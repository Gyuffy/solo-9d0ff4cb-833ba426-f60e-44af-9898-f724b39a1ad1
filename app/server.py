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
import re
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__
from .dst_model import DstFormatError, DstTruncated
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
            self.send_error_json(404, "NOT_FOUND", f"路径不存在: {path}")
        except Exception as exc:  # pragma: no cover - 兜底
            traceback.print_exc()
            self.send_error_json(500, "INTERNAL", f"服务器内部错误: {exc}")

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
                headers = {
                    "X-GSB-OK": "1",
                    "X-GSB-Completed": str(meta["completed"]),
                    "X-GSB-Next-Needle": str(meta["next_needle_no"]),
                    "X-GSB-Next-Segment": str(meta["next_segment_no"]),
                    "X-GSB-Base-Needle": str(meta["new_base_needle"]),
                    "X-GSB-Base-Segment": str(meta["new_base_segment"]),
                    "X-GSB-Repair-Needles": str(meta["repair_needles"]),
                }
                self.send_bytes(
                    out,
                    content_type="application/octet-stream",
                    extra_headers=headers,
                    download_name=meta["filename"],
                )
                return

            self.send_error_json(404, "NOT_FOUND", f"路径不存在: {path}")
        except RepairInputError as exc:
            self.send_error_json(400, "BAD_REQUEST", str(exc))
        except Exception as exc:  # pragma: no cover - 兜底
            traceback.print_exc()
            self.send_error_json(500, "INTERNAL", f"服务器内部错误: {exc}")


def _rfc5987(name: str) -> str:
    from urllib.parse import quote

    return quote(name, safe="")


def create_server(host: str = "0.0.0.0", port: int = 8000) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), RepairHandler)
    server.daemon_threads = True
    return server


def main(argv: list[str] | None = None) -> int:
    import argparse
    import os

    parser = argparse.ArgumentParser(description="GSB 绣花断线补绣台")
    parser.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    args = parser.parse_args(argv)

    server = create_server(args.host, args.port)
    sys.stderr.write(
        f"GSB 绣花断线补绣台 v{__version__} 启动: http://{args.host}:{args.port}\n"
        f"  静态界面: /   API: /api/analyze  /api/repair  样例: /api/samples\n"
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
