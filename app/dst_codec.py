"""Tajima DST 三针步记录的底层编解码。

DST 针步记录固定为 3 字节，位移采用权重 81 / 27 / 9 / 3 / 1 的平衡三进制
编码，每个权重对应一对位（正权位 / 负权位），单条记录每轴位移范围为
[-121, +121]（单位 0.1 mm）。

位映射与 EmbroidePy pyembroidery 的 ``DstReader.decode_dx/dy`` 与
``DstWriter.encode_record`` 逐位一致，便于与主流 DST 工具交叉验证：

* 第三字节 ``b2`` 的低两位 ``0x03`` 是针步/跳针记录的固定标记；
* ``b2 & 0xF3 == 0xF3`` 为结束记录（``00 00 F3``）；
* ``b2 & 0xC3 == 0xC3`` 为换色记录（``00 00 C3``）；
* ``b2 & 0x43 == 0x43`` 为亮片模式（本项目不使用）；
* ``b2 & 0x83 == 0x83`` 为抬针跳针记录（``0x83`` 基标记加位移位）；
* 其余按普通落针针迹处理。

注意 DST 的 Y 轴方向与本模块对外坐标相反：``decode_delta`` 返回的 y 已经
按 pyembroidery 惯例取反，``encode_delta`` 接收的也是该坐标系，因此
``decode(encode(x, y)) == (x, y)`` 严格成立。补绣逻辑大量逐字节复制原始
记录，坐标约定只影响我们自己生成的定位跳针与预览。
"""

from __future__ import annotations

HEADER_SIZE = 512
"""DST 头部固定 512 字节，针步记录区从偏移 512 开始。"""

MAX_DELTA = 121
"""单条 DST 记录每轴可编码的最大绝对位移（81+27+9+3+1）。"""

# 记录类型
KIND_STITCH = "stitch"
KIND_JUMP = "jump"
KIND_COLOR_CHANGE = "color_change"
KIND_END = "end"
KIND_SEQUIN_MODE = "sequin_mode"
KIND_SEQUIN_EJECT = "sequin_eject"

# 前端预览用的整数编码
KIND_CODE = {
    KIND_STITCH: 0,
    KIND_JUMP: 1,
    KIND_COLOR_CHANGE: 2,
    KIND_END: 3,
    KIND_SEQUIN_MODE: 4,
    KIND_SEQUIN_EJECT: 5,
}


def getbit(b: int, pos: int) -> int:
    return (b >> pos) & 1


def decode_dx(b0: int, b1: int, b2: int) -> int:
    """解码 X 位移（与 pyembroidery 完全相同的位表）。"""
    x = 0
    x += getbit(b2, 2) * (+81)
    x += getbit(b2, 3) * (-81)
    x += getbit(b1, 2) * (+27)
    x += getbit(b1, 3) * (-27)
    x += getbit(b0, 2) * (+9)
    x += getbit(b0, 3) * (-9)
    x += getbit(b1, 0) * (+3)
    x += getbit(b1, 1) * (-3)
    x += getbit(b0, 0) * (+1)
    x += getbit(b0, 1) * (-1)
    return x


def decode_dy_flipped(b0: int, b1: int, b2: int) -> int:
    """解码 Y 位移并按 DST 惯例翻转方向。"""
    y = 0
    y += getbit(b2, 5) * (+81)
    y += getbit(b2, 4) * (-81)
    y += getbit(b1, 5) * (+27)
    y += getbit(b1, 4) * (-27)
    y += getbit(b0, 5) * (+9)
    y += getbit(b0, 4) * (-9)
    y += getbit(b1, 7) * (+3)
    y += getbit(b1, 6) * (-3)
    y += getbit(b0, 7) * (+1)
    y += getbit(b0, 6) * (-1)
    return -y


def decode_delta(record: bytes | bytearray) -> tuple[int, int]:
    """把一条 3 字节记录解码为 ``(dx, dy)``（内部统一坐标系）。"""
    b0, b1, b2 = record[0], record[1], record[2]
    return decode_dx(b0, b1, b2), decode_dy_flipped(b0, b1, b2)


def classify_kind(b2: int) -> str:
    """按第三字节的命令掩码判定记录类型。

    判定顺序必须与规范阅读器一致（结束 → 换色 → 亮片 → 跳针 → 普通针），
    因为高位命令模式之间存在掩码包含关系。
    """
    if (b2 & 0b11110011) == 0b11110011:  # 0xF3
        return KIND_END
    if (b2 & 0b11000011) == 0b11000011:  # 0xC3
        return KIND_COLOR_CHANGE
    if (b2 & 0b01000011) == 0b01000011:  # 0x43
        return KIND_SEQUIN_MODE
    if (b2 & 0b10000011) == 0b10000011:  # 0x83
        return KIND_JUMP
    return KIND_STITCH


