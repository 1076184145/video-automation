"""Check in a real browser that the offline banner takes its own row and covers nothing.

Not part of CI: it needs Playwright for Python (not a dependency of this project) and a Chromium browser.

    python tools/check_offline_banner_layout.py [--browser chrome.exe] [--screenshots DIR] [--root OTHER_CHECKOUT]

It serves the app on a free loopback port with placeholder jobs in a temporary directory and no queue worker. The
page is told that the network is gone (navigator.onLine and the window events) while the local API keeps answering.
Each case compares rendered rectangles online, offline and online again. Exits non-zero when a check fails.
With ``--root`` the same checks run against another checkout, for a before/after comparison.
"""

from __future__ import annotations

import argparse
import socket
import sys
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from playwright.sync_api import Browser, Page, sync_playwright

VIEWPORTS = ((1084, 661), (1100, 700), (1440, 960))
NARROW = (480, 360)
FOCUS_RING = 4  # px around the search field: its accent ring when focused, and some air
JOB_COUNT = 14  # enough to scroll at every size

NETWORK_SWITCH = """(() => {
  let online = true;
  Object.defineProperty(Navigator.prototype, "onLine", { configurable: true, get: () => online });
  window.setOnline = (value) => { online = value; window.dispatchEvent(new Event(value ? "online" : "offline")); };
})()"""

# The page renders again after a reconnect or a language switch (router.js), so measure once its list is back, the
# entrance animations are over and two frames have passed: one for the new layout, one for what follows from it.
SETTLE = """async () => {
  const frame = () => new Promise((done) => requestAnimationFrame(done));
  const ready = () => document.querySelector("#app.page-enter-active")
    && [...document.querySelectorAll("#dashboard-jobs .job-card")].some((card) => card.checkVisibility());
  const running = () => document.getAnimations().some((item) => Number.isFinite(item.effect.getComputedTiming().endTime) && item.playState === "running");
  const deadline = performance.now() + 10000;
  do { await frame(); await frame(); } while ((!ready() || running()) && performance.now() < deadline);
  return Boolean(ready());
}"""

MEASURE = """() => {
  const rect = (element) => {
    if (!element) return null;
    const { left, top, right, bottom } = element.getBoundingClientRect();
    return { left, top, right, bottom };
  };
  const banner = document.getElementById("offline-banner");
  const page = document.scrollingElement;
  const main = document.getElementById("app").getBoundingClientRect();
  const controls = [...document.querySelectorAll("a, button, input, select")]
    .filter((element) => element.checkVisibility({ visibilityProperty: true }) && !element.closest(".sr-only"))
    .map((element) => ({ name: element.id || element.textContent.trim() || element.className, ...rect(element) }));
  return {
    banner: banner.hidden ? null : {
      ...rect(banner), text: banner.textContent,
      clipped: banner.scrollWidth > banner.clientWidth + 1 || banner.scrollHeight > banner.clientHeight + 1,
    },
    topbar: rect(document.querySelector(".topbar")),
    tabs: rect(document.querySelector("#section-tabs:not([hidden])")),
    search: rect(document.getElementById("search")),
    heading: rect(document.querySelector("#app .page-head")),
    dock: rect(document.getElementById("activity-bar")),
    controls,
    main: { left: main.left, top: main.top, right: main.right, below: page.scrollHeight - page.scrollTop - main.bottom },
    scroll: { top: page.scrollTop, width: page.scrollWidth },
    view: { width: page.clientWidth, height: page.clientHeight },
  };
}"""

Box = dict[str, Any]


def overlap(a: Box, b: Box, margin: float = 0) -> float:
    """The shared area of two rectangles, the second one grown by ``margin``, in square pixels."""
    width = min(a["right"], b["right"] + margin) - max(a["left"], b["left"] - margin)
    height = min(a["bottom"], b["bottom"] + margin) - max(a["top"], b["top"] - margin)
    return width * height if width > 0.01 and height > 0.01 else 0


def round_box(box: Box) -> str:
    return f"x {box['left']:.0f}-{box['right']:.0f}, y {box['top']:.0f}-{box['bottom']:.0f}"


class Report:
    def __init__(self) -> None:
        self.passed = 0
        self.failures: list[str] = []

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        if ok:
            self.passed += 1
            return
        self.failures.append(name)
        print(f"FAIL {name}" + (f": {detail}" if detail else ""), flush=True)


