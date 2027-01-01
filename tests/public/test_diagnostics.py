"""Synthetic reports and loopback requests only: every name, key and address below is made up."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
from dataclasses import replace
from auth_test_support import AuthenticatedConnection
from pathlib import Path

import pytest

from video_automation import build_info, diagnostics
from video_automation.api import create_server

ROOT = Path(__file__).resolve().parents[2]
JOB = "20261213-100000-my_wedding_2024-0123456789abcdef0123456789abcdef"
KEY = diagnostics.PRIVATE_KEY


@pytest.fixture(autouse=True)
def identity(monkeypatch):
    """The same user and computer names on every runner."""
    for name in ("USERNAME", "USER", "LOGNAME", "COMPUTERNAME", "USERDOMAIN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("USERNAME", "Alice")
    monkeypatch.setattr(diagnostics.socket, "gethostname", lambda: "My-PC")
    monkeypatch.setattr(diagnostics.getpass, "getuser", lambda: "Alice")
    monkeypatch.setattr(diagnostics, "_profile_name", lambda: "alice-profile")


@pytest.fixture
def logs(settings, monkeypatch):
    settings.logs_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(diagnostics, "health_payload", lambda _: {
        "checks": [{"name": "ffmpeg_path", "version": "ffmpeg version 7.0", "exists": True}],
        "settings": {"openai_api_key": "leaked-health"},
    })
    monkeypatch.setattr(diagnostics, "build_info", lambda: {
        "version": "1.2.3", "channel": "source", "git_commit": "abcd1234",
    })
    return settings.logs_dir / "worker.log"


# --- Build identity -----------------------------------------------------------------------------

def test_build_channels(tmp_path, monkeypatch):
    monkeypatch.setattr(build_info.subprocess, "check_output", lambda *a, **kw: "abcdef12\n")
    monkeypatch.setattr(build_info, "__file__", str(tmp_path / "src" / "build_info.py"))
    (tmp_path / ".git").mkdir()
    assert build_info.build_info() == {"version": build_info.__version__, "channel": "source", "git_commit": "abcdef12"}
    for channel in ("standard", "full"):
        path = build_info.write_build_info(tmp_path, channel)
        written = json.loads(path.read_text())
        assert written["channel"] == channel and written["build_time"].endswith("Z")
    for retired in ("lite", "release", "source"):
        with pytest.raises(ValueError):
            build_info.write_build_info(tmp_path, retired)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(path.parent), raising=False)
    assert build_info.build_info()["channel"] == "full" and build_info.build_info()["git_commit"] == "abcdef12"
    path.write_text(json.dumps({"channel": "full\n## injected", "git_commit": 5}))
    assert build_info.build_info() == {"version": build_info.__version__, "channel": "unknown", "git_commit": "unknown"}
    path.unlink()
    assert build_info.build_info()["channel"] == "unknown"


@pytest.mark.parametrize("spec,channel", [("desktop_app_slim.spec", "standard"), ("desktop_app.spec", "full")])
def test_specs_stamp_their_channel(spec, channel):
    assert f'write_build_info(project_root, "{channel}")' in (ROOT / spec).read_text(encoding="utf-8")
    script = (ROOT / "tools" / "build_desktop.ps1").read_text(encoding="utf-8")
    # The Standard release is the slim spec; the full spec builds the VideoAutomation bundle.
    assert re.search(r'"desktop_app_slim\.spec" \} else \{ "desktop_app\.spec"', script)
    assert re.search(r'"VideoAutomationStandard" \} else \{ "VideoAutomation"', script)


# --- Mandatory redaction: always on, whatever the user picks ------------------------------------

MANDATORY = [
    ("Authorization: Basic c2VjcmV0OnBhc3N3b3Jk", ["c2VjcmV0"]),
    ("2026-12-13 10:00:00,123 [ERROR] Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.c2lnbmF0dXJl failed", ["eyJ"]),
    ("Cookie: SESSDATA=fakesess%2C1; bili_jct=fakejct", ["fakesess", "fakejct"]),
    ("SESSDATA=fakesess123; bili_jct=fakejct456; DedeUserID=1", ["fakesess", "fakejct"]),
    ('{"api_key": "sk-proj-FAKEfake1234567890", "model": "gpt-4o"}', ["FAKEfake"]),
    ("OpenRouter key sk-or-v1-FAKEfake1234567890abcdef in use", ["FAKEfake"]),
    ("x-goog-api-key: AIzaFAKEfake0123456789abcdefghijklmno", ["AIzaFAKE"]),
    ("url: https://example.googleapis.com/v1/m:gen?key=AIzaFAKEfake0123456789abcdefghijklmno&alt=json", ["AIzaFAKE"]),
    ("loaded AIzaFAKEfake0123456789abcdefghijklmno from env", ["AIzaFAKE"]),
    ("pushed with ghp_FAKEfake0123456789abcdefghij and github_pat_FAKE_fake0123456789abcdef", ["FAKE"]),
    ("hf_FAKEfake0123456789abcdefghij loaded; AWS AKIAFAKEFAKEFAKE1234 used", ["FAKEfake", "AKIAFAKE"]),
    ("access_token=fake-token-value&expires=3600", ["fake-token-value"]),
    ("password: correct horse battery staple, retry=1", ["horse", "staple"]),
    ("proxy https://someone:fakepass@proxy.example:8080 refused", ["someone", "fakepass"]),
    ("Signed in as person.name@example.com today", ["person.name"]),
    ("lan 192.168.2.4:88 cgnat 100.101.102.103 public 8.8.4.4 v6 2001:db8::1 link fe80::1%eth0",
     ["192.168", "100.101", "8.8.4.4", "2001:db8", "fe80"]),
    ("adapter 00:1A:2B:3C:4D:5E up", ["4D:5E"]),
    (r"copy C:\Users\Alice and C:\Users\Bob\x", ["Alice", "Bob"]),
    (r"Profile C:\Users\John Smith", ["John", "Smith"]),
    (r"Unable to open C\:/Users/Carol Ann/Videos/sub.ass", ["Carol", "Ann/"]),
    ("/home/Eve/test and /Users/Frank/x and /mnt/c/Users/Gina Lee/clip", ["Eve", "Frank", "Gina", "Lee"]),
    ("Alice on My-PC as alice-profile", ["Alice", "My-PC", "alice-profile"]),
    ("tool --api-key demo_secret_123 --token fake_token_456 --password 'secret value'",
     ["demo_secret_123", "fake_token_456", "secret value"]),
    ("--api_key k1fake --access-token k2fake --client-secret \"k3 fake\" --secret k4fake",
     ["k1fake", "k2fake", "k3", "k4fake"]),
    ("Command: ['tool.py', '--api-key', 'k5fake', '--password', \"k6 fake\", '--threads', '8']", ["k5fake", "k6"]),
    (r"C:\Users\O'Brien\dir\clip.mp4", ["Brien"]),
    (r"home is 'C:\Users\O'Brien', next", ["Brien"]),
    (r"subtitles='C\:/Users/O\'\''Brien/job/subtitles.ass'", ["Brien"]),
    ("/home/o'brien/clip.mp4 failed", ["brien"]),
]


@pytest.mark.parametrize("hide_names", [True, False])
@pytest.mark.parametrize("line,secrets", MANDATORY)
def test_mandatory_redaction_ignores_the_name_option(line, secrets, hide_names):
    text = diagnostics.redact(line, hide_names)
    assert not [secret for secret in secrets if secret in text], text


def test_mandatory_redaction_keeps_the_message():
    assert diagnostics.redact("lan 10.0.0.1 local 127.0.0.1:8765 and ::1", False) == "lan <IP> local 127.0.0.1:8765 and ::1"
    assert diagnostics.redact("/home/bob is missing a file", False) == "<USER_HOME> is missing a file"
    assert diagnostics.redact(r"copy C:\Users\Alice and C:\Users\Bob\x", False) == r"copy <USER_HOME> and <USER_HOME>\x"
    assert diagnostics.redact("Basic Settings loaded; Basic dXNlcjpwYXNzd29yZA==", False) == \
        "Basic Settings loaded; Basic [REDACTED]"
    assert diagnostics.redact("password: hunter2 secret words, retry=1", False) == "password: [REDACTED], retry=1"


CREDENTIAL_OPTIONS = ["--api-key", "--api_key", "--token", "--access-token", "--password", "--secret",
                      "--client-secret"]


@pytest.mark.parametrize("hide_names", [True, False])
@pytest.mark.parametrize("option", CREDENTIAL_OPTIONS)
def test_command_line_credentials(option, hide_names):
    def redact(line):
        return diagnostics.redact(line, hide_names)

    assert redact(f"{option} demo_secret_123 --threads 8") == f"{option} [REDACTED] --threads 8"
    assert redact(f"{option} 'secret value' --threads 8") == f"{option} [REDACTED] --threads 8"
    assert redact(f'{option} "secret value" --threads 8') == f"{option} [REDACTED] --threads 8"
    assert redact(f"{option}=demo_secret_123 --threads 8") == f"{option}=[REDACTED] --threads 8"
    assert redact(f"['tool', '{option}', 'demo_secret_123', '--threads', '8']") == \
        f"['tool', '{option}', [REDACTED], '--threads', '8']"
    # A missing value leaves the next option alone.
    assert redact(f"{option} --verbose") == f"{option} --verbose"


@pytest.mark.parametrize("hide_names", [True, False])
def test_command_line_keeps_the_other_arguments(hide_names):
    line = ("2026-12-13 10:00:00,123 [INFO] Running tool --api-key demo_secret_123 --token fake_token_456 "
            "--password 'secret value' --threads 8 --max-tokens 512 --token-count 4 --author 'Jane Doe' "
            "--no-auth --model base")
    assert diagnostics.redact(line, hide_names) == (
        "2026-12-13 10:00:00,123 [INFO] Running tool --api-key [REDACTED] --token [REDACTED] "
        "--password [REDACTED] --threads 8 --max-tokens 512 --token-count 4 --author 'Jane Doe' "
        "--no-auth --model base"
    )
    # A scheme value is still caught when the option carries it.
    assert diagnostics.redact("--auth-token Bearer abc123xyz --region us", hide_names) == \
        "--auth-token [REDACTED] [REDACTED] --region us"
    # FFmpeg's single-dash form.
    ffmpeg = diagnostics.redact("ffmpeg -decryption_key 0123456789abcdef -i in.mp4 -c:v libx264 -crf 23", hide_names)
    assert "0123456789abcdef" not in ffmpeg and "-decryption_key [REDACTED] -i " in ffmpeg
    assert ffmpeg.endswith(".mp4 -c:v libx264 -crf 23")


@pytest.mark.parametrize("hide_names", [True, False])
def test_home_folder_with_an_apostrophe(hide_names):
    def redact(line):
        return diagnostics.redact(line, hide_names)

    assert redact(r"home is C:\Users\O'Brien") == "home is <USER_HOME>"
    assert redact(r"home is 'C:\Users\O'Brien', next") == "home is '<USER_HOME>', next"
    assert redact(r"['C:\\Users\\O'Brien', 'D:\\Clips']")[:16] == "['<USER_HOME>', "
    assert redact(r"Profile C:\Users\O'Brien Smith\Videos: not found") == "Profile <USER_HOME>\\Videos: not found"
    path = r"Opened 'C:\Users\O'Brien\dir\clip.mp4' at 3/10"
    ffmpeg = r"[0:v]subtitles='C\:/Users/O\'\''Brien/dir/subtitles.ass'[outv]"
    posix = "/home/o'brien/clip.mp4 failed"
    if hide_names:
        assert redact(path) == r"Opened '<USER_HOME>\<dir_1>\<media_2>.mp4' at 3/10"
        assert redact(ffmpeg) == "[0:v]subtitles='<USER_HOME>/<dir_1>/subtitles.ass'[outv]"
        assert redact(posix) == "<USER_HOME>/<media_1>.mp4 failed"
    else:
        assert redact(path) == r"Opened '<USER_HOME>\dir\clip.mp4' at 3/10"
        assert redact(ffmpeg) == "[0:v]subtitles='<USER_HOME>/dir/subtitles.ass'[outv]"
        assert redact(posix) == "<USER_HOME>/clip.mp4 failed"


def test_computer_name_containing_the_user_name(monkeypatch):
    monkeypatch.setattr(diagnostics.socket, "gethostname", lambda: "Alice-Laptop")
    assert diagnostics.redact("on Alice-Laptop as Alice", False) == "on <HOST> as <USER>"


def test_redaction(settings, logs, monkeypatch):
    logs.write_text(
        "Alice My-PC /Users/Bob/project /home/Eve/test C:\\Users\\Carol\\test\n"
        "Authorization: Basic leaked\nBearer leaked\nsk-leaked\napi_key=leaked\n"
        "access_token: leaked\nhttps://foo:leaked@proxy.example:80\nCookie: leaked\n"
        "127.0.0.1 10.0.0.1 192.168.2.4:88 fd00::1\n", encoding="utf8",
    )
    result = diagnostics.report(replace(settings, openai_api_key="leaked-setting"), hide_names=False)
    text = result["markdown"]
    for name in ("Alice", "My-PC", "Bob", "Eve", "Carol", "leaked", "10.0.0.1", "192.168.", "fd00::1"):
        assert name not in text
    for name in ("<HOST>", "<USER>", "<USER_HOME>", "127.0.0.1", "FFmpeg: 7.0"):
        assert name in text
    assert result["byte_length"] == len(text.encode())


# --- Private keys ---------------------------------------------------------------------------------

KEY_BODY = [
    "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7FAKE",
    "FAKEfakeFAKEfake0123456789abcdefABCDEF0123456789abcd",
    "Zm9vYmFy==",
]


@pytest.mark.parametrize("hide_names", [True, False])
def test_private_key_blocks(hide_names):
    body = "\n".join(KEY_BODY)
    full = f"10:00 [INFO] loaded\n-----BEGIN PRIVATE KEY-----\n{body}\n-----END PRIVATE KEY-----\nnext ok"
    tail = "\n".join(KEY_BODY[1:]) + "\n-----END RSA PRIVATE KEY-----\nafter"
    unterminated = f"x\n-----BEGIN OPENSSH PRIVATE KEY-----\n{body}"
    inline = '{"private_key": "-----BEGIN PRIVATE KEY-----\\nMIIEfake\\n-----END PRIVATE KEY-----\\n", "n": 1}'
    loose = "\n".join(KEY_BODY[:2])
    for text in (full, tail, unterminated, inline, loose):
        redacted = diagnostics.redact(text, hide_names)
        assert not [part for part in ("MIIE", "FAKEfake", "Zm9v") if part in redacted], redacted
    assert diagnostics.redact(full, hide_names).splitlines() == ["10:00 [INFO] loaded", KEY, "next ok"]
    assert diagnostics.redact(tail, hide_names).splitlines() == [KEY, "after"]
    assert diagnostics.redact(unterminated, hide_names).splitlines() == ["x", KEY]


def test_log_tail_starting_inside_a_key(settings, logs):
    line = "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0U1v2W3x4Y5z6" * 2
    logs.write_text("start\n-----BEGIN PRIVATE KEY-----\n" + (line + "\n") * 300
                    + "-----END PRIVATE KEY-----\n2026-12-13 10:00:00,123 [ERROR] render failed 3/10\n")
    text, truncated = diagnostics.recent_logs(settings, "", True)
    assert truncated and "A1b2" not in text and "BEGIN" not in text
    assert text.splitlines() == ["--- worker.log ---", KEY, "2026-12-13 10:00:00,123 [ERROR] render failed 3/10"]


def test_byte_cut_drops_the_partial_first_record(settings, logs):
    secret = "password=" + "S3cr3t-Tail_" * 20
    filler = ("x" * 203 + "\n") * 100
    size = len(secret) + 1 + len(filler)
    budget = diagnostics.MAX_BYTES - diagnostics.LABEL_BYTES
    assert len(secret) + 1 > size - budget > 0, "the cut must land inside the secret line"
    logs.write_text(secret + "\n" + filler)
    text, truncated = diagnostics.recent_logs(settings, "", True)
    assert truncated and "S3cr3t" not in text and text.splitlines()[0] == "--- worker.log ---"
    assert len(text.splitlines()) == 101


# --- Name layer -----------------------------------------------------------------------------------

def test_job_and_media_names_are_hidden(settings, logs, make_job):
    job = make_job("completed", JOB)
    job.source_path = Path("D:/Clips/My Wedding 2024.mp4")
    job.save()
    logs.write_text("\n".join([
        f"2026-12-13 10:00:00,123 [ERROR] Queue item 12 ({JOB}) failed",
        "Skipping job 20251101-080000-Secret_Project-abcdefabcdefabcdefabcdefabcdefab",
        "Loaded My Wedding 2024.mp4 from the library",
        "Thumbnail for My Wedding 2024 is ready",
        "Imported holiday_video.MTS and family.3gp",
        "Opening 'beach day.mov' now",
        "Project A/private.mp4 other.mov",
        "project_name=Secret Launch; title: My Trip, n=1",
        r"D:\Clips\Hidden Trip\raw take.mp4 now 3/10",
        r"\\NAS-HOME\share\Vault\clip.mp4",
        "GET https://cdn.example.com/u/12/holiday.mp4 -> 404",
    ]), encoding="utf8")
    hidden, _ = diagnostics.recent_logs(settings, "", True)
    leaks = ("my_wedding", "Wedding", "Secret", "holiday", "family", "beach", "Project A", "private", "other",
             "Launch", "Trip", "raw take", "NAS-HOME", "Vault", "clip")
    assert not [name for name in leaks if name in hidden], hidden
    for kept in ("Queue item 12 (<job_", ") failed", "3/10", "-> 404", ".MTS", ".3gp", "now", "n=1"):
        assert kept in hidden
    # A known media name keeps its extension, and shares one alias with its stem.
    loaded = re.search(r"Loaded (<media_\d+>)\.mp4 from the library", hidden)
    assert loaded and f"Thumbnail for {loaded[1]} is ready" in hidden, hidden
    shown, _ = diagnostics.recent_logs(settings, "", False)
    assert JOB in shown and "My Wedding 2024.mp4" in shown


READABLE = [
    "2026-12-13 10:00:00,123 [INFO] Transcribing chunk 3/10 with faster-whisper",
    "Stream #0:0: Video: h264, yuv420p, 1920x1080, 30 fps, 15360 tbn 30000/1001",
    "POST https://api.openai.com/v1/chat/completions -> 500 Internal Server Error",
    "2026-12-13 10:00:00,123 [INFO] task-queue started; disk-cache ok",
    "llm call max_tokens=4096 prompt_tokens=12",
    "elapsed 12:34:56 at 127.0.0.1:8765",
    "Basic Settings loaded",
    r"wrote D:\video-automation\processing\jobs\final.mp4 and transcript.json",
    r"C:\Program Files (x86)\ffmpeg\bin\ffmpeg.exe",
    "whisper --model base --threads 8 --max-tokens 512 --token-count 4 --author 'Jane Doe' --verbose",
    "tool --token --verbose; --no-password set",
]


@pytest.mark.parametrize("line", READABLE)
def test_useful_log_text_survives(line):
    assert diagnostics.redact(line) == line


def test_error_after_a_hidden_path_survives():
    line = r"2026-12-13 10:00:00,123 [ERROR] Waveform failed for D:\Clips\Trip\audio.wav: [Errno 2] No such file"
    assert diagnostics.redact(line) == \
        r"2026-12-13 10:00:00,123 [ERROR] Waveform failed for D:\<dir_1>\<dir_2>\audio.wav: [Errno 2] No such file"


def test_names():
    raw = "C:\\Users\\Alice\\私人 素材\\my.clip.mp4\n/home/Bob/show/movie.mov\nhidden.mkv"
    hidden = diagnostics.redact(raw)
    assert diagnostics.redact(raw) == hidden
    assert all(s not in hidden for s in ("私人", "my.clip", "movie", "show", "hidden"))
    assert all(s in hidden for s in ("<USER_HOME>", ".mp4", ".mov", ".mkv"))
    assert diagnostics.redact(raw, False) == "<USER_HOME>\\私人 素材\\my.clip.mp4\n<USER_HOME>/show/movie.mov\nhidden.mkv"


def test_multiple_names():
    raw = "Project A/private.mp4 other.mov\nC:/John's wedding/film.mp4 to D:/Private/x.wav\nproject=Vacation"
    hidden = diagnostics.redact(raw)
    assert all(name not in hidden for name in ("Project A", "private", "other", "wedding", "film", "Private", "Vacation"))
    assert all(name in hidden for name in (".mov", "C:/", "D:/", ".wav"))
    assert hidden.count(".mp4") == 2


# --- Log selection and limits ---------------------------------------------------------------------

@pytest.mark.parametrize("count,width", [(300, 2), (50, 900)])
def test_limits(settings, logs, count, width):
    logs.write_bytes((b"x" * width + b"\n") * count + b"last\n")
    text, truncated = diagnostics.recent_logs(settings, "", True)
    assert truncated and text.endswith("last")
    assert len(text.encode()) <= 20480 and len(text.splitlines()) <= 150
    logs.rename(logs.with_suffix(".old"))


def test_jobs(settings, logs, make_job):
    logs.write_text("worker")
    for status, name in (("failed", "job-a"), ("completed", "job-b")):
        job = make_job(status, name)
        (job.job_dir / "job.log").write_text(f"{status} run")
    failed = "--- worker.log ---\nworker\n--- job.log (most recently failed job) ---\nfailed run"
    assert diagnostics.recent_logs(settings, "", True) == (failed, False)
    selected = "--- worker.log ---\nworker\n--- job.log (selected job) ---\ncompleted run"
    assert diagnostics.recent_logs(settings, "job-b", True) == (selected, False)
    # The labels name the log, never the job: names show only when the user turns name hiding off.
    shown, _ = diagnostics.recent_logs(settings, "job-b", False)
    assert "job-b" not in shown and shown.splitlines()[2] == "--- job.log (selected job) ---"


def test_each_log_keeps_its_label_within_the_limits(settings, logs, make_job):
    logs.write_bytes((b"w" * 300 + b"\n") * 400)
    job = make_job("failed", "job-a")
    (job.job_dir / "job.log").write_bytes((b"j" * 300 + b"\n") * 400)
    text, truncated = diagnostics.recent_logs(settings, "", True)
    lines = text.splitlines()
    assert truncated and lines[0] == "--- worker.log ---"
    assert "--- job.log (most recently failed job) ---" in lines and lines[-1] == "j" * 300
    assert len(text.encode()) <= diagnostics.MAX_BYTES and len(lines) <= diagnostics.MAX_LINES


def test_log_sources_and_control_characters(settings, logs):
    logs.write_text("\x1b[31mERROR\x1b[0m failed\r 10%|#   |\r 20%|##  |\n")
    other = settings.logs_dir / "server.log"
    other.write_text("not an app log")
    os.utime(other, (logs.stat().st_atime + 60, logs.stat().st_mtime + 60))
    assert diagnostics.log_sources(settings, "") == [logs]
    assert diagnostics.recent_logs(settings, "", True) == (
        "--- worker.log ---\nERROR failed\n 10%|#   |\n 20%|##  |", False)


# --- Resilience -----------------------------------------------------------------------------------

def test_report_survives_broken_sections(settings, logs, monkeypatch):
    logs.write_text("2026-12-13 10:00:00,123 [ERROR] render failed")
    message = r"C:\Users\Alice\private sk-FAKEfake1234567890abcd"

    def broken(*_args, **_kwargs):
        raise RuntimeError(message)

    for name in ("health_payload", "build_info", "list_jobs", "known_names", "native_status"):
        monkeypatch.setattr(diagnostics, name, broken)
    text = diagnostics.report(settings)["markdown"]
    assert "render failed" in text and "FFmpeg: not probed" in text and "native_cuts: unknown" in text
    for label in ("Build info", "Health checks", "Native module status", "Job log", "Job list"):
        assert f"- {label} unavailable (RuntimeError)" in text
    assert "private" not in text and "FAKE" not in text and "Alice" not in text


def test_one_damaged_job_keeps_the_other_names_hidden(settings, logs, make_job):
    job = make_job("failed", JOB)
    job.source_path = Path("D:/Clips/My Wedding 2024.mp4")
    job.save()
    broken = settings.jobs_dir / "Broken Holiday Job"
    broken.mkdir()
    # A malformed version must not suppress the healthy job's log or either file name's redaction.
    job.log_path.write_text("failed render marker", encoding="utf8")
    (broken / "job.json").write_text('{"source_path": "D:/Clips/Broken Holiday.mp4", "state_version": "corrupt"}')
    logs.write_text("\n".join([
        "Loaded My Wedding 2024.mp4 from the library",
        "Loaded Broken Holiday.mp4 from the library",
        "Job Broken Holiday Job failed",
    ]), encoding="utf8")
    text = diagnostics.report(settings)["markdown"]
    assert "failed render marker" in text
    assert "Job log unavailable" not in text and "Job list unavailable" not in text
    assert not [name for name in ("Wedding", "Broken", "Holiday") if name in text], text
    assert text.count(".mp4 from the library") == 2
    (broken / "job.json").write_text("{not json")
    text = diagnostics.report(settings)["markdown"]
    assert "Wedding" not in text and "Broken Holiday Job" not in text


def test_failed_job_lookup_preserves_redacted_worker_log(settings, logs, monkeypatch):
    def broken_lookup(_settings):
        raise ValueError("private details")

    monkeypatch.setattr(diagnostics, "list_jobs", broken_lookup)
    logs.write_text("worker marker token=FAKE", encoding="utf8")
    text = diagnostics.report(settings)["markdown"]
    assert "- Job log unavailable (ValueError)" in text and "worker marker" in text
    assert "private details" not in text and "FAKE" not in text


def test_report_survives_broken_logs(settings, logs, monkeypatch):
    monkeypatch.setattr(diagnostics, "recent_logs", lambda *a: (_ for _ in ()).throw(OSError("C:\\secret")))
    text = diagnostics.report(settings)["markdown"]
    assert "- Recent logs unavailable (OSError)" in text and "secret" not in text and "## Settings" in text


# --- HTTP and the GitHub form ---------------------------------------------------------------------

@pytest.fixture
def request_local(settings):
    server = create_server(replace(settings, api_host="127.0.0.1", api_port=0), start_queue_worker=False)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()

    def send(query="", post=False, headers=None):
        connection = AuthenticatedConnection(server, timeout=5)
        try:
            connection.request("POST" if post else "GET", "/api/diagnostics" + query,
                               '{"path":"ignored"}' if post else None, headers or {})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    try:
        yield send
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_get(request_local, logs):
    logs.write_text("/home/Alice/movie.mp4")
    status, result = request_local(headers={"Accept-Language": "zh-CN"})
    assert status == 200 and result["log_dir_exists"] and "zh-CN" in result["markdown"]
    assert result["github_issue_field"] == "diagnostics" and result["github_issue_url"] == diagnostics.ISSUE_URL
    assert "movie" not in result["markdown"] and ".mp4" in result["markdown"]
    assert "movie.mp4" in request_local("?hide_names=0")[1]["markdown"]
    assert "Recent Logs" not in request_local("?include_logs=0")[1]["markdown"]
    for query in ("hide_names=true", "include_logs=", "job_id=..%2Fbad", "hide_names=0&hide_names=1", "path=x"):
        assert request_local("?" + query)[0] == 400
    assert request_local(headers={"Sec-Fetch-Site": "cross-site"})[0] == 403


def test_get_with_broken_health_and_report(request_local, logs, monkeypatch):
    def bad_json(_settings):
        raise json.JSONDecodeError("C:\\Users\\Alice\\health.json", "", 0)

    monkeypatch.setattr(diagnostics, "health_payload", bad_json)
    status, result = request_local()
    assert status == 200 and "Health checks unavailable (JSONDecodeError)" in result["markdown"]
    monkeypatch.setattr(diagnostics, "report", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("sk-FAKEfake12345678")))
    assert request_local() == (500, {"error": "diagnostic report unavailable"})


def test_issue_form_field_matches_the_prefill_id():
    template = (ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml").read_text(encoding="utf-8")
    assert re.search(rf"^\s+id: {diagnostics.ISSUE_FIELD}\s*$", template, re.M)
    assert diagnostics.ISSUE_URL.endswith("?template=bug_report.yml")


def test_open(request_local, settings, monkeypatch):
    calls = []
    monkeypatch.setattr(diagnostics.os, "startfile", calls.append, raising=False)
    monkeypatch.setattr(diagnostics.subprocess, "Popen", lambda args: calls.append(args[-1]))
    settings.logs_dir.mkdir(parents=True, exist_ok=True)
    assert request_local("/open-logs", True, {"Origin": "https://example.org"})[0] == 403
    assert request_local("/open-logs", True) == (200, {"ok": True})
    assert calls == [str(settings.logs_dir.resolve())]
    settings.logs_dir.rename(settings.logs_dir.with_name("moved"))
    assert request_local("/open-logs", True)[0] == 404
    assert len(calls) == 1


def test_frontend_report_card_under_node():
    """The GitHub flow lives in web/js/diagnostics.js; its node:test file runs here so CI runs it too."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed")
    result = subprocess.run([node, "--test", str(Path(__file__).with_name("test_diagnostics_ui.mjs"))],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
