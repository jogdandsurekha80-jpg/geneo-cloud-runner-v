"""Geneo Cloud Runner — orchestrator entry point.

Thin layer that wires the four refactor modules together:

    config    — secrets, env parsing, mutable runtime state, time/window helpers
    prompts   — AI prompt templates (stdlib only)
    ai_router — multi-provider AI vision + DeepSeek text solving
    browser   — Playwright page automation (login, Assess tab, solving UI)

This file keeps only the orchestration layer: ``solve_active_subject()``,
``run_cycle()``, ``run_all_accounts()`` and ``main()``. Runtime flags are read and
written through the ``config`` module reference (``config.X``), never
``from config import ...``, so every module observes the same live values.

Backward compatibility: ``python geneo_runner.py --once [--force] [--verify]
[--supervised]`` behaves exactly as before, and the legacy symbols below are
re-exported so existing callers and tests keep working.
"""

import os
import random
import re
import sys
import time

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

import ai_router
import browser
import config
import prompts

# Backward-compatible re-exports: legacy callers and the unit tests import these
# from geneo_runner. They are pure functions / constants, so a direct import is safe.
from ai_router import _build_daily_runs_url, solve_text_with_deepseek_verified
from browser import _pick_aligned_badge_column, is_subject_list_url
from config import (GENEO_ACCOUNTS, MAX_ACCOUNTS, mask_user,
                    parse_geneo_accounts, safe_account_slug)
from prompts import AUDIT_PROMPT_3_TEMPLATE


