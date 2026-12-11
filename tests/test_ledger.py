"""工单台账核心测试：开单 / 拆补累计 / 拒收不变 / 快照冻结 / 整理 / 崩溃恢复。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.dst_model import DstTruncated, parse_dst  # noqa: E402
from app.ledger import (  # noqa: E402
    BadInputError,
    ConflictError,
    LedgerStore,
    NotFoundError,
    STATUS_ACTIVE,
    STATUS_CLOSED,
    STATUS_COMPLETED,
)
from app.repair import build_repair_bytes  # noqa: E402

SAMPLES = ROOT / "samples"
GOOD = (SAMPLES / "demo_flat.dst").read_bytes()
TRUNC_MID = (SAMPLES / "demo_flat_trunc_mid.dst").read_bytes()
TRUNC_REC = (SAMPLES / "demo_flat_trunc_records.dst").read_bytes()
STRESS = (SAMPLES / "stress_24k_6seg.dst").read_bytes()


class LedgerTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.dir = Path(self._td.name)
        self.store = LedgerStore(self.dir)

    def tearDown(self) -> None:
        self._td.cleanup()


class TestOrderLifecycle(LedgerTestBase):
    def test_open_starts_at_zero_with_next_needle_one(self):
        view = self.store.create_order(GOOD, "demo_flat.dst", "M1")
        self.assertTrue(view["id"].startswith("WO-"))
        self.assertEqual(view["status"], STATUS_ACTIVE)
        self.assertEqual(view["cumulative"], 0)
        self.assertEqual(view["total_needles"], 81)
        self.assertEqual(view["segment_count"], 3)
        self.assertEqual(view["next_needle_no"], 1)
        self.assertEqual(view["next_segment_no"], 1)
        # 数据目录确实落盘
        self.assertTrue((self.dir / "orders" / f"{view['id']}.json").is_file())
        self.assertEqual(len(list((self.dir / "patterns").glob("*.dst"))), 1)

    def test_truncated_and_bad_files_rejected_without_persistence(self):
        for bad in (TRUNC_MID, TRUNC_REC):
            with self.assertRaises(DstTruncated):
                self.store.create_order(bad, "trunc.dst")
        with self.assertRaises(Exception):
            self.store.create_order(b"not a dst" * 60, "x.dst")
        self.assertEqual(self.store.list_orders(), [])
        self.assertEqual(list((self.dir / "patterns").glob("*.dst")), [])
        self.assertEqual(list((self.dir / "patterns").glob("*.meta.json")), [])

    def test_cumulative_stitched_minus_ripped(self):
        o = self.store.create_order(GOOD, "d.dst")
        v = self.store.update_order(o["id"], 28, 0)
        self.assertEqual((v["cumulative"], v["total_stitched"], v["total_ripped"]),
                         (28, 28, 0))
        self.assertEqual((v["next_needle_no"], v["next_segment_no"]), (29, 2))
        v = self.store.update_order(o["id"], 5, 3)
        self.assertEqual(v["cumulative"], 30)
        self.assertEqual((v["total_stitched"], v["total_ripped"]), (33, 3))
        self.assertEqual(v["next_needle_no"], 31)

    def test_over_rip_rejected_keeps_state(self):
        o = self.store.create_order(GOOD, "d.dst")
        self.store.update_order(o["id"], 10, 0)
        with self.assertRaises(ConflictError):
            self.store.update_order(o["id"], 0, 11)
        # 现态不变
        v = self.store.get_order(o["id"])
        self.assertEqual(v["cumulative"], 10)
        self.assertEqual(v["update_count"], 1)

    def test_over_bound_rejected_keeps_state(self):
        o = self.store.create_order(GOOD, "d.dst")
        with self.assertRaises(ConflictError):
            self.store.update_order(o["id"], 82, 0)
        self.assertEqual(self.store.get_order(o["id"])["cumulative"], 0)
        # 累计 80 合法；之后再实绣 2 → 82 越界，累计仍停在 80
        self.store.update_order(o["id"], 80, 0)
        with self.assertRaises(ConflictError):
            self.store.update_order(o["id"], 2, 0)
        self.assertEqual(self.store.get_order(o["id"])["cumulative"], 80)
        # 恰好绣满合法且自动停用
        v = self.store.update_order(o["id"], 1, 0)
        self.assertEqual(v["cumulative"], 81)
        self.assertEqual(v["status"], STATUS_COMPLETED)

    def test_negative_and_non_integer_inputs_rejected(self):
        o = self.store.create_order(GOOD, "d.dst")
        for bad in (-1, "-3", 1.5, "abc", "", None, True):
            with self.assertRaises(BadInputError, msg=str(bad)):
                self.store.update_order(o["id"], bad, 0)
            with self.assertRaises(BadInputError, msg=str(bad)):
                self.store.update_order(o["id"], 0, bad)
        self.assertEqual(self.store.get_order(o["id"])["cumulative"], 0)

    def test_needle_full_auto_completes_and_freezes(self):
        o = self.store.create_order(GOOD, "d.dst")
        v = self.store.update_order(o["id"], 81, 0)
        self.assertEqual(v["status"], STATUS_COMPLETED)
        self.assertFalse(v["active"])
        self.assertIsNone(v["next_needle_no"])
        with self.assertRaises(ConflictError):
            self.store.update_order(o["id"], 0, 1)
        with self.assertRaises(ConflictError):
            self.store.order_repair(o["id"])

    def test_close_freezes_order(self):
        o = self.store.create_order(GOOD, "d.dst")
        self.store.update_order(o["id"], 20, 0)
        v = self.store.close_order(o["id"])
        self.assertEqual(v["status"], STATUS_CLOSED)
        with self.assertRaises(ConflictError):
            self.store.update_order(o["id"], 1, 0)
        with self.assertRaises(ConflictError):
            self.store.close_order(o["id"])
        with self.assertRaises(ConflictError):
            self.store.order_repair(o["id"])

    def test_unknown_order_404(self):
        with self.assertRaises(NotFoundError):
            self.store.get_order("WO-999999")
        with self.assertRaises(NotFoundError):
            self.store.update_order("WO-999999", 1, 0)
        with self.assertRaises(NotFoundError):
            self.store.order_repair("WO-999999")


class TestRepairEquivalence(LedgerTestBase):
    def test_order_repair_byte_identical_to_stateless_page(self):
        o = self.store.create_order(GOOD, "demo_flat.dst")
        for k in (0, 1, 28, 46, 55, 80):
            # 直接把累计调到 k（先退后再补，确保累计合法）
            cur = self.store.get_order(o["id"])["cumulative"]
            if k < cur:
                self.store.update_order(o["id"], 0, cur - k)
            elif k > cur:
                self.store.update_order(o["id"], k - cur, 0)
            got, meta = self.store.order_repair(o["id"])
            want, _ = build_repair_bytes(GOOD, k, "demo_flat.dst")
            self.assertEqual(got, want, f"k={k}")
            self.assertEqual(meta["next_needle_no"], k + 1)

    def test_stress_sample_segment_boundaries(self):
        o = self.store.create_order(STRESS, "stress_24k_6seg.dst")
        self.assertEqual(self.store.get_order(o["id"])["total_needles"], 24000)
        self.store.update_order(o["id"], 4000, 0)
        v = self.store.get_order(o["id"])
        self.assertEqual((v["next_needle_no"], v["next_segment_no"]), (4001, 2))
        self.store.update_order(o["id"], 16000, 0)  # 累计 20000
        v = self.store.get_order(o["id"])
        self.assertEqual((v["next_needle_no"], v["next_segment_no"]), (20001, 6))
        got, _ = self.store.order_repair(o["id"])
        want, _ = build_repair_bytes(STRESS, 20000, "stress_24k_6seg.dst")
        self.assertEqual(got, want)
        self.assertEqual(len(parse_dst(got).stitches), 4000)


class TestSnapshots(LedgerTestBase):
    def test_snapshot_freezes_state_and_repair(self):
        o = self.store.create_order(GOOD, "demo_flat.dst", "M1")
        self.store.update_order(o["id"], 28, 0)
        want28, _ = build_repair_bytes(GOOD, 28, "demo_flat.dst")
        snap = self.store.create_snapshot("交班A")
        self.assertEqual(snap["order_count"], 1)
        self.assertEqual(snap["active_count"], 1)
        frozen = snap["orders"][0]
        self.assertEqual((frozen["cumulative"], frozen["next_needle_no"],
                          frozen["next_segment_no"]), (28, 29, 2))

        # 后续拆退、绣满、结单
        self.store.update_order(o["id"], 0, 8)   # 20
        self.store.update_order(o["id"], 61, 0)  # 81 → 绣满
        self.assertEqual(self.store.get_order(o["id"])["status"],
                         STATUS_COMPLETED)
        got, meta = self.store.snapshot_repair(snap["id"], o["id"])
        self.assertEqual(meta["completed"], 28)
        self.assertEqual(got, want28)

    def test_snapshot_repair_unknowns(self):
        o = self.store.create_order(GOOD, "d.dst")
        snap = self.store.create_snapshot()
        with self.assertRaises(NotFoundError):
            self.store.get_snapshot("SS-999999")
        with self.assertRaises(NotFoundError):
            self.store.snapshot_repair(snap["id"], "WO-999999")
        self.store.close_order(o["id"])
        snap2 = self.store.create_snapshot()
        with self.assertRaises(ConflictError):
            self.store.snapshot_repair(snap2["id"], o["id"])

    def test_snapshot_survives_cleanup_and_restart(self):
        o = self.store.create_order(GOOD, "d.dst")
        self.store.update_order(o["id"], 40, 0)
        want, _ = build_repair_bytes(GOOD, 40, "d.dst")
        snap = self.store.create_snapshot()
        # 绣满后整理：快照当刻未完单仍需要花样，必须保留
        self.store.update_order(o["id"], 41, 0)
        self.store.cleanup()
        got, _ = self.store.snapshot_repair(snap["id"], o["id"])
        self.assertEqual(got, want)
        # 重启
        revived = LedgerStore(self.dir)
        self.assertEqual(len(revived.list_snapshots()), 1)
        got2, _ = revived.snapshot_repair(snap["id"], o["id"])
        self.assertEqual(got2, want)


class TestCleanupAndRecovery(LedgerTestBase):
    def test_pattern_dedup_and_reclaim(self):
        a = self.store.create_order(GOOD, "a.dst")
        b = self.store.create_order(GOOD, "b.dst")  # 同内容 → 同花样
        self.assertEqual(self.store.stats()["patterns"], 1)
        self.store.update_order(a["id"], 81, 0)
        self.store.close_order(b["id"])
        report = self.store.cleanup()
        self.assertEqual(report["removed_pattern_count"], 1)
        self.assertEqual(self.store.stats()["patterns"], 0)
        # 工单 / 快照等已确认状态仍在
        self.assertEqual(len(self.store.list_orders()), 2)

    def test_distinct_patterns_individually_reclaimed(self):
        from app.dst_codec import build_header
        ids = []
        for seed in range(5):
            header = build_header([
                ("LA", f"VARIANT-{seed}"),
                ("ST", "     81"),
                ("CO", "  2"),
                ("PD", "******"),
            ])
            self.assertEqual(len(header), 512)
            data = header + GOOD[512:]
            o = self.store.create_order(data, f"v{seed}.dst")
            ids.append(o["id"])
        self.assertEqual(self.store.stats()["patterns"], 5)
        for oid in ids:
            self.store.close_order(oid)
        report = self.store.cleanup()
        self.assertEqual(report["removed_pattern_count"], 5)

    def test_restart_preserves_confirmed_state(self):
        o1 = self.store.create_order(GOOD, "a.dst", "M1")
        self.store.update_order(o1["id"], 30, 10)  # 累计 20
        o2 = self.store.create_order(GOOD, "b.dst", "M2")
        self.store.close_order(o2["id"])
        snap = self.store.create_snapshot("交班")
        del self.store

        revived = LedgerStore(self.dir)
        v1 = revived.get_order(o1["id"])
        self.assertEqual((v1["cumulative"], v1["total_stitched"],
                          v1["total_ripped"]), (20, 30, 10))
        self.assertEqual(v1["status"], STATUS_ACTIVE)
        self.assertEqual(revived.get_order(o2["id"])["status"], STATUS_CLOSED)
        self.assertEqual(revived.get_snapshot(snap["id"])["note"], "交班")
        # 序列号不回退
        o3 = revived.create_order(GOOD, "c.dst")
        self.assertGreater(int(o3["id"].split("-")[-1]),
                           int(o2["id"].split("-")[-1]))

    def test_tmp_files_discarded_on_restart(self):
        o = self.store.create_order(GOOD, "a.dst")
        before = self.store.get_order(o["id"])["cumulative"]
        # 模拟落盘半途强停：留下未 rename 的临时文件，工单仍是旧内容
        tmp = self.dir / "orders" / f".{o['id']}.json.deadbeef.tmp"
        tmp.write_text("{broken", encoding="utf-8")
        revived = LedgerStore(self.dir)
        self.assertFalse(tmp.exists())
        self.assertEqual(revived.get_order(o["id"])["cumulative"], before)

    def test_event_ring_compaction(self):
        o = self.store.create_order(GOOD, "d.dst")
        # 81 针容量内做高频往返
        for i in range(60):
            self.store.update_order(o["id"], 1, 0)
            self.store.update_order(o["id"], 0, 1)
        order_file = self.dir / "orders" / f"{o['id']}.json"
        raw = json.loads(order_file.read_text(encoding="utf-8"))
        # 汇总步长 10，环上限 20 → 明细条数有界
        self.assertLessEqual(len(raw.get("events", [])), 20)
        self.assertEqual(raw["update_count"], 120)
        self.assertEqual(raw["cumulative"], 0)
        # 整理不影响权威累计
        self.store.cleanup()
        self.assertEqual(self.store.get_order(o["id"])["cumulative"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
