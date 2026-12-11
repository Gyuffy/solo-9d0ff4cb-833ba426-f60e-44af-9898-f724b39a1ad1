#!/usr/bin/env python3
"""端到端业务剧情验证：直接打正在运行的补绣台 HTTP 服务。

剧情：
  1. 上传随附完好花样 demo_flat.dst，填入首轮落针数 28（恰好绣完色段1）；
     核对下一针 = 原花样第 29 针 / 第 2 色段，下载 R1 补绣 DST 并校验字节。
  2. 上传两个截断副本，核对 422 与截断位置，且当次无补绣件；
     随后再传完好花样仍正常（无状态）。
  3. 模拟第二次断线：把 R1 拿到“没有原档和历史”的补绣台，只上传 R1 + 本轮
     落针数 27（R1 内色段2 恰好绣完），核对下一针 = 原花样第 56 针 / 第 3 段，
     下载 R2 并核对其首针落点与原花样第 56 针一致、头部基准已滚动。
  4. 静态页面与样例清单可访问。

用法：python3 scripts/verify_scenario.py [base_url]
默认 http://127.0.0.1:8000
"""

from __future__ import annotations

import json
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.dst_model import parse_dst  # noqa: E402

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
SAMPLES = ROOT / "samples"
PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name} {detail}")
    else:
        FAIL += 1
        print(f"  ❌ {name} {detail}")


def multipart(url: str, fields: dict[str, str], filename: str, data: bytes,
              field_name: str = "file"):
    boundary = "----verify" + uuid.uuid4().hex
    body = b""
    for k, v in fields.items():
        body += (f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n'
                 f"{v}\r\n").encode()
    body += (f'--{boundary}\r\nContent-Disposition: form-data; name="{field_name}"; '
             f'filename="{filename}"\r\nContent-Type: application/octet-stream\r\n\r\n').encode()
    body += data + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        resp = urllib.request.urlopen(req, timeout=20)
        return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def get(url: str):
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read()


