"""补绣核心逻辑测试：编解码、样例解析、截断、补绣不变量、链式续绣。"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.dst_codec import (  # noqa: E402
    decode_delta,
    encode_delta,
    chunk_move,
)
from app.dst_model import DstFormatError, DstTruncated, parse_dst  # noqa: E402
from app.repair import (  # noqa: E402
    NothingToRepairError,
    RepairInputError,
    analyze_document,
    build_repair_bytes,
    make_plan,
    parse_completed,
)

SAMPLES = ROOT / "samples"
GOOD = (SAMPLES / "demo_flat.dst").read_bytes()
REPAIR1 = (SAMPLES / "demo_flat_repair_after28.dst").read_bytes()
TRUNC_MID = (SAMPLES / "demo_flat_trunc_mid.dst").read_bytes()
TRUNC_REC = (SAMPLES / "demo_flat_trunc_records.dst").read_bytes()
MANIFEST = json.loads((SAMPLES / "manifest.json").read_text(encoding="utf-8"))


class TestCodec(unittest.TestCase):
    def test_known_vectors(self):
        # (dx, dy) -> 期望 3 字节（与 pyembroidery 位表一致）
        self.assertEqual(encode_delta(1, 0, "stitch").hex(), "010003")
        self.assertEqual(encode_delta(0, 1, "stitch").hex(), "400003")
        self.assertEqual(encode_delta(10, 0, "jump").hex(), "050083")
        self.assertEqual(encode_delta(0, 0, "color_change").hex(), "0000c3")
        self.assertEqual(encode_delta(0, 0, "end").hex(), "0000f3")
        # 解码回读
        self.assertEqual(decode_delta(bytes.fromhex("010003")), (1, 0))
        self.assertEqual(decode_delta(bytes.fromhex("400003")), (0, 1))
        self.assertEqual(decode_delta(bytes.fromhex("050083")), (10, 0))

    def test_roundtrip_boundaries_and_random_like(self):
        values = [-121, -120, -81, -41, -40, -14, -13, -5, -4, -2, -1,
                  0, 1, 2, 4, 5, 13, 14, 40, 41, 81, 120, 121]
        for x in values:
            for y in values:
                rec = encode_delta(x, y, "stitch")
                self.assertEqual(decode_delta(rec), (x, y), (x, y, rec.hex()))
                rec_j = encode_delta(x, y, "jump")
                self.assertEqual(decode_delta(rec_j), (x, y), (x, y, rec_j.hex()))
                self.assertEqual(rec_j[2] & 0x83, 0x83)

    def test_chunk_move(self):
        chunks = chunk_move(-185, -35)
        self.assertEqual(chunks, [(-121, -35), (-64, 0)])
        total_x = sum(c[0] for c in chunks)
        total_y = sum(c[1] for c in chunks)
        self.assertEqual((total_x, total_y), (-185, -35))
        for dx, dy in chunks:
            encode_delta(dx, dy, "jump")  # 不抛异常即可编码

    def test_out_of_range_rejected(self):
        with self.assertRaises(ValueError):
            encode_delta(122, 0, "stitch")


class TestSampleParse(unittest.TestCase):
    def test_demo_structure(self):
        doc = parse_dst(GOOD)
        self.assertEqual(len(doc.stitches), 81)
        self.assertEqual(len(doc.records), 91)
        self.assertEqual(len(doc.segments), 3)
        self.assertEqual([(s.no, s.needle_start, s.needle_end, s.count)
                          for s in doc.segments],
                         [(1, 1, 28, 28), (2, 29, 55, 27), (3, 56, 81, 26)])
        self.assertEqual(sum(1 for r in doc.records if r.kind == "jump"), 7)
        self.assertEqual(sum(1 for r in doc.records if r.kind == "color_change"), 2)
        self.assertIsNotNone(doc.end_record)
        self.assertEqual(doc.tail, b"")
        # 关键坐标：首针落点、色段边界针、末针
        self.assertEqual((doc.stitches[0].x, doc.stitches[0].y), (-175, -35))
        # 第一针是从 (-185,-35) 沿边细分的第 1 段：(-175,-35)
        self.assertEqual((doc.stitches[27].x, doc.stitches[27].y), (-185, -35))
        # 第 29 针（色段2 首针，弧 A 角度 55°）落点约 (23,33)；(28,28) 只是跳针落点
        self.assertEqual((doc.stitches[28].x, doc.stitches[28].y), (23, 33))
        self.assertEqual((doc.stitches[-1].x, doc.stitches[-1].y), (170, 40))
        self.assertFalse(doc.is_repair)
        self.assertEqual((doc.base_needle, doc.base_segment), (1, 1))

    def test_prebuilt_repair_provenance(self):
        doc = parse_dst(REPAIR1)
        self.assertTrue(doc.is_repair)
        self.assertEqual((doc.base_needle, doc.base_segment), (29, 2))
        self.assertEqual(doc.original_needles, 81)
        self.assertEqual(doc.original_segments, 3)
        self.assertEqual(len(doc.stitches), 53)  # 81-28


class TestTruncation(unittest.TestCase):
    def test_mid_record_truncation_position(self):
        with self.assertRaises(DstTruncated) as cm:
            parse_dst(TRUNC_MID)
        p = cm.exception.position
        self.assertEqual(p["offset"], 632)
        self.assertEqual(p["hex"], "0x278")
        self.assertEqual(p["record_index"], 40)
        self.assertEqual(p["bytes_available"], 2)
        self.assertEqual(p["kind"], "partial_record")

    def test_record_boundary_truncation_position(self):
        with self.assertRaises(DstTruncated) as cm:
            parse_dst(TRUNC_REC)
        p = cm.exception.position
        self.assertEqual(p["offset"], 677)
        self.assertEqual(p["hex"], "0x2A5")
        self.assertEqual(p["record_index"], 55)
        self.assertEqual(p["bytes_available"], 0)
        self.assertEqual(p["kind"], "missing_end")

    def test_header_truncation(self):
        with self.assertRaises(DstTruncated) as cm:
            parse_dst(b"LA:short")
        self.assertEqual(cm.exception.position["kind"], "header")

    def test_garbage_is_format_error(self):
        with self.assertRaises(DstFormatError):
            parse_dst(b"not a dst file at all" * 40)

    def test_manifest_truncation_contracts_match(self):
        for entry in MANIFEST["samples"]:
            if entry["kind"] != "truncated":
                continue
            data = (SAMPLES / entry["file"]).read_bytes()
            with self.assertRaises(DstTruncated) as cm:
                parse_dst(data)
            self.assertEqual(cm.exception.position,
                             entry["truncation"]["expected_position"])


class TestRepairInvariants(unittest.TestCase):
    def _assert_repair_matches_original(self, k: int):
        orig = parse_dst(GOOD)
        out, meta = build_repair_bytes(GOOD, k, "demo_flat.dst")
        rdoc = parse_dst(out)

        target = orig.stitches[k]
        # 下一针的针号 / 色段（原花样坐标系）
        self.assertEqual(meta["next_needle_no"], k + 1)
        self.assertEqual(meta["next_segment_no"], target.segment_no)
        self.assertEqual(rdoc.base_needle, k + 1)
        self.assertEqual(rdoc.base_segment, target.segment_no)

        # 补绣件第一针（第一个 stitch 记录）的落点 == 原目标针落点
        first_stitch_rec = next(r for r in rdoc.records if r.kind == "stitch")
        first_stitch = rdoc.stitches[0]
        self.assertEqual((first_stitch.x, first_stitch.y), (target.x, target.y))
        self.assertEqual(first_stitch.record_index, first_stitch_rec.index)
        # 第一针记录字节与原目标针记录逐字节相同 → 起点/落点/位移完全一致
        self.assertEqual(first_stitch_rec.raw,
                         orig.records[target.record_index].raw)
        # 第一针起点（定位跳针终点）== 原目标针记录执行前的累计坐标
        self.assertEqual(
            rdoc.cum_before(first_stitch_rec.index),
            orig.cum_before(target.record_index),
        )
        # 补绣针数 = 剩余针数
        self.assertEqual(len(rdoc.stitches), 81 - k)

        # 除新头部与定位跳针外，后缀与原文件从目标记录到结束记录逐字节一致
        pos_len = meta["positioning_jump_records"] * 3
        suffix_in_out = out[512 + pos_len:]
        target_rec = orig.records[target.record_index]
        suffix_in_orig = GOOD[target_rec.offset:orig.end_record.offset + 3]
        self.assertEqual(suffix_in_out, suffix_in_orig)
        return out, meta, rdoc

    def test_break_points(self):
        for k in (0, 1, 27, 28, 29, 40, 46, 55, 56, 80):
            with self.subTest(k=k):
                self._assert_repair_matches_original(k)

    def test_color_boundary_starts_next_segment_and_keeps_later_cc(self):
        # K=28：色段 1 恰好绣完，下一针是色段 2 首针（原针 29）
        out, meta, rdoc = self._assert_repair_matches_original(28)
        self.assertEqual(meta["next_needle_no"], 29)
        self.assertEqual(meta["next_segment_no"], 2)
        self.assertEqual(len(rdoc.segments), 2)  # 后缀只含色段 2、3
        self.assertEqual(rdoc.segments[0].no, 1)
        self.assertEqual(
            (rdoc.segments[0].needle_start, rdoc.segments[0].needle_end), (1, 27))
        self.assertTrue(rdoc.segments[0].color_change_record_index is not None)
        # 后缀中保留的换色记录正是原文件 55 针之后那条（记录序号 61）
        cc_records = [r for r in rdoc.records if r.kind == "color_change"]
        self.assertEqual(len(cc_records), 1)
        orig = parse_dst(GOOD)
        self.assertEqual(cc_records[0].raw, orig.records[61].raw)
        # 补绣件开头不应携带断点前的换色记录（原记录 30）
        self.assertNotIn(orig.records[30].raw,
                         b"".join(r.raw for r in rdoc.records[:3]))

    def test_positioning_route_ends_at_join_start(self):
        doc = parse_dst(GOOD)
        plan = make_plan(doc, 46)
        self.assertEqual(plan.join_start, (28, -28))   # 段内跳针后的位置
        self.assertEqual(plan.next_point, (33, -23))   # 弧段 B 首针（角度 325°）落点
        self.assertEqual(plan.positioning_track[-1], (28, -28))
        # 定位跳针记录全部可被识别为 jump 且数量与块数一致
        out, _ = build_repair_bytes(GOOD, 46)
        rdoc = parse_dst(out)
        head_jumps = []
        for r in rdoc.records:
            if r.kind == "jump":
                head_jumps.append(r)
            else:
                break
        self.assertEqual(len(head_jumps), plan.positioning_jump_records)

    def test_count_validation(self):
        with self.assertRaises(RepairInputError):
            parse_completed("abc")
        with self.assertRaises(RepairInputError):
            parse_completed("-3")
        doc = parse_dst(GOOD)
        with self.assertRaises(RepairInputError):
            make_plan(doc, 82)
        plan = make_plan(doc, 81)
        self.assertTrue(plan.finished)
        with self.assertRaises(NothingToRepairError):
            build_repair_bytes(GOOD, 81)

    def test_analyze_payload_and_manifest_presets(self):
        payload = analyze_document(GOOD, 28, "demo_flat.dst")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["plan"]["next_needle_no"], 29)
        self.assertEqual(payload["plan"]["next_segment_no"], 2)
        self.assertEqual(len(payload["track"]), 91)
        self.assertEqual(len(payload["needle_points"]), 81)
        self.assertEqual(payload["provenance"]["kind"], "original")

        for entry in MANIFEST["samples"]:
            if entry["kind"] == "truncated":
                continue
            data = (SAMPLES / entry["file"]).read_bytes()
            for preset in entry.get("presets", []):
                k = preset["completed"]
                p = analyze_document(data, k, entry["file"])["plan"]
                exp = preset["expect"]
                if exp.get("finished"):
                    self.assertTrue(p["finished"], entry["file"])
                else:
                    self.assertEqual(p["next_needle_no"], exp["next_needle_no"],
                                     (entry["file"], k))
                    self.assertEqual(p["next_segment_no"], exp["next_segment_no"],
                                     (entry["file"], k))


class TestChainedRepair(unittest.TestCase):
    """二次断线：只有上一轮补绣文件 + 本轮落针数，换到无原档补绣台续绣。"""

    def test_chain_second_round(self):
        orig = parse_dst(GOOD)
        r1, m1 = build_repair_bytes(GOOD, 28, "demo_flat.dst")
        self.assertEqual(m1["new_base_needle"], 29)
        self.assertEqual(m1["new_base_segment"], 2)

        for m in (0, 10, 18, 26, 27):
            with self.subTest(m=m):
                r2, m2 = build_repair_bytes(r1, m, "demo_flat_repair_after28.dst")
                r2doc = parse_dst(r2)
                # R1 的第 m 个 0-based 针 = 原花样下标 28+m
                orig_target = orig.stitches[28 + m]
                self.assertEqual(m2["next_needle_no"], 29 + m)
                self.assertEqual(m2["next_segment_no"], orig_target.segment_no)
                self.assertEqual((r2doc.stitches[0].x, r2doc.stitches[0].y),
                                 (orig_target.x, orig_target.y))
                self.assertEqual(r2doc.base_needle, 29 + m)
                self.assertEqual(r2doc.base_segment, orig_target.segment_no)
                # R2 自身仍带可继续链式续绣的基准
                self.assertEqual(r2doc.original_needles, 81)

    def test_chain_third_round(self):
        r1, _ = build_repair_bytes(GOOD, 10, "demo_flat.dst")  # 基准针 11 / 段1
        r2, m2 = build_repair_bytes(r1, 5, "r1.dst")          # 原针 16
        r3, m3 = build_repair_bytes(r2, 2, "r2.dst")          # 原针 18
        self.assertEqual(m2["next_needle_no"], 16)
        self.assertEqual(m3["next_needle_no"], 18)
        orig = parse_dst(GOOD)
        r3doc = parse_dst(r3)
        target = orig.stitches[17]  # 原针 18 → 0-based 17
        self.assertEqual((r3doc.stitches[0].x, r3doc.stitches[0].y),
                         (target.x, target.y))

    def test_repair_file_analysis_without_original(self):
        # 模拟补绣台：磁盘上只有 REPAIR1，没有 demo_flat.dst
        payload = analyze_document(REPAIR1, 18, "demo_flat_repair_after28.dst")
        self.assertEqual(payload["provenance"]["kind"], "repair")
        self.assertEqual(payload["plan"]["next_needle_no"], 47)
        self.assertEqual(payload["plan"]["next_segment_no"], 2)
        self.assertEqual(payload["plan"]["join_start"], [28, -28])


if __name__ == "__main__":
    unittest.main(verbosity=2)
