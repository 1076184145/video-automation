"""GET /jobs/<job>/log: the activity dock's job.log tail answers 200 for every poll, so the browser logs no 416."""
from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import replace
from auth_test_support import AuthenticatedConnection
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlencode

import pytest

from video_automation.api import create_server
from video_automation.api_routes_base import LOG_TAIL_MAX_BYTES
from video_automation.jobs import close_job_logger, configure_job_logger


@pytest.fixture
def server(settings):
    server = create_server(replace(settings, api_host="127.0.0.1", api_port=0), start_queue_worker=False)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture
def get(server):
    def send(path, headers=None):
        connection = AuthenticatedConnection(server, timeout=5)
        try:
            connection.request("GET", path, headers=headers or {})
            response = connection.getresponse()
            return response.status, {name.lower(): value for name, value in response.getheaders()}, response.read()
        finally:
            connection.close()

    return send


@pytest.fixture
def log(make_job):
    job = make_job(status="running", name="job-log-tail")
    path = job.job_dir / "job.log"
    path.write_bytes(b"")
    return path


def tail(get, query=""):
    status, headers, body = get("/jobs/job-log-tail/log" + query)
    assert status == 200, (status, body)
    assert headers["cache-control"] == "no-store"
    assert headers["content-length"] == str(len(body))
    return int(headers["x-log-start"]), int(headers["x-log-size"]), headers["x-log-reset"] == "1", body


def test_empty_log(get, log):
    assert tail(get) == (0, 0, True, b"")
    assert tail(get, "?offset=0") == (0, 0, False, b"")


def test_unchanged_log_is_an_empty_delta(get, log):
    log.write_bytes(b"2026-12-17 10:00:00,000 [INFO] start\n")
    size = log.stat().st_size
    assert tail(get) == (0, size, True, log.read_bytes())
    for _ in range(3):
        assert tail(get, f"?offset={size}") == (size, size, False, b"")


def test_appended_bytes(get, log):
    log.write_bytes(b"first\n")
    with log.open("ab") as handle:
        handle.write("第二行\n".encode("utf-8"))
    assert tail(get, "?offset=6") == (6, 6 + len("第二行\n".encode("utf-8")), False, "第二行\n".encode("utf-8"))


def test_first_read_is_the_last_tail_bytes(get, log):
    log.write_bytes(b"".join(f"line {i:03d}\n".encode() for i in range(100)))
    size = log.stat().st_size
    start, reported, reset, body = tail(get, "?tail=20")
    assert (start, reported, reset) == (size - 20, size, True)
    assert body == log.read_bytes()[-20:]


def test_truncated_log_resets(get, log):
    log.write_bytes(b"x" * 500 + b"\n")
    log.write_bytes(b"after truncation\n")
    assert tail(get, "?offset=501") == (0, 17, True, b"after truncation\n")


def test_rotated_log_resets(get, log):
    log.write_bytes(b"old line\n" * 50)
    old_size = log.stat().st_size
    log.rename(log.with_name("job.log.1"))
    log.write_bytes(b"new log\n")
    assert tail(get, f"?offset={old_size}") == (0, 8, True, b"new log\n")
    assert tail(get, "?offset=8") == (8, 8, False, b"")


@pytest.fixture
def follow(get):
    """One client that polls like the dock: it echoes the offset and X-Log-Id of the last answer and starts over on a
    reset. ``poll`` returns that answer's (reset, body); ``shown`` is what the client displays by then."""

    class Follower:
        offset = log_id = None
        shown = b""

        def poll(self, **params):
            if self.offset is not None:
                params = {"offset": self.offset, "log_id": self.log_id, **params}
            status, headers, body = get("/jobs/job-log-tail/log?" + urlencode(params))
            assert status == 200, (status, body)
            reset = headers["x-log-reset"] == "1"
            self.shown = body if reset else self.shown + body
            self.offset = int(headers["x-log-start"]) + len(body)
            self.log_id = headers.get("x-log-id", "")
            return reset, body

    return Follower()


def rotate(log, content):
    """What RotatingFileHandler does: rename job.log to job.log.1 and start a new job.log."""
    log.replace(log.with_name("job.log.1"))
    log.write_bytes(content)


def append(log, content):
    with log.open("ab") as handle:
        handle.write(content)


@pytest.mark.parametrize("new", [b"", b"new\n", b"new log\n", b"new log\nnext\n", b"new log\n" * 1000],
                         ids=["empty", "shorter", "equal", "larger", "much-larger"])
