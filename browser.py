"""browser.py — Playwright page/DOM helpers extracted from geneo_runner.py.

Contains the debug/UI helpers, the auth/modal/URL checks, the question-execution DOM
helpers, and the isolated per-account browser context factory. Every DOM function takes
the Playwright `page` (and sometimes other) object as an argument; this module never
owns a browser except through open_account_context().

Import graph (acyclic): browser -> config (+ stdlib, + playwright.sync_api for the
TimeoutError exception class the verbatim bodies need). This module does NOT import
ai_router or geneo_runner.

Mutable config state (DEBUG_PREFIX, DEBUG_SUBDIR, DEBUG_DIR, DOM_DIR, HOME_URL,
ASSESS_DASH_URL, GENEO_USER, GENEO_PASS, PROFILE_DIR) is always read via `config.<NAME>`
through the module reference so runtime mutations made elsewhere in config are observed.
Read-only config helpers (config.active_debug_dir, config.normalize_option_token, ...)
are likewise accessed via `config.`.
"""

import config

import json
import os
import re
import time
from datetime import datetime
from urllib.parse import urlparse

# PWTimeout is a runtime exception class used by the verbatim bodies of
# dismiss_login_modals() and ensure_logged_in() (except clauses).
from playwright.sync_api import TimeoutError as PWTimeout


# ---------------- LOCAL MIRRORS ----------------
# browser.py must not import geneo_runner, so the two tiny pure helpers that some
# extracted functions call are mirrored here. Both are behavior-identical copies of
# their geneo_runner counterparts; if config later exposes them, swapping the callers
# to config.<NAME> is a one-line change.


def now_ist():
    """Returns the current time in IST.

    Local mirror of geneo_runner.now_ist (open_assess_tab calls it verbatim). Uses
    config.IST when config defines it, otherwise falls back to Asia/Kolkata."""
    ist = getattr(config, "IST", None)
    if ist is None:
        from zoneinfo import ZoneInfo
        ist = ZoneInfo("Asia/Kolkata")
    return datetime.now(ist)


def normalize_true_false_answer(answer, answer_text: str = "") -> str:
    """Maps True/False answers (words, T/F, 1/2, A/B, yes/no) to 'true'/'false' ('' if unknown).

    Local mirror of geneo_runner.normalize_true_false_answer so select_true_false()
    stays self-contained. Pure function; no config state."""
    ans = str(answer or "").strip().lower()
    txt = str(answer_text or "").strip().lower()
    if re.search(r"\btrue\b", ans):
        return "true"
    if re.search(r"\bfalse\b", ans):
        return "false"
    # Bare option index/letter ("1"/"2"/"A"/"B") or "t"/"f": check the option text first for 1/2/A/B.
    txt_true = bool(re.search(r"\btrue\b", txt))
    txt_false = bool(re.search(r"\bfalse\b", txt))
    if ans in ("1", "a"):
        return "false" if (txt_false and not txt_true) else "true"
    if ans in ("2", "b"):
        return "true" if (txt_true and not txt_false) else "false"
    if ans in ("t", "y", "yes", "correct", "right"):
        return "true"
    if ans in ("f", "n", "no", "0", "incorrect", "wrong"):
        return "false"
    if txt_true and not txt_false:
        return "true"
    if txt_false and not txt_true:
        return "false"
    return ""


# ---------------- DEBUG & UI HELPERS ----------------
def save_debug(page, name: str) -> None:
    try:
        path = os.path.join(config.active_debug_dir(config.DEBUG_DIR), f"{config.DEBUG_PREFIX}{name}.png")
        page.screenshot(path=path, full_page=False)
    except Exception:
        pass


def dump_dom(page, stage: str) -> None:
    """DOM harvester: dumps clickable elements (tag, classes, roles, aria-labels, innerText — sanitized,
    max 30 KB) to dom_dumps/<stage>.json. Called on first question screen, end popup, and stuck screens."""
    try:
        data = page.evaluate("""() => {
            const items = [];
            const els = document.querySelectorAll('button, a, input, textarea, select, [role="button"], [role="checkbox"], [role="radio"], [role="dialog"], [class*="option"], [class*="card"], [class*="ans"], [class*="modal"], [class*="popup"]');
            for (const el of els) {
                const r = el.getBoundingClientRect();
                if (r.width === 0 || r.height === 0) continue;
                items.push({
                    tag: el.tagName.toLowerCase(),
                    type: el.getAttribute('type') || '',
                    role: el.getAttribute('role') || '',
                    aria_label: el.getAttribute('aria-label') || '',
                    disabled: Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true'),
                    cls: (el.className || '').toString().slice(0, 160),
                    text: (el.innerText || el.value || '').trim().slice(0, 160),
                    x: Math.round(r.x),
                    y: Math.round(r.y),
                    w: Math.round(r.width),
                    h: Math.round(r.height)
                });
                if (items.length >= 150) break;
            }
            return { url: location.href, title: document.title, vw: window.innerWidth, vh: window.innerHeight, elements: items };
        }""")
        out = os.path.join(config.active_debug_dir(config.DOM_DIR), f"{config.DEBUG_PREFIX}{stage}.json")
        blob = json.dumps(data, indent=2, ensure_ascii=False)
        # Sanitize control chars and cap at 30 KB
        blob = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", blob)
        if len(blob) > 30720:
            blob = blob[:30720] + "\n...TRUNCATED (30 KB cap)...\n}"
        with open(out, "w", encoding="utf-8") as f:
            f.write(blob)
    except Exception:
        pass


def is_element_enabled(el) -> bool:
    try:
        if el.is_disabled():
            return False
        aria_dis = el.get_attribute("aria-disabled")
        if aria_dis and aria_dis.lower() == "true":
            return False
        cls = (el.get_attribute("class") or "").lower()
        if "disabled" in cls or "pointer-events-none" in cls:
            return False
        return True
    except Exception:
        return True


def _any_visible(loc) -> bool:
    """True when the locator has at least one visible match (case-insensitive matching is the caller's job)."""
    try:
        cnt = loc.count()
    except Exception:
        return False
    for i in range(cnt):
        try:
            if loc.nth(i).is_visible():
                return True
        except Exception:
            continue
    return False


def click_first_visible(locators, use_last: bool = False, require_enabled: bool = True) -> bool:
    for loc in locators:
        try:
            cnt = loc.count()
            if cnt == 0:
                continue
            indices = range(cnt - 1, -1, -1) if use_last else range(cnt)
            for idx in indices:
                el = loc.nth(idx)
                if not el.is_visible():
                    continue
                if require_enabled and not is_element_enabled(el):
                    continue
                el.scroll_into_view_if_needed()
                el.click(timeout=4000)
                return True
        except Exception:
            continue
    return False


def is_loading_overlay_visible(page) -> bool:
    """Detects Geneo's full-screen gray 3-sparkle loading overlay even when Q. N remains in the DOM behind it."""
    try:
        return bool(page.evaluate("""() => {
            const cx = Math.floor(window.innerWidth * 0.45);
            const cy = Math.floor(window.innerHeight * 0.45);
            const topEl = document.elementFromPoint(cx, cy);
            if (!topEl) return false;
            let el = topEl;
            for (let i = 0; i < 6 && el; i++, el = el.parentElement) {
                const st = window.getComputedStyle(el);
                const r = el.getBoundingClientRect();
                const coversScreen = r.width >= window.innerWidth * 0.85 && r.height >= window.innerHeight * 0.85;
                const isFixed = st.position === 'fixed' || st.position === 'absolute';
                const z = parseInt(st.zIndex, 10) || 0;
                const cls = (el.className || '').toString().toLowerCase();
                if (coversScreen && isFixed && (z >= 10 || cls.includes('loader') || cls.includes('loading') || cls.includes('spinner') || cls.includes('overlay') || cls.includes('backdrop'))) {
                    const txt = (el.innerText || '').trim();
                    if (txt.length < 25) return true;
                }
            }
            return false;
        }"""))
    except Exception:
        return False


