"""补绣台 Web 服务（仅 Python 标准库）。

启动：
    python -m app.server                # 监听 0.0.0.0:8000
    python -m app.server --port 8080
    HOST=127.0.0.1 PORT=9000 python -m app.server

也可用 ``docker compose up --build`` 启动（见仓库根目录 docker-compose.yml）。

API：
    GET  /api/health            健康检查
    GET  /api/samples           随附样例清单（samples/manifest.json）
    GET  /samples/<name>        下载随附 DST 样例
    POST /api/analyze           上传 DST + needle_count，返回针号/色段/预览 JSON
    POST /api/repair           上传 DST + needle_count，成功直接返回补绣 DST
                                （元信息在 X-GSB-* 响应头），截断时 422 JSON

上传支持三种编码：multipart/form-data（字段 file + needle_count）、
application/json（{"filename":..., "needle_count":N, "content_base64":...}）、
以及原始 application/octet-stream（落针数走 ?needle_count=N 或 X-Needle-Count）。
"""

from __future__ import annotations

import base64
import binascii
import json
import mimetypes
import os
import re
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__
from .dst_model import DstFormatError, DstTruncated
from .ledger import (
    BadInputError,
    ConflictError,
    LedgerStore,
    NotFoundError,
)
from .repair import (
    NothingToRepairError,
    RepairInputError,
    analyze_document,
    build_repair_bytes,
    parse_completed,
)

ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "web"
SAMPLES_DIR = ROOT / "samples"
DEFAULT_DATA_DIR = ROOT / "data"
MAX_UPLOAD_BYTES = 64 * 1024 * 1024

SAFE_SAMPLE_NAME = re.compile(r"^[A-Za-z0-9._\-一-龥]+$")

MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".dst": "application/octet-stream",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".md": "text/markdown; charset=utf-8",
}


# ---------------------------------------------------------------------------
# multipart/form-data 解析（二进制安全）
# ---------------------------------------------------------------------------

def parse_multipart(body: bytes, content_type: str) -> dict:
    m = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', content_type or "")
    if not m:
        raise RepairInputError("multipart 请求缺少 boundary。")
    boundary = (m.group(1) or m.group(2)).strip().encode("ascii")
    delimiter = b"--" + boundary

    fields: dict[str, str] = {}
    files: dict[str, tuple[str, str, bytes]] = {}

    for part in body.split(delimiter):
        if not part or part in (b"--", b"--\r\n", b"\r\n", b"\n"):
            continue
        if part.startswith(b"--"):
            continue
        header_end = part.find(b"\r\n\r\n")
        if header_end == -1:
            continue
        header_blob = part[:header_end].decode("latin-1", errors="replace")
        content = part[header_end + 4:]
        # 每个部分内容结尾带 CRLF（下一个 boundary 前的分隔）
        if content.endswith(b"\r\n"):
            content = content[:-2]
        elif content.endswith(b"\n"):
            content = content[:-1]

        headers: dict[str, str] = {}
        for line in header_blob.split("\r\n"):
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        cd = headers.get("content-disposition", "")
        name_m = re.search(r'name="([^"]*)"', cd)
        file_m = re.search(r'filename="([^"]*)"', cd)
        field_name = name_m.group(1) if name_m else None
        if file_m and field_name is not None:
            filename = unquote(file_m.group(1))
            # 某些客户端会带路径，只保留 basename
            filename = Path(filename.replace("\\", "/")).name
            ctype = headers.get("content-type", "application/octet-stream")
            files[field_name] = (filename, ctype, content)
        elif field_name is not None:
            fields[field_name] = content.decode("utf-8", errors="replace")

    return {"fields": fields, "files": files}