def test_a_rotated_log_resets_whatever_its_size(follow, log, new):
    """The new file may have reached the old offset by the next poll, so its size alone does not show the rotation."""
    log.write_bytes(b"old log\n")
    assert follow.poll() == (True, b"old log\n")
    old_id = follow.log_id
    rotate(log, new)
    assert follow.poll() == (True, new)
    new_id = follow.log_id
    assert new_id != old_id
    assert follow.poll() == (False, b"")
    append(log, "下一行\n".encode("utf-8"))
    assert follow.poll() == (False, "下一行\n".encode("utf-8"))
    assert follow.poll() == (False, b"")
    assert follow.shown == log.read_bytes()
    assert follow.log_id == new_id


def test_the_tail_of_a_rotated_log_is_bounded(follow, log):
    log.write_bytes(b"old log\n")
    follow.poll()
    rotate(log, b"".join(f"line {i:05d}\n".encode() for i in range(10000)))
    assert log.stat().st_size < LOG_TAIL_MAX_BYTES  # so only the identity can ask for the reset
    assert follow.poll(tail=110) == (True, log.read_bytes()[-110:])
    assert follow.offset == log.stat().st_size


def test_every_rotation_resets_once(follow, log):
    log.write_bytes(b"file 0\n")
    follow.poll()
    for number in range(1, 4):
        rotate(log, b"file %d\n" % number)
        assert follow.poll() == (True, b"file %d\n" % number)
        assert follow.poll() == (False, b"")


def test_a_rotation_by_the_job_logger_resets(follow, make_job):
    """The handler that writes job.log (video_automation/jobs.py), rolled over by hand instead of after 2 MiB."""
    logger = configure_job_logger(make_job(status="running", name="job-log-tail"))
    try:
        logger.info("before the rotation")
        assert b"[INFO] before the rotation" in follow.poll()[1]
        next(item for item in logger.handlers if isinstance(item, RotatingFileHandler)).doRollover()
        logger.info("after the rotation, and longer than the old log")
        logger.info("second line")
        reset, body = follow.poll()
        assert reset and body.count(b"[INFO]") == 2 and b"before the rotation" not in body
        logger.info("third line")
        reset, body = follow.poll()
        assert not reset and body.count(b"[INFO]") == 1 and b"third line" in body
    finally:
        close_job_logger(logger)


def test_appends_keep_the_identity_and_send_only_new_bytes(follow, log):
    assert follow.poll() == (True, b"")
    log_id = follow.log_id
    assert log_id
    second = "第二行\n".encode("utf-8")
    for text in (b"first\n", b"half a li", b"ne\n", second[:4], second[4:], b"x" * 70000):
        append(log, text)
        assert follow.poll() == (False, text)
        assert follow.log_id == log_id
    assert follow.shown == log.read_bytes()


def test_truncation_in_place_still_resets(follow, log):
    """It stays the same file, so only its size can tell."""
    log.write_bytes(b"a long first log\n")
    follow.poll()
    log_id = follow.log_id
    log.write_bytes(b"short\n")
    assert follow.poll() == (True, b"short\n")
    assert follow.log_id == log_id


def test_the_identity_is_opaque_and_names_the_file_that_was_read(follow, log, monkeypatch):
    """A rotation right after the log was opened: by then the path names the new file, but the handle reads the old."""
    log.write_bytes(b"old log\n")
    follow.poll()
    old_id = follow.log_id
    assert re.fullmatch(r"[0-9a-f]{16}", old_id)
    rotate(log, b"new log\n")
    open_file = Path.open
    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", lambda path, *args, **kwargs: open_file(path.with_name("job.log.1") if path == log else path, *args, **kwargs))
        assert follow.poll() == (False, b"")
        assert follow.log_id == old_id
    assert follow.poll() == (True, b"new log\n")


def test_clients_that_send_only_an_offset_are_served_as_before(get, log):
    log.write_bytes(b"first\n")
    append(log, b"second\n")
    assert tail(get, "?offset=6") == (6, 13, False, b"second\n")
    assert tail(get, "?offset=6&log_id=") == (6, 13, False, b"second\n")
    rotate(log, b"other\n" * 3)
    assert tail(get, "?offset=13") == (13, 18, False, b"ther\n")  # an offset alone cannot show the rotation


