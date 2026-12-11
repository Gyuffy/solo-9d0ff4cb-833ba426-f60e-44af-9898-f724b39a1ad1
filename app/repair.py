"""补绣方案：根据“已完成落针数”计算接针位置并生成补绣 DST。

核心约定（网页与 API 均按此口径）：

* 落针数 ``K`` 指当前上传文件中**已经完成的普通落针记录条数**；
  抬针跳针、换色、结束指令都不是落针，不参与计数。
* 该文件的第 ``K`` 个 0-based 落针（即第 ``K+1`` 针）就是下一针。
* 原始花样文件没有 GSB 溯源字段，其第 1 针对应原花样针号 1、色段 1。
* 我们生成的补绣文件在 512 字节头部写入 ``GSB-BASE-NEEDLE`` /
  ``GSB-BASE-SEGMENT``，声明它自己的第 1 针在**原花样**中的针号与色段号。
  由于补绣件的针迹是原花样从断点开始的连续后缀，针号/色段映射严格连续，
  所以在一台没有原档、没有历史记录的补绣台上，仅靠补绣文件 + 本轮落针数
  即可无限续绣。

补绣件的物理构造：

1. 先写若干条**抬针跳针**，从原点 (0,0) 移动到目标针记录的“起点”
   （即原记录执行前的累计坐标）；长距离自动拆成多条 ≤121 单位的跳针；
2. 然后**逐字节复制**从目标针记录开始到原结束标记为止的全部原始记录
   （目标针的同一条 3 字节记录保证起点→落点与原样完全一致，其后的跳针、
   换色、针迹全部原样保留，后续换色仍在原位置停机）；
3. 断点恰好位于色段末尾时，目标针就是下一色段的第一针；其前面那条换色
   记录位于被跳过的前缀中，不会在补绣件开头产生多余换色停机。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .dst_codec import (
    HEADER_SIZE,
    KIND_CODE,
    KIND_END,
    KIND_JUMP,
    KIND_STITCH,
    build_header,
    chunk_move,
    encode_delta,
)
from .dst_model import DstDocument, DstTruncated, parse_dst


class RepairInputError(ValueError):
    """落针数等输入参数不合法（HTTP 400）。"""


class NothingToRepairError(Exception):
    """落针数已等于总针数，花样全部绣完，没有下一针（HTTP 409）。"""


@dataclass
class Plan:
    completed: int
    total_needles: int
    finished: bool = False
    target_index: int | None = None              # 0-based 目标落针在 doc.stitches 中的下标
    target_record_index: int | None = None
    next_local_needle_no: int | None = None       # 上传文件内 1-based 针号 K+1
    next_original_needle: int | None = None      # 原花样 1-based 针号（ headline ）
    next_original_segment: int | None = None     # 原花样 1-based 色段号
    target_local_segment_no: int | None = None
    join_start: tuple[int, int] | None = None    # 目标针起点（DST 单位）
    next_point: tuple[int, int] | None = None    # 目标针落点
    positioning_chunks: list[tuple[int, int]] = field(default_factory=list)
    positioning_track: list[tuple[int, int]] = field(default_factory=list)
    positioning_jump_records: int = 0
    repair_needles: int = 0
    suffix_cc_count: int = 0
    out_base_needle: int | None = None
    out_base_segment: int | None = None


def parse_completed(value: Any, total: int | None = None) -> int:
    """把表单 / 查询里的落针数解析为非负整数。"""
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        raise RepairInputError("落针数必须是整数。")
    if isinstance(value, int):
        k = value
    else:
        text = str(value).strip()
        if not re.fullmatch(r"[+-]?\d+", text):
            raise RepairInputError(
                f"落针数必须是非负整数，收到的是 {value!r}。"
            )
        k = int(text)
    if k < 0:
        raise RepairInputError("落针数不能为负数。")
    if total is not None and k > total:
        raise RepairInputError(
            f"落针数 {k} 超过该文件的总落针数 {total}（跳针与换色不计入落针）。"
        )
    return k


def make_plan(doc: DstDocument, completed: int) -> Plan:
    total = len(doc.stitches)
    k = parse_completed(completed, total)
    plan = Plan(completed=k, total_needles=total)

    if k == total:
        plan.finished = True
        return plan

    target = doc.stitches[k]
    rs = target.record_index
    join_start = doc.cum_before(rs)
    next_point = (target.x, target.y)

    chunks = chunk_move(join_start[0], join_start[1])
    track = [(0, 0)]
    cx = cy = 0
    for dx, dy in chunks:
        cx += dx
        cy += dy
        track.append((cx, cy))

    # 目标针在“上传文件”内的色段号 → 映射回原花样色段号
    target_seg = doc.segment_by_no(target.segment_no)
    next_orig_segment = doc.base_segment + (target_seg.no - 1)
    next_orig_needle = doc.base_needle + k  # 本文件第 k 个 0-based 针 ↔ 原针号基准+k

    suffix_cc = sum(
        1 for r in doc.records[rs:] if r.kind == "color_change"
    )

    plan.target_index = k
    plan.target_record_index = rs
    plan.next_local_needle_no = k + 1
    plan.next_original_needle = next_orig_needle
    plan.next_original_segment = next_orig_segment
    plan.target_local_segment_no = target.segment_no
    plan.join_start = join_start
    plan.next_point = next_point
    plan.positioning_chunks = chunks
    plan.positioning_track = track
    plan.positioning_jump_records = len(chunks)
    plan.repair_needles = total - k
    plan.suffix_cc_count = suffix_cc
    plan.out_base_needle = next_orig_needle
    plan.out_base_segment = next_orig_segment
    return plan


def _sanitize_tag(name: str | None) -> str:
    if not name:
        return "pattern"
    stem = re.sub(r"\.[^.]+$", "", name)
    tag = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")
    return (tag or "pattern")[:24]


def _repair_bounds(doc: DstDocument, plan: Plan) -> tuple[int, int, int, int]:
    """补绣件实际轨迹的包围盒：定位路径 + 复制后缀的累计点。"""
    rs = plan.target_record_index or 0
    points: list[tuple[int, int]] = list(plan.positioning_track)
    points.extend((r.x_after, r.y_after) for r in doc.records[rs:])
    xs = [p[0] for p in points] + [0]
    ys = [p[1] for p in points] + [0]
    return min(xs), min(ys), max(xs), max(ys)


def build_repair_header(
    doc: DstDocument, plan: Plan, source_name: str | None = None
) -> bytes:
    minx, miny, maxx, maxy = _repair_bounds(doc, plan)
    last_stitch = doc.stitches[-1]
    tag = _sanitize_tag(source_name or doc.source_tag or "pattern")
    fields: list[tuple[str, str]] = [
        ("LA", "GSB-REPAIR"),
        ("ST", f"{plan.repair_needles:7d}"),
        ("CO", f"{plan.suffix_cc_count:3d}"),
        ("+X", f"{maxx:5d}"),
        ("-X", f"{abs(minx):5d}"),
        ("+Y", f"{maxy:5d}"),
        ("-Y", f"{abs(miny):5d}"),
        ("AX", f"{last_stitch.x:+d}"),
        ("AY", f"{-last_stitch.y:+d}"),
        ("MX", f"{0:5d}"),
        ("MY", f"{0:5d}"),
        ("PD", "******"),
        # ---- GSB 补绣溯源（补绣台无原档/历史时唯一的针号-色段映射依据）----
        ("GSB-KIND", "repair"),
        ("GSB-FORMAT", "1"),
        ("GSB-BASE-NEEDLE", str(plan.out_base_needle)),
        ("GSB-BASE-SEGMENT", str(plan.out_base_segment)),
        ("GSB-ORIG-NEEDLES", str(doc.original_needles)),
        ("GSB-ORIG-SEGMENTS", str(doc.original_segments)),
        ("GSB-CUT", str(plan.completed)),
        ("GSB-SRC", tag),
    ]
    return build_header(fields)


def repair_filename(source_name: str | None, plan: Plan) -> str:
    tag = _sanitize_tag(source_name)
    return f"repair_{tag}_n{plan.next_original_needle}_s{plan.next_original_segment}.dst"


def build_repair_bytes(
    data: bytes, completed: int, source_name: str | None = None
) -> tuple[bytes, dict[str, Any]]:
    """解析 + 规划 + 拼装，返回 ``(补绣 DST 字节, 元信息)``。

    截断 / 格式错误由 :func:`parse_dst` 抛 :class:`DstTruncated` /
    :class:`DstFormatError`；落针数非法抛 :class:`RepairInputError`；
    全部绣完抛 :class:`NothingToRepairError`。
    """
    doc = parse_dst(data)
    plan = make_plan(doc, completed)
    if plan.finished:
        raise NothingToRepairError(
            f"落针数 {plan.completed} 已等于总落针数 {plan.total_needles}，"
            "该花样已经全部绣完，没有需要补绣的下一针。"
        )

    # 1) 原点 → 接针起点的抬针定位跳针（可多条）
    positioning = b"".join(
        encode_delta(dx, dy, KIND_JUMP) for dx, dy in plan.positioning_chunks
    )

    # 2) 从目标针记录开始，逐字节复制到原结束记录（含）为止
    rs = plan.target_record_index  # type: ignore[assignment]
    assert rs is not None
    start_abs = doc.records[rs].offset
    assert doc.end_record is not None
    end_abs = doc.end_record.offset + 3
    suffix = doc.data[start_abs:end_abs]

    expected_suffix_len = (doc.end_record.index - rs + 1) * 3
    if len(suffix) != expected_suffix_len:
        raise DstTruncated(
            "内部错误：复制后缀长度与记录边界不一致。",
            offset=start_abs,
            record_index=rs,
            bytes_available=len(suffix),
            kind="internal",
        )

    header = build_repair_header(doc, plan, source_name)
    out = header + positioning + suffix
    if len(out) < HEADER_SIZE + 3:
        raise RuntimeError("生成的补绣 DST 长度异常")

    meta = plan_to_meta(plan, doc, source_name)
    meta["filename"] = repair_filename(source_name, plan)
    meta["output_size"] = len(out)
    return out, meta


# ---------------------------------------------------------------------------
# 面向 Web/API 的序列化
# ---------------------------------------------------------------------------

def _segment_view(seg, doc: DstDocument) -> dict[str, Any]:
    return {
        "segment_no": seg.no,
        "original_segment_no": doc.base_segment + seg.no - 1,
        "needle_start": seg.needle_start,
        "needle_end": seg.needle_end,
        "needle_count": seg.count,
        "original_needle_start": doc.base_needle + seg.needle_start - 1,
        "original_needle_end": doc.base_needle + seg.needle_end - 1,
        "color_change_after": seg.color_change_record_index is not None,
        "color_change_record_index": seg.color_change_record_index,
    }


def plan_to_meta(plan: Plan, doc: DstDocument, source_name: str | None = None) -> dict[str, Any]:
    return {
        "completed": plan.completed,
        "total_needles": plan.total_needles,
        "finished": plan.finished,
        "next_local_needle_no": plan.next_local_needle_no,
        "next_needle_no": plan.next_original_needle,
        "next_segment_no": plan.next_original_segment,
        "target_local_segment_no": plan.target_local_segment_no,
        "join_start": list(plan.join_start) if plan.join_start else None,
        "next_point": list(plan.next_point) if plan.next_point else None,
        "positioning_jump_records": plan.positioning_jump_records,
        "repair_needles": plan.repair_needles,
        "suffix_color_changes": plan.suffix_cc_count,
        "new_base_needle": plan.out_base_needle,
        "new_base_segment": plan.out_base_segment,
        "source_name": source_name or doc.source_tag or None,
    }


def analyze_document(data: bytes, completed: int, source_name: str | None = None) -> dict[str, Any]:
    """返回 ``/api/analyze`` 的完整 JSON 负载。"""
    doc = parse_dst(data)
    plan = make_plan(doc, completed)

    jump_count = sum(1 for r in doc.records if r.kind == KIND_JUMP)
    cc_count = sum(1 for r in doc.records if r.kind == "color_change")
    end_count = sum(1 for r in doc.records if r.kind == KIND_END)
    stitch_by_record = {s.record_index: s for s in doc.stitches}

    track = [
        {
            "x": r.x_after,
            "y": r.y_after,
            "k": KIND_CODE.get(r.kind, 4),
            "seg": stitch_by_record[r.index].segment_no
            if r.kind == KIND_STITCH and r.index in stitch_by_record
            else None,
        }
        for r in doc.records
    ]
    needle_points = [[s.x, s.y] for s in doc.stitches]

    analysis: dict[str, Any] = {
        "ok": True,
        "format": "tajima-dst",
        "file": {
            "name": source_name or None,
            "size": len(data),
        },
        "header_fields": doc.fields,
        "provenance": {
            "kind": "repair" if doc.is_repair else "original",
            "base_needle": doc.base_needle,
            "base_segment": doc.base_segment,
            "original_needles": doc.original_needles,
            "original_segments": doc.original_segments,
            "source_tag": doc.source_tag,
        },
        "counts": {
            "needles": len(doc.stitches),
            "records": len(doc.records),
            "jumps": jump_count,
            "color_changes": cc_count,
            "ends": end_count,
            "segments": len(doc.segments),
        },
        "bounds": list(doc.bounds),
        "segments": [_segment_view(s, doc) for s in doc.segments],
        "track": track,
        "needle_points": needle_points,
        "plan": plan_to_meta(plan, doc, source_name),
    }

    if not plan.finished:
        analysis["plan"]["positioning_track"] = [list(p) for p in plan.positioning_track]
        analysis["plan"]["positioning_chunks"] = [list(p) for p in plan.positioning_chunks]

    return analysis
