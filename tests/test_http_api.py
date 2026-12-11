"""HTTP 端到端测试：在临时端口启动真实服务，走 multipart / 原始字节 / JSON。"""

from __future__ import annotations

import json
import sys
import threading
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.server import create_server  # noqa: E402
from app.dst_model import parse_dst  # noqa: E402

SAMPLES = ROOT / "samples"
GOOD = (SAMPLES / "demo_flat.dst").read_bytes()
TRUNC_MID = (SAMPLES / "demo_flat_trunc_mid.dst").read_bytes()


def multipart_request(url: str, fields: dict[str, str], files: dict[str, tuple[str, bytes, str]]):
    boundary = "----gsbtest" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for key, value in fields.items():
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )
    for key, (filename, data, ctype) in files.items():
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"; '
            f'filename="{filename}"\r\nContent-Type: {ctype}\r\n\r\n'.encode("utf-8")
            + data
            + b"\r\n"
        )
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(chunks)
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        resp = urllib.request.urlopen(req, timeout=15)
        return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read()


def get_json(url: str):
    with urllib.request.urlopen(url, timeout=15) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


class HttpApiTests(unittest.TestCase):
    server = None
    thread = None
    base = ""

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = create_server("127.0.0.1", 0)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def test_health_and_samples(self):
        status, body = get_json(f"{self.base}/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        status, manifest = get_json(f"{self.base}/api/samples")
        self.assertEqual(status, 200)
        names = [s["file"] for s in manifest["samples"]]
        self.assertIn("demo_flat.dst", names)
        self.assertIn("demo_flat_trunc_mid.dst", names)

    def test_sample_file_download(self):
        with urllib.request.urlopen(f"{self.base}/samples/demo_flat.dst", timeout=15) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.read(), GOOD)

    def test_analyze_good_multipart(self):
        status, _h, raw = multipart_request(
            f"{self.base}/api/analyze",
            {"needle_count": "28"},
            {"file": ("demo_flat.dst", GOOD, "application/octet-stream")},
        )
        self.assertEqual(status, 200, raw.decode("utf-8", "replace"))
        payload = json.loads(raw)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["plan"]["next_needle_no"], 29)
        self.assertEqual(payload["plan"]["next_segment_no"], 2)
        self.assertEqual(len(payload["segments"]), 3)
        self.assertGreater(len(payload["track"]), 80)

    def test_analyze_truncated_reports_position(self):
        status, _h, raw = multipart_request(
            f"{self.base}/api/analyze",
            {"needle_count": "10"},
            {"file": ("trunc.dst", TRUNC_MID, "application/octet-stream")},
        )
        self.assertEqual(status, 422)
        err = json.loads(raw)["error"]
        self.assertEqual(err["code"], "DST_TRUNCATED")
        self.assertEqual(err["position"]["offset"], 632)
        self.assertEqual(err["position"]["record_index"], 40)
        self.assertIn("截断", err["message"])

    def test_repair_returns_dst_with_headers_and_matches_original(self):
        status, headers, raw = multipart_request(
            f"{self.base}/api/repair",
            {"needle_count": "28"},
            {"file": ("demo_flat.dst", GOOD, "application/octet-stream")},
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-GSB-Next-Needle"), "29")
        self.assertEqual(headers.get("X-GSB-Next-Segment"), "2")
        self.assertTrue(raw[:512].find(b"GSB-BASE-NEEDLE") != -1)
        rdoc = parse_dst(raw)
        orig = parse_dst(GOOD)
        self.assertEqual((rdoc.stitches[0].x, rdoc.stitches[0].y),
                         (orig.stitches[28].x, orig.stitches[28].y))

    def test_repair_truncated_has_no_file(self):
        status, _h, raw = multipart_request(
            f"{self.base}/api/repair",
            {"needle_count": "5"},
            {"file": ("trunc.dst", TRUNC_MID, "application/octet-stream")},
        )
        self.assertEqual(status, 422)
        err = json.loads(raw)["error"]
        self.assertEqual(err["code"], "DST_TRUNCATED")
        self.assertFalse(err.get("downloadable", True))

    def test_good_file_after_truncation_still_works(self):
        # 服务器无状态：先传截断件，再传完好件，必须正常
        self.test_analyze_truncated_reports_position()
        status, _h, raw = multipart_request(
            f"{self.base}/api/analyze",
            {"needle_count": "0"},
            {"file": ("demo_flat.dst", GOOD, "application/octet-stream")},
        )
        self.assertEqual(status, 200, raw.decode("utf-8", "replace"))
        self.assertEqual(json.loads(raw)["plan"]["next_needle_no"], 1)

    def test_raw_octet_stream_and_json_modes(self):
        req = urllib.request.Request(
            f"{self.base}/api/repair?needle_count=55", data=GOOD, method="POST",
            headers={"Content-Type": "application/octet-stream"},
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get("X-GSB-Next-Needle"), "56")
            self.assertEqual(r.headers.get("X-GSB-Next-Segment"), "3")
            repair = r.read()
        self.assertTrue(repair.endswith(bytes.fromhex("0000f3")))

        body = json.dumps({
            "filename": "demo_flat.dst", "needle_count": 46,
            "content_base64": __import__("base64").b64encode(GOOD).decode(),
        }).encode()
        req = urllib.request.Request(
            f"{self.base}/api/analyze", data=body, method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            payload = json.loads(r.read().decode())
        self.assertEqual(payload["plan"]["next_needle_no"], 47)
        self.assertEqual(payload["plan"]["next_segment_no"], 2)

    def test_bad_count_400(self):
        status, _h, raw = multipart_request(
            f"{self.base}/api/analyze",
            {"needle_count": "not-a-number"},
            {"file": ("demo_flat.dst", GOOD, "application/octet-stream")},
        )
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(raw)["error"]["code"], "BAD_REQUEST")

    def test_static_index_served(self):
        with urllib.request.urlopen(f"{self.base}/", timeout=15) as r:
            html = r.read().decode("utf-8")
        self.assertIn("绣花", html)
        self.assertIn("app.js", html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
