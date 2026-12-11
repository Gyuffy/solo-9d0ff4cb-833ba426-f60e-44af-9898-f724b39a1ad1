#!/usr/bin/env python3
"""工单台账压力与正确性剧情（本地生成 2.4 万针六色段样件驱动）。

剧情（与题目验收口径一致）：

  1. 用确定性方式生成 **30 单异款**（同一 24k 样件按机台号做头部 LA 区分，
     针步区一致、内容不同），开单后即结单 → 先结单；
  2. 用完全相同的 24k 花样连开 **40 单同款**，每单登记 **1000 次** 实绣 /
     拆退（确定性往返，累计始终合法），过程中留 **8 份交班快照**；
  3. 在线整理：30 个异款花样（已结单、无快照引用）全部回收，同款花样因快照
     中的当刻未完单仍需补绣而保留；
  4. 断言数据目录 **不超过 1.5 MiB**；
  5. 用 ``resource`` 测量峰值 RSS 相对空闲基线的增量 **不超过 32 MiB**；
  6. 校验补绣件与原单文件页同累计值产物逐字节一致、快照冻结、并发读写下载
     不报错且不丢已确认改动、崩溃重启后状态不变。

用法：python3 scripts/stress_scenario.py [--data-dir DIR] [--http URL]
默认在独立临时目录内进行（结束自动清理）；--http 可对运行中的服务补跑
HTTP 级并发断言。
"""

from __future__ import annotations

import argparse
import json
import os
import resource
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.dst_codec import HEADER_SIZE, build_header  # noqa: E402
from app.dst_model import parse_dst  # noqa: E402
from app.ledger import LedgerStore  # noqa: E402
from app.repair import build_repair_bytes  # noqa: E402
from scripts.build_stress_sample import (  # noqa: E402
    NEEDLES_PER_SEGMENT,
    SEGMENT_COUNT,
    TOTAL_NEEDLES,
    build_stress_design,
)

VARIANT_ORDERS = 30
SAME_ORDERS = 40
UPDATES_PER_ORDER = 1000
SNAPSHOTS = 8
DATA_LIMIT = int(1.5 * 1024 * 1024)          # 1.5 MiB
RSS_LIMIT_MIB = 32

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


def rss_mib() -> float:
    # Linux ru_maxrss 单位 KB
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def make_variant(seed: int, body: bytes) -> bytes:
    """同一针步体 + 不同 LA 头部 → 异款（内容哈希不同、针数色段完全一致）。"""
    header = build_header([
        ("LA", f"VARIANT-{seed:03d}"),
        ("ST", f"{TOTAL_NEEDLES:7d}"),
        ("CO", f"{SEGMENT_COUNT - 1:3d}"),
        ("PD", "******"),
    ])
    return header + body


