"""Optional real Chrome settings workflow against an in-memory credential store."""
from __future__ import annotations

import argparse
import json
import os
import shutil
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
    from video_automation import api_settings, config
    from video_automation.api import create_server
    from video_automation.api_security import browser_launch_url
    from video_automation.credentials import CONFIG_SECRET_REFERENCES, MemoryCredentialStore

    args.scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="secret-clear-qa-", dir=args.scratch, ignore_cleanup_errors=True) as temporary:
        root = Path(temporary)
        shutil.copytree(repo / "web", root / "web")
        config.PROJECT_ROOT = root
        store=MemoryCredentialStore()
        ref=CONFIG_SECRET_REFERENCES["COVER_API_KEY"]
        old_key="synthetic-old-fixture"
        new_key="synthetic-new-fixture"
        store.set(ref,old_key)
        config.SystemCredentialStore=lambda:store
        api_settings.SystemCredentialStore=lambda:store
        (root / ".env").write_text(f"COVER_PROVIDER=openai\nCOVER_BASE_URL=https://api.openai.com/v1\nCOVER_API_KEY_REF={ref}\nCOVER_COUNT=1\n",encoding="utf-8")
        settings=replace(config.Settings.load(),api_host="127.0.0.1",api_port=0,api_allow_remote=False)
        server=create_server(settings,start_queue_worker=False)
        server.handle_error=lambda *_:None
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        base=f"http://127.0.0.1:{server.server_port}"
        try:
            with sync_playwright() as pw:
                browser=pw.chromium.launch(executable_path=args.browser)
                context=browser.new_context()
                context.route("**/*",lambda route:route.continue_() if urlsplit(route.request.url).netloc==urlsplit(base).netloc else route.abort())
                page=context.new_page()
                page.goto(browser_launch_url(base,server.session_token,"/#/settings/ai"))
                page.wait_for_selector("#settings-editor",timeout=20000)
                def field(selector):
                    element=page.locator(selector)
                    element.evaluate("""el=>{let p=el;while(p){if(p.tagName==="DETAILS")p.open=true;if(p.classList?.contains("settings-edit-field")||p.hasAttribute?.("data-settings-group"))p.hidden=false;p=p.parentElement;}}""")
                    return element
                def save(expected):
                    with page.expect_response(lambda r:r.url==base+"/settings" and r.request.method=="POST") as saved:
                        page.locator("#save-settings").click()
                    assert saved.value.status==expected
                    page.wait_for_timeout(150)
                    return saved.value.json()
                key=field('[data-env="COVER_API_KEY"]')
                assert key.input_value()==""
                field('[data-env="COVER_COUNT"]').fill("2")
                save(200)
                assert store.get(ref)==old_key
                field('[data-env="COVER_BASE_URL"]').fill("https://new.invalid/v1")
                save(400)
                assert store.get(ref)==old_key
                clear='button[data-clear-secret="COVER_API_KEY"]'
                field(clear).click()
                page.locator("#confirm-dialog [data-confirm-cancel]").click()
                assert store.get(ref)==old_key
                field(clear).click()
                with page.expect_response(lambda r:r.url==base+"/settings" and r.request.method=="POST") as cleared:
                    page.locator("#confirm-dialog [data-confirm-accept]").click()
                assert cleared.value.status==200 and cleared.value.json().get("changed")==["COVER_API_KEY"]
                assert cleared.value.request.post_data_json=={"env":{"COVER_API_KEY":""},"clear_secret":"COVER_API_KEY"}
                assert store.get(ref) is None
                page.wait_for_selector(clear,state="detached",timeout=8000)
                assert field('[data-env="COVER_BASE_URL"]').input_value()=="https://new.invalid/v1"
                save(200)
                assert server.RequestHandlerClass.api_context.settings.cover_base_url=="https://new.invalid/v1"
                assert store.get(ref) is None
                field('[data-env="COVER_API_KEY"]').fill(new_key)
                save(200)
                assert store.get(ref)==new_key
                assert field('[data-env="COVER_API_KEY"]').input_value()==""
                print(json.dumps({"status":"pass","blank_preserved":True,"cross_origin_blocked":True,
                                  "cancel_preserved":True,"explicit_single_clear":True,"draft_preserved":True,
                                  "new_endpoint_saved_without_key":True,"new_key_added":True}))
                browser.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(10)
    return 0


if __name__=="__main__":
    raise SystemExit(main())