# ---------------- AUTH, FULLSCREEN & MODALS ----------------
def clear_proctoring_session_key(page) -> None:
    """Clears Geneo's client-side 'proctoring_session' marker before clicking START/RESUME TEST.

    Geneo's proctoring hook stores {sessionId, tabId, timestamp} in localStorage['proctoring_session']
    and raises the 'Multiple Sessions Detected' popup whenever it mounts while the stored tabId belongs
    to an earlier tab/session. Removing it right before the exam opens avoids stale-marker false alarms."""
    try:
        had_key = page.evaluate(
            "() => { try { const k = 'proctoring_session'; const had = !!localStorage.getItem(k); "
            "localStorage.removeItem(k); return had; } catch (e) { return false; } }"
        )
        if had_key:
            print("[PROCTOR] Cleared stale localStorage['proctoring_session'] before starting test.", flush=True)
    except Exception:
        pass


def ensure_fullscreen_modal_cleared(page) -> bool:
    """Clicks 'ENTER FULLSCREEN MODE' (trusted gesture) whenever Geneo's fullscreen modal appears."""
    fs_rx = re.compile(r"enter\s+fullscreen\s+mode|return\s+to\s+fullscreen|go\s+fullscreen", re.I)
    if click_first_visible([
        page.get_by_role("button", name=fs_rx),
        page.get_by_text(fs_rx),
    ], use_last=True, require_enabled=False):
        print("[INFO] Cleared 'Kindly Use Fullscreen Mode' modal.", flush=True)
        page.wait_for_timeout(1200)
        return True
    return False


def is_login_url(url: str) -> bool:
    u = (url or "").lower()
    return ("login" in u) or ("enter-uid" in u)


def is_subject_list_url(url: str) -> bool:
    u = (url or "").lower()
    return ("/start-exam" in u) or ("/fa-start-cover" in u)


def dismiss_login_modals(page) -> bool:
    """Clears Geneo's 'Optional analytics cookies' dialog or any Material-UI modal blocking login."""
    cleared = False
    for attempt in range(3):
        backdrop = page.locator(".MuiBackdrop-root, .MuiDialog-root, [role='dialog']").first
        try:
            if not backdrop.is_visible():
                break
        except Exception:
            break

        save_debug(page, "00_login_modal")
        dump_dom(page, "00_login_modal")
        dialog = page.locator(".MuiDialog-root, .MuiModal-root, [role='dialog']").last
        cookie_rx = re.compile(r"reject\s+analytics|accept\s+analytics|reject\s+all|accept\s+all|accept\s+cookies", re.I)
        dismissed = click_first_visible([
            page.get_by_role("button", name=cookie_rx),
            page.get_by_text(cookie_rx),
            dialog.get_by_role("button", name=re.compile(r"reject|accept|allow|close|ok|okay|got it|continue|skip|later|dismiss|no thanks|cancel", re.I)),
            dialog.locator("button[aria-label*='close' i], button[title*='close' i], .MuiIconButton-root"),
            dialog.get_by_text(re.compile(r"^(close|ok|okay|got it|continue|skip|later|accept|allow|dismiss|no thanks|cancel|×|x)$", re.I)),
        ], use_last=False, require_enabled=False)

        if dismissed:
            print(f"[LOGIN] Dismissed modal/cookie banner (attempt {attempt + 1}).", flush=True)
            try:
                page.locator(".MuiBackdrop-root, .MuiDialog-root, [role='dialog']").first.wait_for(state="hidden", timeout=4000)
            except PWTimeout:
                page.wait_for_timeout(600)
        else:
            try:
                page.keyboard.press("Escape")
                page.wait_for_timeout(400)
                if backdrop.is_visible():
                    page.mouse.click(10, 10)
            except Exception:
                pass
            page.wait_for_timeout(500)

        cleared = True
    return cleared


def reset_browser_session(page) -> None:
    """Clears cookies + site storage so the next account starts logged out and gets a fresh login."""
    ctx = page.context
    try:
        page.goto(config.HOME_URL, wait_until="domcontentloaded", timeout=25000)
    except Exception:
        pass
    try:
        cdp = ctx.new_cdp_session(page)
        try:
            cdp.send("Storage.clearDataForOrigin", {"origin": "https://learn.geneo.in", "storageTypes": "all"})
        finally:
            try:
                cdp.detach()
            except Exception:
                pass
    except Exception as e:
        print(f"[WARN] Storage clear via CDP failed: {str(e)[:120]}", flush=True)
    try:
        page.evaluate("() => { try { localStorage.clear(); sessionStorage.clear(); } catch (e) {} }")
    except Exception:
        pass
    try:
        ctx.clear_cookies()
    except Exception as e:
        print(f"[WARN] Cookie clear failed: {str(e)[:120]}", flush=True)


