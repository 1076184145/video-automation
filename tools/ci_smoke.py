"""Smoke checks for CI that need only the tracked sources (run by .github/workflows/test.yml).

1. Import every module of the video_automation package.
2. Run ``run_worker.py --help``.
3. Start the local API on a free loopback port, with job, log and recording folders in a temporary
   directory and no queue worker, then fetch /health, the dashboard shell and the frontend entry module.

Exits non-zero with a message on the first failure.
"""

from __future__ import annotations

import importlib
import json
import pkgutil
import subprocess
import sys
import tempfile
import threading
import urllib.request
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def import_every_module() -> int:
    import video_automation

    names = [info.name for info in pkgutil.walk_packages(video_automation.__path__, "video_automation.")]
    for name in names:
        importlib.import_module(name)
    return len(names)


def run_cli_help() -> None:
    result = subprocess.run(
        [sys.executable, str(ROOT / "run_worker.py"), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    if result.returncode != 0 or "--serve" not in result.stdout:
        raise SystemExit(f"run_worker.py --help failed with exit code {result.returncode}:\n{result.stderr[-2000:]}")


def fetch(url: str, token: str) -> bytes:
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    # Never forward a loopback session token to an inherited desktop/CI proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=60) as reply:
        if reply.status != 200:
            raise SystemExit(f"GET {url} returned HTTP {reply.status}")
        return reply.read()


def serve_and_fetch() -> None:
    from video_automation.api import create_server
    from video_automation.config import Settings

    with tempfile.TemporaryDirectory() as temp_dir:
        temp = Path(temp_dir)
        settings = replace(
            Settings.load(),
            jobs_dir=temp / "jobs",
            logs_dir=temp / "logs",
            input_recordings_dir=temp / "recordings",
            api_host="127.0.0.1",
            api_port=0,
        )
        server = create_server(settings, start_queue_worker=False)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_address[1]}"
            health = json.loads(fetch(base + "/health", server.session_token).decode("utf-8"))
            if not isinstance(health.get("checks"), list) or not isinstance(health.get("settings"), dict):
                raise SystemExit("/health returned an unexpected payload")
            if b'id="app"' not in fetch(base + "/", server.session_token):
                raise SystemExit("GET / did not return the dashboard shell")
            if not fetch(base + "/static/js/app.js", server.session_token).strip():
                raise SystemExit("GET /static/js/app.js returned an empty body")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(10)


def main() -> None:
    count = import_every_module()
    print(f"imported {count} modules")
    run_cli_help()
    print("run_worker.py --help: ok")
    serve_and_fetch()
    print("local API: /health, /, /static/js/app.js ok")


if __name__ == "__main__":
    main()