@pytest.mark.parametrize("log_id", ["0" * 16, "x", "%00", "..%2F..%2Fjob.log", "%E6%97%A5%E5%BF%97", "a" * 5000],
                         ids=["other", "short", "nul", "path", "chinese", "long"])
def test_an_unknown_identity_reads_as_a_replaced_log(get, log, log_id):
    log.write_bytes(b"line\n")
    assert tail(get, f"?offset=5&log_id={log_id}") == (0, 5, True, b"line\n")
    assert tail(get, f"?log_id={log_id}") == (0, 5, True, b"line\n")


def test_a_poll_sequence_never_leaves_200(get, log):
    statuses = []
    offset = None
    steps = [b"", b"", b"one\n", b"", b"two\n", None, b"", b"three\n"]  # None: truncate to a shorter log
    for step in steps:
        if step is None:
            log.write_bytes(b"r\n")
        elif step:
            with log.open("ab") as handle:
                handle.write(step)
        status, headers, body = get("/jobs/job-log-tail/log" + ("" if offset is None else f"?offset={offset}"))
        statuses.append(status)
        offset = int(headers["x-log-start"]) + len(body)
    assert statuses == [200] * len(steps)
    assert offset == log.stat().st_size


def test_a_large_gap_is_sent_as_a_tail(get, log):
    log.write_bytes(b"a" * (LOG_TAIL_MAX_BYTES + 10))
    start, size, reset, body = tail(get, "?offset=0&tail=100")
    assert (start, size, reset, len(body)) == (size - 100, LOG_TAIL_MAX_BYTES + 10, True, 100)


@pytest.mark.parametrize("query", [
    "?offset=-1", "?offset=-0", "?offset=abc", "?offset=", "?offset=1.5", "?offset=1e3", "?offset=0x10",
    "?offset=%2B5",  # "+5"
    "?offset=%C2%B2",  # "²": a digit to str.isdigit, not to int()
    "?offset=%EF%BC%95",  # fullwidth "５"
    "?offset=99999999999999999999999",  # past the end: read as a reset
    "?tail=x", "?tail=-5", "?tail=0",
])
def test_malformed_numbers_read_as_a_first_read(get, log, query):
    log.write_bytes(b"line\n")
    assert tail(get, query) == (0, 5, True, b"line\n")


@pytest.mark.parametrize("name", [
    "..", "%2E%2E", "..%2Fsecret", "%2E%2E%2Fsecret", "..%2F..%2Fsecret", "..%5Csecret", "%2Fetc", "C%3A%5CWindows",
    "job%00", ".",
])
def test_job_names_are_confined_like_the_other_job_routes(get, settings, log, name):
    """The log route resolves <job> with the same _safe_job_dir as /jobs/<job>/files/: a name that leaves the jobs
    dir is a 400, one that stays inside but has no job.log a 404, and neither route ever reads the decoys."""
    outside = settings.jobs_dir.parent
    (outside / "secret").mkdir(parents=True, exist_ok=True)
    (outside / "secret" / "job.log").write_bytes(b"DECOY outside the jobs dir\n")
    (outside / "job.log").write_bytes(b"DECOY next to the jobs dir\n")
    status, _, body = get(f"/jobs/{name}/log?offset=0")
    file_status, _, file_body = get(f"/jobs/{name}/files/job.log")
    assert status in (400, 404), (name, status, body)
    assert status == file_status, (name, status, file_status)
    assert b"DECOY" not in body + file_body


@pytest.mark.parametrize("tail_bytes", [LOG_TAIL_MAX_BYTES, 64 * 1024])
def test_a_tail_that_starts_mid_character_is_sent_byte_exact(get, log, tail_bytes):
    """The server never decodes: a tail of a Chinese log that starts inside a 3-byte character is still a 200 with the
    file's exact last bytes. The client drops the partial first line (test_activity_log_lines.mjs)."""
    data = "".join(f"2026-12-17 10:00:00,000 [INFO] 转写进度：第 {i} 段已完成\n" for i in range(25000)).encode("utf-8")
    assert len(data) > LOG_TAIL_MAX_BYTES  # so ?offset=0 is a gap over the cap
    for pad in range(64):  # trailing bytes shift where the tail starts; stop inside a character
        content = data + b"." * pad
        if 0x80 <= content[len(content) - tail_bytes] <= 0xBF:
            break
    log.write_bytes(content)
    size = len(content)
    start, reported, reset, body = tail(get, f"?offset=0&tail={tail_bytes}")  # a gap over 1 MiB: sent as a tail
    assert (start, reported, reset) == (size - tail_bytes, size, True)
    assert body == content[start:]
    assert 0x80 <= body[0] <= 0xBF, "the tail starts mid-character"