def ensure_logged_in(page, user: str | None = None, password: str | None = None) -> bool:
    login_user = (config.GENEO_USER if user is None else user).strip()
    login_pass = config.GENEO_PASS if password is None else password
    page.goto(config.HOME_URL, wait_until="domcontentloaded", timeout=35000)
    # Wait up to 10s for either login screen/cookie modal OR dashboard content to hydrate
    wait_end = time.time() + 10.0
    while time.time() < wait_end:
        try:
            body_chk = page.locator("body").inner_text()
            if (
                is_login_url(page.url)
                or page.locator("input[type='text'], input[type='email'], input[type='password']").first.is_visible()
                or page.locator(".MuiDialog-root, [role='dialog']").first.is_visible()
                or re.search(r"No Active Assessments|Ongoing Lessons|Active Assessments", body_chk, re.I)
            ):
                break
        except Exception:
            pass
        page.wait_for_timeout(400)

    page.wait_for_timeout(1200)
    print(f"[LOGIN] Initial URL: {page.url}", flush=True)
    dismiss_login_modals(page)

    has_user_prompt = False
    try:
        body_now = page.locator("body").inner_text()
        has_user_prompt = bool(re.search(r"enter username|phone\s*/\s*email|start your learning journey", body_now, re.I))
    except Exception:
        pass

    pwd_visible_now = False
    try:
        pwd_visible_now = page.locator("input[type='password']").first.is_visible()
    except Exception:
        pass

    # Step 1: Username screen (/enter-uid -> Username + green "Next")
    if (has_user_prompt or (is_login_url(page.url) and "login_password" not in page.url.lower())) and not pwd_visible_now:
        user_input = page.locator("input[type='text'], input[type='email'], input:not([type='hidden']):not([type='password']):not([type='checkbox'])").first
        if user_input.is_visible():
            dismiss_login_modals(page)
            try:
                user_input.click(timeout=6000)
            except Exception:
                dismiss_login_modals(page)
                user_input.click(force=True, timeout=6000)
            user_input.fill(login_user)
            page.wait_for_timeout(400)

            next_loc = page.get_by_role("button", name=re.compile(r"^(next|continue|proceed)$", re.I)).first
            try:
                if next_loc.is_visible() and not is_element_enabled(next_loc):
                    user_input.fill("")
                    user_input.press_sequentially(login_user, delay=25)
                    page.wait_for_timeout(400)
            except Exception:
                pass

            dismiss_login_modals(page)
            print("[LOGIN] Filled username, clicking Next...", flush=True)
            clicked_next = click_first_visible([
                page.get_by_role("button", name=re.compile(r"^(next|continue|proceed)$", re.I)),
                page.get_by_text(re.compile(r"^(next|continue|proceed)$", re.I)),
            ])
            if not clicked_next:
                page.keyboard.press("Enter")
            # Wait up to 10s for password input to render
            try:
                page.locator("input[type='password']").first.wait_for(state="visible", timeout=10000)
            except PWTimeout:
                page.wait_for_timeout(2000)

    # Step 2: Password screen (/login_password -> Password + Privacy Policy checkbox + green "Start")
    try:
        pwd_input = page.locator("input[type='password']").first
        if "login_password" in page.url.lower() or pwd_input.is_visible():
            print(f"[LOGIN] Password step URL: {page.url}", flush=True)
            dismiss_login_modals(page)
            try:
                pwd_input.click(timeout=6000)
            except Exception:
                dismiss_login_modals(page)
                pwd_input.click(force=True, timeout=6000)
            pwd_input.fill(login_pass)
            page.wait_for_timeout(300)

            cb = page.locator("input[type='checkbox']").first
            if cb.is_visible() and not cb.is_checked():
                cb.check(force=True)
                page.wait_for_timeout(200)

            start_loc = page.get_by_role("button", name=re.compile(r"^(start|login|sign in)$", re.I)).first
            try:
                if start_loc.is_visible() and not is_element_enabled(start_loc):
                    pwd_input.click(timeout=4000)
                    pwd_input.fill("")
                    pwd_input.press_sequentially(login_pass, delay=30)
                    page.wait_for_timeout(400)
            except Exception:
                pass

            dismiss_login_modals(page)
            print("[LOGIN] Clicking Start...", flush=True)
            clicked = click_first_visible([
                page.get_by_role("button", name=re.compile(r"^(start|login|sign in)$", re.I)),
                page.get_by_text(re.compile(r"^(start|login|sign in)$", re.I)),
            ])
            if not clicked:
                page.keyboard.press("Enter")

            # Wait past login loading overlay until dashboard renders (up to 20s)
            deadline = time.time() + 20.0
            while time.time() < deadline:
                if not is_login_url(page.url) and not is_loading_overlay_visible(page):
                    break
                page.wait_for_timeout(400)
            page.wait_for_timeout(1500)
    except Exception as e:
        print(f"[WARN] Password step exception: {e}", flush=True)

    dismiss_login_modals(page)
    save_debug(page, "01_after_login")

    try:
        still_pwd = page.locator("input[type='password']").first.is_visible()
        body_after = page.locator("body").inner_text()
        still_user = bool(re.search(r"enter username|phone\s*/\s*email", body_after, re.I))
    except Exception:
        still_pwd, still_user = False, False

    print(f"[LOGIN] Final URL: {page.url}", flush=True)
    if is_login_url(page.url) or still_pwd or still_user:
        dump_dom(page, "01_after_login")
        print(f"[ERROR] Login did not reach dashboard. Current URL: {page.url}", flush=True)
        return False
    return True


def wait_for_dashboard_ready(page, timeout_s: float = 15.0) -> str:
    """Waits past the dashboard yellow/gray skeleton loader so pending cards aren't missed."""
    deadline = time.time() + timeout_s
    last_text = ""
    while time.time() < deadline:
        if is_loading_overlay_visible(page):
            page.wait_for_timeout(400)
            continue
        try:
            last_text = page.locator("body").inner_text()
            if (
                "No Active Assessments" in last_text
                or re.search(r"\b(In Progress|Pending|Not Submitted|Resume|Ongoing Lessons)\b", last_text, re.I)
            ):
                # Give cards 1 extra second to finish hydrating after Ongoing Lessons appears
                page.wait_for_timeout(1000)
                return page.locator("body").inner_text()
        except Exception:
            pass
        page.wait_for_timeout(450)
    return last_text


def _safe_body_text(page) -> str:
    try:
        return page.locator("body").inner_text()
    except Exception:
        return ""


def open_assess_tab(page) -> bool:
    """Geneo /home opens on the Learn tab; active assessments are behind the Assess tab
    (/student-homework-dash, headed 'Your Assessments'). Clicks the Assess tab and waits for
    the assessments page; falls back to loading the route directly if the tab click fails."""
    try:
        if _looks_like_assess_page(page):
            return True

        def on_assess_page() -> bool:
            # Same rule as _looks_like_assess_page: identify the Assess page by its URL
            # (student-homework-dash / fa-start-cover / fa-active-assessment) and never accept
            # /home body text, so the tab click / direct load must actually leave /home before
            # we start searching for Pending / In Progress cards.
            return _looks_like_assess_page(page)

        ts = now_ist().strftime("%H:%M:%S")
        print(f"[{ts}] [ASSESS] Opening Assess tab (assessments are not on the Learn home tab)...", flush=True)
        clicked = False
        assess_rx = re.compile(r"^assess$", re.I)
        try:
            assess_btn = page.get_by_role("button", name=assess_rx).first
            if assess_btn.is_visible():
                try:
                    assess_btn.scroll_into_view_if_needed()
                    assess_btn.click(timeout=6000)
                    clicked = True
                except Exception:
                    try:
                        assess_btn.click(force=True, timeout=5000)
                        clicked = True
                    except Exception:
                        pass
        except Exception:
            pass
        if not clicked:
            clicked = click_first_visible([
                page.get_by_role("tab", name=assess_rx),
                page.get_by_role("button", name=assess_rx),
                page.get_by_text(assess_rx),
            ])
        if not clicked:
            try:
                clicked = bool(page.evaluate("""() => {
                    const els = [...document.querySelectorAll('button,[role="button"],[role="tab"],a')];
                    const target = els.find(el => ((el.innerText || '').trim().toLowerCase() === 'assess')
                        && el.getBoundingClientRect().width > 0 && el.getBoundingClientRect().height > 0);
                    if (!target) return false;
                    target.click();
                    return true;
                }"""))
            except Exception:
                clicked = False

        if clicked:
            deadline = time.time() + 12.0
            while time.time() < deadline:
                if on_assess_page():
                    break
                try:
                    page.wait_for_timeout(300)
                except Exception:
                    time.sleep(0.3)

        if not on_assess_page():
            print(
                f"[{now_ist().strftime('%H:%M:%S')}] [ASSESS] Assess tab click did not open assessments page "
                f"(url={getattr(page, 'url', '?')}) - loading {config.ASSESS_DASH_URL} directly...",
                flush=True,
            )
            try:
                page.goto(config.ASSESS_DASH_URL, wait_until="domcontentloaded", timeout=30000)
            except Exception as e:
                print(f"[WARN] Direct Assess navigation failed: {str(e)[:120]}", flush=True)
                return False
            deadline = time.time() + 12.0
            while time.time() < deadline:
                if on_assess_page():
                    break
                try:
                    page.wait_for_timeout(300)
                except Exception:
                    time.sleep(0.3)

        ok = on_assess_page()
        print(
            f"[{now_ist().strftime('%H:%M:%S')}] [ASSESS] Assessments page "
            f"{'opened' if ok else 'NOT detected'} (url={getattr(page, 'url', '?')})",
            flush=True,
        )
        return ok
    except Exception as e:
        print(f"[WARN] open_assess_tab failed: {str(e)[:140]}", flush=True)
        return False


