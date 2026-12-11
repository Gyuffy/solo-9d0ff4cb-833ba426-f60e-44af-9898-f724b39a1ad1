#!/usr/bin/env python3
"""生成 2.4 万针 / 六色段的平绣压力样件（确定性，不含时间戳）。

用于工单台账的容量 / 内存验收剧情（见 :mod:`scripts.stress_scenario`）：

* 恰好 ``24000`` 个普通落针、``6`` 个色段（每段 4000 针）、5 次换色；
* 全部单针位移都在 DST 单条记录 ±121（0.1mm）范围内，可直接被
  :func:`app.dst_model.parse_dst` 解析，并可在任意累计值下生成补绣件；
* 花样由固定正弦波参数生成，重复运行逐字节一致。

运行：python3 scripts/build_stress_sample.py
输出：samples/stress_24k_6seg.dst（并在 manifest 中由 build_samples 登记时使用）
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.dst_codec import (  # noqa: E402
    KIND_COLOR_CHANGE,
    KIND_END,
    KIND_JUMP,
    KIND_STITCH,
    build_header,
    chunk_move,
    encode_delta,
)
from app.dst_model import parse_dst  # noqa: E402

NEEDLES_PER_SEGMENT = 4000
SEGMENT_COUNT = 6
TOTAL_NEEDLES = NEEDLES_PER_SEGMENT * SEGMENT_COUNT  # 24000
OUT_PATH = ROOT / "samples" / "stress_24k_6seg.dst"


def build_stress_design() -> bytes:
    """构造 24000 针、6 色段、单针位移不越界的花样。"""
    buf = bytearray()
    x = y = 0
    needles = 0
    jumps = 0

    def jump_to(tx: int, ty: int) -> None:
        nonlocal x, y, jumps
        for dx, dy in chunk_move(tx - x, ty - y):
            buf.extend(encode_delta(dx, dy, KIND_JUMP))
            jumps += 1
        x, y = tx, ty

    def stitch_to(tx: int, ty: int) -> None:
        nonlocal x, y, needles
        dx, dy = tx - x, ty - y
        if abs(dx) > 121 or abs(dy) > 121:
            raise ValueError(f"单针位移越界: ({dx},{dy})")
        buf.extend(encode_delta(dx, dy, KIND_STITCH))
        x, y = tx, ty
        needles += 1

    # 原点抬针定位到第一针起点（与演示花样一致的定位习惯）
    jump_to(-120, -60)

    for seg in range(SEGMENT_COUNT):
        if seg > 0:
            buf.extend(encode_delta(0, 0, KIND_COLOR_CHANGE))
            # 段间抬针移动到下一段基线（长距自动拆跳针，不计落针）
            jump_to(-120, -60 + seg * 24)
        base_y = -60 + seg * 24
        for i in range(NEEDLES_PER_SEGMENT):
            # 相邻点位移经参数控制在 ±121 内：X 每针 +6（整段 4000 针 → +24000，
            # 段末抬针复位），Y 为低频正弦，单针变化很小。
            tx = -120 + (i + 1) * 6
            ty = base_y + int(round(40 * math.sin((i + 1) * math.pi / 53.0)))
            stitch_to(tx, ty)
        # 段末抬针回到下一段起点附近（不计落针）
        jump_to(-120, base_y)

    buf.extend(encode_delta(0, 0, KIND_END))
    if needles != TOTAL_NEEDLES:
        raise AssertionError(f"落针数 {needles} != {TOTAL_NEEDLES}")
    return bytes(buf)


def stress_header(body: bytes, doc) -> bytes:
    minx, miny, maxx, maxy = doc.bounds
    fields = [
        ("LA", "STRESS-24K-6SEG"),
        ("ST", f"{TOTAL_NEEDLES:7d}"),
        ("CO", f"{SEGMENT_COUNT - 1:3d}"),
        ("+X", f"{maxx:5d}"),
        ("-X", f"{abs(minx):5d}"),
        ("+Y", f"{maxy:5d}"),
        ("-Y", f"{abs(miny):5d}"),
        ("AX", f"{doc.stitches[-1].x:+d}"),
        ("AY", f"{-doc.stitches[-1].y:+d}"),
        ("MX", f"{0:5d}"),
        ("MY", f"{0:5d}"),
        ("PD", "******"),
    ]
    return build_header(fields)


def main() -> Path:
    body = build_stress_design()
    # 先用一个占位头解析一次以拿到真实包围盒，再写正式头
    placeholder = build_header([("LA", "STRESS-24K-6SEG"), ("ST", "24000"),
                                ("CO", "5"), ("PD", "******")]) + body
    doc = parse_dst(placeholder)
    if len(doc.stitches) != TOTAL_NEEDLES or len(doc.segments) != SEGMENT_COUNT:
        raise AssertionError("压力样件针数 / 色段数不符合契约")
    out = stress_header(body, doc) + body
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_bytes(out)
    check = parse_dst(out)
    print(
        f"{OUT_PATH.name}: {OUT_PATH.stat().st_size} 字节; "
        f"落针 {len(check.stitches)}; 色段 {len(check.segments)}; "
        f"跳针 {sum(1 for r in check.records if r.kind == KIND_JUMP)}; "
        f"换色 {sum(1 for r in check.records if r.kind == KIND_COLOR_CHANGE)}; "
        f"记录 {len(check.records)}"
    )
    for seg in check.segments:
        print(f"  色段 {seg.no}: 针 {seg.needle_start}..{seg.needle_end} "
              f"({seg.count} 针)")
    return OUT_PATH


if __name__ == "__main__":
    main()
