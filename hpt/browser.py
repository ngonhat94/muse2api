"""Browser plumbing shared by both sources.

Only Shopee truly needs a browser (its JSON API is signed by page JS, so the
page has to make the call); Creative Center needs one just once to mint a
signature. Both go through here so there is one place that knows how to find a
browser on Windows / macOS / Linux.
"""

from __future__ import annotations

import os
import sys

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

CANDIDATE_PATHS = [
    "/usr/local/bin/chromium", "/usr/bin/chromium", "/usr/bin/chromium-browser",
    "/usr/bin/google-chrome", "/usr/bin/google-chrome-stable",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]


class BrowserError(RuntimeError):
    pass


def have_playwright() -> bool:
    try:
        import playwright  # noqa: F401
        return True
    except Exception:
        return False


def find_browser():
    env = os.environ.get("HPT_BROWSER") or os.environ.get("CHROME_PATH")
    if env and os.path.exists(env):
        return env
    for path in CANDIDATE_PATHS:
        if os.path.exists(path):
            return path
    return None


def playwright_or_die():
    if not have_playwright():
        raise BrowserError(
            "Cần Playwright để lấy dữ liệu qua trình duyệt.\n"
            "  pip install playwright\n"
            "  python -m playwright install chromium\n"
            "Hoặc dùng Chrome/Edge có sẵn: --browser chrome"
        )
    from playwright.sync_api import sync_playwright
    return sync_playwright


VIEWPORT = {"width": 1400, "height": 900}


def new_context(pw, headless=True, profile=None, browser="auto", locale="vi-VN"):
    """Open a browser context.

    profile:  path -> persistent context (keeps Shopee login between runs)
    browser:  auto | chromium | chrome | msedge
    """
    exe = find_browser()
    args = ["--no-sandbox", "--disable-blink-features=AutomationControlled",
            "--disable-dev-shm-usage"]
    common = {"locale": locale, "viewport": VIEWPORT, "user_agent": UA}

    if profile:
        os.makedirs(profile, exist_ok=True)
        kw = {"user_data_dir": profile, "headless": headless, "args": args, **common}
        if browser == "chrome":
            kw["channel"] = "chrome"
        elif browser == "msedge":
            kw["channel"] = "msedge"
        elif exe:
            kw["executable_path"] = exe
        try:
            return pw.chromium.launch_persistent_context(**kw)
        except Exception:
            kw.pop("executable_path", None)
            kw.pop("channel", None)
            return pw.chromium.launch_persistent_context(**kw)

    ctx_kw = dict(common)
    launch_kw = {"headless": headless, "args": args}
    if browser in ("chrome", "msedge"):
        launch_kw["channel"] = browser
    elif exe:
        launch_kw["executable_path"] = exe
    try:
        engine = pw.chromium.launch(**launch_kw)
    except Exception:
        launch_kw.pop("executable_path", None)
        launch_kw.pop("channel", None)
        engine = pw.chromium.launch(**launch_kw)
    try:
        return engine.new_context(**ctx_kw)
    except Exception:
        return engine.new_context(user_agent=UA, locale=locale)


def default_profile_dir():
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, ".browser-profile")


def note(msg):
    sys.stderr.write(msg + "\n")
    sys.stderr.flush()