def test_tail_is_capped(get, log):
    log.write_bytes(b"b" * (LOG_TAIL_MAX_BYTES + 50))
    start, size, reset, body = tail(get, f"?tail={LOG_TAIL_MAX_BYTES * 4}")
    assert (start, reset, len(body)) == (50, True, LOG_TAIL_MAX_BYTES)


def test_missing_log_and_bad_job(get, make_job):
    make_job(status="queued", name="job-without-log")
    assert get("/jobs/job-without-log/log")[0] == 404
    assert get("/jobs/no-such-job/log")[0] == 404
    assert get("/jobs/..%2F..%2Fetc/log")[0] == 400


@pytest.fixture
def link_log(log):
    """Replace job.log with a link. Windows needs Developer Mode or an elevated account for that; without either the
    link tests cannot run there, and CI's VA_TESTS_FORBID_SKIPS turns the skip into a failure."""

    def link(target):
        log.unlink()
        try:
            os.symlink(target, log)
        except OSError as error:
            pytest.skip(f"this account cannot create symbolic links: {error}")

    return link


@pytest.mark.parametrize("route", ["/log", "/log?offset=0", "/files/job.log"])
def test_a_log_link_out_of_the_job_folder_is_rejected(get, link_log, tmp_path, route):
    outside = tmp_path / "outside" / "job.log"
    outside.parent.mkdir()
    outside.write_bytes(b"synthetic text outside the job folder\n")
    link_log(outside)
    status, headers, body = get("/jobs/job-log-tail" + route)
    assert (status, json.loads(body)) == (400, {"error": "invalid file"})
    assert "x-log-size" not in headers


def test_a_log_link_inside_the_job_folder_is_rejected_before_following(get, log, link_log):
    # Even an apparently internal alias is no longer accepted: its target may
    # be a junction/network path, and normal logs are always regular files.
    target = log.with_name("job.20261218.log")
    target.write_bytes(b"linked\n")
    link_log(target)
    assert get("/jobs/job-log-tail/log")[0] == 400
    assert target.read_bytes() == b"linked\n"
    target.unlink()
    assert get("/jobs/job-log-tail/log")[0] == 400


@pytest.mark.parametrize("error", [OSError, RuntimeError, ValueError])
@pytest.mark.parametrize("route", ["/log", "/files/job.log"])
def test_a_log_path_that_cannot_be_checked_is_rejected(get, log, monkeypatch, route, error):
    """The no-follow check fails: the client gets an answer without following a target."""
    lstat = Path.lstat

    def fail_for_the_log(path, *args, **kwargs):
        if path.name == "job.log":
            raise error("cannot check")
        return lstat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", fail_for_the_log)
    status, _, body = get("/jobs/job-log-tail" + route)
    assert (status, json.loads(body)) == (400, {"error": "invalid file"})


def test_a_log_that_disappears_before_the_read_is_missing(get, log, monkeypatch):
    open_file = Path.open

    def gone(path, *args, **kwargs):
        if path.name == "job.log":
            raise FileNotFoundError(path.name)
        return open_file(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", gone)
    assert get("/jobs/job-log-tail/log")[0] == 404


def test_the_tail_headers_are_exposed(get, log):
    _, headers, _ = get("/jobs/job-log-tail/log")
    exposed = {name.strip() for name in headers["access-control-expose-headers"].split(",")}
    assert {"X-Log-Start", "X-Log-Size", "X-Log-Reset", "X-Log-Id"} <= exposed


def test_the_file_endpoint_keeps_its_range_semantics(get, log):
    """Video seeking and downloads use /files/: its Range answers are unchanged, 416 included."""
    log.write_bytes(b"abcdef")
    status, headers, body = get("/jobs/job-log-tail/files/job.log", {"Range": "bytes=2-"})
    assert (status, headers["content-range"], body) == (206, "bytes 2-5/6", b"cdef")
    status, headers, _ = get("/jobs/job-log-tail/files/job.log", {"Range": "bytes=6-"})
    assert (status, headers["content-range"]) == (416, "bytes */6")