def _looks_like_assess_page(page) -> bool:
    try:
        url = page.url or ""
    except Exception:
        url = ""
    if "student-homework-dash" in url or "fa-start-cover" in url or "fa-active-assessment" in url:
        return True
    # The Learn /home tab (and the login routes) can mention "Assessments" in nav labels or
    # links, so body text alone is not proof we are on the Assess page. Only fall back to it
    # once we have genuinely left /home, /enter-uid, and /login_password.
    try:
        path = urlparse(url).path
    except Exception:
        path = ""
    if path.strip("/").split("/")[0].lower() in ("home", "enter-uid", "login_password"):
        return False
    txt = _safe_body_text(page)
    return bool(re.search(r"Your\s+Assessments|Active\s+Assessments|No\s+Active\s+Assessments", txt, re.I))


CARD_STATUS_RE = re.compile(
    r"(?mi)^\s*(In\s+Progress|Pending|Not\s+Submitted|Exited|Starts\s+In|Resume|"
    r"Completed(?:\s+with\s+\d+%)?|Submitted|Evaluation\s+in\s+Progress|Evaluation\s+not\s+Started)\s*$"
)


def wait_for_assessments_loaded(page, timeout_s: float = 25.0) -> str:
    """Waits for the Assess dashboard (/student-homework-dash) to finish fetching assessments.

    The page briefly renders 'No Active Assessments' before its first fetch starts and then shows
    skeleton cards, so we wait past the skeleton and require the empty state to stay stable."""
    deadline = time.time() + timeout_s
    last_text = ""
    empty_since = None
    try:
        page.wait_for_timeout(900)
    except Exception:
        pass
    while time.time() < deadline:
        if is_loading_overlay_visible(page):
            empty_since = None
            try:
                page.wait_for_timeout(350)
            except Exception:
                time.sleep(0.35)
            continue
        text = _safe_body_text(page)
        last_text = text
        loading_skeleton = False
        try:
            loading_skeleton = page.locator(".MuiSkeleton-root").first.is_visible()
        except Exception:
            loading_skeleton = False
        if loading_skeleton:
            empty_since = None
            try:
                page.wait_for_timeout(350)
            except Exception:
                time.sleep(0.35)
            continue
        if CARD_STATUS_RE.search(text):
            # Cards are rendered; give the list a moment to settle before scanning
            try:
                page.wait_for_timeout(600)
            except Exception:
                pass
            return _safe_body_text(page)
        if re.search(r"Error\s+Occured|Error\s+Occurred", text, re.I):
            return text
        if re.search(r"No\s+Active\s+Assessments", text, re.I):
            if empty_since is None:
                empty_since = time.time()
            elif time.time() - empty_since >= 1.5:
                return text
        else:
            empty_since = None
        try:
            page.wait_for_timeout(350)
        except Exception:
            time.sleep(0.35)
    return last_text


# Geneo proctoring popups (vHe in Geneo's bundle). They are MUI dialogs with MuiDialog-*/MuiModal-*
# classes, so the old lowercase [class*='modal'] selector missed them. Detect by the visible popup
# title text and dismiss by exact button label; none of these buttons submits the test.
PROCTORING_POPUPS = (
    (
        re.compile(r"Multiple\s+Sessions\s+Detected", re.I),
        re.compile(r"^(ok|okay)$", re.I),
        "Multiple Sessions Detected",
    ),
    (
        re.compile(r"Avoid\s+Switching\s+Tabs", re.I),
        re.compile(r"^(ok,?\s*i\s+understand|i\s+understand)$", re.I),
        "Avoid Switching Tabs",
    ),
    (
        re.compile(r"Idle\s+for\s+Too\s+Long", re.I),
        re.compile(r"^(continue|ok|okay)$", re.I),
        "Idle for Too Long",
    ),
    (
        re.compile(r"The\s+allotted\s+time\s+for\s+the\s+assessment\s+has\s+ended", re.I),
        re.compile(r"^(ok|okay)$", re.I),
        "Assessment time ended",
    ),
)


def dismiss_blocking_modal(page) -> bool:
    """Clears Fullscreen warning or blocking popups WITHOUT ever pressing Escape (which breaks fullscreen)
    and without ever clicking End Test / Submit / Exit."""
    if ensure_fullscreen_modal_cleared(page):
        return True

    # Dismiss 'Proctoring Do's & Don'ts' popover only when its popup body is open (not permanent header link)
    try:
        if page.get_by_text(re.compile(r"do not switch tabs|don't switch tabs|proctoring guidelines", re.I)).first.is_visible():
            page.mouse.click(25, 220)
            page.wait_for_timeout(350)
            return True
    except Exception:
        pass

    # Geneo proctoring dialogs:
    #   'Multiple Sessions Detected' (OK) / 'Avoid Switching Tabs' (OK, I UNDERSTAND) /
    #   'Idle for Too Long' (CONTINUE) / 'The allotted time for the assessment has ended.' (Ok -> /home)
    try:
        body_text = page.locator("body").inner_text()
    except Exception:
        body_text = ""
    for title_rx, button_rx, label in PROCTORING_POPUPS:
        if not title_rx.search(body_text):
            continue
        if click_first_visible([
            page.get_by_role("button", name=button_rx),
            page.get_by_text(button_rx),
        ], use_last=True, require_enabled=False):
            print(f"[MODAL] Dismissed proctoring popup: {label}", flush=True)
            page.wait_for_timeout(400)
            return True

    # Never touch the end-of-test confirmation dialog here (try_submit_popup owns it).
    try:
        if is_end_popup_visible(page):
            return False
    except Exception:
        pass

    # Generic MUI/ARIA dialog fallback (MUI uses MuiDialog-* / MuiModal-root classes)
    dialogs = page.locator("[role='dialog'], [role='alertdialog'], .MuiDialog-root, .MuiModal-root")
    try:
        has_dialog = dialogs.count() > 0
    except Exception:
        has_dialog = False
    if has_dialog:
        safe_labels = re.compile(r"^(ok|okay|continue|got it|i understand|ok,?\s*i\s+understand|dismiss)$", re.I)
        if click_first_visible([
            dialogs.get_by_role("button", name=safe_labels),
            dialogs.get_by_text(safe_labels),
        ], use_last=True, require_enabled=False):
            page.wait_for_timeout(400)
            return True
    return False


def is_submitted_url(page) -> bool:
    """True once Geneo has navigated to its post-submission result page."""
    try:
        url = (page.url or "").lower()
    except Exception:
        url = ""
    return any(p in url for p in ("/submitted-assessment", "/completed-assessment", "/submitted-homework"))


def is_exam_finished_url(page) -> bool:
    """True when Geneo has left the question screen after submitting/finishing a subject or assessment."""
    try:
        url = (page.url or "").lower()
    except Exception:
        url = ""
    return "/start-exam" in url or is_submitted_url(page)


# ---------------- QUESTION-EXECUTION DOM ----------------


def get_question_signature(page) -> str:
    try:
        text = page.locator("body").inner_text()
    except Exception:
        return ""
    m = re.search(r"Q\.\s*\d+", text)
    prefix = m.group(0) if m else ""
    idx = text.find(prefix) if prefix else 0
    snippet = re.sub(r"\b\d{2}:\d{2}\b", "", text[idx:idx + 500])
    return f"{prefix}|{hash(snippet)}"