def run_scenario(data_dir: str) -> int:
    idle_rss = rss_mib()
    print(f"== 台账压力剧情，数据目录 {data_dir}；空闲 RSS={idle_rss:.1f} MiB ==")

    body = build_stress_design()
    same_pattern = build_header([
        ("LA", "STRESS-24K-6SEG"), ("ST", f"{TOTAL_NEEDLES:7d}"),
        ("CO", f"{SEGMENT_COUNT - 1:3d}"), ("PD", "******"),
    ]) + body
    parse_dst(same_pattern)  # 预校验

    store = LedgerStore(data_dir)

    # ---- 阶段 1：30 单异款，开单即结单 ----
    print(f"\n[1] {VARIANT_ORDERS} 单异款开单后立即结单")
    variant_ids = []
    for seed in range(VARIANT_ORDERS):
        data = make_variant(seed, body)
        order = store.create_order(data, f"variant_{seed:03d}.dst", f"M-{seed:03d}")
        store.close_order(order["id"])
        variant_ids.append(order["id"])
    check("30 单均为 closed",
          all(store.get_order(oid)["status"] == "closed" for oid in variant_ids))
    check("30 个异款花样去重落盘",
          store.stats()["patterns"] == VARIANT_ORDERS,
          f"patterns={store.stats()['patterns']}")

    # ---- 阶段 2：40 单同款 × 1000 次拆补，留 8 份快照 ----
    print(f"\n[2] {SAME_ORDERS} 单同款，每单 {UPDATES_PER_ORDER} 次拆补，"
          f"过程中 {SNAPSHOTS} 份快照")
    same_ids = []
    for i in range(SAME_ORDERS):
        order = store.create_order(same_pattern, "stress_24k_6seg.dst",
                                   f"LINE-{i:02d}")
        same_ids.append(order["id"])

    # 确定性 1000 次更新：净推进为 0，但会触碰拆退与实绣两条路径；
    # 每 100 次为一个 (实绣+24, 拆退-24) 往返，再实绣收尾保证累计非负。
    snapshot_at = set(
        round((k + 1) * UPDATES_PER_ORDER / SNAPSHOTS) for k in range(SNAPSHOTS)
    )
    snapshot_ids = []
    # 快照在所有工单的统一进度点上建立，保证每份快照冻结当刻 40 单
    for step in range(1, UPDATES_PER_ORDER + 1):
        for oid in same_ids:
            if step % 2 == 1:
                st, rp = 24, 0
            else:
                st, rp = 0, 24
            store.update_order(oid, st, rp)
        if step in snapshot_at:
            snap = store.create_snapshot(f"交班快照@{step}")
            snapshot_ids.append(snap["id"])

    check(f"建立 {SNAPSHOTS} 份快照", len(snapshot_ids) == SNAPSHOTS,
          f"got {len(snapshot_ids)}")
    view0 = store.get_order(same_ids[0])
    check("每单累计 1000 次更新后可计算且仍为 active",
          view0["update_count"] == UPDATES_PER_ORDER and view0["active"],
          f"cumulative={view0['cumulative']}")
    check("同款花样内容寻址去重（仅 1 份 + 30 异款）",
          store.stats()["patterns"] == VARIANT_ORDERS + 1,
          f"patterns={store.stats()['patterns']}")
    check("累计推进后下一针色段正确（段边界 4000/段）",
          view0["next_segment_no"] ==
          (view0["cumulative"] // NEEDLES_PER_SEGMENT) + 1
          if view0["cumulative"] < TOTAL_NEEDLES else True)

    # ---- 阶段 3：补绣件与原单文件页逐字节一致 ----
    print("\n[3] 工单补绣件与原单文件页一致性")
    probe = same_ids[5]
    cumulative = store.get_order(probe)["cumulative"]
    order_bytes, order_meta = store.order_repair(probe)
    page_bytes, _ = build_repair_bytes(same_pattern, cumulative, "stress_24k_6seg.dst")
    check("同累计值补绣件逐字节一致", order_bytes == page_bytes,
          f"k={cumulative}, size={len(order_bytes)}")
    rdoc = parse_dst(order_bytes)
    check("补绣件针数 = 剩余针数",
          len(rdoc.stitches) == TOTAL_NEEDLES - cumulative)

    # ---- 阶段 4：快照冻结，不受后续拆补 / 结单影响 ----
    print("\n[4] 快照冻结语义")
    snap = store.get_snapshot(snapshot_ids[3])
    frozen = next(o for o in snap["orders"] if o["id"] == probe)
    fk = frozen["cumulative"]
    snap_bytes, snap_meta = store.snapshot_repair(snap["id"], probe)
    page_at_fk, _ = build_repair_bytes(same_pattern, fk, "stress_24k_6seg.dst")
    check("快照补绣件按当刻累计生成", snap_meta["completed"] == fk
          and snap_bytes == page_at_fk)
    # 后续再登记 / 结单
    store.update_order(probe, 100, 0)
    store.close_order(probe)
    check("结单后工单停用", store.get_order(probe)["status"] == "closed")
    snap_bytes2, snap_meta2 = store.snapshot_repair(snap["id"], probe)
    check("快照补绣件不受后续拆补 / 结单影响",
          snap_bytes2 == snap_bytes and snap_meta2["completed"] == fk)
    try:
        store.order_repair(probe)
        check("停用单拒绝下补绣件", False)
    except Exception as exc:
        check("停用单拒绝下补绣件", type(exc).__name__ == "ConflictError")

    # ---- 阶段 5：在线整理 ----
    print("\n[5] 在线整理回收")
    report = store.cleanup()
    check("30 个无引用异款花样全部回收",
          report["removed_pattern_count"] == VARIANT_ORDERS,
          f"removed={report['removed_pattern_count']}")
    check("同款花样被快照当刻未完单保留",
          store.stats()["patterns"] == 1)
    check("停用单旧记录被压缩", report["compacted_orders"] >= 1)
    # 整理后快照补绣仍然可用
    still_ok, _ = store.snapshot_repair(snap["id"], probe)
    check("整理后快照补绣件不变", still_ok == snap_bytes)

    # ---- 阶段 6：容量与内存 ----
    print("\n[6] 容量与峰值内存")
    stats = store.stats()
    check("数据目录 ≤ 1.5 MiB", stats["total_bytes"] <= DATA_LIMIT,
          f"{stats['total_bytes']} 字节 = {stats['total_bytes_mib']} MiB")
    peak_rss = rss_mib()
    delta = peak_rss - idle_rss
    check("峰值 RSS 较空闲增量 ≤ 32 MiB", delta <= RSS_LIMIT_MIB,
          f"idle={idle_rss:.1f} peak={peak_rss:.1f} delta={delta:.1f} MiB")
    print(f"    容量明细: {json.dumps(stats, ensure_ascii=False)}")

    # ---- 阶段 7：并发读写下载不报错、不丢已确认改动 ----
    print("\n[7] 并发读写 / 下载 / 整理")
    errors: list[str] = []
    barrier = threading.Barrier(4)
    target = same_ids[10]
    before = store.get_order(target)["cumulative"]

    def worker_writes() -> None:
        try:
            barrier.wait()
            for _ in range(50):
                store.update_order(target, 10, 0)
                store.update_order(target, 0, 10)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"write: {exc!r}")

    def worker_reads() -> None:
        try:
            barrier.wait()
            for _ in range(200):
                store.list_orders()
                store.get_order(target)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"read: {exc!r}")

    def worker_downloads() -> None:
        try:
            barrier.wait()
            for _ in range(60):
                store.order_repair(target)
                store.snapshot_repair(snap["id"], target)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"download: {exc!r}")

    def worker_cleanup() -> None:
        try:
            barrier.wait()
            for _ in range(5):
                store.cleanup()
        except Exception as exc:  # noqa: BLE001
            errors.append(f"cleanup: {exc!r}")

    threads = [threading.Thread(target=fn) for fn in
               (worker_writes, worker_reads, worker_downloads, worker_cleanup)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    after = store.get_order(target)["cumulative"]
    check("并发期间无异常", not errors, str(errors[:3]))
    check("已确认改动不丢失（净变化为 0）", after == before,
          f"before={before} after={after}")
    check("整理未误删仍被引用的同款花样", store.stats()["patterns"] == 1)

    # ---- 阶段 8：崩溃恢复（连续重启两次）----
    print("\n[8] 连续重启恢复")
    del store
    for round_no in (1, 2):
        revived = LedgerStore(data_dir)
        check(f"第 {round_no} 次重启后 {SAME_ORDERS + VARIANT_ORDERS} 单全在",
              len(revived.list_orders()) == SAME_ORDERS + VARIANT_ORDERS)
        check(f"第 {round_no} 次重启后 {SNAPSHOTS} 份快照全在",
              len(revived.list_snapshots()) == SNAPSHOTS)
        rb, _ = revived.snapshot_repair(snap["id"], probe)
        check(f"第 {round_no} 次重启后快照补绣件不变", rb == snap_bytes)
        check(f"第 {round_no} 次重启后已结单状态不变",
              revived.get_order(probe)["status"] == "closed")
    check("重启后数据目录仍 ≤ 1.5 MiB",
          revived.stats()["total_bytes"] <= DATA_LIMIT,
          f"{revived.stats()['total_bytes_mib']} MiB")

    print(f"\n==== 结果：{PASS} 通过，{FAIL} 失败；"
          f"峰值 RSS 增量 {delta:.1f} MiB；"
          f"数据 {stats['total_bytes']} 字节 ====")
    return 1 if FAIL else 0


# ---------------------------------------------------------------------------
# 可选：对运行中的 HTTP 服务做并发冒烟（数据隔离，不影响上面的本地断言）
# ---------------------------------------------------------------------------

def http_concurrency(base: str) -> int:
    print(f"\n[HTTP] 对 {base} 做台账接口并发冒烟")
    local_fail = 0

    def post(path: str, payload: dict) -> tuple[int, dict | bytes]:
        req = urllib.request.Request(
            base + path, data=json.dumps(payload).encode(), method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    sample = (ROOT / "samples" / "stress_24k_6seg.dst").read_bytes()
    import base64
    status, body = post("/api/orders", {
        "filename": "http_stress.dst",
        "content_base64": base64.b64encode(sample).decode(),
        "machine": "HTTP-1",
    })
    if status != 201:
        print(f"  ❌ HTTP 开单失败 {status} {body}")
        return 1
    oid = body["order"]["id"]  # type: ignore[index]

    errors: list[str] = []
    barrier = threading.Barrier(3)

    def writes() -> None:
        try:
            barrier.wait()
            for _ in range(40):
                post(f"/api/orders/{oid}/updates", {"stitched": 12, "ripped": 0})
                post(f"/api/orders/{oid}/updates", {"stitched": 0, "ripped": 12})
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    def reads() -> None:
        try:
            barrier.wait()
            for _ in range(80):
                with urllib.request.urlopen(f"{base}/api/orders", timeout=30) as r:
                    json.loads(r.read().decode())
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    def downloads() -> None:
        try:
            barrier.wait()
            for _ in range(30):
                with urllib.request.urlopen(
                        f"{base}/api/orders/{oid}/repair", timeout=60) as r:
                    r.read()
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    ts = [threading.Thread(target=fn) for fn in (writes, reads, downloads)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    if errors:
        local_fail += 1
        print("  ❌ HTTP 并发异常:", errors[:3])
    else:
        print("  ✅ HTTP 并发读写下载无异常")
    status, body = post(f"/api/orders/{oid}/close", {})
    if status != 200:
        local_fail += 1
        print(f"  ❌ HTTP 结单失败 {status}")
    else:
        print("  ✅ HTTP 结单成功")
    return local_fail


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default=None)
    ap.add_argument("--http", default=None, help="可选：对运行中的服务补跑 HTTP 并发")
    args = ap.parse_args()

    created = False
    if args.data_dir:
        data_dir = args.data_dir
        Path(data_dir).mkdir(parents=True, exist_ok=True)
    else:
        data_dir = tempfile.mkdtemp(prefix="gsb-stress-")
        created = True
    try:
        rc = run_scenario(data_dir)
        if args.http:
            rc |= http_concurrency(args.http)
        return rc
    finally:
        if created:
            shutil.rmtree(data_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
