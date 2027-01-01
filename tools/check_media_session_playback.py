"""Manual offline browser regression: a synthetic video survives actual job refresh.

Run with existing Playwright, Chromium and FFmpeg only; no real recordings/config.
All application data, web assets and browser state are temporary and isolated.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


def main() -> int:
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--browser", required=True)
    args.add_argument("--ffmpeg", required=True)
    args.add_argument("--scratch", required=True, type=Path)
    options = args.parse_args()
    source_root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(source_root))
    from video_automation import config
    from video_automation.api import create_server
    from video_automation.api_security import browser_launch_url
    from video_automation.jobs import Job

    options.scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="media-session-", dir=options.scratch, ignore_cleanup_errors=True) as temp:
        root = Path(temp)
        shutil.copytree(source_root / "web", root / "web")
        config.PROJECT_ROOT = root
        settings = replace(config.Settings.load(), api_host="127.0.0.1", api_port=0, api_allow_remote=False)
        job = Job(source_path=root / "sample.mp4", job_dir=settings.jobs_dir / "synthetic", status="done")
        job.save()
        subprocess.run([
            options.ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
            "testsrc2=size=320x180:rate=24", "-t", "14", "-an", "-c:v", "libx264",
            "-pix_fmt", "yuv420p", "-y", str(job.job_dir / "final.mp4"),
        ], check=True, timeout=30)
        job.source_path.write_bytes(b"synthetic")
        server = create_server(settings, start_queue_worker=False)
        server.handle_error = lambda *_: None
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        failures: list[str] = []
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=options.browser)
                context = browser.new_context()
                # Deny every request unrelated to the single synthetic local server.
                context.route("**/*", lambda route: route.continue_() if urlsplit(route.request.url).netloc == urlsplit(base).netloc else route.abort())
                page = context.new_page()
                page.on("pageerror", lambda _error: failures.append("pageerror"))
                page.goto(browser_launch_url(base, server.session_token, "/#/jobs/synthetic"))
                video = page.locator("#section-preview video")
                video.wait_for(state="attached", timeout=15000)
                page.wait_for_function("document.querySelector('#section-preview video')?.readyState >= 1")
                before = video.evaluate("""async v => {v.muted=true; v.currentTime=3; await v.play(); return {time:v.currentTime,src:v.getAttribute('src')};}""")
                assert before["time"] >= 2.9
                page.wait_for_timeout(1500)
                # Trigger the real job-detail visibility refresh, wait for the authenticated
                # request and show that it produced a different server-side file capability.
                with page.expect_response(lambda r: r.url == base + "/jobs/synthetic" and r.status == 200) as refreshed:
                    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                data = refreshed.value.json()
                file = next(x for x in data["files"] if x["name"] == "final.mp4")
                old_token = dict(__import__("urllib.parse",fromlist=["parse_qsl"]).parse_qsl(urlsplit(before["src"]).query))["media_token"]
                assert file["access_token"] != old_token, "fixture must prove rotation occurred"
                page.wait_for_timeout(800)
                after = video.evaluate("v => ({time:v.currentTime,src:v.getAttribute('src'),paused:v.paused})")
                assert after["src"] == before["src"] and after["time"] > before["time"] and not after["paused"], "refresh interrupted playback"
                # Save ordinary settings through browser; dynamic origin must still work.
                result = page.evaluate("""async () => {
                  const header = { Authorization:'Bearer '+sessionStorage.getItem('videoAutomationSessionToken'), 'Content-Type':'application/json' };
                  const saved = await fetch('/settings',{method:'POST',headers:header,body: JSON.stringify({env:{WHISPER_LANGUAGE:'zh'}})});
                  const health = await fetch('/health',{headers:header});
                  return [saved.status, health.status, location.hash];
                }""")
                assert result[:2] == [200,200] and result[2] == "#/jobs/synthetic"
                assert not failures, failures
                print(json.dumps({"status":"pass","rotated":True,"playback_before_seconds":round(before["time"],2),
                                  "playback_after_seconds":round(after["time"],2),"dynamic_settings":True,
                                  "fresh_browser_context":True}, ensure_ascii=False))
                browser.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(10)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
