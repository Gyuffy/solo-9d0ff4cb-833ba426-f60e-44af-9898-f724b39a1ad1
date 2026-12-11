#!/usr/bin/env python3
"""生成随附样例花样与截断副本，并写出 samples/manifest.json。

生成内容（全部为确定性产物，不含时间戳）：

* ``demo_flat.dst``                 平绣演示花样：3 个色段（红方 / 蓝圆带跳针缺口 / 绿三角），
                                     含原点定位跳针、段间换色、段内跳针与段间长距跳针；
* ``demo_flat_repair_after28.dst``  由 demo_flat 在第 28 针（色段 1 恰好绣完）断线后
                                     生成的补绣件，头部内嵌原针号/色段基准，供“只有补绣
                                     文件的补绣台”链式续绣演练；
* ``demo_flat_trunc_mid.dst``       针步记录中间截断（第 41 条记录只留 2/3 字节）；
* ``demo_flat_trunc_records.dst``   按完整记录边界截断（55 条记录后缺少 0xF3 结束标记）；
* ``manifest.json``                 样例清单、已知断点预设与截断位置契约。

运行：python3 scripts/build_samples.py
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.dst_codec import (  # noqa: E402
    HEADER_SIZE,
    KIND_COLOR_CHANGE,
    KIND_END,
    KIND_JUMP,
    KIND_STITCH,
    build_header,
    chunk_move,
    encode_delta,
)
from app.dst_model import DstTruncated, parse_dst  # noqa: E402
from app.repair import make_plan  # noqa: E402

SAMPLES = ROOT / "samples"


class DesignBuilder:
    """按绝对目标点累积构造 DST 体；位移自动拆分 / 编码。"""

    def __init__(self) -> None:
        self.buf = bytearray()
        self.x = 0
        self.y = 0
        self.needle_count = 0
        self.jump_count = 0
        self.cc_count = 0

    def jump_to(self, x: int, y: int) -> None:
        for dx, dy in chunk_move(x - self.x, y - self.y):
            self.buf.extend(encode_delta(dx, dy, KIND_JUMP))
            self.jump_count += 1
        self.x, self.y = x, y

    def stitch_to(self, x: int, y: int) -> None:
        dx, dy = x - self.x, y - self.y
        if abs(dx) > 121 or abs(dy) > 121:
            raise ValueError(f"单针位移过大: ({dx},{dy})")
        self.buf.extend(encode_delta(dx, dy, KIND_STITCH))
        self.x, self.y = x, y
        self.needle_count += 1

    def line_to(self, x: int, y: int, step: int = 10) -> None:
        """从当前点沿直线细分到 ``(x,y)``，每段长度尽量不超过 step（单位 0.1mm）。"""
        dx, dy = x - self.x, y - self.y
        length = (dx * dx + dy * dy) ** 0.5
        n = max(1, int((length + step - 1) // step))
        sx, sy = self.x, self.y
        for i in range(1, n + 1):
            px = int(round(sx + dx * i / n))
            py = int(round(sy + dy * i / n))
            self.stitch_to(px, py)

    def color_change(self) -> None:
        self.buf.extend(encode_delta(0, 0, KIND_COLOR_CHANGE))
        self.cc_count += 1

    def end(self) -> None:
        self.buf.extend(encode_delta(0, 0, KIND_END))


def build_demo_design() -> bytes:
    d = DesignBuilder()

    # ---- 色段 1（红）：位于 x=-170 附近的正方形轮廓，边长 70（7 段×10）----
    p0 = (-185, -35)
    d.jump_to(*p0)                      # 原点抬针定位到第一针起点（拆成 2 条跳针）
    d.line_to(-115, -35, step=10)       # 下边 7 针
    d.line_to(-115, 35, step=10)        # 右边 7 针
    d.line_to(-185, 35, step=10)        # 上边 7 针
    d.line_to(-185, -35, step=10)       # 左边 7 针，闭合 → 色段1共 28 针
    assert d.needle_count == 28, d.needle_count

    d.color_change()                    # 换色 1 → 色段 2

    # ---- 色段 2（蓝）：圆心 (0,0) 半径 40 的圆弧，含一处段内跳针缺口 ----
    start = (28, 28)                    # 角度 45°
    d.jump_to(*start)                   # 从方角落点长距抬针（拆成 2 条）
    # 弧段 A：45° → 225°（上半圆+左侧），18 针
    for i in range(1, 19):
        import math
        ang = math.radians(45 + 10 * i)
        d.stitch_to(int(round(40 * math.cos(ang))), int(round(40 * math.sin(ang))))
    assert d.needle_count == 28 + 18
    # 段内跳针：从 225° 点 (-28,-28) 抬针跨过底部缺口到 315° 点 (28,-28)
    d.jump_to(28, -28)
    # 弧段 B：315° → 405°(=45°) 右侧四分之一圆，9 针
    for i in range(1, 10):
        import math
        ang = math.radians(315 + 10 * i)
        d.stitch_to(int(round(40 * math.cos(ang))), int(round(40 * math.sin(ang))))
    assert d.needle_count == 55, d.needle_count
    assert (d.x, d.y) == (28, 28)

    d.color_change()                    # 换色 2 → 色段 3

    # ---- 色段 3（绿）：x=170 附近的三角形轮廓 ----
    top = (170, 40)
    d.jump_to(*top)                     # 长距抬针到三角形顶点（拆成 2 条）
    d.line_to(130, -35, step=10)        # 左边 85 → 9 针
    d.line_to(210, -35, step=10)        # 底边 80 → 8 针
    d.line_to(170, 40, step=10)          # 右边 85 → 9 针
    assert d.needle_count == 81, d.needle_count

    d.end()
    return bytes(d.buf)


def demo_header(body: bytes) -> bytes:
    # 与设计实际包围盒一致的标准头部字段（不含 GSB 溯源字段 = 原始花样）
    # 轨迹范围在 build_demo_design 中固定：x[-185,210] y[-35,40]
    fields = [
        ("LA", "DEMO-FLAT"),
        ("ST", f"{81:7d}"),
        ("CO", f"{2:3d}"),
        ("+X", f"{210:5d}"),
        ("-X", f"{185:5d}"),
        ("+Y", f"{40:5d}"),
        ("-Y", f"{35:5d}"),
        ("AX", f"{170:+d}"),
        ("AY", f"{-40:+d}"),
        ("MX", f"{0:5d}"),
        ("MY", f"{0:5d}"),
        ("PD", "******"),
    ]
    return build_header(fields)


def sha256_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def preset_expectations(doc, completed_values: list[int]) -> list[dict]:
    out = []
    for k in completed_values:
        plan = make_plan(doc, k)
        if plan.finished:
            out.append({"completed": k, "finished": True})
        else:
            out.append({
                "completed": k,
                "next_needle_no": plan.next_original_needle,
                "next_segment_no": plan.next_original_segment,
                "next_local_needle_no": plan.next_local_needle_no,
            })
    return out


def truncation_contract(data: bytes, cut: int) -> dict:
    truncated = data[:cut]
    try:
        parse_dst(truncated)
    except DstTruncated as exc:
        return {
            "cut_bytes": cut,
            "expected_position": exc.position,
            "message": exc.message,
        }
    raise RuntimeError(f"截断副本 {cut} 字节竟然解析成功，生成脚本有误")


def main() -> None:
    SAMPLES.mkdir(parents=True, exist_ok=True)

    body = build_demo_design()
    good = demo_header(body) + body
    good_path = SAMPLES / "demo_flat.dst"
    good_path.write_bytes(good)

    doc = parse_dst(good)
    print(f"demo_flat.dst: {len(good)} 字节; 记录 {len(doc.records)}; "
          f"落针 {len(doc.stitches)}; 跳针 "
          f"{sum(1 for r in doc.records if r.kind == KIND_JUMP)}; "
          f"换色 {sum(1 for r in doc.records if r.kind == KIND_COLOR_CHANGE)}; "
          f"色段 {len(doc.segments)}")
    for seg in doc.segments:
        print(f"  色段 {seg.no}: 针 {seg.needle_start}..{seg.needle_end} "
              f"({seg.count} 针) 段末换色={seg.color_change_record_index is not None}")

    # 预生成的一轮补绣件：在第 28 针后（色段 1 恰好结束）断线
    from app.repair import build_repair_bytes
    repair1, meta1 = build_repair_bytes(good, 28, "demo_flat")
    repair_path = SAMPLES / "demo_flat_repair_after28.dst"
    repair_path.write_bytes(repair1)
    r1doc = parse_dst(repair1)
    print(f"demo_flat_repair_after28.dst: {len(repair1)} 字节; 基准针号 "
          f"{r1doc.base_needle} 基准色段 {r1doc.base_segment}; "
          f"补绣落针 {len(r1doc.stitches)}; meta next="
          f"{meta1['next_needle_no']}/段{meta1['next_segment_no']}")

    # 截断副本 1：保留 40 条完整记录 + 第 41 条的前 2 字节
    cut_mid = HEADER_SIZE + 40 * 3 + 2
    trunc_mid = good[:cut_mid]
    mid_path = SAMPLES / "demo_flat_trunc_mid.dst"
    mid_path.write_bytes(trunc_mid)
    mid_contract = truncation_contract(good, cut_mid)
    print("demo_flat_trunc_mid.dst:", mid_contract["expected_position"])

    # 截断副本 2：恰好保留 55 条完整记录，缺少结束标记
    cut_rec = HEADER_SIZE + 55 * 3
    trunc_rec = good[:cut_rec]
    rec_path = SAMPLES / "demo_flat_trunc_records.dst"
    rec_path.write_bytes(trunc_rec)
    rec_contract = truncation_contract(good, cut_rec)
    print("demo_flat_trunc_records.dst:", rec_contract["expected_position"])

    # 24000 针 / 6 色段压力样件（工单台账容量 / 内存验收用），由独立模块确定性生成
    from scripts.build_stress_sample import main as build_stress
    stress_path = build_stress()
    stress_doc = parse_dst(stress_path.read_bytes())
    stress_entry = {
        "file": stress_path.name,
        "title": "压力样件：24000 落针 / 6 色段平绣花样",
        "kind": "good",
        "description": (
            "每色段 4000 针、共 6 段 24000 个普通落针、5 次换色；"
            "用于工单台账 30+40 单、千次拆补、快照与整理的容量 / 内存验收剧情。"
        ),
        "size": stress_path.stat().st_size,
        "sha256": sha256_file(stress_path),
        "counts": {
            "needles": len(stress_doc.stitches),
            "records": len(stress_doc.records),
            "jumps": sum(1 for r in stress_doc.records if r.kind == KIND_JUMP),
            "color_changes": sum(
                1 for r in stress_doc.records if r.kind == KIND_COLOR_CHANGE
            ),
            "segments": len(stress_doc.segments),
        },
        "segments": [
            {"segment_no": s.no, "needle_start": s.needle_start,
             "needle_end": s.needle_end, "count": s.count}
            for s in stress_doc.segments
        ],
        "presets": [],
    }

    manifest = {
        "manifest_version": 1,
        "unit": "0.1mm",
        "counting_convention": (
            "落针数=文件内普通落针记录的已完成条数；跳针/换色/结束不计。"
            "填入 K 后下一针为该文件第 K+1 针；补绣文件头部 GSB-BASE-* "
            "给出其在原花样中的针号/色段基准。"
        ),
        "samples": [
            {
                "file": "demo_flat.dst",
                "title": "平绣演示花样（3 色段 · 含跳针与换色）",
                "kind": "good",
                "description": (
                    "红色正方形轮廓 → 蓝色带跳针缺口的圆弧 → 绿色三角形；"
                    "含原点抬针定位、2 次换色、7 条跳针记录，共 81 个落针。"
                ),
                "size": good_path.stat().st_size,
                "sha256": sha256_file(good_path),
                "counts": {
                    "needles": len(doc.stitches),
                    "records": len(doc.records),
                    "jumps": sum(1 for r in doc.records if r.kind == KIND_JUMP),
                    "color_changes": sum(
                        1 for r in doc.records if r.kind == KIND_COLOR_CHANGE
                    ),
                    "segments": len(doc.segments),
                },
                "segments": [
                    {"segment_no": s.no, "needle_start": s.needle_start,
                     "needle_end": s.needle_end, "count": s.count}
                    for s in doc.segments
                ],
                "presets": [
                    {"label": "从头开始（落针数 0）", "completed": 0,
                     "expect": preset_expectations(doc, [0])[0]},
                    {"label": "色段1恰好绣完（已落 28 针）", "completed": 28,
                     "expect": preset_expectations(doc, [28])[0]},
                    {"label": "色段2 弧段A 后（已落 46 针）", "completed": 46,
                     "expect": preset_expectations(doc, [46])[0]},
                    {"label": "色段2 中段（已落 40 针）", "completed": 40,
                     "expect": preset_expectations(doc, [40])[0]},
                    {"label": "色段2恰好绣完（已落 55 针）", "completed": 55,
                     "expect": preset_expectations(doc, [55])[0]},
                    {"label": "最后一针前（已落 80 针）", "completed": 80,
                     "expect": preset_expectations(doc, [80])[0]},
                ],
            },
            {
                "file": "demo_flat_repair_after28.dst",
                "title": "一轮补绣件（第 28 针后断点 · 可用于二次续绣演练）",
                "kind": "repair",
                "description": (
                    "由 demo_flat.dst 在 28 针后生成的补绣 DST；头部内嵌 "
                    "GSB-BASE-NEEDLE=29、GSB-BASE-SEGMENT=2。把它上传到没有原档"
                    "和历史记录的补绣台，填入本轮落针数即可继续按原花样针号/色段续绣。"
                ),
                "size": repair_path.stat().st_size,
                "sha256": sha256_file(repair_path),
                "provenance": {
                    "base_needle": r1doc.base_needle,
                    "base_segment": r1doc.base_segment,
                    "original_needles": r1doc.original_needles,
                    "original_segments": r1doc.original_segments,
                },
                "counts": {"needles": len(r1doc.stitches),
                           "records": len(r1doc.records)},
                "presets": [
                    {"label": "本轮 0 针（接原第 29 针 / 色段2）", "completed": 0,
                     "expect": preset_expectations(r1doc, [0])[0]},
                    {"label": "本轮 10 针（→ 原第 39 针）", "completed": 10,
                     "expect": preset_expectations(r1doc, [10])[0]},
                    {"label": "本轮 18 针（弧段A 完，接弧段B）", "completed": 18,
                     "expect": preset_expectations(r1doc, [18])[0]},
                    {"label": "本轮 26 针（→ 原第 55 针）", "completed": 26,
                     "expect": preset_expectations(r1doc, [26])[0]},
                    {"label": "本轮 27 针（色段2 绣完 → 原第 56 针 / 色段3）",
                     "completed": 27,
                     "expect": preset_expectations(r1doc, [27])[0]},
                ],
            },
            {
                "file": "demo_flat_trunc_mid.dst",
                "title": "截断副本 A：针步记录中间截断（2/3 字节）",
                "kind": "truncated",
                "description": "保留完整 512 字节头部、40 条完整记录与第 41 条记录的前 2 字节。",
                "size": mid_path.stat().st_size,
                "sha256": sha256_file(mid_path),
                "truncation": mid_contract,
                "presets": [],
            },
            {
                "file": "demo_flat_trunc_records.dst",
                "title": "截断副本 B：完整记录边界截断（缺结束标记）",
                "kind": "truncated",
                "description": "保留完整头部与前 55 条完整记录，文件在第 55 条记录后结束，无 0xF3。",
                "size": rec_path.stat().st_size,
                "sha256": sha256_file(rec_path),
                "truncation": rec_contract,
                "presets": [],
            },
            stress_entry,
        ],
    }
    (SAMPLES / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print("manifest.json 已写出，样例生成完成。")


if __name__ == "__main__":
    main()
