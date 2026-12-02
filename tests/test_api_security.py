from __future__ import annotations

import unittest
import hashlib
import http.client
import json
import os
import socket
import tempfile
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from video_automation.api import create_server
from video_automation.api_security import (
    UnsafeAPIBindingError,
    allowed_request_host,
    api_binding_status,
    is_loopback_api_host,
)
from video_automation.config import Settings


class ApiSecurityTests(unittest.TestCase):
    def test_loopback_host_detection_accepts_only_local_bindings(self) -> None:
        for host in ("127.0.0.1", "127.12.34.56", "::1", "[::1]", "localhost", "LOCALHOST."):
            with self.subTest(host=host):
                self.assertTrue(is_loopback_api_host(host))
        for host in ("0.0.0.0", "::", "[::]", "192.168.1.5", "example.test", ""):
            with self.subTest(host=host):
                self.assertFalse(is_loopback_api_host(host))

    def test_create_server_rejects_remote_binding_without_explicit_opt_in(self) -> None:
        settings = SimpleNamespace(api_host="0.0.0.0", api_allow_remote=False)

        with self.assertRaisesRegex(UnsafeAPIBindingError, "API_ALLOW_REMOTE"):
            create_server(settings, start_queue_worker=False)  # type: ignore[arg-type]

    def test_remote_binding_status_reports_explicit_high_visibility_warning(self) -> None:
        status = api_binding_status("0.0.0.0", allow_remote=True)

        self.assertTrue(status["remote_binding"])
        self.assertTrue(status["allowed"])
        self.assertEqual(status["warning_code"], "remote_api_exposed")

    def test_loopback_binding_needs_no_opt_in_or_warning(self) -> None:
        status = api_binding_status("127.0.0.1", allow_remote=False)

        self.assertFalse(status["remote_binding"])
        self.assertTrue(status["allowed"])
        self.assertEqual(status["warning_code"], "")

    def test_job_routes_reject_encoded_path_traversal(self) -> None:
        # The router unquotes each matched segment (routing.py), so %2F becomes
        # a real separator after matching; job_name must never escape jobs_dir.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside"
            outside.mkdir()
            (outside / "job.json").write_text(
                json.dumps({"source_path": "secret.mp4", "status": "done"}),
                encoding="utf-8",
            )
            settings = replace(
                Settings.load(),
                root=root,
                jobs_dir=root / "jobs",
                logs_dir=root / "logs",
                api_host="127.0.0.1",
                api_port=0,
                api_allow_remote=False,
                api_allowed_origins=(),
            )
            settings.jobs_dir.mkdir()
            web_root = root / "web"
            web_root.mkdir()
            (web_root / "index.html").write_text("ok", encoding="utf-8")
            server = create_server(settings, start_queue_worker=False)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.server_port
                paths = [
                    "/jobs/..%2Foutside",
                    "/jobs/%2E%2E%2Foutside",
                    "/jobs/..%2F..%2Foutside",
                    "/jobs/..",
                    "/jobs/..%2F",
                ]
                if os.name == "nt":
                    # On Windows a decoded backslash is also a separator.
                    paths.append("/jobs/..%5Coutside")
                for path in paths:
                    with self.subTest(path=path):
                        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                        connection.request("GET", path, headers={"Host": f"127.0.0.1:{port}"})
                        response = connection.getresponse()
                        body = response.read()
                        self.assertEqual(response.status, 400)
                        self.assertIn(b"invalid job", body)
                        connection.close()
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                connection.request("GET", "/jobs", headers={"Host": f"127.0.0.1:{port}"})
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                response.read()
                connection.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

    def test_host_guard_blocks_rebinding_without_origin_and_keeps_local_access(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = replace(
                Settings.load(),
                root=root,
                jobs_dir=root / "jobs",
                logs_dir=root / "logs",
                api_host="127.0.0.1",
                api_port=0,
                api_allow_remote=False,
                api_allowed_origins=(),
            )
            web_root = root / "web"
            web_root.mkdir()
            (web_root / "index.html").write_text("ok", encoding="utf-8")
            server = create_server(settings, start_queue_worker=False)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.server_port
                for host, path, expected in (
                    (f"evil.example:{port}", "/api/v1/capabilities", 421),
                    (f"127.0.0.1.evil.example:{port}", "/api/v1/capabilities", 421),
                    (f"localhost:{port}", "/api/v1/capabilities", 200),
                    (f"127.0.0.1:{port}", "/", 200),
                ):
                    with self.subTest(host=host):
                        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                        connection.request("GET", path, headers={"Host": host})
                        response = connection.getresponse()
                        self.assertEqual(response.status, expected)
                        response.read()
                        connection.close()
                server.RequestHandlerClass.api_context.replace_settings(
                    replace(settings, api_allow_remote=True)
                )
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                connection.request("GET", "/api/v1/capabilities", headers={"Host": f"evil.example:{port}"})
                response = connection.getresponse()
                self.assertEqual(response.status, 421)
                response.read()
                connection.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

    def test_host_guard_rejects_ambiguous_hosts_and_accepts_configured_proxy(self) -> None:
        common = dict(
            bound_host="127.0.0.1",
            bound_port=8765,
            allow_remote=False,
            allowed_origins=("https://review.example",),
        )
        for headers in ([], ["localhost:8765", "evil.example:8765"],
                        ["evil.example:8765"], ["localhost:bad"],
                        ["user@localhost:8765"]):
            with self.subTest(headers=headers):
                self.assertFalse(allowed_request_host(headers, **common))
        self.assertTrue(allowed_request_host(["review.example"], **common))
        self.assertFalse(allowed_request_host(
            ["evil.example:8765"], **{**common, "allow_remote": True}
        ))


def _etag_of(data: bytes) -> str:
    return '"' + hashlib.sha256(data).hexdigest()[:16] + '"'


class StaticFileCacheTests(unittest.TestCase):
    """Static files may be kept by the browser but are revalidated by content on every load."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.web_root = root / "web"
        (self.web_root / "js").mkdir(parents=True)
        (self.web_root / "index.html").write_text("<!doctype html><title>ok</title>", encoding="utf-8")
        (self.web_root / "js" / "app.js").write_bytes(b"export const version = 1;\n")
        job_dir = root / "jobs" / "job-a"
        job_dir.mkdir(parents=True)
        (job_dir / "notes.txt").write_text("job file", encoding="utf-8")
        settings = replace(
            Settings.load(), root=root, jobs_dir=root / "jobs", logs_dir=root / "logs", api_host="127.0.0.1",
            api_port=0, api_allow_remote=False, api_allowed_origins=(),
        )
        self.server = create_server(settings, start_queue_worker=False)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self._tmp.cleanup()

    def _get(self, path: str, **headers: str):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request("GET", path, headers={"Host": f"127.0.0.1:{self.server.server_port}", **headers})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read(), response.version
        finally:
            connection.close()

    def _raw_get(self, path: str, **headers: str) -> tuple[bytes, bytes]:
        """The exact bytes on the wire, split into the header block and whatever follows it until the server closes."""
        lines = [f"GET {path} HTTP/1.1", f"Host: 127.0.0.1:{self.server.server_port}"]
        lines += [f"{name}: {value}" for name, value in headers.items()]
        with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=5) as sock:
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
            received = b""
            while chunk := sock.recv(65536):
                received += chunk
        head, _, rest = received.partition(b"\r\n\r\n")
        return head, rest

    def test_static_files_revalidate_and_unchanged_files_answer_304(self) -> None:
        for path in ("/", "/static/js/app.js"):
            with self.subTest(path=path):
                status, headers, body, version = self._get(path)
                self.assertEqual((status, version), (200, 11))
                self.assertTrue(body)
                self.assertEqual(headers["Cache-Control"], "no-cache")
                self.assertEqual(headers["Connection"], "close")
                self.assertRegex(headers["ETag"], r'^"[0-9a-f]{16}"$')

                status, revalidated, body, version = self._get(path, **{"If-None-Match": headers["ETag"]})
                self.assertEqual((status, version), (304, 11))
                self.assertEqual(body, b"")
                self.assertEqual(revalidated["ETag"], headers["ETag"])
                self.assertEqual(revalidated["Cache-Control"], "no-cache")
                self.assertEqual(revalidated["Connection"], "close")

    def test_changed_static_file_is_sent_again_even_with_the_same_size_and_mtime(self) -> None:
        script = self.web_root / "js" / "app.js"
        _, headers, old_body, _ = self._get("/static/js/app.js")
        stat = script.stat()
        script.write_bytes(b"export const version = 2;\n")
        os.utime(script, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.assertEqual(script.stat().st_size, stat.st_size)

        status, changed, body, _ = self._get("/static/js/app.js", **{"If-None-Match": headers["ETag"]})

        self.assertEqual(status, 200)
        self.assertEqual(body, b"export const version = 2;\n")
        self.assertNotEqual(body, old_body)
        self.assertNotEqual(changed["ETag"], headers["ETag"])

    def test_if_none_match_accepts_lists_weak_tags_and_wildcard(self) -> None:
        etag = self._get("/static/js/app.js")[1]["ETag"]
        for value, expected in ((f'"other", W/{etag}', 304), ("*", 304), ('"other"', 200), ("", 200)):
            with self.subTest(if_none_match=value):
                self.assertEqual(self._get("/static/js/app.js", **{"If-None-Match": value})[0], expected)

    def test_unchanged_static_file_answers_304_with_nothing_after_the_headers(self) -> None:
        etag = self._get("/static/js/app.js")[1]["ETag"]

        head, rest = self._raw_get("/static/js/app.js", **{"If-None-Match": etag})

        self.assertTrue(head.startswith(b"HTTP/1.1 304 "), head)
        self.assertIn(f"ETag: {etag}".encode(), head.split(b"\r\n"))
        self.assertEqual(rest, b"")

    def test_etag_length_and_body_come_from_one_read_of_the_file(self) -> None:
        script = self.web_root / "js" / "app.js"
        version_a = script.read_bytes()
        version_b = b"export const version = 2; // a longer replacement\n"
        read_bytes = Path.read_bytes
        replaced = []

        def read_then_replace(path: Path) -> bytes:
            data = read_bytes(path)
            if path.name == "app.js" and not replaced:
                script.write_bytes(version_b)  # replaced right after the server has read the file
                replaced.append(path)
            return data

        with patch.object(Path, "read_bytes", read_then_replace):
            status, headers, body, _ = self._get("/static/js/app.js")

        self.assertTrue(replaced)
        self.assertEqual(status, 200)
        self.assertEqual(body, version_a)
        self.assertEqual(headers["Content-Length"], str(len(version_a)))
        self.assertEqual(headers["ETag"], _etag_of(version_a))

        status, headers, body, _ = self._get("/static/js/app.js", **{"If-None-Match": _etag_of(version_a)})

        self.assertEqual((status, body, headers["ETag"]), (200, version_b, _etag_of(version_b)))

    def test_range_with_a_stale_if_range_etag_sends_the_whole_current_file(self) -> None:
        script = self.web_root / "js" / "app.js"
        old_etag = self._get("/static/js/app.js")[1]["ETag"]
        current = b"export const version = 2; // replaced\n"
        script.write_bytes(current)

        status, headers, body, _ = self._get("/static/js/app.js", Range="bytes=0-5", **{"If-Range": old_etag})

        self.assertEqual(status, 200)
        self.assertEqual(body, current)
        self.assertEqual(headers["Content-Length"], str(len(current)))
        self.assertEqual(headers["ETag"], _etag_of(current))
        self.assertNotIn("Content-Range", headers)

    def test_range_with_the_current_if_range_etag_sends_exactly_the_requested_bytes(self) -> None:
        script = self.web_root / "js" / "app.js"
        current = b"export const version = 2; // replaced\n"
        script.write_bytes(current)
        etag = self._get("/static/js/app.js")[1]["ETag"]
        size = len(current)
        cases = (("bytes=2-9", 2, 9), ("bytes=5-", 5, size - 1), ("bytes=-4", size - 4, size - 1), ("bytes=3-999", 3, size - 1))
        for if_range in (etag, None):
            for range_header, start, end in cases:
                with self.subTest(range=range_header, if_range=if_range):
                    extra = {"If-Range": if_range} if if_range else {}
                    status, headers, body, _ = self._get("/static/js/app.js", Range=range_header, **extra)

                    self.assertEqual(status, 206)
                    self.assertEqual(body, current[start:end + 1])
                    self.assertEqual(headers["Content-Range"], f"bytes {start}-{end}/{size}")
                    self.assertEqual(headers["Content-Length"], str(end - start + 1))
                    self.assertEqual(headers["ETag"], etag)

    def test_if_range_needs_a_strong_match_of_the_current_etag(self) -> None:
        script = self.web_root / "js" / "app.js"
        current = script.read_bytes()
        etag = self._get("/static/js/app.js")[1]["ETag"]
        # A weak tag or a date never matches: If-Range needs a strong comparison, and static files have no Last-Modified.
        for value in (f"W/{etag}", "Sun, 29 Nov 2026 00:00:00 GMT", '"other"', ""):
            with self.subTest(if_range=value):
                status, headers, body, _ = self._get("/static/js/app.js", Range="bytes=0-3", **{"If-Range": value})

                self.assertEqual((status, body), (200, current))
                self.assertNotIn("Content-Range", headers)

        # An unsatisfiable range is ignored when If-Range fails, and refused when it matches.
        stale = self._get("/static/js/app.js", Range="bytes=999-", **{"If-Range": '"other"'})
        self.assertEqual((stale[0], stale[2]), (200, current))
        status, headers, _, _ = self._get("/static/js/app.js", Range="bytes=999-", **{"If-Range": etag})
        self.assertEqual((status, headers["Content-Range"]), (416, f"bytes */{len(current)}"))

    def test_job_files_keep_their_uncached_http_1_0_response(self) -> None:
        status, headers, body, version = self._get("/jobs/job-a/files/notes.txt")

        self.assertEqual((status, version, body), (200, 10, b"job file"))
        self.assertNotIn("ETag", headers)
        self.assertNotIn("Cache-Control", headers)
        self.assertNotIn("Connection", headers)

    def test_job_file_ranges_keep_their_http_1_0_response(self) -> None:
        status, headers, body, version = self._get("/jobs/job-a/files/notes.txt", Range="bytes=1-3")

        self.assertEqual((status, version, body), (206, 10, b"ob "))
        self.assertEqual((headers["Content-Range"], headers["Content-Length"]), ("bytes 1-3/8", "3"))
        self.assertNotIn("ETag", headers)
        status, headers, _, _ = self._get("/jobs/job-a/files/notes.txt", Range="bytes=99-")
        self.assertEqual((status, headers["Content-Range"]), (416, "bytes */8"))

    def test_an_empty_job_file_is_sent_with_content_length_0_and_no_body(self) -> None:
        # The header must announce exactly the bytes that follow it: a client reading "Content-Length: 1" before
        # the server closes the connection gets an incomplete response instead of an empty file.
        (Path(self._tmp.name) / "jobs" / "job-a" / "empty.txt").write_bytes(b"")
        for query in ("", "?download=1"):
            with self.subTest(query=query):
                head, rest = self._raw_get(f"/jobs/job-a/files/empty.txt{query}")
                lines = head.split(b"\r\n")
                self.assertTrue(lines[0].startswith(b"HTTP/1.0 200 "), head)
                self.assertIn(b"Content-Length: 0", lines)
                self.assertEqual(rest, b"")

                status, headers, body, _ = self._get(f"/jobs/job-a/files/empty.txt{query}")
                self.assertEqual((status, headers["Content-Length"], body), (200, "0", b""))
        # An empty file has no byte to serve, so every range of it stays unsatisfiable, as before.
        status, headers, body, _ = self._get("/jobs/job-a/files/empty.txt", Range="bytes=0-")
        self.assertEqual((status, headers["Content-Range"], body), (416, "bytes */0", b""))


if __name__ == "__main__":
    unittest.main()
