"""GET /jobs/<job>/files/<file> while a save or a render moves the file.

A saved transcript edit and a new render move the finished video away. If that happened between looking the video up and
opening it, the request ended without an answer and with a traceback in the server's output. It is now answered like any
missing file. Once an answer has begun it never goes on with another file.
"""

from __future__ import annotations

import json
import os
import re
import socket
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from video_automation import api_routes_base
from video_automation.api import create_server

VIDEO = bytes(range(256)) * 40  # 10,240 bytes
CHUNK = 4096
RANGES = pytest.mark.parametrize("range_header", [None, "bytes=0-", "bytes=5000-"], ids=["whole", "from the start", "seek"])


@pytest.fixture
def video(make_job, monkeypatch) -> Path:
    monkeypatch.setattr(api_routes_base, "CHUNK_SIZE", CHUNK)
    path = make_job(status="done").job_dir / "final.mp4"
    path.write_bytes(VIDEO)
    return path


@pytest.fixture
def get(settings, video, monkeypatch):
    """get(range) returns (status, headers, all bytes of the body that came). ``get.errors`` are the server's exceptions."""
    server = create_server(replace(settings, api_host="127.0.0.1", api_port=0), start_queue_worker=False)
    errors: list[str] = []
    monkeypatch.setattr(server, "handle_error", lambda *_args: errors.append(repr(sys.exc_info()[1])))
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()

    def get(range_header: str | None = None, name: str = "final.mp4", query: str = "") -> tuple[int, dict[str, str], bytes]:
        # Read as it comes, so that a second answer on the same connection or a short one is seen.
        lines = [f"GET /jobs/{video.parent.name}/files/{name}{query} HTTP/1.1", f"Host: 127.0.0.1:{server.server_port}", f"Authorization: Bearer {server.session_token}", "Connection: close"]
        with socket.create_connection(server.server_address, timeout=15) as client:
            client.sendall("\r\n".join([*lines, *([f"Range: {range_header}"] if range_header else []), "", ""]).encode())
            answer = b""
            while piece := client.recv(65536):
                answer += piece
        head, _, body = answer.partition(b"\r\n\r\n")
        status, *headers = head.decode("latin-1").split("\r\n")
        return int(status.split()[1]) if status else 0, {k.lower(): v for k, v in (line.split(": ", 1) for line in headers)}, body

    get.errors, get.address, get.token = errors, server.server_address, server.session_token
    yield get
    server.shutdown()
    server.server_close()
    thread.join()


def before_it_is_sent(monkeypatch, action) -> None:
    """Runs ``action(path)`` after the file was looked up and before it is opened."""
    send = api_routes_base.CoreHTTPRoutes._send_file

    def send_file(self, path: Path, *args: Any, **kwargs: Any) -> None:
        action(path)
        send(self, path, *args, **kwargs)

    monkeypatch.setattr(api_routes_base.CoreHTTPRoutes, "_send_file", send_file)