def detect_ui_question_type(page) -> str:
    """Reads Geneo's explicit question-type badge ('MCQ Single' / 'MCQ Multiple' / 'True/False' / text types),
    with a DOM fallback for the True/False option cards."""
    try:
        if _any_visible(page.get_by_text(re.compile(r"^MCQ\s+Multiple$", re.I))):
            return "mcq_multi"
        if _any_visible(page.get_by_text(re.compile(r"^MCQ\s+Single$", re.I))):
            return "mcq_single"
        if _any_visible(page.get_by_text(re.compile(r"^True\s*/\s*False$", re.I))):
            return "true_false"
        if _any_visible(page.get_by_text(re.compile(
            r"^(Fill\s+in\s+the\s+Blanks|Very\s+Short|Short|Long|Competency\s+Based)$", re.I
        ))):
            return "text"
    except Exception:
        pass
    try:
        if _any_visible(page.locator("[data-id='option_true']")) or _any_visible(page.locator("[data-id='option_false']")):
            return "true_false"
    except Exception:
        pass
    return ""


def wait_for_question_ready(page, timeout_ms: int = 16000) -> bool:
    """Waits past Geneo's gray 3-sparkle loading overlay until Q. N is actually unobscured and ready."""
    deadline = time.time() + (timeout_ms / 1000.0)
    while time.time() < deadline:
        dismiss_blocking_modal(page)
        if is_end_popup_visible(page):
            return True
        if is_exam_finished_url(page):
            return False
        if is_loading_overlay_visible(page):
            page.wait_for_timeout(350)
            continue
        try:
            body = page.locator("body").inner_text()
            if re.search(r"Q\.\s*\d+", body):
                page.wait_for_timeout(250)
                if not is_loading_overlay_visible(page):
                    return True
        except Exception:
            pass
        page.wait_for_timeout(350)
    return False


def get_left_pane_bounds(page) -> tuple[float, float]:
    """Returns (max_x_for_left_pane, min_y_below_question_header) dynamically for ANY viewport width."""
    vw = 1366
    try:
        vp = page.viewport_size
        if vp and vp.get("width"):
            vw = vp["width"]
    except Exception:
        pass
    max_x = vw * 0.62  # Right-hand Questions Summary sidebar always sits past ~64% width

    min_y = 140.0
    try:
        q_el = page.get_by_text(re.compile(r"^Q\.\s*\d+")).first
        if q_el.is_visible():
            q_box = q_el.bounding_box()
            if q_box:
                # Options always sit below the Q. N line
                min_y = max(120.0, q_box["y"] + q_box["height"] + 15.0)
    except Exception:
        pass
    return max_x, min_y


def extract_question_text_and_has_image(page) -> tuple[str, bool]:
    """Extracts visible question + option text from the left question pane and detects figures.

    has_image is True when the question pane shows any visible <img>, <canvas>, or <svg>
    larger than 60x60 px, OR any visible KaTeX/MathJax rendered formula larger than 4x4 px
    (rendered math is a formula image too, so the question routes straight to Vision).
    On extraction failure returns ("", True) so the caller uses Vision.
    """
    try:
        max_x, min_y = get_left_pane_bounds(page)
        # Start just above the "Q. N" line so the top navigation bar is excluded from the text.
        pane_top = max(0.0, float(min_y) - 90.0)
        try:
            q_el = page.get_by_text(re.compile(r"^Q\.\s*\d+")).first
            if q_el.is_visible():
                q_box = q_el.bounding_box()
                if q_box:
                    pane_top = max(0.0, float(q_box["y"]) - 35.0)
        except Exception:
            pass
        data = page.evaluate(
            """([maxX, paneTop]) => {
                const isVisible = (el) => {
                    if (!el) return false;
                    const s = window.getComputedStyle(el);
                    if (!s) return false;
                    if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity || '1') <= 0) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                };
                const rectInPane = (r) => {
                    const left = Math.max(r.left, 0);
                    const right = Math.min(r.right, window.innerWidth);
                    if (right <= left) return false;
                    if (r.bottom <= paneTop || r.top >= window.innerHeight) return false;
                    // Majority of the text/element must sit inside the left question pane.
                    return ((left + right) / 2) < maxX;
                };
                const parts = [];
                const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
                while (walker.nextNode()) {
                    const node = walker.currentNode;
                    const txt = (node.nodeValue || '').replace(/\\s+/g, ' ').trim();
                    if (!txt) continue;
                    const parent = node.parentElement;
                    if (!parent) continue;
                    if (parent.closest('script, style, noscript, template, [aria-hidden="true"]')) continue;
                    if (!isVisible(parent)) continue;
                    const range = document.createRange();
                    range.selectNodeContents(node);
                    const rects = Array.from(range.getClientRects()).filter(r => r.width > 0 && r.height > 0 && rectInPane(r));
                    if (!rects.length) continue;
                    const top = Math.min(...rects.map(r => r.top));
                    const left = Math.min(...rects.map(r => r.left));
                    parts.push({ top: top, left: left, text: txt });
                }
                parts.sort((a, b) => (a.top - b.top) || (a.left - b.left));
                const text = parts.map(p => p.text).join('\\n').replace(/\\n{3,}/g, '\\n\\n').trim().slice(0, 8000);
                let hasImage = false;
                for (const el of document.querySelectorAll('img, canvas, svg')) {
                    const r = el.getBoundingClientRect();
                    if (r.width > 60 && r.height > 60 && r.right > 0 && r.bottom > paneTop && r.top < window.innerHeight && r.left < maxX) {
                        if (isVisible(el)) { hasImage = true; break; }
                    }
                }
                // KaTeX/MathJax rendered math counts as a formula image too (same pane-geometry and
                // visibility checks as img/canvas/svg above): any visible rendered formula sets
                // hasImage so the question routes straight to Vision.
                for (const el of document.querySelectorAll('.katex, .MathJax, mjx-container, math, [class*="katex"], [class*="MathJax"]')) {
                    const r = el.getBoundingClientRect();
                    if (r.width > 4 && r.height > 4 && r.right > 0 && r.bottom > paneTop && r.top < window.innerHeight && r.left < maxX) {
                        if (isVisible(el)) { hasImage = true; break; }
                    }
                }
                return { text: text, hasImage: hasImage };
            }""",
            [max_x, pane_top],
        )
        if isinstance(data, dict):
            return str(data.get("text") or "").strip(), bool(data.get("hasImage"))
        return "", True
    except Exception as e:
        print(f"[ROUTER WARN] Question text extraction failed ({str(e)[:140]}); using Gemini Vision", flush=True)
        return "", True


def get_mcq_multi_checkboxes(page):
    """Returns the ordered list of visible option checkboxes inside the left question pane."""
    max_x, min_y = get_left_pane_bounds(page)
    cbs = page.locator("input[type='checkbox']")
    found = []
    try:
        for i in range(min(cbs.count(), 10)):
            cb = cbs.nth(i)
            if not cb.is_visible():
                continue
            box = cb.bounding_box()
            if box and box["x"] < max_x and box["y"] >= min_y:
                found.append((box["y"], cb))
    except Exception:
        pass
    found.sort(key=lambda pair: pair[0])
    return [cb for _, cb in found]


def _pick_aligned_badge_column(candidates_by_label: dict[str, list[dict]], order: tuple[str, ...]) -> dict[str, dict]:
    """Finds the vertical column of option badges (1..4 or A..D) sharing one X column with strictly increasing Y.
    Ignores digits inside math equations/question stems that don't form a vertical option column."""
    best: dict[str, dict] = {}
    best_score = (-1, -1.0)

    anchors = candidates_by_label.get(order[0], [])
    for a in anchors:
        col = {order[0]: a}
        last_y = a["y"]
        ax = a["x"]
        for lbl in order[1:]:
            matches = [
                c for c in candidates_by_label.get(lbl, [])
                if abs(c["x"] - ax) <= 32.0 and c["y"] > last_y + 20.0
            ]
            if not matches:
                break
            # Pick the closest aligned badge below last_y
            matches.sort(key=lambda c: (c["y"] - last_y, abs(c["x"] - ax)))
            picked = matches[0]
            col[lbl] = picked
            last_y = picked["y"]

        # Prefer more matched badges (4 > 3 > 2), then lower Y (below question stem), then leftmost X
        if len(col) >= 2:
            score = (len(col), round(a["y"], 1), -round(ax, 1))
            if score > best_score:
                best_score = score
                best = col

    return best