def encode_delta(x: int, y: int, kind: str = KIND_STITCH) -> bytes:
    """把一个位移编码为 3 字节 DST 记录。

    ``x, y`` 必须落在 ``[-121, 121]``。普通针迹与跳针使用同一套位移位，
    跳针额外置位第三字节 bit7。换色 / 结束为固定命令字节。
    """
    if kind == KIND_COLOR_CHANGE:
        return bytes((0x00, 0x00, 0xC3))
    if kind == KIND_END:
        return bytes((0x00, 0x00, 0xF3))
    if kind not in (KIND_STITCH, KIND_JUMP, KIND_SEQUIN_EJECT):
        raise ValueError(f"不支持的记录类型: {kind!r}")
    if not (-MAX_DELTA <= x <= MAX_DELTA and -MAX_DELTA <= y <= MAX_DELTA):
        raise ValueError(
            f"单条 DST 记录位移超出 ±{MAX_DELTA}: dx={x}, dy={y}；"
            "长距离移动必须拆成多条跳针记录"
        )

    # DST 的 Y 轴与对外坐标相反（与 pyembroidery 写入端一致）。
    vy = -y
    b0 = b1 = b2 = 0

    if kind == KIND_JUMP or kind == KIND_SEQUIN_EJECT:
        b2 |= 1 << 7  # 跳针基标记 10xxxx11
    # 普通针 / 跳针都带低两位固定标记
    b2 |= (1 << 0) | (1 << 1)

    # ---- X 轴平衡三进制贪心编码（权 81/27/9/3/1）----
    if x > 40:
        b2 |= 1 << 2
        x -= 81
    if x < -40:
        b2 |= 1 << 3
        x += 81
    if x > 13:
        b1 |= 1 << 2
        x -= 27
    if x < -13:
        b1 |= 1 << 3
        x += 27
    if x > 4:
        b0 |= 1 << 2
        x -= 9
    if x < -4:
        b0 |= 1 << 3
        x += 9
    if x > 1:
        b1 |= 1 << 0
        x -= 3
    if x < -1:
        b1 |= 1 << 1
        x += 3
    if x > 0:
        b0 |= 1 << 0
        x -= 1
    if x < 0:
        b0 |= 1 << 1
        x += 1
    if x != 0:
        raise ValueError(f"X 位移编码残差非零: {x}")

    # ---- Y 轴（在翻转后的 vy 上编码）----
    if vy > 40:
        b2 |= 1 << 5
        vy -= 81
    if vy < -40:
        b2 |= 1 << 4
        vy += 81
    if vy > 13:
        b1 |= 1 << 5
        vy -= 27
    if vy < -13:
        b1 |= 1 << 4
        vy += 27
    if vy > 4:
        b0 |= 1 << 5
        vy -= 9
    if vy < -4:
        b0 |= 1 << 4
        vy += 9
    if vy > 1:
        b1 |= 1 << 7
        vy -= 3
    if vy < -1:
        b1 |= 1 << 6
        vy += 3
    if vy > 0:
        b0 |= 1 << 7
        vy -= 1
    if vy < 0:
        b0 |= 1 << 6
        vy += 1
    if vy != 0:
        raise ValueError(f"Y 位移编码残差非零: {vy}")

    return bytes((b0, b1, b2))


def chunk_move(tx: int, ty: int, limit: int = MAX_DELTA) -> list[tuple[int, int]]:
    """把从原点到 ``(tx, ty)`` 的长距离移动拆成若干条可编码的位移块。

    每块两个分量都不超过 ``limit``，因此可直接交给 :func:`encode_delta`
    生成抬针跳针记录；所有块首尾相接，终点恰好是 ``(tx, ty)``。
    """
    chunks: list[tuple[int, int]] = []
    rx, ry = tx, ty
    while rx != 0 or ry != 0:
        dx = max(-limit, min(limit, rx))
        dy = max(-limit, min(limit, ry))
        chunks.append((dx, dy))
        rx -= dx
        ry -= dy
    return chunks


def parse_header_fields(header: bytes) -> dict[str, str]:
    """从 512 字节头部提取 ``KEY:VALUE`` 文本字段。

    头部是 ASCII/UTF-8 文本行（CR/LF 分隔）加空格 / 0x1A 填充；
    用 latin-1 解码保证任意字节都不会抛异常。
    """
    text = header.decode("latin-1")
    fields: dict[str, str] = {}
    for line in text.replace("\r", "\n").split("\n"):
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip()
        if key:
            fields[key] = value
    return fields


def build_header(fields: list[tuple[str, str]]) -> bytes:
    """构造恰好 512 字节的 DST 头部（CRLF 文本 + 空格填充）。"""
    text = "".join(f"{key}:{value}\r\n" for key, value in fields)
    raw = text.encode("ascii", errors="strict")
    if len(raw) > HEADER_SIZE:
        raise ValueError(f"DST 头部文本超过 {HEADER_SIZE} 字节: {len(raw)}")
    return raw + b" " * (HEADER_SIZE - len(raw))


class Record:
    """一条已解析的 3 字节记录（冻结 + 槽位）。

    使用 ``__slots__``：2.4 万针花样含约 2.5 万条记录，槽位可避免每条记录
    都携带实例字典，明显压低解析 / 补绣时的峰值内存。
    """

    __slots__ = (
        "index", "offset", "raw", "b0", "b1", "b2",
        "dx", "dy", "kind", "x_after", "y_after",
    )

    def __init__(self, index: int, offset: int, raw: bytes, b0: int, b1: int,
                 b2: int, dx: int, dy: int, kind: str,
                 x_after: int, y_after: int) -> None:
        object.__setattr__(self, "index", index)
        object.__setattr__(self, "offset", offset)
        object.__setattr__(self, "raw", raw)
        object.__setattr__(self, "b0", b0)
        object.__setattr__(self, "b1", b1)
        object.__setattr__(self, "b2", b2)
        object.__setattr__(self, "dx", dx)
        object.__setattr__(self, "dy", dy)
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "x_after", x_after)
        object.__setattr__(self, "y_after", y_after)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(f"Record 是不可变对象，不能赋值 {name}")

    def __repr__(self) -> str:
        return (f"Record(index={self.index}, kind={self.kind!r}, "
                f"dx={self.dx}, dy={self.dy})")

    index: int          # 针步记录区中的序号（从 0 开始）
    offset: int         # 在整个 DST 文件中的字节偏移
    raw: bytes          # 原始 3 字节
    b0: int
    b1: int
    b2: int
    dx: int             # 解码位移（统一坐标系）
    dy: int
    kind: str
    x_after: int        # 执行该记录后的累计 X
    y_after: int        # 执行该记录后的累计 Y