def solve_active_subject(page, start_ts: float, total_q_hint: int, supervised: bool = False) -> tuple[int, int]:
    answered = 0
    modals_cleared = 0
    stuck_streak = 0
    verified_2pass = 0
    verified_3pass = 0
    ai_unavailable_attempts = 0
    last_solved_sig = ""
    cached_decision = None
    # FIX (Wave 2 #1): floor raised 0.4 -> 0.6 so random.uniform(0.6, min(2.5, base_delay))
    # can never receive an upper bound below its lower bound (which would raise ValueError).
    base_delay = max(0.6, min(2.0, (720 / max(total_q_hint, 1)) - 4.0))

    while True:
        elapsed = time.time() - start_ts

        if not browser.wait_for_question_ready(page, timeout_ms=16000):
            break

        if browser.dismiss_blocking_modal(page):
            modals_cleared += 1

        # Check the end dialog on EVERY pass (including a resumed exam already showing it before any answer).
        if browser.try_submit_popup(page, force_any_submit=False, supervised=supervised):
            break

        # Hard cutoff at the configured budget -> click End Test / END TEST so chosen answers are submitted
        if elapsed >= config.HARD_LIMIT_SEC:
            if not browser.try_submit_popup(page, force_any_submit=True, supervised=supervised):
                if browser.click_first_visible([
                    page.get_by_role("button", name=re.compile(r"^(end\s+test|submit(\s+test)?|finish)$", re.I)),
                    page.get_by_text(re.compile(r"^(end\s+test|submit(\s+test)?|finish)$", re.I)),
                ], use_last=True, require_enabled=False):
                    page.wait_for_timeout(1500)
                    browser.try_submit_popup(page, force_any_submit=True, supervised=supervised)
            break

        # Max-effort mode keeps the strongest models and full verification passes for the entire assessment.
        use_primary = True if config.MAX_EFFORT else elapsed < config.PRIMARY_CUTOFF_SEC
        fast_mode = False if config.MAX_EFFORT else elapsed >= config.RUSH_THRESHOLD_SEC
        before_sig = browser.get_question_signature(page)
        ui_type = browser.detect_ui_question_type(page)

        reuse_cached = (
            not supervised
            and cached_decision is not None
            and before_sig == last_solved_sig
            and stuck_streak in (1, 2)
        )
        if reuse_cached:
            qtype, answers, answer_texts, used_model, vmeta = cached_decision
            mm, ss = divmod(int(time.time() - start_ts), 60)
            q_label = before_sig.split("|")[0] or f"Step {answered + 1}"
            print(f"[{q_label} | {used_model} | {mm:02d}:{ss:02d} | retry click #{stuck_streak}] {qtype} -> {answers}", flush=True)
        else:
            if answered == 0:
                browser.save_debug(page, "02_first_question")
                browser.dump_dom(page, "02_first_question")
            # Text-only questions go to DeepSeek first (two-pass verified); anything DeepSeek does not
            # accept falls back to Gemini Vision on a screenshot.
            ds_result, ds_status = None, ""
            if config.DEEPSEEK_API_KEY:
                qtext, has_image = browser.extract_question_text_and_has_image(page)
                if has_image:
                    print(f"  {prompts.ROUTER_VISION_FALLBACK_MSG}", flush=True)
                if not has_image and qtext.strip():
                    ds_result, ds_status = ai_router.solve_text_with_deepseek_verified(qtext, ui_type or "")
            if ds_result is not None and ds_status == "deepseek":
                if "_verify_meta" not in ds_result:
                    ds_result["_verify_meta"] = {"checks": 1, "status": "deepseek_text", "confidence": ds_result.get("confidence", 0.0)}
                result = ds_result
                used_model = "deepseek"
            else:
                if ds_result is not None:
                    print("[ROUTER] DeepSeek not accepted (low confidence / needs image) -> Gemini Vision for this question.", flush=True)
                # IMPORTANT: full_page=False prevents CDP viewport resizing from breaking Fullscreen Proctoring!
                png = page.screenshot(full_page=False)
                result, used_model = ai_router.solve_current_screen(png, use_primary=use_primary, fast_mode=fast_mode, ui_type=ui_type)
            qtype = ui_type or result.get("type", "mcq_single")
            vmeta = result.get("_verify_meta") or {"checks": 1, "status": "1pass", "confidence": 0.0}
            raw_answers = result.get("answers") or []
            raw_texts = result.get("answer_texts") or []

            # Deduplicate answers so MCQ Multiple never clicks the same checkbox twice.
            # normalize_option_token falls back to ('1','A') for any answer it cannot parse, so
            # distinct text-style answers ("Option A" vs "Option D") would collapse into one key and
            # the second answer would be silently dropped; use the raw text as the key for those.
            answers, answer_texts = [], []
            seen_toks = set()
            for i, a in enumerate(raw_answers):
                raw_str = str(a).strip()
                if not raw_str:
                    continue
                if qtype in ("mcq_single", "mcq_multi"):
                    u = raw_str.upper()
                    # Check if this is genuinely parseable (not the fallback case)
                    if u in config.NUM_TO_LETTER or u[:1] in config.LETTER_TO_NUM or bool(re.search(r"[1-5]", u)):
                        tok = config.normalize_option_token(raw_str)[0]
                    else:
                        # Unparseable: use raw text as key so distinct answers are not collapsed
                        tok = u
                else:
                    tok = raw_str
                if tok not in seen_toks:
                    seen_toks.add(tok)
                    answers.append(str(a))
                    answer_texts.append(str(raw_texts[i]).strip() if i < len(raw_texts) else "")

            if not answers or vmeta.get("status") == "api_unavailable":
                # All vision providers are down/failed: NEVER blind-click an option on a real exam.
                # Retry a limited number of times with a short backoff, then stop the solve unsubmitted.
                ai_unavailable_attempts += 1
                mm, ss = divmod(int(time.time() - start_ts), 60)
                print(
                    f"[AI UNAVAILABLE] {mm:02d}:{ss:02d} No vision provider returned an answer "
                    f"(attempt {ai_unavailable_attempts}/{config.AI_UNAVAILABLE_MAX_RETRIES}); refusing to guess.",
                    flush=True,
                )
                if ai_unavailable_attempts >= config.AI_UNAVAILABLE_MAX_RETRIES:
                    browser.save_debug(page, "98_ai_unavailable")
                    browser.dump_dom(page, "98_ai_unavailable")
                    raise ai_router.AIUnavailableError(
                        f"all vision providers unavailable after {ai_unavailable_attempts} attempts; "
                        "stopped without clicking or submitting",
                        answered=answered,
                        modals_cleared=modals_cleared,
                    )
                page.wait_for_timeout(2000 * ai_unavailable_attempts)
                continue
            ai_unavailable_attempts = 0
            if vmeta.get("checks", 0) >= 3:
                verified_3pass += 1
            elif vmeta.get("checks", 0) == 2:
                verified_2pass += 1

            last_solved_sig = before_sig
            cached_decision = (qtype, answers, answer_texts, used_model, vmeta)

            mm, ss = divmod(int(time.time() - start_ts), 60)
            q_label = before_sig.split("|")[0] or f"Step {answered + 1}"
            v_pct = int(round(float(vmeta.get("confidence", 0.0)) * 100))
            v_str = f"{vmeta.get('status', 'checked')} ({v_pct}%)"
            print(f"[{q_label} | {used_model} | {mm:02d}:{ss:02d} | {v_str}] {qtype} -> {answers} | {answer_texts}", flush=True)

        if supervised:
            if qtype in ("mcq_single", "mcq_multi"):
                for i, ans in enumerate(answers):
                    num_l, let_l = config.normalize_option_token(ans)
                    el = browser.locate_option_element(page, num_l, let_l, answer_texts[i])
                    if el:
                        browser.highlight_element(el)
            cmd = input("  [Enter=Accept | 1-4 or 1,3=Override | s=Skip | p=Pause]: ").strip()
            # Switching to terminal breaks fullscreen -> re-enter fullscreen BEFORE clicking options!
            if browser.ensure_fullscreen_modal_cleared(page):
                modals_cleared += 1
            if cmd.lower() == "p":
                input("  [PAUSED] Press Enter to resume...")
                browser.ensure_fullscreen_modal_cleared(page)
                continue
            if cmd.lower() == "s":
                # 's' = Skip: advance past this question without selecting anything.
                # Click Skip Question (if present) or Next/Save&Next to move on, then continue.
                browser.click_first_visible([
                    page.get_by_text(re.compile(r"^skip\s+question$", re.I)),
                    page.get_by_role("button", name=re.compile(r"^(next|save\s*&\s*next|finish)$", re.I)),
                    page.get_by_text(re.compile(r"^(next|save\s*&\s*next|finish)$", re.I)),
                ], use_last=False, require_enabled=False)
                page.wait_for_timeout(1200)
                continue
            if cmd:
                answers = [x.strip() for x in cmd.split(",") if x.strip()]
                answer_texts = [""] * len(answers)

        acted = False
        if qtype in ("mcq_single", "mcq_multi"):
            is_multi = (qtype == "mcq_multi")
            for i, ans in enumerate(answers):
                if browser.select_option(page, ans, answer_texts[i], is_multi=is_multi, supervised=supervised, retry_attempt=stuck_streak):
                    acted = True
                page.wait_for_timeout(280)
        elif qtype == "true_false":
            acted = browser.select_true_false(page, answers[0], answer_texts[0] if answer_texts else "")
        else:
            box = page.locator("textarea, input[type='text']").first
            if box.is_visible():
                box.click(timeout=4000)
                box.fill(str(answers[0]))
                acted = True

        if acted:
            answered += 1

        # MCQ Multiple REQUIRES clicking the enabled green "Next" button; MCQ Single auto-advances
        if acted and qtype in ("mcq_multi", "text"):
            page.wait_for_timeout(450)
            browser.click_first_visible([
                page.get_by_role("button", name=re.compile(r"^(next|save\s*&\s*next|finish)$", re.I)),
                page.get_by_text(re.compile(r"^(next|save\s*&\s*next|finish)$", re.I)),
            ], use_last=False, require_enabled=True)

        # Wait up to 12s for 3-sparkle loading overlay + new question (only 1.5s if click didn't register)
        advanced = False
        submitted = False
        wait_until = time.time() + (12.0 if acted else 1.5)
        while time.time() < wait_until:
            page.wait_for_timeout(350)
            if browser.dismiss_blocking_modal(page):
                modals_cleared += 1
            if browser.try_submit_popup(page, force_any_submit=False, supervised=supervised):
                submitted = True
                advanced = True
                break
            if browser.is_exam_finished_url(page):
                submitted = True
                advanced = True
                break
            if browser.is_loading_overlay_visible(page):
                continue
            sig_now = browser.get_question_signature(page)
            if sig_now != before_sig and re.search(r"Q\.\s*\d+", sig_now):
                advanced = True
                break

        if submitted or browser.is_exam_finished_url(page) or browser.try_submit_popup(page, force_any_submit=False, supervised=supervised):
            break

        if not advanced:
            browser.click_first_visible([
                page.get_by_role("button", name=re.compile(r"^(next|save\s*&\s*next|finish)$", re.I)),
                page.get_by_text(re.compile(r"^(next|save\s*&\s*next|finish)$", re.I)),
            ], use_last=False, require_enabled=True)
            page.wait_for_timeout(1500)

            if browser.get_question_signature(page) == before_sig:
                stuck_streak += 1
                if stuck_streak >= 3:
                    browser.save_debug(page, "99_stuck_screen")
                    browser.dump_dom(page, "99_stuck_screen")
                    if not browser.try_submit_popup(page, force_any_submit=False, supervised=supervised):
                        browser.click_first_visible([page.get_by_text(re.compile(r"^skip\s+question$", re.I))], require_enabled=False)
                        page.wait_for_timeout(2000)
                        stuck_streak = 0
                        if browser.get_question_signature(page) == before_sig:
                            break
            else:
                stuck_streak = 0
        else:
            stuck_streak = 0

        if not fast_mode and not supervised:
            time.sleep(random.uniform(0.6, min(2.5, base_delay)))

    print(f"[RECHECK SUMMARY] Answered={answered} | 2-pass verified={verified_2pass} | 3-pass audited={verified_3pass}", flush=True)
    return answered, modals_cleared


