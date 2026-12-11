#!/usr/bin/env python3
"""崩溃恢复验证：在持续落盘 / 整理期间 SIGKILL 强停，连续重启核对已确认数据。

验证题目口径：「落盘或整理半途强停，原目录连续重启后未确认改动无效，
已确认工单、快照和补绣件不变。」

做法：
  1. 子进程在独立数据目录建立已确认基线（3 工单 + 1 快照 + 已知累计）；
  2. 子进程进入高频「实绣 / 拆退（净 0）+ 周期整理」循环，父进程在任意时刻
     发送 SIGKILL（不给清理机会，模拟断电 / kill -9）；
  3. 父进程在**同一目录**连续重启两次 :class:`LedgerStore`，断言：
     - 3 个工单与 1 份快照都在、无 ``*.tmp`` 残留；
     - 累计等权威字段不破坏（净 0 往返下必然等于某合法已确认值）；
     - 补绣件仍可按当前累计确定性重放，且与无状态页面同累计产物一致。

用法：python3 scripts/crash_recovery_test.py
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.ledger import LedgerStore  # noqa: E402
from app.repair import build_repair_bytes  # noqa: E402

WORKER = r'''
import sys
sys.path.insert(0, "/workspace")
from app.ledger import LedgerStore
from pathlib import Path
store = LedgerStore(sys.argv[1])
good = Path("/workspace/samples/demo_flat.dst").read_bytes()
ids = []
for i in range(3):
    o = store.create_order(good, f"d{i}.dst", f"M{i}")
    store.update_order(o["id"], 10 + i, 0)
    ids.append(o["id"])
store.create_snapshot("base")
print("BASELINE_READY", flush=True)
i = 0
while True:
    for oid in ids:                       # 净 0 往返：累计始终回到已确认值
        store.update_order(oid, 1, 0)
        store.update_order(oid, 0, 1)
    if i % 5 == 0:
        store.cleanup()
    i += 1
'''


def main() -> int:
    work = tempfile.mkdtemp(prefix="gsb-crash-")
    worker_path = Path(work) / "worker.py"
    worker_path.write_text(WORKER)
    good = (ROOT / "samples" / "demo_flat.dst").read_bytes()

    proc = subprocess.Popen(
        [sys.executable, "-I", str(worker_path), work],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        line = proc.stdout.readline()
        if "BASELINE_READY" not in line:
            err = proc.stderr.read()
            print(f"❌ 子进程基线建立失败：{line} / {err}")
            return 1
        time.sleep(0.4)  # 进入持续落盘 + 整理窗口后强停
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait()
        print(f"子进程已 SIGKILL（rc={proc.returncode}），数据目录 {work}")

        baseline = {10, 11, 12}
        for round_no in (1, 2):
            store = LedgerStore(work)
            orders = store.list_orders()
            snapshots = store.list_snapshots()
            assert len(orders) == 3, f"第{round_no}次重启工单丢失"
            assert len(snapshots) == 1, f"第{round_no}次重启快照丢失"
            assert not list(Path(work).rglob("*.tmp")), "有临时文件残留"
            for o in orders:
                assert o["status"] == "active"
                assert o["cumulative"] in baseline, o
                got, _ = store.order_repair(o["id"])
                want, _ = build_repair_bytes(good, o["cumulative"], o["filename"])
                assert got == want, "补绣件重放不一致"
            print(f"  ✅ 第 {round_no} 次重启：3 单 / 1 快照齐全，无临时文件，"
                  f"累计={sorted(o['cumulative'] for o in orders)}，补绣可重放")
        print("崩溃恢复验证通过：未确认改动无效，已确认工单 / 快照 / 补绣不变。")
        return 0
    finally:
        if proc.poll() is None:
            proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
