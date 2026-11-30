import json
import math
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from mcpstat_sdk import Client, FlushResult


class Receiver(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        payload = json.loads(raw)
        self.server.received.append((self.path, dict(self.headers), payload, len(raw)))
        if self.path == "/slow":
            time.sleep(0.15)
        status = {
            "/redirect": 302,
            "/unauthorized": 401,
            "/forbidden": 403,
            "/rate": 429,
            "/unavailable": 503,
            "/invalid": 422,
        }.get(self.path, 202)
        ack = {
            "accepted": len(payload["events"]),
            "batch_id": "1-0",
        }
        body = json.dumps(ack).encode()
        if self.path == "/bad_ack":
            body = b'{"accepted":true,"batch_id":"1-0"}'
        elif self.path == "/bad_json":
            body = b"not json"
        elif self.path == "/oversized":
            body = b"x" * 16385
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Location", "/accepted")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


class ClientTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        cls.server.received = []
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        self.server.received.clear()

    def client(self, path="/accepted", **options):
        return Client(
            "k" * 32,
            endpoint=f"http://127.0.0.1:{self.server.server_port}{path}",
            allow_http=True,
            **options,
        )

    def test_success_error_unknown_and_idempotence(self):
        client = self.client(environment="test")
        call = client.tool_call("search", client_name="test-client", transport="stdio")
        call.success(result_count=0, content_count=1)
        call.error()
        client.tool_call("fail").error("jsonrpc_error", jsonrpc_error_code=-32602)
        client.tool_call("cancelled").unknown("cancelled")
        self.assertEqual(client.flush(), FlushResult(3, 0, "accepted"))
        self.assertEqual(client.flush().reason, "empty")
        path, headers, payload, _ = self.server.received[-1]
        self.assertEqual(path, "/accepted")
        self.assertEqual(headers["Authorization"], "Bearer " + "k" * 32)
        self.assertEqual(payload["schema_version"], 2)
        self.assertNotIn("server_id", payload)
        self.assertNotIn("counter_id", payload)
        events = payload["events"]
        self.assertEqual(len({event["event_id"] for event in events}), 3)
        self.assertTrue(events[0]["started_at"].endswith("Z"))
        self.assertEqual(events[0]["environment"], "test")
        self.assertEqual(events[0]["result_count"], 0)
        self.assertIsInstance(events[0]["duration_ms"], int)
        self.assertEqual(events[1]["jsonrpc_error_code"], -32602)
        self.assertNotIn("duration_ms", events[2])
        self.assertEqual(client.stats()["accepted"], 3)

    def test_context_manager_keeps_application_exception(self):
        client = self.client()
        with client.tool_call("ok"):
            pass
        with self.assertRaisesRegex(RuntimeError, "private-message"):
            with client.tool_call("fail"):
                raise RuntimeError("private-message")
        client.flush()
        payload = self.server.received[-1][2]
        self.assertEqual([event["outcome"] for event in payload["events"]], ["success", "error"])
        self.assertNotIn("private-message", json.dumps(payload))

    def test_invalid_metadata_and_counts_are_discarded(self):
        client = self.client()
        for metadata in ({"input_arguments": {}}, {"api_key": "secret"}, {"client_name": "bad\nname"}):
            client.tool_call("search", **metadata).success()
        client.tool_call("bad\nname").success()
        for value in (True, -1, "1", math.inf, 10**5000):
            client.tool_call("search").success(result_count=value)
        client.tool_call("search").error("jsonrpc_error", jsonrpc_error_code=2**31)
        client.tool_call("search").unknown("invalid")
        client.tool_call("search").success()
        self.assertEqual(client.stats()["queued"], 1)
        self.assertEqual(client.stats()["dropped"], {"invalid_metadata": 4, "invalid_event": 7})
        self.assertNotIn("secret", repr(client))
        self.assertNotIn("k" * 32, repr(client.stats()))

    def test_count_and_byte_limits_include_envelope(self):
        client = self.client(max_events=1)
        client.tool_call("first").success()
        client.tool_call("second").success()
        self.assertEqual(client.stats()["dropped"]["buffer_full"], 1)
        size = client.stats()["buffer_bytes"]
        client.flush()
        self.assertEqual(size, self.server.received[-1][3])
        client = self.client(max_buffer_bytes=1024)
        client.tool_call("я" * 256, client_name="x" * 128, client_version="x" * 128, session_id="x" * 128).success()
        self.assertEqual(client.stats()["queued"], 0)
        self.assertEqual(client.stats()["dropped"]["buffer_full"], 1)

    def test_http_errors_redirects_and_invalid_ack_are_not_retried(self):
        for path, expected in {
            "/redirect": "redirect_rejected",
            "/unauthorized": "unauthorized",
            "/forbidden": "forbidden",
            "/rate": "rate_limited",
            "/unavailable": "unavailable",
            "/invalid": "rejected",
            "/bad_ack": "invalid_acknowledgement",
            "/bad_json": "invalid_acknowledgement",
            "/oversized": "response_too_large",
        }.items():
            with self.subTest(path=path):
                before = len(self.server.received)
                client = self.client(path)
                client.tool_call("search").success()
                self.assertEqual(client.flush(), FlushResult(0, 1, expected))
                self.assertEqual(client.flush().reason, "empty")
                self.assertEqual(len(self.server.received), before + 1)
                self.assertEqual(client.stats()["dropped"][expected], 1)

    def test_timeout_and_tls_failure_discard_the_extracted_buffer(self):
        client = self.client("/slow", timeout=0.03)
        client.tool_call("search").success()
        self.assertEqual(client.flush().reason, "network_error")
        self.assertEqual(client.stats()["queued"], 0)
        client = Client("k" * 32)
        client.tool_call("search").success()
        with patch("http.client.HTTPSConnection") as connection:
            connection.return_value.request.side_effect = ssl.SSLCertVerificationError("untrusted certificate")
            self.assertEqual(client.flush().reason, "network_error")
            connection.return_value.close.assert_called_once()

    def test_real_tls_rejects_untrusted_certificate_before_post(self):
        with tempfile.TemporaryDirectory() as directory:
            cert = Path(directory) / "certificate.pem"
            key = Path(directory) / "key.pem"
            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-keyout",
                    str(key),
                    "-out",
                    str(cert),
                    "-days",
                    "1",
                    "-subj",
                    "/CN=localhost",
                ],
                check=True,
                capture_output=True,
            )
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)
            server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
            server.received = []
            server.socket = context.wrap_socket(server.socket, server_side=True)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                client = Client("k" * 32, endpoint=f"https://127.0.0.1:{server.server_port}/events")
                client.tool_call("search").success()
                self.assertEqual(client.flush(), FlushResult(0, 1, "network_error"))
                self.assertEqual(server.received, [])
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

    def test_invalid_configuration(self):
        for options in (
            {"endpoint": "http://example.com"},
            {"endpoint": "https://user:secret@example.com"},
            {"endpoint": "https://example.com?secret=x"},
            {"endpoint": "https://example.com#fragment"},
            {"timeout": math.nan},
            {"timeout": True},
            {"max_events": True},
            {"max_buffer_bytes": 1023},
            {"environment": "bad\nname"},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                Client("k" * 32, **options)
        with self.assertRaises(ValueError):
            Client("invalid-key")


if __name__ == "__main__":
    unittest.main()