def find_option_badge_column(page) -> dict[str, dict]:
    """Queries the DOM for Geneo's aligned green circular option badges (1-4 or A-D), excluding math formulas."""
    max_x, min_y = get_left_pane_bounds(page)
    try:
        raw_nodes = page.evaluate(
            """([maxX, minY]) => {
                const valid = new Set(['1', '2', '3', '4', '5', 'A', 'B', 'C', 'D', 'E']);
                const out = [];
                const nodes = document.querySelectorAll('span, div, p, button, label');
                for (const el of nodes) {
                    if (el.children.length > 0) continue;
                    const txt = (el.textContent || '').trim().toUpperCase();
                    if (!valid.has(txt)) continue;
                    // Strictly exclude KaTeX / MathJax / SVG / math equation digits inside question stem!
                    if (el.closest('.katex, .MathJax, mjx-container, math, svg, sup, sub, [class*="katex"], [class*="MathJax"]')) continue;
                    const st = window.getComputedStyle(el);
                    if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0) continue;
                    const r = el.getBoundingClientRect();
                    if (r.width < 8 || r.height < 10 || r.width > 90 || r.height > 90) continue;
                    if (r.left < 0 || r.left >= maxX || r.top < minY) continue;
                    // Check if clickable option card ancestor exists
                    const card = el.closest("button, label, [role='button'], [role='radio'], [class*='option'], [class*='Option'], [class*='card'], [class*='Card'], [class*='ans'], [class*='MuiPaper']");
                    const cr = card ? card.getBoundingClientRect() : null;
                    out.push({
                        label: txt,
                        x: r.left,
                        y: r.top,
                        w: r.width,
                        h: r.height,
                        cx: r.left + r.width / 2,
                        cy: r.top + r.height / 2,
                        card_w: cr ? cr.width : 0,
                        card_h: cr ? cr.height : 0,
                        card_cx: cr && cr.width < maxX * 1.15 && cr.height < 260 ? (cr.left + Math.min(cr.width * 0.35, 140)) : (r.left + r.width + 65),
                        card_cy: cr && cr.height < 260 ? (cr.top + cr.height / 2) : (r.top + r.height / 2),
                    });
                }
                return out;
            }""",
            [max_x, min_y],
        )
    except Exception:
        return {}

    if not raw_nodes:
        return {}

    by_lbl: dict[str, list[dict]] = {}
    for node in raw_nodes:
        by_lbl.setdefault(node["label"], []).append(node)

    num_col = _pick_aligned_badge_column(by_lbl, ("1", "2", "3", "4", "5"))
    if len(num_col) >= 2:
        return num_col
    let_col = _pick_aligned_badge_column(by_lbl, ("A", "B", "C", "D", "E"))
    if len(let_col) >= 2:
        return let_col
    return {}


def locate_option_element(page, num_label: str, letter_label: str, opt_text: str = ""):
    """Finds the Geneo option card inside the left question pane (strictly below Q. N and excluding math stem digits)."""
    max_x, min_y = get_left_pane_bounds(page)
    strategies = []

    # 1. Exact option text inside left pane (only if non-LaTeX plain text of >= 5 chars)
    looks_latex = bool(re.search(r"\\|\^|_|\{|\}", opt_text or ""))
    if opt_text and len(opt_text) >= 5 and not looks_latex:
        strategies.append(page.get_by_text(opt_text, exact=True))
        strategies.append(page.get_by_text(opt_text, exact=False))

    # 2. Non-math option row/badge matching green circle number (1-4)
    math_excl = "not(ancestor::*[contains(@class,'katex') or contains(@class,'MathJax') or self::math or self::svg or self::sup or self::sub])"
    for badge in (num_label, letter_label):
        if not badge:
            continue
        strategies.append(
            page.locator(
                f"xpath=//*[normalize-space(text())='{badge}' and {math_excl}]"
                f"/ancestor::*[self::button or self::label or @role='button' or contains(@class,'option') or contains(@class,'card') or contains(@class,'ans')][1]"
            )
        )
        strategies.append(page.locator(f"xpath=//*[normalize-space(text())='{badge}' and {math_excl}]"))

    for loc in strategies:
        try:
            count = loc.count()
            for idx in range(min(count, 12)):
                el = loc.nth(idx)
                if not el.is_visible():
                    continue
                box = el.bounding_box()
                # Ignore top header, Q. N line, footer ("2 Mins"), and right sidebar
                if box and box["x"] < max_x and box["y"] >= min_y and 14 <= box["height"] < 260:
                    return el
        except Exception:
            continue
    return None


def highlight_element(el) -> None:
    try:
        el.evaluate("e => { e.style.outline = '3px solid red'; e.style.outlineOffset = '2px'; }")
    except Exception:
        pass


def select_option(
    page,
    raw_ans: str,
    opt_text: str = "",
    is_multi: bool = False,
    supervised: bool = False,
    retry_attempt: int = 0,
) -> bool:
    """Selects an option cleanly: checkbox index / Geneo's data-id option cards first, then aligned
    vertical badge coordinates (math-proof) and finally text/DOM locators."""
    num_label, letter_label = config.normalize_option_token(raw_ans)

    if is_multi:
        cbs = get_mcq_multi_checkboxes(page)
        idx = int(num_label) - 1 if num_label.isdigit() else -1
        if 0 <= idx < len(cbs):
            cb = cbs[idx]
            try:
                if cb.is_checked():
                    return True  # Already checked -> do NOT toggle off on retry!
                cb.scroll_into_view_if_needed()
                if supervised:
                    highlight_element(cb)
                    page.wait_for_timeout(200)
                cb.click(timeout=4000)
                page.wait_for_timeout(150)
                if not cb.is_checked():
                    cb.check(force=True)
                return True
            except Exception:
                pass

    # Primary for this exam UI: Geneo marks each option card with data-id="option_1".."option_5"
    # (text and image options alike), so clicks work even when badges are images or options use math.
    try:
        opt_loc = page.locator(f"[data-id='option_{num_label}']")
        cnt = opt_loc.count()
        for idx in range(min(cnt, 4)):
            el = opt_loc.nth(idx)
            try:
                if not el.is_visible():
                    continue
                el.scroll_into_view_if_needed()
                if supervised:
                    highlight_element(el)
                    page.wait_for_timeout(200)
                el.click(timeout=4000)
                return True
            except Exception:
                continue
    except Exception:
        pass

    # Secondary math-proof path: aligned vertical badge column (1, 2, 3, 4) in left pane
    col = find_option_badge_column(page)
    badge_info = col.get(num_label) or col.get(letter_label)
    if badge_info is not None:
        try:
            # Attempt 0: click option card area just right of badge; Attempt 1+: click badge center or further right
            if retry_attempt == 0:
                tx, ty = badge_info["card_cx"], badge_info["card_cy"]
            elif retry_attempt == 1:
                tx, ty = badge_info["cx"], badge_info["cy"]
            else:
                tx, ty = badge_info["x"] + badge_info["w"] + 120.0, badge_info["cy"]
            page.mouse.click(tx, ty)
            return True
        except Exception:
            pass

    # Secondary fallback: DOM locator (with math-node exclusion)
    el = locate_option_element(page, num_label, letter_label, opt_text)
    if el is None:
        return False
    try:
        el.scroll_into_view_if_needed()
        if supervised:
            highlight_element(el)
            page.wait_for_timeout(250)
        el.click(timeout=4000)
        return True
    except Exception:
        try:
            el.click(force=True)
            return True
        except Exception:
            return False


