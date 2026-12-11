"""DST 文档模型：把二进制 DST 解析为记录 / 落针 / 色段，并识别截断。"""

from __future__ import annotations

from dataclasses import dataclass

from .dst_codec import (
    HEADER_SIZE,
    KIND_COLOR_CHANGE,
    KIND_END,
    Record,
    classify_kind,
    decode_delta,
    parse_header_fields,
)


class DstError(Exception):
    """DST 解析相关错误的基类。"""


class DstFormatError(DstError):
    """文件看起来不是 Tajima DST（头部缺少 DST 字段等）。"""


class DstTruncated(DstError):
    """针步记录被截断。

    ``position`` 是可直接展示给用户的位置信息：

    * ``offset``：截断/残缺记录在整个文件中的起始字节偏移（十进制）；
    * ``hex``：同一偏移的十六进制；
    * ``record_index``：下一条（或残缺的）记录序号，从 0 开始；
    * ``bytes_available``：该残缺记录实际读到的字节数（0 表示完整记录区
      已结束但缺少结束标记）；
    * ``header_size``：DST 头部大小。
    """

    def __init__(
        self,
        message: str,
        *,
        offset: int,
        record_index: int | None = None,
        bytes_available: int | None = None,
        kind: str = "record",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.position: dict[str, object] = {
            "offset": offset,
            "hex": f"0x{offset:X}",
            "record_index": record_index,
            "bytes_available": bytes_available,
            "record_size": 3,
            "header_size": HEADER_SIZE,
            "kind": kind,
        }


@dataclass(slots=True)
class Stitch:
    """一条真正落针的针迹记录（一次 needle drop）。"""

    needle_no: int          # 本文件内 1-based 落针号
    segment_no: int          # 本文件内 1-based 色段号
    record_index: int        # 在 records 中的下标
    x: int                   # 落点累计坐标（0.1mm）
    y: int


@dataclass(slots=True)
class Segment:
    """一个色段：两次换色指令之间的全部落针。"""

    no: int                          # 本文件内 1-based 色段号
    needle_start: int                # 段内第一针的本文件针号
    needle_end: int                  # 段内最后一针的本文件针号
    count: int
    start_record_index: int
    end_record_index: int
    color_change_record_index: int | None = None  # 段末的换色记录


@dataclass(slots=True)
class DstDocument:
    data: bytes
    header: bytes
    fields: dict[str, str]
    records: list[Record]
    stitches: list[Stitch]
    segments: list[Segment]
    cum_after: tuple[tuple[int, int], ...]  # 每条记录执行后的累计坐标（紧凑元组）
    end_record: Record | None
    end_offset: int                    # 结束记录之后的文件偏移
    tail: bytes
    bounds: tuple[int, int, int, int]  # minx, miny, maxx, maxy（含原点与全部轨迹）

    # ---- 补绣文件自带的原花样溯源基准（GSB-* 头部字段）----
    is_repair: bool = False
    base_needle: int = 1        # 本文件第 1 针在原花样中的 1-based 针号
    base_segment: int = 1       # 本文件第 1 针所属色段在原花样中的 1-based 段号
    original_needles: int = 0   # 原花样总落针数
    original_segments: int = 0  # 原花样色段总数
    source_tag: str = ""

    def cum_before(self, record_index: int) -> tuple[int, int]:
        """某条记录执行之前的累计坐标（即该记录的起点）。"""
        if record_index <= 0:
            return (0, 0)
        return self.cum_after[record_index - 1]

    def segment_by_no(self, no: int) -> Segment:
        for seg in self.segments:
            if seg.no == no:
                return seg
        raise KeyError(f"色段号不存在: {no}")


def _as_int(value: str | None, default: int = 0) -> int:
    if value is None:
        return default
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _header_looks_like_dst(fields: dict[str, str], header: bytes) -> bool:
    """DST 没有魔数，用常见头部字段 / 典型前缀做轻量识别。"""
    known = {"LA", "ST", "CO", "+X", "-X", "+Y", "-Y", "AX", "AY", "MX", "MY", "PD"}
    if known & set(fields):
        return True
    head = header[:256]
    return any(token in head for token in (b"LA:", b"ST:", b"CO:", b"TAJIMA", b"Tajima"))


def parse_dst(data: bytes | bytearray) -> DstDocument:
    """解析 DST 字节。

    遇到头部不足、残缺 3 字节记录、或完整记录后缺少结束标记时抛
    :class:`DstTruncated`；明显不是 DST 时抛 :class:`DstFormatError`。
    """
    if not isinstance(data, (bytes, bytearray)):
        raise DstFormatError("上传内容不是二进制数据")
    data = bytes(data)

    if len(data) < HEADER_SIZE:
        raise DstTruncated(
            f"DST 头部不完整：标准头部为 {HEADER_SIZE} 字节，当前文件只有 "
            f"{len(data)} 字节，无法定位针步记录区。",
            offset=len(data),
            record_index=0,
            bytes_available=len(data),
            kind="header",
        )

    header = data[:HEADER_SIZE]
    fields = parse_header_fields(header)
    if not _header_looks_like_dst(fields, header):
        raise DstFormatError(
            "无法识别为 Tajima DST：512 字节头部中未找到 LA/ST/CO 等 DST 头部字段。"
            "请上传 .dst 平绣花样文件。"
        )

    body = data[HEADER_SIZE:]
    records: list[Record] = []
    cum_after: list[tuple[int, int]] = []
    stitches: list[Stitch] = []
    segments: list[Segment] = []

    cx = cy = 0
    pos = 0
    rec_index = 0
    current_seg_no = 1
    end_record: Record | None = None

    while pos < len(body):
        remaining = len(body) - pos
        if remaining < 3:
            abs_offset = HEADER_SIZE + pos
            raise DstTruncated(
                f"针步记录截断：第 {rec_index + 1} 条记录（记录序号 {rec_index}，"
                "从 0 开始）只有 "
                f"{remaining} 个字节，一条完整 DST 针步记录需要 3 字节。",
                offset=abs_offset,
                record_index=rec_index,
                bytes_available=remaining,
                kind="partial_record",
            )

        raw = body[pos:pos + 3]
        b0, b1, b2 = raw[0], raw[1], raw[2]
        dx, dy = decode_delta(raw)
        kind = classify_kind(b2)
        cx += dx
        cy += dy
        rec = Record(
            index=rec_index,
            offset=HEADER_SIZE + pos,
            raw=raw,
            b0=b0,
            b1=b1,
            b2=b2,
            dx=dx,
            dy=dy,
            kind=kind,
            x_after=cx,
            y_after=cy,
        )
        records.append(rec)
        cum_after.append((cx, cy))

        if kind == KIND_END:
            end_record = rec
            pos += 3
            break

        if kind == KIND_COLOR_CHANGE:
            # 换色记录是色段边界：闭合当前段（若已有落针），下一针进入新段。
            if segments and segments[-1].color_change_record_index is None \
                    and segments[-1].no == current_seg_no:
                segments[-1].color_change_record_index = rec.index
            current_seg_no += 1
        elif kind == "stitch":  # KIND_STITCH
            needle_no = len(stitches) + 1
            st = Stitch(
                needle_no=needle_no,
                segment_no=current_seg_no,
                record_index=rec.index,
                x=cx,
                y=cy,
            )
            stitches.append(st)
            if not segments or segments[-1].no != current_seg_no:
                segments.append(
                    Segment(
                        no=current_seg_no,
                        needle_start=needle_no,
                        needle_end=needle_no,
                        count=1,
                        start_record_index=rec.index,
                        end_record_index=rec.index,
                    )
                )
            else:
                seg = segments[-1]
                seg.needle_end = needle_no
                seg.count += 1
                seg.end_record_index = rec.index

        pos += 3
        rec_index += 1

    if end_record is None:
        # 全部是完整 3 字节记录，但没有结束标记 —— 典型的“按记录边界截断”副本。
        abs_offset = HEADER_SIZE + len(records) * 3
        raise DstTruncated(
            f"针步记录截断：已完整读到 {len(records)} 条记录（文件偏移 "
            f"{abs_offset} 处结束），但未遇到 DST 结束标记 0xF3，"
            "花样针步记录区被截断。",
            offset=abs_offset,
            record_index=len(records),
            bytes_available=0,
            kind="missing_end",
        )

    end_offset = end_record.offset + 3
    tail = data[end_offset:]

    all_x = [p[0] for p in cum_after] + [0]
    all_y = [p[1] for p in cum_after] + [0]
    bounds = (min(all_x), min(all_y), max(all_x), max(all_y))

    doc = DstDocument(
        data=data,
        header=header,
        fields=fields,
        records=records,
        stitches=stitches,
        segments=segments,
        cum_after=tuple(cum_after),
        end_record=end_record,
        end_offset=end_offset,
        tail=tail,
        bounds=bounds,
    )

    # ---- GSB 补绣溯源字段：让“只有补绣文件、没有原档/历史”的补绣台也能续绣 ----
    kind_tag = fields.get("GSB-KIND", "").strip().lower()
    if kind_tag == "repair":
        doc.is_repair = True
        doc.base_needle = _as_int(fields.get("GSB-BASE-NEEDLE"), 1)
        doc.base_segment = _as_int(fields.get("GSB-BASE-SEGMENT"), 1)
        doc.original_needles = _as_int(
            fields.get("GSB-ORIG-NEEDLES"), len(stitches)
        )
        doc.original_segments = _as_int(
            fields.get("GSB-ORIG-SEGMENTS"), len(segments)
        )
        doc.source_tag = fields.get("GSB-SRC", "").strip()
    else:
        doc.original_needles = len(stitches)
        doc.original_segments = len(segments)

    return doc
