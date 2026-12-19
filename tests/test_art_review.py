"""Synthetic art service responses. Never connect to a real service."""
from http.client import HTTPConnection, HTTPResponse, RemoteDisconnected
import importlib.util
from io import BytesIO
import json
from pathlib import Path
import stat
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch


spec = importlib.util.spec_from_file_location("art_review", Path(__file__).resolve().parents[1]
                                              / "plugins/art-review/art_review.py")
art = importlib.util.module_from_spec(spec)
spec.loader.exec_module(art)


def response(body, status=200, mime="application/json", length=None):
    if not isinstance(body, bytes):
        body = json.dumps(body).encode()
    headers = f"HTTP/1.1 {status} Test\r\nContent-Type: {mime}\r\n"
    if length is not False:
        headers += f"Content-Length: {len(body) if length is None else length}\r\n"
    stream = Mock()
    stream.makefile.return_value = BytesIO((headers + "\r\n").encode() + body)
    result = HTTPResponse(stream)
    result.begin()
    return result


class ArtReviewTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.path = self.home / "var/config/art-review.json"
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(b'{"enabled":true}')
        self.connect = self.enterContext(patch.object(art, "HTTPConnection"))
        self.conn = self.connect.return_value
        self.enterContext(patch.object(art, "_probe", None))

    def read(self):
        return art.overview(self.home)

    def test_opt_in_requires_one_explicit_boolean(self):
        self.path.unlink()
        self.assertIsNone(self.read())
        self.assertFalse(self.path.exists())
        self.path.write_bytes(b'{"enabled":false}')
        self.assertIsNone(self.read())
        for bad in (b"", b"\xff", b"{}", b"[]", b'{"enabled":1}', b'{"enabled":"true"}',
                    b'{"enabled":false,"enabled":true}', b'{"enabled":true,"port":1234}',
                    b'{"enabled":true}' + b" " * 1024):
            with self.subTest(bad=bad[:40]):
                self.path.write_bytes(bad)
                self.assertEqual(self.read(), {"state": "invalid", "collections": []})
        self.connect.assert_not_called()

    def test_linked_config_is_not_read(self):
        for mode, attributes in ((stat.S_IFLNK, 0), (stat.S_IFDIR, stat.FILE_ATTRIBUTE_REPARSE_POINT)):
            info = Mock(st_mode=mode, st_file_attributes=attributes)
            with patch.object(Path, "lstat", return_value=info), patch.object(Path, "open") as opened:
                self.assertEqual(self.read(), {"state": "invalid", "collections": []})
                opened.assert_not_called()
        self.connect.assert_not_called()

    def test_counts_all_available_decisions_independently_and_redacts_payload(self):
        entries = [
            {"available": True, "decision": "ACCEPT", "finalPass": False,
             "batchStatus": "HISTORICAL_NOT_CURRENT_INPUT", "file": "private-file"},
            {"available": True, "decision": "ACCEPT", "finalPass": True, "candidateId": "private-id"},
            {"available": True, "decision": None, "finalPass": True, "note": "private-note"},
            {"available": True, "decision": "REVISE", "finalPass": 1},
            {"available": False, "decision": "ACCEPT", "finalPass": True},
        ]
        self.conn.getresponse.return_value = response({"collections": [
            {"id": "Group_a-1", "title": "示例合集", "entries": entries,
             "designBrief": "private-brief", "reviewUrl": "/private-location"}]})
        expected = {"state": "online", "collections": [
            {"id": "Group_a-1", "title": "示例合集", "total": 5, "available": 4, "accepted": 2, "passed": 2}]}
        result = self.read()
        self.assertEqual(result, expected)
        result["collections"][0]["title"] = "changed"
        self.assertEqual(self.read(), expected)
        self.path.unlink()
        self.assertIsNone(self.read())
        self.connect.assert_called_once_with("127.0.0.1", 4317, timeout=15.0)
        self.conn.request.assert_called_once_with("GET", "/api/collections", headers={"Connection": "close"})
        self.conn.close.assert_called_once()

    def test_real_http_client_sends_only_the_local_get_over_fake_socket(self):
        sock = Mock()
        sock.makefile.return_value = BytesIO(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json; charset=utf-8\r\n"
            b"Content-Length: 18\r\nConnection: close\r\n\r\n" + b'{"collections":[]}')
        with patch.object(art, "HTTPConnection", HTTPConnection), \
                patch("socket.create_connection", return_value=sock) as dial:
            self.assertEqual(self.read(), {"state": "online", "collections": []})
        dial.assert_called_once()
        self.assertEqual(dial.call_args.args[0], ("127.0.0.1", 4317))
        sock.sendall.assert_called_once()
        lines = sock.sendall.call_args.args[0].decode("ascii").split("\r\n")
        self.assertEqual(lines[0], "GET /api/collections HTTP/1.1")
        self.assertEqual(sorted(lines[1:-2]), ["Accept-Encoding: identity", "Connection: close", "Host: 127.0.0.1:4317"])
        self.assertEqual(lines[-2:], ["", ""])

    def test_safe_titles_and_ids(self):
        for title in ("/absolute/example", r"\\server\example", "example\nline", "x\u202e", "<img>", None):
            data = {"collections": [{"id": "example", "title": title, "entries": []}]}
            self.assertEqual(art._summarize(data)["collections"][0]["title"], "example")
        self.assertEqual(len(art._title("长" * 256, "example")), 96)
        for key in ("", "../path", "abc?x", "a#b", "a\n", "中文", "a" * 129, None):
            with self.assertRaises(ValueError):
                art._summarize({"collections": [{"id": key, "entries": []}]})

    def test_invalid_responses_and_size_limits(self):
        self.enterContext(patch.object(art, "_TTL", 0))
        valid = {"collections": []}
        for invalid in (response(valid, 302), response(valid, mime="text/html"), response(b"{"),
                        response(b"\xff"), response(b'{"collections":[],"collections":[]}'),
                        response(valid, length=art._MAX_BYTES + 1), response(valid, length=100),
                        response(b" " * (art._MAX_BYTES + 1), length=False), response({}),
                        response({"collections": [{"id": "bad", "entries": [{"available": "true"}]}]})):
            self.conn.getresponse.return_value = invalid
            self.assertEqual(self.read(), {"state": "invalid", "collections": []})
        self.assertEqual(self.conn.request.call_count, 10)
        self.assertEqual(self.conn.close.call_count, 10)

    def test_offline_no_retry_or_exception_details(self):
        self.enterContext(patch.object(art, "_TTL", 0))
        self.conn.getresponse.side_effect = [
            ConnectionRefusedError("private"), TimeoutError("private"), RemoteDisconnected(), response({}, 503)]
        for _ in range(4):
            self.assertEqual(self.read(), {"state": "offline", "collections": []})
        self.assertEqual(self.conn.request.call_count, 4)

    def test_expired_failure_recovers_on_next_request(self):
        self.conn.getresponse.side_effect = [TimeoutError(), response({"collections": []})]
        for _ in range(2):
            self.assertEqual(self.read()["state"], "offline")
        art._probe.expires = 0
        self.conn.request.assert_called_once()
        self.assertEqual(self.read()["state"], "online")
        self.assertEqual(self.conn.request.call_count, 2)

    def test_slow_scan_is_shared_and_cached_without_blocking_the_console(self):
        release = threading.Event()

        def pending():
            release.wait(3)
            return response({"collections": []})

        self.conn.getresponse.side_effect = pending
        self.enterContext(patch.object(art, "_WAIT", 0.02))
        start = time.monotonic()
        try:
            for _ in range(3):
                self.assertEqual(self.read(), {"state": "loading", "collections": []})
            self.assertLess(time.monotonic() - start, 1)
        finally:
            release.set()
        self.assertTrue(art._probe.done.wait(1))
        self.assertEqual(self.read(), {"state": "online", "collections": []})
        self.conn.request.assert_called_once()

    def test_wall_clock_deadline_interrupts_stalled_read(self):
        interrupted = threading.Event()

        def stalled():
            interrupted.wait(2)
            return response(b"truncated")

        self.conn.sock.shutdown.side_effect = lambda *args: interrupted.set()
        self.conn.getresponse.side_effect = stalled
        self.enterContext(patch.object(art, "_TIMEOUT", 0.05))
        self.assertEqual(self.read(), {"state": "offline", "collections": []})
        self.assertTrue(interrupted.wait(1))
        self.assertTrue(art._probe.done.wait(1))
        self.assertEqual(self.read()["state"], "offline")
        self.conn.request.assert_called_once()


if __name__ == "__main__":
    unittest.main()