END_POPUP_TEXT_RE = re.compile(
    r"You\s+have\s+answered\s+all\s+the\s+questions|"
    r"Would\s+you\s+like\s+to\s+submit\s+the\s+test|"
    r"Do\s+you\s+want\s+to\s+end\s+the\s+test|"
    # When any question is unanswered (or on a resumed last question), Geneo's end dialog renders
    # customComponent wHe ("You Have: Total / Answered / Not Answered ... Are you sure you want to end the test?")
    # instead of popupText, so the old phrases never appear in the DOM.
    r"Are\s+you\s+sure\s+you\s+want\s+to\s+end\s+the\s+test|"
    r"You\s+Have:\s*Total",
    re.I,
)

_END_DIALOG_SELECTOR = "[role='dialog'], [role='alertdialog'], .MuiDialog-root, .MuiModal-root"
_END_TEST_BUTTON_RE = re.compile(r"^end\s+test$", re.I)


def select_true_false(page, raw_answer: str, answer_text: str = "") -> bool:
    """Selects True/False using Geneo's data-id buttons (option_true/option_false), with text fallback.
    Accepts true/false words, T/F, yes/no, 1/2, A/B (disambiguating 1/2/A/B with answer_text when given)."""
    tf_raw = str(raw_answer).strip()
    tf_norm = normalize_true_false_answer(tf_raw, answer_text)
    locs = []
    if tf_norm == "true":
        locs.append(page.locator("[data-id='option_true']"))
        tf_rx = re.compile(r"^true$", re.I)
    elif tf_norm == "false":
        locs.append(page.locator("[data-id='option_false']"))
        tf_rx = re.compile(r"^false$", re.I)
    else:
        tf_rx = re.compile(rf"^{re.escape(tf_raw)}$", re.I)
    locs.append(page.get_by_text(tf_rx))
    return click_first_visible(locs, use_last=False, require_enabled=False)


def is_end_popup_visible(page) -> bool:
    """Detects Geneo's end-of-assessment confirmation dialog without false-triggering on the header 'End Test'.

    FA multi-subject exams (oYe) render a dialog with either the standard text ('You have answered all
    the questions.' / 'Would you like to submit the test?' / 'Do you want to end the test?') or, when any
    question is unanswered, the customComponent wHe summary ('You Have: Total / Answered / Not Answered ...
    Are you sure you want to end the test?'). Both have buttons button[data-id='delete_yes_button']
    ('END TEST') / button[data-id='delete_no_button'] ('GO BACK TO TEST' or 'REVIEW TEST')."""
    yes_btn = page.locator("button[data-id='delete_yes_button']")
    try:
        body = page.locator("body").inner_text()
    except Exception:
        body = ""
    if END_POPUP_TEXT_RE.search(body):
        if _any_visible(yes_btn):
            return True
        # Fallback if data-id isn't rendered on the confirm button: visible dialog with an END TEST button
        try:
            dialogs = page.locator(_END_DIALOG_SELECTOR)
            if _any_visible(dialogs.get_by_role("button", name=_END_TEST_BUTTON_RE)):
                return True
        except Exception:
            pass

    # Legacy / regular-exam dialogs: visible Review + Submit controls, or a dialog containing Submit
    review_rx = re.compile(r"^(review\s+test|review\s+answers|review\s+assessment|review)$", re.I)
    submit_rx = re.compile(r"^submit(\s+test)?$", re.I)
    if _any_visible(page.get_by_text(review_rx)) and _any_visible(page.get_by_text(submit_rx)):
        return True
    try:
        dialogs = page.locator(_END_DIALOG_SELECTOR)
        if dialogs.count() > 0 and _any_visible(dialogs.get_by_text(submit_rx)):
            return True
    except Exception:
        pass
    return False