def load_samples_manifest() -> dict:
    manifest_path = SAMPLES_DIR / "manifest.json"
    if manifest_path.exists():
        try:
            return json.loads(manifest_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    entries = []
    if SAMPLES_DIR.exists():
        for p in sorted(SAMPLES_DIR.glob("*.dst")):
            entries.append({
                "file": p.name,
                "title": p.name,
                "kind": "good",
                "size": p.stat().st_size,
                "presets": [],
                "truncation": None,
            })
    return {"samples": entries}


# ---------------------------------------------------------------------------
# HTTP Handler
# ---------------------------------------------------------------------------

class RepairHandler(BaseHTTPRequestHandler):
    server_version = f"GSBRepairStation/{__version__}"

    # 静默默认访问日志的完整格式，保留一行精简日志
    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        sys.stderr.write(
            f"[{self.log_date_time_string()}] {self.address_string()} {fmt % args}\n"
        )

    # ---- 基础响应 ----
    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Needle-Count")

    def send_json(self, obj: dict, status: int = 200, extra_headers: dict | None = None) -> None:
        payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        for k, v in (extra_headers or {}).items():
            self.send_header(k, str(v))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def send_bytes(
        self,
        data: bytes,
        status: int = 200,
        content_type: str = "application/octet-stream",
        extra_headers: dict | None = None,
        download_name: str | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self._cors()
        if download_name:
            ascii_name = re.sub(r"[^A-Za-z0-9._-]", "_", download_name)
            self.send_header(
                "Content-Disposition",
                f'attachment; filename="{ascii_name}"; '
                f"filename*=UTF-8''{_rfc5987(download_name)}",
            )
        for k, v in (extra_headers or {}).items():
            self.send_header(k, str(v))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def send_static(self, path: Path, download_name: str | None = None) -> None:
        if not path.is_file():
            self.send_json({"ok": False, "error": {"code": "NOT_FOUND", "message": path.name}}, 404)
            return
        ctype = MIME.get(path.suffix.lower(), mimetypes.guess_type(str(path))[0]
                         or "application/octet-stream")
        data = path.read_bytes()
        headers = {"Cache-Control": "no-cache"} if path.suffix in (".html", ".js", ".css") else None
        self.send_bytes(data, content_type=ctype, extra_headers=headers,
                       download_name=download_name)

    def send_error_json(self, status: int, code: str, message: str,
                        extra: dict | None = None) -> None:
        err: dict[str, object] = {"code": code, "message": message}
        if extra:
            err.update(extra)
        self.send_json({"ok": False, "error": err}, status=status)

    # ---- 输入提取 ----
    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_UPLOAD_BYTES:
            raise RepairInputError(f"上传内容超过 {MAX_UPLOAD_BYTES // 1024 // 1024}MB 限制。")
        if length <= 0:
            return b""
        return self.rfile.read(length)

    def _read_json_object(self) -> dict:
        body = self._read_body()
        if not body:
            raise BadInputError("请求体为空，需要 JSON 对象。")
        try:
            obj = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BadInputError(f"JSON 请求体无法解析: {exc}")
        if not isinstance(obj, dict):
            raise BadInputError("JSON 请求体必须是对象。")
        return obj

    @property
    def store(self) -> LedgerStore:
        return self.server.ledger_store  # type: ignore[attr-defined]

    def extract_upload(self, query: dict[str, list[str]]) -> tuple[str | None, bytes, int]:
        content_type = self.headers.get("Content-Type", "")
        body = self._read_body()
        count_raw: str | None = None
        if "needle_count" in query:
            count_raw = query["needle_count"][0]
        elif "count" in query:
            count_raw = query["count"][0]
        hdr_count = self.headers.get("X-Needle-Count")
        if hdr_count is not None:
            count_raw = hdr_count

        filename: str | None = None
        data: bytes = b""

        ct_lower = content_type.lower()
        if ct_lower.startswith("multipart/form-data"):
            form = parse_multipart(body, content_type)
            if "needle_count" in form["fields"]:
                count_raw = form["fields"]["needle_count"]
            elif "count" in form["fields"]:
                count_raw = form["fields"]["count"]
            up = form["files"].get("file")
            if up is None and form["files"]:
                up = next(iter(form["files"].values()))
            if up is None:
                raise RepairInputError("未找到上传的花样文件（multipart 字段名应为 file）。")
            filename, _ctype, data = up
        elif ct_lower.startswith("application/json"):
            try:
                obj = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RepairInputError(f"JSON 请求体无法解析: {exc}")
            if not isinstance(obj, dict):
                raise RepairInputError("JSON 请求体必须是对象。")
            b64 = obj.get("content_base64") or obj.get("data_base64") or obj.get("base64")
            if b64:
                try:
                    data = base64.b64decode(str(b64), validate=True)
                except (ValueError, binascii.Error) as exc:
                    raise RepairInputError(f"content_base64 不是合法 Base64: {exc}")
            elif isinstance(obj.get("content"), str):
                data = obj["content"].encode("latin-1")
            else:
                raise RepairInputError("JSON 请求缺少 content_base64 字段。")
            filename = obj.get("filename") or obj.get("name") or "upload.dst"
            if "needle_count" in obj:
                count_raw = obj["needle_count"]
            elif "count" in obj:
                count_raw = obj["count"]
        else:
            data = body
            qf = query.get("filename", [None])[0]
            filename = unquote(qf) if qf else None

        if not data:
            raise RepairInputError("上传的文件内容为空。")
        completed = parse_completed(count_raw)
        return filename, data, completed

    # ---- 路由 ----
    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        try:
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            query = parse_qs(parsed.query)

            if path in ("/", "/index.html"):
                self.send_static(WEB_DIR / "index.html")
                return
            if path == "/app.js":
                self.send_static(WEB_DIR / "app.js")
                return
            if path == "/ledger.js":
                self.send_static(WEB_DIR / "ledger.js")
                return
            if path == "/styles.css":
                self.send_static(WEB_DIR / "styles.css")
                return
            if path == "/favicon.ico":
                self.send_response(204)
                self._cors()
                self.end_headers()
                return
            if path == "/api/health":
                self.send_json({
                    "ok": True,
                    "service": "gsb-embroidery-repair-station",
                    "version": __version__,
                    "dst_unit": "0.1mm",
                    "stateless": True,
                    "ledger": True,
                    "data_dir": str(self.store.root),
                })
                return
            if path == "/api/samples":
                self.send_json(load_samples_manifest())
                return
            if path.startswith("/samples/"):
                name = path[len("/samples/"):]
                name = Path(name).name  # 防目录穿越
                if not SAFE_SAMPLE_NAME.match(name):
                    self.send_error_json(400, "BAD_SAMPLE_NAME", "非法样例文件名。")
                    return
                self.send_static(SAMPLES_DIR / name, download_name=name)
                return
            if self._handle_ledger_get(path):
                return
            self.send_error_json(404, "NOT_FOUND", f"路径不存在: {path}")
        except NotFoundError as exc:
            self.send_error_json(404, "NOT_FOUND", str(exc))
        except ConflictError as exc:
            self.send_error_json(409, "CONFLICT", str(exc))
        except BadInputError as exc:
            self.send_error_json(400, "BAD_REQUEST", str(exc))
        except Exception as exc:  # pragma: no cover - 兜底
            traceback.print_exc()
            self.send_error_json(500, "INTERNAL", f"服务器内部错误: {exc}")

    # ---- 台账路由（GET / 下载）----
    def _handle_ledger_get(self, path: str) -> bool:
        m = re.fullmatch(r"/api/orders(/([^/]+))?", path)
        if m:
            if m.group(2):
                self.send_json({"ok": True, "order": self.store.get_order(m.group(2))})
            else:
                self.send_json({"ok": True, "orders": self.store.list_orders()})
            return True
        if path == "/api/snapshots":
            self.send_json({"ok": True, "snapshots": self.store.list_snapshots()})
            return True
        m = re.fullmatch(r"/api/snapshots/([^/]+)", path)
        if m:
            self.send_json({"ok": True, "snapshot": self.store.get_snapshot(m.group(1))})
            return True
        m = re.fullmatch(r"/api/orders/([^/]+)/repair", path)
        if m:
            out, meta = self.store.order_repair(m.group(1))
            self.send_bytes(out, extra_headers=self._repair_headers(meta),
                            download_name=meta["filename"])
            return True
        m = re.fullmatch(r"/api/snapshots/([^/]+)/orders/([^/]+)/repair", path)
        if m:
            out, meta = self.store.snapshot_repair(m.group(1), m.group(2))
            self.send_bytes(out, extra_headers=self._repair_headers(meta),
                            download_name=meta["filename"])
            return True
        if path == "/api/stats":
            self.send_json({"ok": True, "stats": self.store.stats()})
            return True
        return False

    @staticmethod
    def _repair_headers(meta: dict) -> dict:
        return {
            "X-GSB-OK": "1",
            "X-GSB-Completed": str(meta["completed"]),
            "X-GSB-Next-Needle": str(meta["next_needle_no"]),
            "X-GSB-Next-Segment": str(meta["next_segment_no"]),
            "X-GSB-Base-Needle": str(meta["new_base_needle"]),
            "X-GSB-Base-Segment": str(meta["new_base_segment"]),
            "X-GSB-Repair-Needles": str(meta["repair_needles"]),
        }

    def do_POST(self) -> None:  # noqa: N802
        try:
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)

            if path == "/api/analyze":
                filename, data, completed = self.extract_upload(query)
                try:
                    payload = analyze_document(data, completed, filename)
                except DstTruncated as exc:
                    self.send_error_json(
                        422, "DST_TRUNCATED", exc.message,
                        extra={"position": exc.position},
                    )
                    return
                except DstFormatError as exc:
                    self.send_error_json(400, "DST_FORMAT", str(exc))
                    return
                except RepairInputError as exc:
                    self.send_error_json(400, "BAD_REQUEST", str(exc))
                    return
                self.send_json(payload)
                return

            if path == "/api/repair":
                filename, data, completed = self.extract_upload(query)
                try:
                    out, meta = build_repair_bytes(data, completed, filename)
                except DstTruncated as exc:
                    self.send_error_json(
                        422, "DST_TRUNCATED", exc.message,
                        extra={"position": exc.position, "downloadable": False},
                    )
                    return
                except DstFormatError as exc:
                    self.send_error_json(400, "DST_FORMAT", str(exc))
                    return
                except NothingToRepairError as exc:
                    self.send_error_json(409, "NOTHING_TO_REPAIR", str(exc),
                                        extra={"downloadable": False})
                    return
                except RepairInputError as exc:
                    self.send_error_json(400, "BAD_REQUEST", str(exc))
                    return
                self.send_bytes(
                    out,
                    content_type="application/octet-stream",
                    extra_headers=self._repair_headers(meta),
                    download_name=meta["filename"],
                )
                return

            if self._handle_ledger_post(path, query):
                return

            self.send_error_json(404, "NOT_FOUND", f"路径不存在: {path}")
        except (BadInputError, RepairInputError) as exc:
            self.send_error_json(400, "BAD_REQUEST", str(exc))
        except ConflictError as exc:
            self.send_error_json(409, "CONFLICT", str(exc))
        except NotFoundError as exc:
            self.send_error_json(404, "NOT_FOUND", str(exc))
        except DstTruncated as exc:
            self.send_error_json(
                422, "DST_TRUNCATED", exc.message,
                extra={"position": exc.position, "downloadable": False},
            )
        except DstFormatError as exc:
            self.send_error_json(400, "DST_FORMAT", str(exc))
        except Exception as exc:  # pragma: no cover - 兜底
            traceback.print_exc()
            self.send_error_json(500, "INTERNAL", f"服务器内部错误: {exc}")

    # ---- 台账路由（POST）----
    def _handle_ledger_post(self, path: str, query: dict) -> bool:
        if path == "/api/orders":
            content_type = self.headers.get("Content-Type", "")
            if content_type.lower().startswith("multipart/form-data"):
                form = parse_multipart(self._read_body(), content_type)
                up = form["files"].get("file") or next(iter(form["files"].values()), None)
                if up is None:
                    raise BadInputError("未找到上传的花样文件（multipart 字段名应为 file）。")
                filename, _ctype, data = up
                machine = form["fields"].get("machine")
            else:
                obj = self._read_json_object()
                b64 = obj.get("content_base64") or obj.get("data_base64") or obj.get("base64")
                if not b64:
                    raise BadInputError("JSON 请求缺少 content_base64 字段。")
                try:
                    data = base64.b64decode(str(b64), validate=True)
                except (ValueError, binascii.Error) as exc:
                    raise BadInputError(f"content_base64 不是合法 Base64: {exc}")
                filename = obj.get("filename") or "upload.dst"
                machine = obj.get("machine")
            if not data:
                raise BadInputError("上传的文件内容为空。")
            order = self.store.create_order(data, filename, machine)
            self.send_json({"ok": True, "order": order}, status=201)
            return True

        m = re.fullmatch(r"/api/orders/([^/]+)/updates", path)
        if m:
            obj = self._read_json_object()
            order = self.store.update_order(
                m.group(1), obj.get("stitched"), obj.get("ripped")
            )
            self.send_json({"ok": True, "order": order})
            return True

        m = re.fullmatch(r"/api/orders/([^/]+)/close", path)
        if m:
            order = self.store.close_order(m.group(1))
            self.send_json({"ok": True, "order": order})
            return True

        if path == "/api/snapshots":
            obj = {}
            if (self.headers.get("Content-Type", "").lower().startswith("application/json")
                    and int(self.headers.get("Content-Length") or 0) > 0):
                obj = self._read_json_object()
            snapshot = self.store.create_snapshot(obj.get("note"))
            self.send_json({"ok": True, "snapshot": snapshot}, status=201)
            return True

        if path == "/api/cleanup":
            report = self.store.cleanup()
            self.send_json({"ok": True, "cleanup": report})
            return True
        return False


def _rfc5987(name: str) -> str:
    from urllib.parse import quote

    return quote(name, safe="")


def create_server(
    host: str = "0.0.0.0", port: int = 8000,
    data_dir: str | os.PathLike[str] | None = None,
) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), RepairHandler)
    server.daemon_threads = True
    server.ledger_store = LedgerStore(data_dir or os.environ.get(
        "GSB_DATA_DIR", str(DEFAULT_DATA_DIR)
    ))
    return server


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="GSB 绣花断线补绣台")
    parser.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("GSB_DATA_DIR", str(DEFAULT_DATA_DIR)),
        help="工单台账数据目录（环境变量 GSB_DATA_DIR）。",
    )
    args = parser.parse_args(argv)

    server = create_server(args.host, args.port, args.data_dir)
    sys.stderr.write(
        f"GSB 绣花断线补绣台 v{__version__} 启动: http://{args.host}:{args.port}\n"
        f"  静态界面: /   单文件 API: /api/analyze  /api/repair\n"
        f"  工单台账: /api/orders  /api/snapshots  /api/cleanup\n"
        f"  数据目录: {server.ledger_store.root}\n"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        sys.stderr.write("\n收到中断，服务停止。\n")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
