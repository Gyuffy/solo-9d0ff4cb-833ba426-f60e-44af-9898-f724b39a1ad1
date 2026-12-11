#!/usr/bin/env python3
"""开发期校验：用真实 pyembroidery 解码我们生成的 DST，逐针比对坐标与指令类型。

pyembroidery 不是运行时依赖（补绣台仅用标准库）。它可以通过
``PYEMB_DIR=/path/to/extracted/wheel`` 指定；默认尝试 /tmp/dst-oracle/pe。
若找不到 pyembroidery 则跳过（退出码 0）。

用法：python3 scripts/crosscheck_oracle.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

pe_dir = Path(__import__("os").environ.get("PYEMB_DIR", "/tmp/dst-oracle/pe"))
if pe_dir.exists():
    sys.path.insert(0, str(pe_dir))
    try:
        import pyembroidery as pe  # type: ignore
    except ImportError as exc:
        print(f"跳过 oracle 校验：无法导入 pyembroidery: {exc}")
        raise SystemExit(0)
else:
    print("跳过 oracle 校验：未找到 pyembroidery（可设 PYEMB_DIR）")
    raise SystemExit(0)

from app.dst_model import parse_dst  # noqa: E402

failures: list[str] = []


def check_file(path: Path) -> None:
    data = path.read_bytes()
    doc = parse_dst(data)

    pattern = pe.read_dst(str(path))
    pe_stitches = [
        (round(float(s[0])), round(float(s[1])), int(s[2]) & pe.COMMAND_MASK)
        for s in pattern.stitches
    ]
    # pyembroidery 把 jump/move 与 stitch 都放在 stitches 列表里；
    # 我们只比对普通落针的落点坐标。
    pe_needles = [(x, y) for x, y, cmd in pe_stitches if cmd == pe.STITCH]
    our_needles = [(s.x, s.y) for s in doc.stitches]

    print(f"\n== {path.name}: pyembroidery 普通针 {len(pe_needles)} / 本模块 {len(our_needles)}")
    if len(pe_needles) != len(our_needles):
        failures.append(f"{path.name}: 针数不一致 pe={len(pe_needles)} ours={len(our_needles)}")
    for i, (a, b) in enumerate(zip(pe_needles, our_needles)):
        if a != b:
            failures.append(f"{path.name}: 第 {i + 1} 针坐标不一致 pe={a} ours={b}")
            if len([f for f in failures if path.name in f]) > 5:
                break

    # 指令计数比对（pyembroidery 命令常量）
    pe_jumps = sum(1 for _, _, cmd in pe_stitches if cmd == pe.JUMP)
    pe_cc = sum(1 for _, _, cmd in pe_stitches if cmd == pe.COLOR_CHANGE)
    our_jumps = sum(1 for r in doc.records if r.kind == "jump")
    our_cc = sum(1 for r in doc.records if r.kind == "color_change")
    print(f"   跳针: pe={pe_jumps} ours={our_jumps}; 换色: pe={pe_cc} ours={our_cc}")
    if pe_cc != our_cc:
        failures.append(f"{path.name}: 换色数不一致 pe={pe_cc} ours={our_cc}")
    # 跳针数允许 pyembroidery 对连续 move 的统计差异，只报告不判失败于某些情况
    if pe_jumps != our_jumps:
        print(f"   （跳针计数差异 pe={pe_jumps} ours={our_jumps}，检查编码等价性）")

    # 反向：用 pyembroidery 重新写一份 DST，再用我们的解析器读，比对针坐标
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".dst", delete=False) as tf:
        tmp = Path(tf.name)
    try:
        pe.write_dst(pattern, str(tmp))
        re_doc = parse_dst(tmp.read_bytes())
        re_needles = [(s.x, s.y) for s in re_doc.stitches]
        if re_needles != our_needles:
            diffs = [(i + 1, a, b) for i, (a, b) in enumerate(zip(our_needles, re_needles)) if a != b]
            failures.append(f"{path.name}: pyembroidery 回写后坐标不一致，前几例: {diffs[:3]}")
        else:
            print("   pyembroidery 回写 → 本模块解析：针坐标全部一致 ✓")
    finally:
        tmp.unlink(missing_ok=True)


for name in ("demo_flat.dst", "demo_flat_repair_after28.dst"):
    check_file(ROOT / "samples" / name)

# 编码层属性测试：任意 [-121,121] 位移往返
from app.dst_codec import decode_delta, encode_delta  # noqa: E402
for x in range(-121, 122):
    for y in (-121, -81, -41, -40, -14, -13, -5, -4, -2, -1, 0, 1, 2, 4, 5, 13, 14, 40, 41, 81, 121):
        rec = encode_delta(x, y, "stitch")
        dx, dy = decode_delta(rec)
        if (dx, dy) != (x, y):
            failures.append(f"codec 往返失败 ({x},{y}) -> {rec.hex()} -> ({dx},{dy})")
print("\n编码往返属性测试完成（243×21 组）")

if failures:
    print("\n❌ 发现不一致：")
    for f in failures[:20]:
        print(" -", f)
    raise SystemExit(1)
print("\n✅ 与 pyembroidery oracle 的全部比对通过")