def main() -> int:
    good = (SAMPLES / "demo_flat.dst").read_bytes()
    orig = parse_dst(good)

    print(f"== 补绣台剧情验证，目标 {BASE} ==")
    status, _h, health = get(f"{BASE}/api/health")
    check("健康检查", status == 200 and json.loads(health)["ok"])

    print("\n[1] 首轮断线：原花样 + 落针数 28（色段1恰好绣完）")
    status, _h, raw = multipart(f"{BASE}/api/analyze", {"needle_count": "28"},
                                 "demo_flat.dst", good)
    check("analyze HTTP 200", status == 200, f"status={status}")
    a1 = json.loads(raw)
    check("下一针针号 = 29", a1["plan"]["next_needle_no"] == 29,
          f"got {a1['plan']['next_needle_no']}")
    check("下一针色段 = 2", a1["plan"]["next_segment_no"] == 2,
          f"got {a1['plan']['next_segment_no']}")
    check("色段表 3 段且范围正确",
          [(s["original_needle_start"], s["original_needle_end"]) for s in a1["segments"]]
          == [(1, 28), (29, 55), (56, 81)])
    check("接针起点 = (28,28)（色段2首针记录起点）",
          a1["plan"]["join_start"] == [28, 28], str(a1["plan"]["join_start"]))

    status, headers, r1 = multipart(f"{BASE}/api/repair", {"needle_count": "28"},
                                    "demo_flat.dst", good)
    check("repair HTTP 200 返回 DST", status == 200 and r1[:512] and r1[-3:] == b"\x00\x00\xf3",
          f"status={status} len={len(r1)}")
    check("响应头 X-GSB-Next-Needle=29", headers.get("X-GSB-Next-Needle") == "29",
          str(headers.get("X-GSB-Next-Needle")))
    check("响应头 X-GSB-Next-Segment=2", headers.get("X-GSB-Next-Segment") == "2")
    r1doc = parse_dst(r1)
    target29 = orig.stitches[28]
    check("R1 第一针落点 == 原花样第29针落点",
          (r1doc.stitches[0].x, r1doc.stitches[0].y) == (target29.x, target29.y),
          f"R1=({r1doc.stitches[0].x},{r1doc.stitches[0].y}) "
          f"orig29=({target29.x},{target29.y})")
    first_stitch_rec = next(r for r in r1doc.records if r.kind == "stitch")
    check("R1 第一针记录字节与原第29针记录逐字节相同",
          first_stitch_rec.raw == orig.records[target29.record_index].raw)
    check("R1 溯源基准 B=29 / S=2",
          r1doc.base_needle == 29 and r1doc.base_segment == 2)
    check("R1 保留后续换色 1 次（2→3，原处）",
          sum(1 for r in r1doc.records if r.kind == "color_change") == 1)
    with tempfile.NamedTemporaryFile(suffix=".dst", delete=False) as tf:
        tf.write(r1)
        r1_path = Path(tf.name)
    print(f"    R1 已保存临时文件 {r1_path}（{len(r1)} 字节）")

    print("\n[2] 截断副本：指出位置、当次无补绣件、之后仍可处理完好花样")
    for name, expect_off, expect_idx in (
        ("demo_flat_trunc_mid.dst", 632, 40),
        ("demo_flat_trunc_records.dst", 677, 55),
    ):
        td = (SAMPLES / name).read_bytes()
        status, _h, raw = multipart(f"{BASE}/api/analyze", {"needle_count": "5"}, name, td)
        err = json.loads(raw).get("error", {})
        pos = err.get("position", {})
        check(f"{name} analyze 422 DST_TRUNCATED",
              status == 422 and err.get("code") == "DST_TRUNCATED", f"status={status}")
        check(f"{name} 位置 offset={expect_off}", pos.get("offset") == expect_off,
              f"got {pos.get('offset')}")
        check(f"{name} 记录序号={expect_idx}", pos.get("record_index") == expect_idx,
              f"got {pos.get('record_index')}")
        status, _h, raw2 = multipart(f"{BASE}/api/repair", {"needle_count": "5"}, name, td)
        check(f"{name} repair 422 且无 DST 下载",
              status == 422 and json.loads(raw2)["error"]["code"] == "DST_TRUNCATED",
              f"status={status}")

    status, _h, raw = multipart(f"{BASE}/api/analyze", {"needle_count": "0"},
                                "demo_flat.dst", good)
    check("截断之后再传完好花样仍 200（无状态）",
          status == 200 and json.loads(raw)["plan"]["next_needle_no"] == 1)

    print("\n[3] 二次断线：补绣台只有 R1（无原档/历史）+ 本轮落针数 27")
    status, _h, raw = multipart(f"{BASE}/api/analyze", {"needle_count": "27"},
                                "repair_round1.dst", r1)
    check("R1 分析 200", status == 200, f"status={status}")
    a2 = json.loads(raw)
    check("R1+27 → 原花样下一针 = 56", a2["plan"]["next_needle_no"] == 56,
          f"got {a2['plan']['next_needle_no']}")
    check("R1+27 → 色段 = 3", a2["plan"]["next_segment_no"] == 3,
          f"got {a2['plan']['next_segment_no']}")
    check("R1 被识别为补绣文件且基准正确",
          a2["provenance"]["kind"] == "repair"
          and a2["provenance"]["base_needle"] == 29
          and a2["provenance"]["base_segment"] == 2)

    status, headers, r2 = multipart(f"{BASE}/api/repair", {"needle_count": "27"},
                                    "repair_round1.dst", r1)
    check("R2 repair 200", status == 200 and r2[-3:] == b"\x00\x00\xf3", f"status={status}")
    check("R2 响应头 Next=56/Seg=3",
          headers.get("X-GSB-Next-Needle") == "56" and headers.get("X-GSB-Next-Segment") == "3")
    r2doc = parse_dst(r2)
    target56 = orig.stitches[55]  # 原针 56 → 0-based 55
    check("R2 第一针落点 == 原花样第56针落点",
          (r2doc.stitches[0].x, r2doc.stitches[0].y) == (target56.x, target56.y),
          f"R2=({r2doc.stitches[0].x},{r2doc.stitches[0].y}) "
          f"orig56=({target56.x},{target56.y})")
    check("R2 头部基准滚动为 B=56 / S=3（可继续链式）",
          r2doc.base_needle == 56 and r2doc.base_segment == 3)
    check("R2 补绣针数 = 26（原针 56..81）", len(r2doc.stitches) == 26,
          f"got {len(r2doc.stitches)}")

    print("\n[4] 网页与样例接口")
    for path, token in (("/", "绣花"), ("/app.js", "addEventListener"),
                        ("/styles.css", ":root"), ("/api/samples", "demo_flat")):
        status, _h, body = get(f"{BASE}{path}")
        check(f"GET {path} 200 且含 {token!r}", status == 200 and token.encode() in body,
              f"status={status}")

    print(f"\n==== 结果：{PASS} 通过，{FAIL} 失败 ====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