def run_cycle(
    page,
    supervised: bool = False,
    verify: bool = False,
    user: str | None = None,
    password: str | None = None,
) -> dict:
    if not browser.ensure_logged_in(page, user=user, password=password):
        # Improvement 3: a single failed login is often transient (cookie modal, slow redirect, stale
        # session). Reset storage + cookies and retry once before declaring the account dead.
        print("[LOGIN] Attempt 1 failed — resetting session and retrying once...", flush=True)
        try:
            browser.reset_browser_session(page)
        except Exception as e:
            print(f"[WARN] Session reset before login retry failed: {str(e)[:120]}", flush=True)
        page.wait_for_timeout(3000)
        if not browser.ensure_logged_in(page, user=user, password=password):
            acct_tag = f"[{config.DEBUG_SUBDIR}] " if config.DEBUG_SUBDIR else ""
            config.send_alert(f"Geneo Login Failed {acct_tag}— check {config.DEBUG_SUBDIR}/01_after_login.png in artifacts.")
            return {"login_ok": False, "dashboard_status": "login_failed", "subjects_done": 0, "answered": 0}
        print("[LOGIN] Attempt 2 succeeded after session reset.", flush=True)

    body_text = browser.wait_for_dashboard_ready(page, timeout_s=15.0)
    browser.save_debug(page, "01a_dashboard_ready")
    if verify:
        browser.dump_dom(page, "01a_dashboard_ready")

    # /home starts on the Learn tab; active assessments are on the Assess tab (/student-homework-dash).
    assess_ok = False
    try:
        assess_ok = browser.open_assess_tab(page)
    except Exception as e:
        print(f"[WARN] Assess tab navigation error: {str(e)[:140]}", flush=True)
    if assess_ok:
        body_text = browser.wait_for_assessments_loaded(page, timeout_s=25.0)
        browser.save_debug(page, "01b_assess_ready")
        if verify:
            browser.dump_dom(page, "01b_assess_ready")

    if re.search(r"No\s+Active\s+Assessments", body_text, re.I):
        print(f"[{config.now_ist().strftime('%H:%M:%S')}] Login OK — 0 active assessments (Assess tab).", flush=True)
        return {"login_ok": True, "dashboard_status": "0 active assessments", "subjects_done": 0, "answered": 0}

    if re.search(r"Error\s+Occured|Error\s+Occurred", body_text, re.I):
        print(f"[{config.now_ist().strftime('%H:%M:%S')}] Assess dashboard showed an error while loading assessments.", flush=True)
        browser.save_debug(page, "01b_assess_error")
        browser.dump_dom(page, "01b_assess_error")
        return {"login_ok": True, "dashboard_status": "assess dashboard error", "subjects_done": 0, "answered": 0}

    if assess_ok:
        badge, label = browser.find_actionable_on_assess_pages(page)
    else:
        # Last-resort compatibility: older/alternate dashboards may expose cards directly on /home
        badge, label = browser.find_actionable_card_badge(page)

    if badge is None:
        print(f"[{config.now_ist().strftime('%H:%M:%S')}] Dashboard loaded — no pending/resume card found (url={page.url}).", flush=True)
        browser.save_debug(page, "01a_dashboard_no_card")
        browser.dump_dom(page, "01a_dashboard_no_card")
        return {"login_ok": True, "dashboard_status": "dashboard loaded (no pending card)", "subjects_done": 0, "answered": 0}

    m_q = re.search(r"(\d+)\s+Questions", body_text, re.I)
    total_q_hint = int(m_q.group(1)) if m_q else 50

    print(f"[{config.now_ist().strftime('%H:%M:%S')}] Card found ({label}, ~{total_q_hint} Qs). Opening...", flush=True)
    opened = browser.click_assessment_card(page, badge)
    if not opened:
        popup_text = ""
        try:
            popup_text = page.locator("[role='dialog'], .MuiDialog-root, .MuiModal-root").first.inner_text(timeout=1000)
        except Exception:
            pass
        # Locked/ended assessments usually surface a Material-UI toast/snackbar instead of a
        # dialog, so capture it too — otherwise the reason never reaches the Actions log.
        try:
            toast = page.locator(".MuiSnackbar-root, .MuiAlert-root, [role='alert']").first.inner_text(timeout=1000)
        except Exception:
            toast = ""
        if toast and toast not in popup_text:
            popup_text = f"{popup_text} | {toast}" if popup_text else toast
        print(
            f"[{config.now_ist().strftime('%H:%M:%S')}] Card '{label}' click did not open the test "
            f"(url={page.url}, popup={popup_text[:120]!r}).",
            flush=True,
        )
        browser.save_debug(page, "01a_card_popup")
        browser.dump_dom(page, "01a_card_popup")
        return {
            "login_ok": True,
            "dashboard_status": f"card '{label}' click did not navigate (popup/no navigation)",
            "subjects_done": 0,
            "answered": 0,
        }

    # Wait for /fa-start-cover (or /fa-active-assessment) subjects list to finish loading
    subj_rx = re.compile(r"^(start\s+test|resume\s+test|start|resume)$", re.I)
    try:
        page.get_by_text(subj_rx).first.wait_for(state="visible", timeout=15000)
    except PWTimeout:
        try:
            page.get_by_role("button", name=subj_rx).first.wait_for(state="visible", timeout=3000)
        except Exception:
            pass
    card_url = page.url
    print(f"[{config.now_ist().strftime('%H:%M:%S')}] Opened assessment page: {card_url}", flush=True)
    browser.save_debug(page, "01b_subjects_page")

    # Pre-START AI preflight: START/RESUME TEST starts the exam timer, so never click it unless at
    # least one vision provider can actually answer a smoke-test image right now.
    try:
        preflight_ok, preflight_info = ai_router.preflight_ai_providers()
    except Exception as e:
        preflight_ok, preflight_info = False, f"preflight error: {str(e)[:180]}"
    print(
        f"[{config.now_ist().strftime('%H:%M:%S')}] AI preflight before START/RESUME TEST: "
        f"{'PASS' if preflight_ok else 'FAIL'} ({preflight_info})",
        flush=True,
    )
    if not preflight_ok:
        reason = f"preflight failed: {preflight_info}"
        print(
            f"[{config.now_ist().strftime('%H:%M:%S')}] Not starting/resuming '{label}' — {reason}",
            flush=True,
        )
        browser.save_debug(page, "98_ai_unavailable")
        browser.dump_dom(page, "98_ai_unavailable")
        config.send_alert(
            "Geneo AI Unavailable — exam not started/resumed (no blind answers)\n"
            f"- Assessment card: {label}\n"
            f"- Reason: {reason}"
        )
        return {
            "login_ok": True,
            "dashboard_status": f"ai unavailable (no blind answers): {reason}",
            "subjects_done": 0,
            "answered": 0,
        }

    start_ts = time.time()
    total_answered = 0
    total_modals = 0
    subjects_done = 0
    ai_unavailable_reason = ""

    while (time.time() - start_ts) < config.HARD_LIMIT_SEC:
        browser.dismiss_blocking_modal(page)
        # Drop any stale Geneo proctoring tab marker before START/RESUME TEST so its multi-session hook
        # starts clean (avoids the 'Multiple Sessions Detected' popup over Q1).
        browser.clear_proctoring_session_key(page)
        clicked_subj = browser.click_first_visible([
            page.get_by_role("button", name=subj_rx),
            page.get_by_text(subj_rx),
        ], require_enabled=True)
        if not clicked_subj:
            # FIX (Wave 2 #3): below-the-fold subject cards. Scroll down and retry once before giving up,
            # so a START/RESUME button that renders below the viewport is still found.
            try:
                page.mouse.wheel(0, 600)
                page.wait_for_timeout(800)
            except Exception:
                pass
            clicked_subj = browser.click_first_visible([
                page.get_by_role("button", name=subj_rx),
                page.get_by_text(subj_rx),
            ], require_enabled=True)
        if not clicked_subj:
            break

        page.wait_for_timeout(2500)
        browser.dismiss_blocking_modal(page)

        try:
            ans, mods = solve_active_subject(page, start_ts, total_q_hint, supervised=supervised)
        except ai_router.AIUnavailableError as e:
            # No vision provider available: stop this assessment/cycle instead of re-entering it blindly.
            total_answered += getattr(e, "answered", 0)
            total_modals += getattr(e, "modals_cleared", 0)
            ai_unavailable_reason = str(e)
            print(f"[{config.now_ist().strftime('%H:%M:%S')}] [AI UNAVAILABLE] Stopping cycle: {ai_unavailable_reason}", flush=True)
            browser.save_debug(page, "98_ai_unavailable")
            browser.dump_dom(page, "98_ai_unavailable")
            break
        total_answered += ans
        total_modals += mods
        subjects_done += 1

        if browser.is_submitted_url(page):
            # One multi-subject FA assessment is now fully submitted; do not re-enter its subject loop.
            print(f"[{config.now_ist().strftime('%H:%M:%S')}] Assessment submitted — {page.url}", flush=True)
            browser.save_debug(page, "03_submitted")
            break

        browser.return_to_subject_list(page, card_url)

    if ai_unavailable_reason:
        print(f"[{config.now_ist().strftime('%H:%M:%S')}] Opened '{label}' card but stopped: {ai_unavailable_reason}", flush=True)
        config.send_alert(
            f"Geneo AI Unavailable — stopped without blind-answering or submitting\n"
            f"- Questions answered before stop: {total_answered}\n"
            f"- Reason: {ai_unavailable_reason}"
        )
        return {
            "login_ok": True,
            "dashboard_status": f"ai unavailable (no blind answers): {ai_unavailable_reason}",
            "subjects_done": subjects_done,
            "answered": total_answered,
        }

    if subjects_done == 0:
        print(f"[{config.now_ist().strftime('%H:%M:%S')}] Opened '{label}' card but no START TEST / RESUME TEST buttons were active.", flush=True)
        browser.save_debug(page, "02_no_start_button")
        browser.dump_dom(page, "02_no_start_button")
        return {"login_ok": True, "dashboard_status": f"card '{label}' opened (no active START/RESUME button)", "subjects_done": 0, "answered": 0}

    elapsed_sec = int(time.time() - start_ts)
    mm, ss = divmod(elapsed_sec, 60)
    cap_mm, cap_ss = divmod(config.HARD_LIMIT_SEC, 60)
    acct_note = f"\n- Account batch slot: {config.DEBUG_SUBDIR}" if config.DEBUG_SUBDIR else ""
    config.send_alert(
        f"Geneo Auto-Run Complete\n"
        f"- Subjects Submitted: {subjects_done}\n"
        f"- Questions Processed: {total_answered}\n"
        f"- Total Time: {mm:02d}:{ss:02d} (Cap: {cap_mm:02d}:{cap_ss:02d})\n"
        f"- Modals Cleared: {total_modals}"
        f"{acct_note}"
    )
    return {"login_ok": True, "dashboard_status": f"solved {subjects_done} subject(s), {total_answered} Q(s)", "subjects_done": subjects_done, "answered": total_answered}


