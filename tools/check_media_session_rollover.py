"""Optional real-browser QA using a short test-only lease and synthetic audio.

No system clock changes; the browser's JavaScript wall clock is offset in an
isolated context. Uses installed Chromium and FFmpeg, mock local data only.
"""
from __future__ import annotations

import argparse
import json
import os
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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", required=True)
    parser.add_argument("--ffmpeg", required=True)
    parser.add_argument("--scratch", required=True, type=Path)
    args = parser.parse_args()
    # Ignore all inherited app/provider configuration. Only keep OS runtime
    # variables needed to launch the installed browser/FFmpeg.
    allowed = ("PATH", "SystemRoot", "WINDIR", "TEMP", "TMP", "COMSPEC", "PATHEXT",
               "USERPROFILE", "LOCALAPPDATA", "APPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
               "COMMONPROGRAMFILES", "SYSTEMDRIVE", "HOMEDRIVE", "HOMEPATH",
               "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS", "LANG", "LC_ALL", "HOME")
    environment = {key: os.environ[key] for key in allowed if key in os.environ}
    os.environ.clear()
    os.environ.update(environment)
    os.environ["NO_PROXY"] = "127.0.0.1,localhost"
    repo = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(repo))
    from video_automation import api_security, config
    from video_automation.api import create_server
    from video_automation.jobs import Job

    args.scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="short-lease-qa-", dir=args.scratch, ignore_cleanup_errors=True) as temporary:
        root = Path(temporary)
        shutil.copytree(repo / "web", root / "web")
        config.PROJECT_ROOT = root
        settings = replace(config.Settings.load(), api_host="127.0.0.1", api_port=0, api_allow_remote=False)
        job = Job(source_path=root / "synthetic.wav", job_dir=settings.jobs_dir / "synthetic-audio", status="failed")
        job.save()
        subprocess.run([args.ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                        "sine=frequency=440:sample_rate=16000", "-t", "9", "-c:a", "pcm_s16le",
                        str(job.job_dir / "audio.wav")], check=True, timeout=25)
        job.source_path.write_bytes(b"synthetic fixture")
        # Override only this isolated Python process; production TTL remains 30 min.
        api_security.MEDIA_CAPABILITY_TTL_SECONDS = 5
        server = create_server(settings, start_queue_worker=False)
        server.handle_error = lambda *_: None
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=args.browser)
                context = browser.new_context()
                context.add_init_script("Date.now = (() => {const original = Date.now.bind(Date); return () => original()+600000;})();")
                context.route("**/*", lambda route: route.continue_() if urlsplit(route.request.url).netloc == urlsplit(base).netloc else route.abort())
                page = context.new_page()
                page.goto(api_security.browser_launch_url(base,server.session_token))
                page.wait_for_selector("#dashboard-jobs .job-card", timeout=20000)
                await_old = page.evaluate("""async () => {
                  const {API}=await import('/static/js/api.js');
                  const {bindCutAudition,syncCutAuditionAudio}=await import('/static/js/cut-audition.js');
                  await API.getJob('synthetic-audio');
                  const root=document.createElement('section'); root.id='qa-fixture';
                  root.innerHTML='<button id="qa-audition" data-cut-audition-side="right" data-cut-audition-time="2">试听</button><button id="qa-stop" data-cut-audition-stop>停止</button><span data-cut-audition-status></span><audio preload="none" data-cut-audition-audio></audio>';
                  document.body.prepend(root);
                  const audio=root.querySelector('audio');
                  audio.muted=true;
                  bindCutAudition(root);
                  syncCutAuditionAudio(audio,API.jobFileUrl('synthetic-audio','audio.wav'),{expectedDuration:9,checkDuration:true});
                  return audio.getAttribute('src');
                }""")
                assert "media_token=" in await_old
                page.wait_for_timeout(6500)
                expired_status = page.evaluate("async src => (await fetch(src,{cache:'no-store',headers:{Range:'bytes=0-0'}})).status", await_old)
                assert expired_status == 401, "test must actually expire the previous read capability"
                page.locator("#qa-audition").click()
                page.wait_for_function("""() => {const a=document.querySelector('#qa-fixture audio'); return a && !a.paused && a.currentTime>2.05;}""",timeout=12000)
                current = page.locator("#qa-fixture audio").evaluate("a => ({src:a.getAttribute('src'),time:a.currentTime,duration:a.duration})")
                assert current["src"] != await_old and current["duration"] >= 8.9 and current["time"] >= 2
                page.locator("#qa-stop").click()
                assert page.locator("#qa-fixture audio").evaluate("a=>a.paused")
                print(json.dumps({"status":"pass","actual_expired_range_status":expired_status,"synthetic_lease_seconds":5,
                                  "js_clock_fast_seconds":600,"audition_after_renewal_seconds":round(current["time"],2),
                                  "new_metadata":True,"stop_pauses":True}))
                browser.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(10)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