@contextmanager
def serve(root: Path) -> Iterator[tuple[str, str | None]]:
    sys.path.insert(0, str(root))
    from video_automation.api import create_server
    from video_automation.config import Settings
    from video_automation.jobs import Job

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    # A request of the page just closed may still be opening a file when the directory goes.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp_dir:
        temp = Path(temp_dir)
        settings = replace(
            Settings.load(),
            jobs_dir=temp / "jobs",
            logs_dir=temp / "logs",
            input_recordings_dir=temp / "recordings",
            api_host="127.0.0.1",
            api_port=port,  # the origin check compares with this, so 0 would not do
        )
        for number in range(JOB_COUNT):
            source = temp / f"Placeholder recording {number + 1}.mp4"
            source.write_bytes(b"synthetic placeholder, never decoded")
            status = "done" if number % 2 else "failed"  # Home folds finished videos away and lists failed ones
            job = Job(source_path=source, job_dir=settings.jobs_dir / f"placeholder-{number + 1:02d}", status=status)
            job.save()
            job.log_path.write_text("2026-01-01 00:00:00,000 [INFO] placeholder\n", encoding="utf-8")
        server = create_server(settings, start_queue_worker=False)
        server.handle_error = lambda *_: None  # a closed page drops its event stream, which is not worth a traceback
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{port}", getattr(server, "session_token", None)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(10)


def set_online(page: Page, online: bool) -> Box:
    page.evaluate("(value) => window.setOnline(value)", online)
    return settled(page)


def settled(page: Page) -> Box:
    if not page.evaluate(SETTLE):
        raise SystemExit("the page did not show its list of videos within 10 s")
    return page.evaluate(MEASURE)


def check_offline(report: Report, case: str, now: Box) -> None:
    """The banner is a readable row of its own, whatever else is on the page."""
    banner = now["banner"]
    report.check(f"{case}: the banner shows", banner is not None)
    if banner is None:
        return
    report.check(f"{case}: no overlap with the search field or its focus ring", overlap(banner, now["search"], FOCUS_RING) == 0,
                 f"{overlap(banner, now['search'], FOCUS_RING):.0f} px² shared; banner {round_box(banner)}; search {round_box(now['search'])}")
    covered = [item["name"][:30] for item in now["controls"] if overlap(banner, item)]
    report.check(f"{case}: no overlap with any control", not covered, ", ".join(covered))
    report.check(f"{case}: directly under the top bar", abs(banner["top"] - now["topbar"]["bottom"]) < 0.5, round_box(banner))
    report.check(f"{case}: inside the window and not clipped", banner["left"] >= 0 and banner["right"] <= now["view"]["width"] and not banner["clipped"], round_box(banner))
    report.check(f"{case}: no horizontal scrolling", now["scroll"]["width"] <= now["view"]["width"], f"{now['scroll']['width']} px")
    dock = now["dock"]
    report.check(f"{case}: the Queue / Log bar stays in place", abs(dock["bottom"] - now["view"]["height"]) < 0.5 and not overlap(banner, dock), round_box(dock))


def check_restored(report: Report, case: str, before: Box, now: Box) -> None:
    changed = [f"{key} {before[key]} -> {now[key]}" for key in ("banner", "topbar", "tabs", "heading", "search", "main", "dock", "scroll") if now[key] != before[key]]
    report.check(f"{case}: reconnecting restores the layout, without a gap", not changed, "; ".join(changed))


def check_typing(report: Report, case: str, page: Page, text: str) -> None:
    """The search keeps its text, focus and caret."""
    now = page.evaluate("() => { const item = document.activeElement; return [item.id, item.value, item.selectionStart]; }")
    report.check(f"{case}: the search keeps its text, focus and caret", now == ["search", text, len(text)], str(now))


def open_page(browser: Browser, base: str, token: str | None, report: Report, *, theme: str, language: str, size: tuple[int, int], route: str = "#/", dock: bool = False) -> Page:
    context = browser.new_context(viewport={"width": size[0], "height": size[1]}, locale="en-US", reduced_motion="reduce")
    context.add_init_script(NETWORK_SWITCH)
    context.add_init_script(f"""if (!sessionStorage.seeded) {{
      sessionStorage.seeded = "1";
      localStorage.setItem("videoAutomationTheme", "{theme}");
      localStorage.setItem("videoAutomationLanguage", "{language}");
      localStorage.setItem("videoAutomationActivityBar", '{{"expanded": {str(dock).lower()}, "tab": "log"}}');
    }}""")
    page = context.new_page()
    problems: list[str] = []
    page.on("console", lambda message: problems.append(message.text) if message.type == "error" else None)
    page.on("pageerror", lambda error: problems.append(str(error)))
    page.on("response", lambda response: problems.append(f"{response.status} {response.url.split('?', 1)[0].split('#', 1)[0]}") if response.status >= 400 else None)
    page.on("request", lambda request: problems.append(f"external: {request.url}") if not request.url.startswith((base, "data:", "blob:")) else None)
    page.on("close", lambda _: report.check(f"{theme} {language} {size[0]}x{size[1]} {route}: no page, HTTP or external-request errors", not problems, "; ".join(problems[:3])))
    link = f"{base}/{route}" if token is None else f"{base}/#" + urlencode({"auth": token, "next": "/" + route})
    page.goto(link)
    page.wait_for_selector("#dashboard-jobs .job-card", state="attached")
    page.evaluate("() => document.fonts.ready")
    return page