def after_the_first_piece(monkeypatch, video: Path, action) -> None:
    """Runs ``action()`` when the server opens the video for the second piece of an answer."""
    plain, opened = Path.open, []

    def open_file(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == video and args[:1] == ("rb",):
            opened.append(self)
            if len(opened) == 2:
                action()
        return plain(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_file)


@RANGES
def test_a_video_moved_before_the_answer_begins_is_a_missing_file_until_it_is_back(get, video, monkeypatch, range_header):
    aside = video.with_name("aside.mp4")
    with monkeypatch.context() as patch:
        before_it_is_sent(patch, lambda path: os.replace(path, aside))
        status, headers, body = get(range_header)
    assert (status, json.loads(body)) == (404, {"error": "file not found"}), "one answer, and nothing after it"
    assert int(headers["content-length"]) == len(body) and "content-range" not in headers
    assert get(range_header)[0] == 404, "the same answer as when it was missing all along"
    os.replace(aside, video)
    status, _, body = get(range_header)
    assert (status, body) == ((206, VIDEO[int(range_header[6:-1]):]) if range_header else (200, VIDEO))
    assert get.errors == []


def test_a_video_moved_while_it_is_looked_up_is_not_a_bad_path(get, video, monkeypatch):
    plain, aside, looked = Path.lstat, video.parent.parent / "aside.mp4", []

    def lstat(self: Path, *args: Any, **kwargs: Any):
        if self == video:
            looked.append(self)
            if len(looked) == 1:
                os.replace(video, aside)
        return plain(self, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", lstat)
    status, _, body = get()
    assert (status, json.loads(body)) == (404, {"error": "file not found"})
    looked.clear()
    # The new boundary refuses linklike entries without resolving even a target
    # inside the job. Simulate a Windows reparse point without touching a link.
    import stat
    from types import SimpleNamespace
    monkeypatch.setattr(Path, "lstat", lambda self, *args, **kwargs: (looked.append(self), SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT))[1] if self == video else plain(self, *args, **kwargs))
    status, _, body = get()
    assert (status, json.loads(body), len(looked)) == (400, {"error": "invalid file"}, 1)


@RANGES
def test_a_video_replaced_before_the_answer_begins_is_sent_whole(get, video, monkeypatch, range_header):
    new = VIDEO[::-1] + b"longer"
    before_it_is_sent(monkeypatch, lambda path: path.write_bytes(new))
    status, headers, body = get(range_header)
    start = int(range_header[6:-1]) if range_header else 0
    assert body == new[start:] and int(headers["content-length"]) == len(body)
    assert headers.get("content-range") == (f"bytes {start}-{len(new) - 1}/{len(new)}" if range_header else None)


def test_a_video_that_cannot_be_read_is_not_a_missing_one(get, video, monkeypatch):
    plain = Path.open

    def refused(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == video:
            raise PermissionError(13, "Permission denied", str(self))
        return plain(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", refused)
        status, _, body = get()
    assert (status, json.loads(body)) == (503, {"error": "the file cannot be read at the moment"}), "and says no path"
    assert get()[0] == 200 and get.errors == []
    assert get(name="..%2Fjob.json")[0] == 400, "a path that leads out of the job"


def same_time(path: Path, stat: os.stat_result) -> None:
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert (path.stat().st_size, path.stat().st_mtime_ns) == (stat.st_size, stat.st_mtime_ns)


@pytest.mark.parametrize("how", ["moved", "replaced", "replaced by one of the same size and time", "deleted and made anew",
                                 "written anew", "written anew and longer"])
@RANGES
def test_an_answer_that_has_begun_ends_early_and_never_goes_on_with_another_file(get, video, monkeypatch, range_header, how):
    start, aside = int(range_header[6:-1]) if range_header else 0, video.with_name("aside.mp4")
    new = b"n" * {"replaced by one of the same size and time": len(VIDEO), "written anew and longer": 20_000}.get(how, 9000)
    first = video.stat()

    def move() -> None:
        if how == "deleted and made anew":
            video.unlink()  # Linux may give its number to the next file
        elif not how.startswith("written anew"):  # in place: always the same number
            os.replace(video, aside)
        if how != "moved":
            video.write_bytes(new)
        if how.endswith("time"):
            same_time(video, first)
            assert video.stat().st_ino != first.st_ino

    with monkeypatch.context() as patch:
        after_the_first_piece(patch, video, move)
        status, headers, body = get(range_header)
    assert status == (206 if range_header else 200)
    assert body == VIDEO[start:start + CHUNK], "what was read of the first file, and no second answer"
    assert int(headers["content-length"]) == len(VIDEO) - start, "so a player sees that it is not complete"
    status, _, body = get(range_header)
    assert status == 404 if how == "moved" else (status, body) == (206 if range_header else 200, new[start:])
    assert get.errors == []


@RANGES
def test_a_log_that_grows_is_still_the_same_file(get, video, monkeypatch, range_header):
    """The job log is only ever added to: what it had when the answer began is sent, however much is added meanwhile."""
    log = video.with_name("job.log")
    log.write_bytes(VIDEO)
    first = log.stat()

    def add() -> None:
        with log.open("ab") as handle:
            handle.write(b"one more line\n" * 1000)
        os.utime(log, ns=(first.st_atime_ns, first.st_mtime_ns + 5_000_000_000))

    with monkeypatch.context() as patch:
        after_the_first_piece(patch, log, add)
        status, headers, body = get(range_header, name="job.log")
    start = int(range_header[6:-1]) if range_header else 0
    assert (status, body) == (206 if range_header else 200, VIDEO[start:]) and int(headers["content-length"]) == len(body)
    for change in (
        lambda: (os.replace(log, video.with_name("last.log")), log.write_bytes(b"n" * 90_000)),  # a log of another run
        lambda: log.write_bytes(b"m" * 60_000),  # emptied and begun anew: shorter than what was promised
    ):
        with monkeypatch.context() as patch:
            after_the_first_piece(patch, log, change)
            begins = log.read_bytes()[:CHUNK]
            assert get(name="job.log")[2] == begins
    assert get.errors == []


def test_nothing_holds_a_video_that_a_client_reads_slowly(get, video):
    """On Windows an open file cannot be moved. A player that is paused keeps its connection, but not the file."""
    video.write_bytes(bytes(40 * 1024 * 1024))  # more than the connection takes in at once
    with socket.create_connection(get.address, timeout=15) as player:
        player.sendall(f"GET /jobs/{video.parent.name}/files/final.mp4 HTTP/1.1\r\nHost: 127.0.0.1:{get.address[1]}\r\nAuthorization: Bearer {get.token}\r\n\r\n".encode())
        assert b" 200 " in player.recv(4096)
        time.sleep(0.3)
        os.replace(video, video.with_name("aside.mp4"))
        assert get()[0] == 404


def test_ranges_downloads_and_an_empty_file(get, video):
    size = len(VIDEO)
    status, headers, body = get()
    assert (status, headers["content-length"], headers["accept-ranges"], body) == (200, str(size), "bytes", VIDEO)
    for asked, begin, end in (("bytes=0-0", 0, 0), ("bytes=100-9000", 100, 9000), ("bytes=-5", size - 5, size - 1), (f"bytes=9000-{size + 9}", 9000, size - 1)):
        status, headers, body = get(asked)
        assert (status, headers["content-range"], body) == (206, f"bytes {begin}-{end}/{size}", VIDEO[begin:end + 1]), asked
    status, headers, body = get(f"bytes={size}-")
    assert (status, headers["content-range"], body) == (416, f"bytes */{size}", b"")
    assert re.search(r'^attachment; filename="final\.mp4"$', get(query="?download=1")[1]["content-disposition"])
    video.write_bytes(b"")
    status, headers, body = get()
    assert (status, headers["content-length"], body) == (200, "0", b"")
    assert get("bytes=0-")[0] == 416 and get.errors == []