def run_all_accounts(playwright, supervised: bool = False, verify: bool = False) -> list[dict]:
    """Runs each configured Geneo account (up to config.MAX_ACCOUNTS) in its own isolated browser
    context, solving its active assessments. A failure in one account never stops the remaining
    accounts; each account's debug screenshots land in its own folder and its context is closed
    before the next account starts, so accounts never share cookies, localStorage or proctoring keys."""
    accounts = config.GENEO_ACCOUNTS[:config.MAX_ACCOUNTS]
    total = len(accounts)
    results: list[dict] = []
    print(
        f"[ACCOUNTS] Sequential run: {total} of {len(config.GENEO_ACCOUNTS)} configured account(s) "
        f"(MAX_ACCOUNTS={config.MAX_ACCOUNTS}) | max_effort={'on' if config.MAX_EFFORT else 'off'} | "
        f"passes={config.MIN_RECHECKS}-{config.MAX_RECHECKS}",
        flush=True,
    )

    # One shared browser; each account gets a fresh isolated context on it (browser.open_account_context).
    shared_browser = playwright.chromium.launch(headless=False, args=list(browser._LAUNCH_ARGS))
    try:
        for idx, (user, password) in enumerate(accounts, start=1):
            subdir = f"acc_{idx:02d}_{config.safe_account_slug(user)}"
            config.DEBUG_SUBDIR = subdir
            config.DEBUG_PREFIX = ""
            label = f"Account {idx}/{total} ({config.mask_user(user)})"
            print(f"\n[{config.now_ist().strftime('%H:%M:%S')}] ===== {label} =====\n", flush=True)
            t0 = time.time()
            context = None
            page = None
            status: dict = {}
            try:
                context, page = browser.open_account_context(playwright, browser=shared_browser)
                status = run_cycle(page, supervised=supervised, verify=verify, user=user, password=password)
            except Exception as e:
                print(f"[ERROR] {label}: {e}", flush=True)
                try:
                    if page is not None:
                        browser.save_debug(page, "99_error")
                        browser.dump_dom(page, "99_error")
                except Exception:
                    pass
                config.send_alert(f"Geneo Runner Error ({label}): {e}")
                status = {
                    "login_ok": False,
                    "dashboard_status": f"error: {str(e)[:160]}",
                    "subjects_done": 0,
                    "answered": 0,
                }
            finally:
                try:
                    if page is not None:
                        browser.save_debug(page, "09_account_end")
                except Exception:
                    pass
                if context is not None:
                    try:
                        context.close()
                    except Exception:
                        pass
                config.DEBUG_SUBDIR = ""
                config.DEBUG_PREFIX = ""

            status = dict(status or {})
            status["account"] = idx
            status["user_masked"] = config.mask_user(user)
            status["elapsed_sec"] = int(time.time() - t0)
            results.append(status)
            print(
                f"[{config.now_ist().strftime('%H:%M:%S')}] ===== {label} done in {status['elapsed_sec']}s | "
                f"login_ok={status.get('login_ok')} | {status.get('dashboard_status')} | "
                f"debug={subdir}/*.png =====\n",
                flush=True,
            )
    finally:
        try:
            shared_browser.close()
        except Exception:
            pass
        config.DEBUG_SUBDIR = ""
        config.DEBUG_PREFIX = ""

    ok_logins = sum(1 for r in results if r.get("login_ok"))
    solved_accts = sum(1 for r in results if int(r.get("subjects_done") or 0) > 0)
    print(
        f"[ACCOUNTS] Finished {total} account(s): login_ok={ok_logins}/{total}, "
        f"accounts_solved={solved_accts}/{total}, "
        f"subjects={sum(int(r.get('subjects_done') or 0) for r in results)}, "
        f"questions={sum(int(r.get('answered') or 0) for r in results)}",
        flush=True,
    )
    if total > 1:
        lines = [f"Geneo Multi-Account Summary ({total} accounts, login ok {ok_logins}/{total})"]
        for r in results:
            lines.append(
                f"- Account {r.get('account')} ({r.get('user_masked')}): "
                f"{'login OK' if r.get('login_ok') else 'login FAILED'} — {r.get('dashboard_status')}"
            )
        config.send_alert("\n".join(lines))
    return results