def _wait_for_submitted_url(page, timeout_s: float = 30.0) -> bool:
    """Polls after clicking END TEST until Geneo finishes the submit call and navigates to /submitted-assessment."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if is_submitted_url(page):
            return True
        try:
            page.wait_for_timeout(350)
        except Exception:
            time.sleep(0.35)
    return is_submitted_url(page)


def try_submit_popup(page, force_any_submit: bool = False, supervised: bool = False) -> bool:
    if not force_any_submit and not is_end_popup_visible(page):
        return False

    save_debug(page, "03_end_popup")
    dump_dom(page, "03_end_popup")
    if not force_any_submit:
        print("[SUBMIT] End-of-test dialog detected; submitting assessment...", flush=True)
        page.wait_for_timeout(800)
    if supervised:
        ans = input("[SUPERVISED] End dialog detected. Submit now? [Y/n]: ").strip().lower()
        ensure_fullscreen_modal_cleared(page)
        if ans in ("n", "no"):
            print("[SUPERVISED] Submit skipped by user — returning to the test.", flush=True)
            # Dismiss the dialog so the solve loop can continue answering.
            no_btn = page.locator("button[data-id='delete_no_button']")
            try:
                if _any_visible(no_btn):
                    no_btn.click(timeout=4000)
                    page.wait_for_timeout(800)
            except Exception:
                pass
            return False

    # Geneo FA multi-subject end dialog: click the green END TEST confirm button (data-id="delete_yes_button").
    # The page header also has an 'End Test' button, so target the dialog button's data-id explicitly,
    # falling back to an END TEST button scoped inside a dialog if the data-id attribute is absent.
    fa_yes = page.locator("button[data-id='delete_yes_button']")
    fa_candidates = [fa_yes]
    try:
        dialogs = page.locator(_END_DIALOG_SELECTOR)
        fa_candidates.append(dialogs.get_by_role("button", name=_END_TEST_BUTTON_RE))
    except Exception:
        pass
    if any(_any_visible(loc) for loc in fa_candidates):
        if click_first_visible(fa_candidates, use_last=True, require_enabled=False):
            print("[SUBMIT] Clicked END TEST on the confirmation dialog; waiting for submission page...", flush=True)
            submitted = _wait_for_submitted_url(page, timeout_s=30.0)
            save_debug(page, "03_after_submit")
            dump_dom(page, "03_after_submit")
            print(
                f"[SUBMIT] {'Assessment submitted' if submitted else 'Submission page not reached yet'} "
                f"(url={getattr(page, 'url', '?')}).",
                flush=True,
            )
            return True

    # Legacy / regular-exam submit dialog
    clicked = click_first_visible([
        page.get_by_role("button", name=re.compile(r"^submit(\s+test)?$", re.I)),
        page.get_by_text(re.compile(r"^submit(\s+test)?$", re.I)),
    ], use_last=True, require_enabled=False)

    if clicked:
        page.wait_for_timeout(1500)
        click_first_visible([
            page.get_by_role("button", name=re.compile(r"^(yes|confirm|submit|ok)$", re.I)),
            page.get_by_text(re.compile(r"^(yes|confirm|submit|ok)$", re.I)),
        ], use_last=True, require_enabled=False)
        _wait_for_submitted_url(page, timeout_s=8.0)
        save_debug(page, "03_after_submit")
        return True
    return False


def return_to_subject_list(page, card_url: str) -> None:
    """Returns to the assessment cover page (/start-exam or /fa-start-cover) so the next START/RESUME TEST runs."""
    url_l = (getattr(page, "url", "") or "").lower()
    if not is_subject_list_url(url_l):
        click_first_visible([
            page.get_by_role("button", name=re.compile(r"^(back|go back|done|close|continue|view assessment)$", re.I)),
            page.get_by_text(re.compile(r"^(back|go back|done|view assessment)$", re.I)),
        ], require_enabled=False)
        page.wait_for_timeout(2200)

    subj_btn = page.get_by_text(re.compile(r"^(start\s*test|resume\s*test|start|resume)$", re.I)).first
    try:
        if not subj_btn.is_visible() and card_url:
            page.goto(card_url, wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(2500)
    except Exception:
        pass


def find_actionable_card_badge(page):
    """Finds the highest-priority actionable assessment status pill on the Assess dashboard.

    Geneo renders each assessment as a clickable card div whose status pill reads 'In Progress',
    'Pending' (active tab) or 'Not Submitted' (ended tab). The pill text can carry trailing spaces,
    so patterns allow surrounding whitespace. Priority: In Progress > Resume > Pending > Not Submitted."""
    for pattern, label in (
        (r"^In\s+Progress\s*$", "In Progress"),
        (r"^Resume(?:\s+Test)?\s*$", "Resume"),
        (r"^Pending\s*$", "Pending"),
        (r"^Not\s+Submitted\s*$", "Not Submitted"),
    ):
        loc = page.get_by_text(re.compile(pattern, re.I))
        try:
            cnt = loc.count()
        except Exception:
            cnt = 0
        for i in range(cnt):
            el = loc.nth(i)
            try:
                if el.is_visible():
                    return el, label
            except Exception:
                continue
    return None, ""


def click_assessment_card(page, badge) -> bool:
    """Clicks an assessment card via its status pill and returns True once navigation occurs."""
    before_url = page.url

    def wait_url_change(timeout_s: float = 5.0) -> bool:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                if page.url != before_url:
                    return True
            except Exception:
                pass
            try:
                page.wait_for_timeout(250)
            except Exception:
                time.sleep(0.25)
        return False

    try:
        badge.scroll_into_view_if_needed()
    except Exception:
        pass
    try:
        badge.click(timeout=4000)
    except Exception:
        try:
            badge.click(force=True)
        except Exception:
            pass
    if wait_url_change(4.0):
        return True

    # Fallback 1: JS click on the nearest ancestor with cursor:pointer (the card root has onClick)
    try:
        clicked_js = badge.evaluate("""(el) => {
            let cur = el;
            for (let i = 0; i < 8 && cur; i++, cur = cur.parentElement) {
                const st = window.getComputedStyle(cur);
                if (st.cursor === 'pointer') {
                    cur.click();
                    return true;
                }
            }
            return false;
        }""")
        if clicked_js and wait_url_change(5.0):
            return True
    except Exception:
        pass

    # Fallback 2: click card container ancestors
    for xp in (
        "xpath=ancestor::*[contains(@class,'MuiCard') or contains(@class,'MuiPaper') or contains(@class,'MuiBox-root') or @role='button'][1]",
        "xpath=ancestor::div[contains(@class,'MuiBox-root')][2]",
    ):
        try:
            badge.locator(xp).click(force=True, timeout=3000)
            if wait_url_change(4.0):
                return True
        except Exception:
            continue

    # Fallback 3: click slightly up-left of the status pill (card body)
    try:
        box = badge.bounding_box()
        if box:
            page.mouse.click(max(100, box["x"] - 120), max(100, box["y"] - 30))
            if wait_url_change(4.0):
                return True
    except Exception:
        pass
    return page.url != before_url


def find_actionable_on_assess_pages(page, max_pages: int = 5):
    """Scans the Assess dashboard and up to max_pages-1 further pagination pages for an actionable card."""
    badge, label = find_actionable_card_badge(page)
    if badge is not None:
        return badge, label
    for _ in range(1, max_pages):
        next_btn = page.locator("button[aria-label='Go to next page'], button[title='Go to next page']").first
        try:
            if next_btn.count() == 0 or not next_btn.is_visible() or not is_element_enabled(next_btn):
                break
            next_btn.scroll_into_view_if_needed()
            next_btn.click(timeout=4000)
            page.wait_for_timeout(1800)
            try:
                if page.locator(".MuiSkeleton-root").first.is_visible():
                    page.wait_for_timeout(1500)
            except Exception:
                pass
            badge, label = find_actionable_card_badge(page)
            if badge is not None:
                return badge, label
        except Exception:
            break
    return None, ""


# ---------------- ISOLATED PER-ACCOUNT BROWSER CONTEXT FACTORY ----------------

# Mirrors the monolith's main() launch block exactly (headless=False under CI xvfb, 1366x900).
_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
_WEBDRIVER_HARDENING_JS = "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
_LAUNCH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--disable-notifications",
    "--window-size=1366,900",
    "--no-sandbox",
    "--disable-dev-shm-usage",
]


def open_account_context(playwright, browser=None, persistent: bool = False):
    """Opens one browser context for a single account and returns ``(context, page)``.

    persistent=False (default; cloud / multi-account): a brand-new isolated context via
    ``browser.new_context(...)`` (or a fresh Chromium launched from ``playwright`` when
    ``browser`` is None), with viewport 1366x900, ``permissions=[]``, a realistic desktop
    Chrome user agent, and the ``navigator.webdriver`` hardening init script. Cookies,
    localStorage, sessionStorage and IndexedDB (including Geneo's proctoring session keys)
    live only in this context, so accounts never see each other's state; closing the
    context discards everything.

    persistent=True (local single-account ``--supervised``): preserves the monolith's
    ``launch_persistent_context`` behaviour so the logged-in session survives restarts.
    The profile dir is ``config.PROFILE_DIR`` with a safe fallback to
    ``os.path.expanduser('~/.geneo_profile')`` when config has no PROFILE_DIR attribute.
    The same viewport/UA/permissions/hardening settings are applied.

    The caller owns the lifecycle: it must ``context.close()`` (and, for persistent=False
    with a browser launched here, the browser too) when done.
    """
    viewport = {"width": 1366, "height": 900}

    if persistent:
        if playwright is None:
            raise RuntimeError(
                "open_account_context(persistent=True) requires a playwright instance "
                "(launch_persistent_context must be started from Playwright); pass one in."
            )
        profile_dir = getattr(config, "PROFILE_DIR", os.path.expanduser("~/.geneo_profile"))
        ctx = playwright.chromium.launch_persistent_context(
            user_data_dir=profile_dir,
            headless=False,
            args=list(_LAUNCH_ARGS),
            viewport=viewport,
            permissions=[],
            user_agent=_DESKTOP_UA,
        )
        ctx.add_init_script(_WEBDRIVER_HARDENING_JS)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        return ctx, page

    if browser is None:
        if playwright is None:
            raise RuntimeError(
                "open_account_context needs either a browser or a playwright instance: "
                "pass browser=<existing Browser>, or playwright=<Playwright> to launch a "
                "fresh Chromium, or both."
            )
        browser = playwright.chromium.launch(headless=False, args=list(_LAUNCH_ARGS))

    ctx = browser.new_context(
        viewport=viewport,
        permissions=[],
        user_agent=_DESKTOP_UA,
    )
    ctx.add_init_script(_WEBDRIVER_HARDENING_JS)
    page = ctx.new_page()
    return ctx, page
