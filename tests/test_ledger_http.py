"""台账 HTTP 端到端测试：真实服务 + 独立临时数据目录，覆盖全部台账路由。"""

from __future__ import annotations

import base64
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.dst_model import parse_dst  # noqa: E402
from app.repair import build_repair_bytes  # noqa: E402
from app.server import create_server  # noqa: E402

SAMPLES = ROOT / "samples"
GOOD = (SAMPLES / "demo_flat.dst").read_bytes()
TRUNC = (SAMPLES / "demo_flat_trunc_mid.dst").read_bytes()


def request(method: str, url: str, payload: dict | None = None,
            raw: bytes | None = None, ctype: str = "application/json"):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = ctype
    elif raw is not None:
        data = raw
        headers["Content-Type"] = ctype
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read()
            return r.status, dict(r.headers), body
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def multipart(url: str, fields: dict[str, str], filename: str, data: bytes):
    boundary = "----ledgertest" + uuid.uuid4().hex
    body = b""
    for k, v in fields.items():
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n"
                 f"{v}\r\n").encode()
    body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
             f"filename=\"{filename}\"\r\nContent-Type: application/octet-stream\r\n\r\n").encode()
    body += data + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


class LedgerHttpTests(unittest.TestCase):
    server = None
    thread = None
    base = ""
    tmp = None

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.server = create_server("127.0.0.1", 0, data_dir=cls.tmp.name)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls.tmp.cleanup()

    def test_01_health_reports_ledger(self):
        status, _h, raw = request("GET", f"{self.base}/api/health")
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertTrue(body["ledger"])
        self.assertEqual(Path(body["data_dir"]), Path(self.tmp.name))

    def test_02_create_order_json_and_multipart(self):
        payload = {
            "filename": "demo_flat.dst",
            "machine": "M-HTTP-1",
            "content_base64": base64.b64encode(GOOD).decode(),
        }
        status, _h, raw = request("POST", f"{self.base}/api/orders", payload)
        self.assertEqual(status, 201, raw)
        order = json.loads(raw)["order"]
        self.assertEqual(order["cumulative"], 0)
        self.assertEqual(order["next_needle_no"], 1)
        self.assertEqual(order["next_segment_no"], 1)
        self.__class__.order_id = order["id"]

        status, _h, raw = multipart(
            f"{self.base}/api/orders", {"machine": "M-HTTP-2"}, "demo_flat.dst", GOOD)
        self.assertEqual(status, 201)
        self.__class__.order_id_2 = json.loads(raw)["order"]["id"]

        # 列表
        status, _h, raw = request("GET", f"{self.base}/api/orders")
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(raw)["orders"]), 2)

    def test_03_truncated_open_422_no_persistence(self):
        status, _h, raw = request("POST", f"{self.base}/api/orders", {
            "filename": "trunc.dst",
            "content_base64": base64.b64encode(TRUNC).decode(),
        })
        self.assertEqual(status, 422)
        err = json.loads(raw)["error"]
        self.assertEqual(err["code"], "DST_TRUNCATED")
        self.assertIn("position", err)
        # 没有新增工单
        status, _h, raw = request("GET", f"{self.base}/api/orders")
        self.assertEqual(len(json.loads(raw)["orders"]), 2)

    def test_04_updates_and_rejections(self):
        oid = self.__class__.order_id
        status, _h, raw = request(
            "POST", f"{self.base}/api/orders/{oid}/updates",
            {"stitched": 28, "ripped": 0})
        self.assertEqual(status, 200)
        v = json.loads(raw)["order"]
        self.assertEqual((v["cumulative"], v["next_needle_no"],
                          v["next_segment_no"]), (28, 29, 2))

        # 拆退过头 → 409，现态不变
        status, _h, raw = request(
            "POST", f"{self.base}/api/orders/{oid}/updates",
            {"stitched": 0, "ripped": 29})
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(raw)["error"]["code"], "CONFLICT")
        status, _h, raw = request("GET", f"{self.base}/api/orders/{oid}")
        self.assertEqual(json.loads(raw)["order"]["cumulative"], 28)

        # 越界 → 409
        status, _h, _ = request(
            "POST", f"{self.base}/api/orders/{oid}/updates",
            {"stitched": 60, "ripped": 0})
        self.assertEqual(status, 409)

        # 非法输入 → 400
        status, _h, raw = request(
            "POST", f"{self.base}/api/orders/{oid}/updates",
            {"stitched": -1, "ripped": 0})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(raw)["error"]["code"], "BAD_REQUEST")

        # 不存在工单 → 404
        status, _h, _ = request(
            "POST", f"{self.base}/api/orders/WO-999999/updates",
            {"stitched": 1, "ripped": 0})
        self.assertEqual(status, 404)

    def test_05_order_repair_matches_stateless_page(self):
        oid = self.__class__.order_id
        status, headers, raw = request(
            "GET", f"{self.base}/api/orders/{oid}/repair")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-GSB-Next-Needle"), "29")
        want, _ = build_repair_bytes(GOOD, 28, "demo_flat.dst")
        self.assertEqual(raw, want)
        rdoc = parse_dst(raw)
        self.assertEqual(rdoc.base_needle, 29)

    def test_06_snapshot_freeze_and_repair(self):
        oid = self.__class__.order_id
        status, _h, raw = request(
            "POST", f"{self.base}/api/snapshots", {"note": "交班快照"})
        self.assertEqual(status, 201)
        snap = json.loads(raw)["snapshot"]
        self.__class__.snap_id = snap["id"]
        self.assertEqual(snap["active_count"], 2)

        # 推进并结单
        request("POST", f"{self.base}/api/orders/{oid}/updates",
                {"stitched": 53, "ripped": 0})  # 81 绣满
        status, _h, raw = request("GET", f"{self.base}/api/snapshots")
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(raw)["snapshots"]), 1)

        status, _h, raw = request(
            "GET", f"{self.base}/api/snapshots/{self.snap_id}/orders/{oid}/repair")
        self.assertEqual(status, 200)
        want28, _ = build_repair_bytes(GOOD, 28, "demo_flat.dst")
        self.assertEqual(raw, want28)

        # 快照详情含当刻累计
        status, _h, raw = request(
            "GET", f"{self.base}/api/snapshots/{self.snap_id}")
        frozen = next(o for o in json.loads(raw)["snapshot"]["orders"]
                      if o["id"] == oid)
        self.assertEqual(frozen["cumulative"], 28)

        # 已绣满工单当前补绣被拒
        status, _h, _ = request(
            "GET", f"{self.base}/api/orders/{oid}/repair")
        self.assertEqual(status, 409)

    def test_07_close_and_cleanup(self):
        oid2 = self.__class__.order_id_2
        status, _h, raw = request("POST",
                                  f"{self.base}/api/orders/{oid2}/close", {})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["order"]["status"], "closed")
        # 重复结单 409
        status, _h, _ = request("POST",
                                f"{self.base}/api/orders/{oid2}/close", {})
        self.assertEqual(status, 409)

        # 整理：同款花样仍被快照当刻未完单（oid2 在快照当刻 active）需要 → 保留
        status, _h, raw = request("POST", f"{self.base}/api/cleanup", {})
        self.assertEqual(status, 200)
        report = json.loads(raw)["cleanup"]
        self.assertEqual(report["patterns"], 1)
        self.assertIn("total_bytes_mib", report)

    def test_08_restart_keeps_state(self):
        # 同一数据目录新建服务实例，模拟重启
        server2 = create_server("127.0.0.1", 0, data_dir=self.tmp.name)
        t2 = threading.Thread(target=server2.serve_forever, daemon=True)
        t2.start()
        base2 = f"http://127.0.0.1:{server2.server_address[1]}"
        try:
            status, _h, raw = request("GET", f"{base2}/api/orders")
            self.assertEqual(status, 200)
            orders = json.loads(raw)["orders"]
            self.assertEqual(len(orders), 2)
            status, _h, raw = request("GET", f"{base2}/api/snapshots")
            self.assertEqual(len(json.loads(raw)["snapshots"]), 1)
            # 快照补绣仍可重放
            status, _h, raw = request(
                "GET", f"{base2}/api/snapshots/{self.snap_id}/orders/"
                       f"{self.order_id}/repair")
            self.assertEqual(status, 200)
            want28, _ = build_repair_bytes(GOOD, 28, "demo_flat.dst")
            self.assertEqual(raw, want28)
        finally:
            server2.shutdown()
            server2.server_close()
            t2.join(timeout=5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