def main() -> None:
    config.validate_secrets()
    normal_order = ai_router._provider_sequence(prefer_fast=False)
    fast_order = ai_router._provider_sequence(prefer_fast=True)
    model_counts = []
    if config.GEMINI_KEYS:
        model_counts.append(f"gemini_keys={len(config.GEMINI_KEYS)}")
    if "openrouter" in config.VISION_PROVIDERS:
        model_counts.append(f"openrouter_models={len(config.OPENROUTER_MODELS)}")
    if "cerebras" in config.VISION_PROVIDERS:
        model_counts.append(f"cerebras_models={len(config.CEREBRAS_MODELS)}")
    if "groq" in config.VISION_PROVIDERS:
        model_counts.append(f"groq_models={len(config.GROQ_MODELS)}")
    if config.CUSTOM_AI_NAME in config.VISION_PROVIDERS:
        model_counts.append(f"{config.CUSTOM_AI_NAME}_models={len(config.CUSTOM_AI_MODELS)}")
    if "bypassed" in config.VISION_PROVIDERS:
        model_counts.append(f"bypassed_models={len(config.BYPASSED_MODELS)}")
    print(
        f"[ROUTER] Providers: {' -> '.join(normal_order) or 'none'} | fast: {' -> '.join(fast_order) or 'none'} | "
        f"cross-provider recheck={'on' if config.AI_CROSS_PROVIDER_RECHECK else 'off'} | {', '.join(model_counts)}",
        flush=True,
    )
    if config.CUSTOM_AI_NAME in config.VISION_PROVIDERS and not config.CUSTOM_AI_API_KEY:
        print(
            f"[ROUTER WARN] CUSTOM_AI_API_KEY is empty for provider '{config.CUSTOM_AI_NAME}'. Requests will be sent without "
            "an Authorization header and hosted endpoints (e.g. WireSeal) will reject them with 401 missing_api_key. "
            "Add CUSTOM_AI_API_KEY under Settings -> Secrets and variables -> Actions -> Secrets "
            "(repository secret, not a Variable).",
            flush=True,
        )
    if "bypassed" in config.VISION_PROVIDERS and all(m == "deepseek-v4.1-flash-unlocked-free" for m in config.BYPASSED_MODELS):
        print(
            "[ROUTER WARN] bypassed.sh free-pass model deepseek-v4.1-flash-unlocked-free is text-only and ignores "
            "image input, so it cannot answer vision checks. Set BYPASSED_MODELS (Variables) to a paid vision model "
            "such as deepseek-v4.1-flash-unlocked to use bypassed.sh for screenshots, or rely on another provider.",
            flush=True,
        )
    run_once = "--once" in sys.argv
    force = "--force" in sys.argv or os.environ.get("TEMP_RUN_NOW", "").strip() == "1"
    verify = "--verify" in sys.argv
    supervised = "--supervised" in sys.argv

    # Free-tier minutes guard: skip scheduled (cron) runs once today's Actions run count hits MAX_DAILY_RUNS.
    if run_once and not (force or verify or supervised) and not ai_router.daily_runs_guard():
        print("[GUARD] Minutes guard: today's Actions run count is at the cap; skipping this scheduled run.", flush=True)
        return

    print(
        f"[EFFORT] {'MAX' if config.MAX_EFFORT else 'standard'} | recheck passes {config.MIN_RECHECKS}-{config.MAX_RECHECKS} | "
        f"primary cutoff={'disabled' if config.MAX_EFFORT else f'{config.PRIMARY_CUTOFF_SEC}s'} | "
        f"rush mode={'disabled' if config.MAX_EFFORT else f'after {config.RUSH_THRESHOLD_SEC}s'} | "
        f"assessment budget={config.HARD_LIMIT_MIN}m | "
        f"accounts={len(config.GENEO_ACCOUNTS)} (limit {config.MAX_ACCOUNTS})",
        flush=True,
    )

    ai_ok = True
    ai_info = "skipped"
    if verify:
        print(f"[VERIFY] Running live verification at {config.now_ist().strftime('%Y-%m-%d %H:%M:%S IST')}...", flush=True)
        ai_ok, ai_info = ai_router.verify_ai_providers()
        print(f"[VERIFY] 1/3 AI API Vision: {'PASS' if ai_ok else 'FAIL'} ({ai_info})", flush=True)

    with sync_playwright() as p:
        if run_once or supervised or verify:
            exit_code = 0
            if force or supervised or verify or config.in_active_window():
                try:
                    results = run_all_accounts(p, supervised=supervised, verify=verify)
                    login_ok = bool(results) and all(bool(r.get("login_ok")) for r in results)
                    ok_accts = sum(1 for r in results if r.get("login_ok"))
                    dash_status = "; ".join(
                        f"acct{r.get('account')}={r.get('dashboard_status', 'unknown')}" for r in results
                    ) or "no accounts"
                    # Improvement 4: detect AI-down on EVERY path (scheduled cron runs included, not just
                    # --verify) so a false-green run — the test is still Pending but the job exits 0 — is
                    # reported honestly instead of looking like a pass.
                    ai_runtime_down = any(
                        str(r.get("dashboard_status", "")).lower().startswith("ai unavailable")
                        for r in results
                    )
                    if verify:
                        for r in results:
                            acct_ok = bool(r.get("login_ok"))
                            print(
                                f"[VERIFY] Account {r.get('account')}/{len(results)} Login & Cookie Modal: "
                                f"{'PASS' if acct_ok else 'FAIL'}",
                                flush=True,
                            )
                            print(
                                f"[VERIFY] Account {r.get('account')}/{len(results)} Dashboard Check: "
                                f"{'PASS' if acct_ok else 'FAIL'} ({r.get('dashboard_status', 'unknown')})",
                                flush=True,
                            )
                        print(
                            f"[VERIFY] 2/3 Geneo Login & Cookie Modal: {'PASS' if login_ok else 'FAIL'} "
                            f"(accounts_ok={ok_accts}/{len(results)})",
                            flush=True,
                        )
                        print(
                            f"[VERIFY] 3/3 Dashboard Check: {'PASS' if login_ok else 'FAIL'} ({dash_status})",
                            flush=True,
                        )
                        if ai_runtime_down:
                            print(
                                "[VERIFY] AI providers became unavailable during the run — "
                                "stopped without blind-answering (see 98_ai_unavailable screenshots).",
                                flush=True,
                            )
                    # Improvement 4: annotate each account outcome as a GitHub Actions warning so a run that
                    # made no progress is visible in the Actions UI instead of silently green.
                    for r in results:
                        st = str(r.get("dashboard_status", ""))
                        st_low = st.lower()
                        acct = r.get("account")
                        if not r.get("login_ok"):
                            print(f"::warning::Account {acct} login failed — {st}", flush=True)
                        elif st_low.startswith("ai unavailable"):
                            print(f"::warning::Account {acct} AI unavailable — exam not started/resumed: {st}", flush=True)
                        elif "did not navigate" in st_low:
                            print(f"::warning::Account {acct} card click did not open the test — {st}", flush=True)
                        elif "no pending card" in st_low:
                            print(f"::warning::Account {acct} no pending/resume card found — {st}", flush=True)
                        elif "0 active assessments" in st_low:
                            print(f"::warning::Account {acct} 0 active assessments — nothing to solve — {st}", flush=True)
                        elif "error" in st_low:
                            print(f"::warning::Account {acct} dashboard error — {st}", flush=True)
                    # Improvement 4: honest exit codes on BOTH the cron path and --verify. Non-zero when the
                    # run could not make progress: login failed, or every AI provider was down (exam not
                    # started). Previously the cron path only failed on login, hiding AI-unavailable runs.
                    if ai_runtime_down or not login_ok or (verify and not ai_ok):
                        exit_code = 1
                    print(
                        f"[RESULT] accounts={len(results)} login_ok={ok_accts}/{len(results)} "
                        f"ai_runtime_down={ai_runtime_down} exit_code={exit_code} | {dash_status}",
                        flush=True,
                    )
                except Exception as e:
                    config.send_alert(f"Geneo Runner Error: {e}")
                    raise
            else:
                print(f"[{config.now_ist().strftime('%H:%M:%S')}] Outside active IST window (Mon-Sun 10:00-14:15 IST). Skipping.", flush=True)
            if exit_code:
                sys.exit(exit_code)
            return

        while True:
            if config.in_active_window():
                try:
                    run_all_accounts(p, supervised=False)
                except Exception as e:
                    config.send_alert(f"Geneo Runner Error: {e}")
                time.sleep(config.POLL_SECONDS + random.randint(5, 15))
            else:
                time.sleep(60)


if __name__ == "__main__":
    main()