def check_home(browser: Browser, base: str, token: str | None, report: Report, shots: Path | None, theme: str, language: str, size: tuple[int, int], dock: bool) -> None:
    case = f"Home {size[0]}x{size[1]} {theme} {language}" + (" dock open" if dock else "")
    other = "zh" if language == "en" else "en"
    page = open_page(browser, base, token, report, theme=theme, language=language, size=size, dock=dock)

    def shoot(name: str) -> None:
        if shots and size == VIEWPORTS[0]:
            page.screenshot(path=str(shots / f"{size[0]}x{size[1]}-{theme}-{language}{'-dock' if dock else ''}-{name}.png"))

    page.fill("#search", "Placeholder")
    page.wait_for_timeout(300)  # the search filters after 200 ms
    online = settled(page)
    report.check(f"{case}: no banner while online", online["banner"] is None)
    shoot("1-online")

    offline = set_online(page, False)
    shoot("2-offline")
    check_offline(report, case, offline)
    check_typing(report, case, page, "Placeholder")

    check_restored(report, case, online, set_online(page, True))
    check_typing(report, f"{case}, online again", page, "Placeholder")
    shoot("3-online-again")
    for _ in range(4):
        set_online(page, False)
        again = set_online(page, True)
    check_restored(report, f"{case}, toggled five times", online, again)

    set_online(page, False)
    page.click(f".lang-button[data-lang='{other}']")
    switched = settled(page)
    changed = switched["banner"] is not None and offline["banner"] is not None and switched["banner"]["text"] != offline["banner"]["text"]
    report.check(f"{case}: the banner follows the language", changed)
    check_offline(report, f"{case}, switched to {other}", switched)
    for width in NARROW:
        page.set_viewport_size({"width": width, "height": size[1]})
        check_offline(report, f"{case}, switched to {other}, narrowed to {width}", settled(page))
    page.set_viewport_size({"width": size[0], "height": size[1]})
    check_offline(report, f"{case}, switched to {other}, widened again", settled(page))
    page.click(f".lang-button[data-lang='{language}']")
    settled(page)
    check_restored(report, f"{case}, after the switch and the resizes", online, set_online(page, True))
    page.context.close()


def check_scrolled(browser: Browser, base: str, token: str | None, report: Report, shots: Path | None, route: str) -> None:
    """Scrolled down, the banner sticks under the top bar, the section tabs under the banner, and the page stays put."""
    case = f"{route} scrolled"
    page = open_page(browser, base, token, report, theme="dark", language="en", size=VIEWPORTS[0], route=route)
    top = settled(page)
    page.evaluate("() => window.scrollTo(0, 200)")
    online = settled(page)
    report.check(f"{case}: the page scrolls", online["scroll"]["top"] == 200, str(online["scroll"]))
    offline = set_online(page, False)
    report.check(f"{case}: the content stays where it was", abs(offline["search"]["top"] - online["search"]["top"]) < 0.5,
                 f"search {round_box(online['search'])} -> {round_box(offline['search'])}")
    if shots:
        page.screenshot(path=str(shots / f"scrolled{route.replace('#', '').replace('/', '-')}-offline.png"))
    banner, tabs = offline["banner"], offline["tabs"]
    report.check(f"{case}: the banner is under the top bar", banner is not None and abs(banner["top"] - offline["topbar"]["bottom"]) < 0.5, str(banner))
    if tabs and banner:
        report.check(f"{case}: the section tabs are under the banner", abs(tabs["top"] - banner["bottom"]) < 0.5, f"banner {round_box(banner)}; tabs {round_box(tabs)}")
    set_online(page, True)
    page.evaluate("() => window.scrollTo(0, 0)")
    check_restored(report, case, top, settled(page))
    page.context.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--browser", help="path of a Chromium browser (default: the one Playwright installed)")
    parser.add_argument("--screenshots", type=Path, help="save screenshots of the smallest window to this directory")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1], help="checkout to serve (default: this one)")
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    report = Report()
    with serve(args.root.resolve()) as (base, token), sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.browser)
        for theme in ("light", "dark"):
            for language in ("en", "zh"):
                for size in VIEWPORTS:
                    check_home(browser, base, token, report, args.screenshots, theme, language, size, dock=False)
                check_home(browser, base, token, report, args.screenshots, theme, language, VIEWPORTS[0], dock=True)
        for route in ("#/", "#/library/videos"):
            check_scrolled(browser, base, token, report, args.screenshots, route)
        browser.close()
        print(f"offline banner layout: {report.passed} checks passed, {len(report.failures)} failed")
    return 1 if report.failures else 0


if __name__ == "__main__":
    sys.exit(main())
