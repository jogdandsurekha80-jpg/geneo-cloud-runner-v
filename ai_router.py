"""AI router: multi-provider vision routing, provider health tracking, verification, and solving.

Extracted from geneo_runner.py (module split). Conventions:
- Mutable runtime state lives in ``config`` and is ALWAYS accessed as ``config.<NAME>``
  (never ``from config import <NAME>``), so key rotation, cooldowns, dead-model tracking
  and discovery flags stay shared across modules.
- Prompt strings live in ``prompts`` and are accessed as ``prompts.<NAME>``.
- Imports: config, prompts, the existing google-genai package, and stdlib only.
  This module must NOT import browser or geneo_runner.
"""
import base64
import json
import os
import re
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import timezone

import config
import prompts

from google import genai
from google.genai import types


# Prefix prepended to the DeepSeek prompt on the independent second-verification pass.
_DEEPSEEK_RECHECK_PREFIX = (
    "Perform an INDEPENDENT second verification from scratch. "
    "Audit negations, grammar, signs, and every option 1-4.\n"
)


def _build_daily_runs_url(repo: str, since_iso_utc: str) -> str:
    """Percent-encoded GitHub Actions runs query for the daily minutes guard.

    Fixes the original hand-concatenated ``?created>={since}`` string: the unencoded
    ``>=`` made GitHub ignore the date filter and count all lifetime runs.
    """
    qs = urllib.parse.urlencode({"created": f">={since_iso_utc}", "per_page": 1})
    return f"https://api.github.com/repos/{repo}/actions/runs?{qs}"


# ---------------- PROVIDER ORDERING AND STATE ----------------


def _provider_sequence(prefer_fast: bool = False) -> list[str]:
    """Configured providers in priority order; unlisted configured providers are appended as extra fallbacks."""
    raw_order = config.AI_PROVIDER_ORDER_FAST if prefer_fast else config.AI_PROVIDER_ORDER
    result: list[str] = []
    for token in raw_order:
        name = config.CUSTOM_AI_NAME if token == "custom" else token
        if name in config.VISION_PROVIDERS and name not in result:
            result.append(name)
    for name in config.VISION_PROVIDERS:
        if name not in result:
            result.append(name)
    return result


def _provider_from_label(label: str) -> str:
    """Maps a router model label ('provider:model' or bare Gemini model) back to its provider name."""
    if not label:
        return ""
    if ":" in label:
        return label.split(":", 1)[0]
    return "gemini"


def _model_key(provider: str, model: str) -> str:
    return f"{provider}:{model}"


def _disable_provider(provider: str, reason: str) -> None:
    if provider not in config.DISABLED_PROVIDERS:
        config.DISABLED_PROVIDERS[provider] = reason
        print(f"[ROUTER] Disabled provider {provider} for this run: {reason[:160]}", flush=True)


def _mark_provider_down(provider: str, seconds: int, reason: str = "") -> None:
    if seconds <= 0:
        return
    until = time.time() + seconds
    if until > config.PROVIDER_COOLDOWN_UNTIL.get(provider, 0.0):
        config.PROVIDER_COOLDOWN_UNTIL[provider] = until
    print(
        f"[ROUTER] Cooling down provider {provider} for {seconds}s"
        + (f": {reason[:140]}" if reason else ""),
        flush=True,
    )


def _is_provider_ready(provider: str) -> bool:
    if provider in config.DISABLED_PROVIDERS:
        return False
    return time.time() >= config.PROVIDER_COOLDOWN_UNTIL.get(provider, 0.0)


def _mark_model_dead(provider: str, model: str) -> None:
    config.DEAD_PROVIDER_MODELS.add(_model_key(provider, model))
    if provider == "gemini":
        config.DEAD_MODELS.add(model)


def _mark_model_cooldown(provider: str, model: str, seconds: int, reason: str = "") -> None:
    if seconds <= 0:
        return
    key = _model_key(provider, model)
    until = time.time() + seconds
    if until > config.MODEL_COOLDOWN_UNTIL.get(key, 0.0):
        config.MODEL_COOLDOWN_UNTIL[key] = until
    print(
        f"[ROUTER] Cooling down {key} for {seconds}s"
        + (f": {reason[:120]}" if reason else ""),
        flush=True,
    )


def _is_model_ready(provider: str, model: str) -> bool:
    if _model_key(provider, model) in config.DEAD_PROVIDER_MODELS:
        return False
    if provider == "gemini" and model in config.DEAD_MODELS:
        return False
    return time.time() >= config.MODEL_COOLDOWN_UNTIL.get(_model_key(provider, model), 0.0)


# ---------------- GEMINI KEY POOL AND CLIENT ----------------


def current_gemini_key() -> str:
    if config.GEMINI_KEYS:
        return config.GEMINI_KEYS[config.GEMINI_KEY_INDEX % len(config.GEMINI_KEYS)]
    return config.GEMINI_API_KEY


def rotate_gemini_key() -> None:
    """Round-robin to the next key in the pool (used on 429/RESOURCE_EXHAUSTED)."""
    if len(config.GEMINI_KEYS) > 1:
        config.GEMINI_KEY_INDEX = (config.GEMINI_KEY_INDEX + 1) % len(config.GEMINI_KEYS)
        config.client = None


def get_client(api_version: str = ""):
    api_key = current_gemini_key()
    if api_version:
        config.API_VERSION_USED = api_version
        return genai.Client(api_key=api_key, http_options={"api_version": api_version})
    if config.client is None:
        config.client = genai.Client(api_key=api_key)
    return config.client


# ---------------- PARSING AND MODEL DISCOVERY ----------------


# Model-name filter tokens for _list_usable_models. Kept module-local: config.py does not
# export this constant and this module is its only consumer.
EXCLUDED_MODEL_TOKENS = (
    "embedding", "embed", "tts", "imagen", "veo", "aqa", "robotics",
    "computer-use", "audio", "live", "-image", "image-", "bisect",
    "learnlm", "gemma", "medgemma", "translate", "transcribe", "omni",
)


def parse_json_object(raw_text: str) -> tuple[dict | None, str]:
    """Parses JSON, unwraps single-element lists like [{"status": "ok"}], and tolerates code fences/prose."""
    text = (raw_text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I).strip()
    try:
        parsed = json.loads(raw)
    except Exception:
        parsed = None
        decoder = json.JSONDecoder()
        idx = 0
        while True:
            start = raw.find("{", idx)
            if start == -1:
                break
            try:
                candidate, end = decoder.raw_decode(raw[start:])
            except Exception:
                idx = start + 1
                continue
            if isinstance(candidate, dict):
                parsed = candidate
                raw = raw[start:start + end]
                break
            idx = start + 1
        if parsed is None:
            raise
    if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
        parsed = parsed[0]
    if isinstance(parsed, dict):
        return parsed, raw
    return None, raw


def _normalize_model_name(raw_name: str) -> str:
    name = (raw_name or "").strip()
    return name[len("models/"):] if name.startswith("models/") else name


def _model_version(name: str) -> float:
    m = re.search(r"gemini-(\d+(?:\.\d+)?)", name.lower())
    return float(m.group(1)) if m else 0.0


def _rank_model(name: str, prefer_lite: bool) -> tuple:
    nl = name.lower()
    ver = _model_version(nl)
    is_lite = ("flash-lite" in nl) or ("lite" in nl)
    is_flash = "flash" in nl
    is_pro = "pro" in nl
    is_helium = "helium" in nl
    is_hydrogen = "hydrogen" in nl
    is_preview = ("preview" in nl) or ("-exp" in nl) or ("experimental" in nl)
    is_latest_alias = nl.endswith("-latest")

    if prefer_lite:
        if is_flash and is_lite:
            tier = 4
        elif is_flash:
            tier = 3
        elif is_helium or is_hydrogen:
            tier = 2
        else:
            tier = 1
    else:
        if is_helium:
            tier = 6
        elif is_hydrogen:
            tier = 5
        elif is_flash and not is_lite:
            tier = 4
        elif is_flash and is_lite:
            tier = 3
        elif is_pro:
            tier = 2
        else:
            tier = 1

    # Prefer higher tier, newer version, explicit version over -latest alias, stable over preview/exp
    return (tier, ver, 0 if is_latest_alias else 1, 0 if is_preview else 1, name)


def _list_usable_models(api_client) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for m in api_client.models.list():
        raw_name = getattr(m, "name", "") or ""
        name = _normalize_model_name(raw_name)
        nl = name.lower()
        if not name or not nl.startswith("gemini") or name in seen:
            continue
        if any(tok in nl for tok in EXCLUDED_MODEL_TOKENS):
            continue
        actions = getattr(m, "supported_actions", None)
        if actions is None:
            actions = getattr(m, "supported_generation_methods", None)
        if actions is not None and not any("generatecontent" in str(a).lower() for a in actions):
            continue
        seen.add(name)
        names.append(name)
    return names


def ensure_models_discovered(force_refresh: bool = False) -> tuple[list[str], list[str]]:
    """Auto-discovers live generateContent Gemini models available to this API key."""
    if config.DISCOVERED_DONE and not force_refresh:
        return config.DISCOVERED_PRIMARY, config.DISCOVERED_FAST

    found: list[str] = []
    try:
        found = _list_usable_models(get_client())
    except Exception as e:
        print(f"[MODELS WARN] default ListModels failed: {str(e)[:160]}", flush=True)

    # If default API version returned nothing usable, fall back to v1beta
    if not found:
        try:
            beta_client = get_client(api_version="v1beta")
            found = _list_usable_models(beta_client)
            if found:
                config.client = beta_client
                print("[MODELS] Switched to API version v1beta.", flush=True)
        except Exception as e:
            print(f"[MODELS WARN] v1beta ListModels failed: {str(e)[:160]}", flush=True)

    config.DISCOVERED_PRIMARY = sorted(found, key=lambda n: _rank_model(n, prefer_lite=False), reverse=True)
    config.DISCOVERED_FAST = sorted(found, key=lambda n: _rank_model(n, prefer_lite=True), reverse=True)
    config.DISCOVERED_DONE = True

    if config.DISCOVERED_PRIMARY:
        print(f"[MODELS] Auto-discovered {len(config.DISCOVERED_PRIMARY)} usable model(s); top candidates: {config.DISCOVERED_PRIMARY[:6]}", flush=True)
    else:
        print("[MODELS WARN] ListModels returned 0 usable Gemini models.", flush=True)
    return config.DISCOVERED_PRIMARY, config.DISCOVERED_FAST


def get_configured_models(prefer_fast: bool = False) -> list[str]:
    if prefer_fast:
        ordered = [config.VERIFIED_FAST, config.MODEL_FAST, config.VERIFIED_PRIMARY, config.MODEL_PRIMARY, config.MODEL_FALLBACK]
    else:
        ordered = [config.VERIFIED_PRIMARY, config.MODEL_PRIMARY, config.MODEL_FALLBACK, config.VERIFIED_FAST, config.MODEL_FAST]
    result: list[str] = []
    for m in ordered:
        nm = _normalize_model_name(m)
        if nm and nm not in config.DEAD_MODELS and nm not in result:
            result.append(nm)
    return result


def get_candidate_models(prefer_fast: bool = False, include_discovered: bool = True) -> list[str]:
    ordered = get_configured_models(prefer_fast=prefer_fast)
    if include_discovered:
        disc_primary, disc_fast = ensure_models_discovered()
        # Try flash-lite models ahead of heavy flash models to avoid 503 high-demand spikes
        ordered = ordered + disc_fast + disc_primary

    result: list[str] = []
    for m in ordered:
        nm = _normalize_model_name(m)
        if nm and nm not in config.DEAD_MODELS and nm not in result:
            result.append(nm)
    return result


# ---------------- DAILY RUNS GUARD ----------------


def daily_runs_guard() -> bool:
    """Free-tier minutes guard: skips the run when today's Actions run count is at/over config.MAX_DAILY_RUNS.
    Only active when GITHUB_REPOSITORY + GITHUB_TOKEN are present (i.e. inside Actions)."""
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("GITHUB_TOKEN", "").strip() or os.environ.get("GH_TOKEN", "").strip()
    if not repo or not token:
        return True
    try:
        ist_midnight = config.now_ist().replace(hour=0, minute=0, second=0, microsecond=0)
        since = ist_midnight.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        url = _build_daily_runs_url(repo, since)
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "geneo-cloud-runner",
        })
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8"))
        count = int(data.get("total_count", 0))
    except Exception as e:
        print(f"[GUARD WARN] Daily run count failed: {str(e)[:140]} — allowing run.", flush=True)
        return True
    if count >= config.MAX_DAILY_RUNS:
        print(f"[GUARD] Minutes guard: {count} runs today >= {config.MAX_DAILY_RUNS} cap. Skipping.", flush=True)
        return False
    return True


# ---------------- VERIFICATION AND PREFLIGHT ----------------


def make_tiny_png(width: int = 32, height: int = 32) -> bytes:
    """Pure-stdlib valid RGB PNG generator (no Pillow needed on GitHub Actions)."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    row = b"\x00" + (b"\xff\xff\xff" * width)
    idat = zlib.compress(row * height)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def make_verify_png(width: int = 64, height: int = 64) -> bytes:
    """4-quadrant color test image (TL red, TR green, BL blue, BR yellow) to prove real vision support."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    half_w, half_h = width // 2, height // 2
    top = b"\xff\x1e\x1e" * half_w + b"\x1e\xb4\x3c" * (width - half_w)
    bottom = b"\x1e\x50\xdc" * half_w + b"\xf0\xd2\x1e" * (width - half_w)
    rows = [b"\x00" + (top if y < half_h else bottom) for y in range(height)]
    idat = zlib.compress(b"".join(rows))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


# Verification smoke-test prompt. Kept module-local: prompts.py exports the solver prompts
# only; this module is the sole consumer.
VERIFY_SMOKE_PROMPT = (
    'Verification smoke test. Look at the attached image (four colored quadrants). Return ONLY a single JSON object '
    '(not an array): {"status": "ok", "top_left": "<color>", "bottom_right": "<color>"}'
)


def _verify_response_ok(parsed: object) -> bool:
    """Requires correct visual answers, so text-only models that ignore the screenshot cannot pass verification."""
    if not isinstance(parsed, dict):
        return False
    if str(parsed.get("status", "")).strip().lower() != "ok":
        return False
    top_left = str(parsed.get("top_left", "")).strip().lower()
    bottom_right = str(parsed.get("bottom_right", "")).strip().lower()
    return top_left == "red" and bottom_right == "yellow"


def _is_gemini_auth_error(text: str) -> bool:
    low = (text or "").lower()
    return any(t in low for t in (
        "401", "403", "api_key_invalid", "api key not valid", "invalid api key",
        "permission_denied", "unauthenticated",
    ))


def _clear_gemini_dead_models() -> None:
    config.DEAD_MODELS.clear()
    for key in [k for k in config.DEAD_PROVIDER_MODELS if k.startswith("gemini:")]:
        config.DEAD_PROVIDER_MODELS.discard(key)


def _smoke_test_model(api_client, model_name: str, png_bytes: bytes) -> tuple[bool, str, bool]:
    """Returns (ok, info_or_err, is_404)."""
    t0 = time.time()
    try:
        resp = api_client.models.generate_content(
            model=model_name,
            contents=[
                types.Part.from_bytes(data=png_bytes, mime_type="image/png"),
                VERIFY_SMOKE_PROMPT,
            ],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.0,
            ),
        )
        ms = int((time.time() - t0) * 1000)
        parsed, raw = parse_json_object(resp.text or "")
        if _verify_response_ok(parsed):
            compact = json.dumps(parsed, separators=(",", ":"))
            return True, f"provider=gemini, model={model_name}, latency={ms}ms, resp={compact[:80]}", False
        return False, f"gemini:{model_name}: vision verification failed (wrong JSON or cannot read image colors): {raw[:100]}", False
    except Exception as e:
        err = f"gemini:{model_name}: {str(e)[:220]}"
        is_404 = ("404" in err) or ("NOT_FOUND" in err) or ("not found" in err.lower()) or ("no longer available" in err.lower())
        return False, err, is_404


def verify_gemini_api() -> tuple[bool, str]:
    """Tests configured model first (fast path), then falls back to ListModels auto-discovery."""
    if not config.GEMINI_KEYS:
        return False, "no Gemini key configured"
    if not _is_provider_ready("gemini"):
        return False, config.DISABLED_PROVIDERS.get("gemini", "gemini cooling down")
    png_bytes = make_verify_png()
    last_err = "no models configured"

    for pass_idx, api_ver in enumerate(("default", "v1beta")):
        if pass_idx == 1 and config.API_VERSION_USED == "v1beta":
            break
        if api_ver == "v1beta":
            try:
                config.client = get_client(api_version="v1beta")
                _clear_gemini_dead_models()
                ensure_models_discovered(force_refresh=True)
            except Exception as e:
                last_err = f"v1beta init failed: {str(e)[:160]}"
                break

        api_client = get_client()
        # Fast path: test configured primary model directly before calling ListModels
        tried: set[str] = set()
        saw_non_404 = False
        for include_disc in (False, True):
            candidates = get_candidate_models(prefer_fast=False, include_discovered=include_disc)
            for model_name in candidates:
                if model_name in tried or len(tried) >= 5 or not _is_model_ready("gemini", model_name):
                    continue
                tried.add(model_name)
                ok, info, is_404 = _smoke_test_model(api_client, model_name, png_bytes)
                if ok:
                    config.VERIFIED_PRIMARY = model_name
                    return True, f"{info}, api={config.API_VERSION_USED}"

                last_err = info
                print(f"[VERIFY WARN] {info}", flush=True)
                if _is_gemini_auth_error(info):
                    _disable_provider("gemini", info)
                    return False, info
                if is_404:
                    _mark_model_dead("gemini", model_name)
                else:
                    saw_non_404 = True

        # Only retry v1beta if default pass had 0 models or only 404s (avoid double 503 stalls)
        if saw_non_404:
            break

    return False, last_err


def verify_openai_provider(provider: str, png_bytes: bytes, max_models: int = 3) -> tuple[bool, str]:
    """Smoke-tests up to max_models for one OpenAI-compatible provider; first valid JSON answer passes."""
    spec = config.VISION_PROVIDERS.get(provider)
    if not spec or spec.get("kind") != "openai":
        return False, "not configured"
    last_err = "no models configured"
    tried = 0
    for model in spec["models"]:
        if tried >= max_models:
            break
        if not _is_model_ready(provider, model):
            continue
        tried += 1
        t0 = time.time()
        try:
            parsed = _openai_vision_call(
                spec["base_url"], spec["api_key"], model, VERIFY_SMOKE_PROMPT, png_bytes,
                temperature=0.0, timeout=min(config.AI_REQUEST_TIMEOUT, 60),
            )
        except Exception as e:
            last_err = f"{provider}:{model}: {str(e)[:220]}"
            print(f"[VERIFY WARN] {last_err}", flush=True)
            _handle_provider_error(provider, model, e)
            if not _is_provider_ready(provider):
                break
            continue
        ms = int((time.time() - t0) * 1000)
        if _verify_response_ok(parsed):
            compact = json.dumps(parsed, separators=(",", ":"))
            return True, f"provider={provider}, model={model}, latency={ms}ms, resp={compact[:80]}"
        last_err = (
            f"{provider}:{model}: vision verification failed (wrong JSON or cannot read image colors): "
            f"{json.dumps(parsed, separators=(',', ':'))[:100] if parsed is not None else 'no JSON'}"
        )
        print(f"[VERIFY WARN] {last_err}", flush=True)
        _mark_model_cooldown(provider, model, config.AI_MODEL_COOLDOWN_SEC, "verification failed")
    return False, last_err


def verify_ai_providers(stop_on_first_success: bool = False) -> tuple[bool, str]:
    """Smoke-tests configured AI providers; verification passes if at least one works.

    stop_on_first_success=True is used by the pre-START preflight so a healthy primary provider
    costs only one quick smoke call before clicking START/RESUME TEST.
    """
    png_bytes = make_verify_png()
    configured = _provider_sequence(prefer_fast=False)
    parts: list[str] = []
    working = 0
    for provider in configured:
        if not _is_provider_ready(provider):
            reason = config.DISABLED_PROVIDERS.get(provider, "cooling down")
            parts.append(f"{provider}=SKIP({reason[:80]})")
            continue
        if provider == "gemini":
            ok, info = verify_gemini_api()
        else:
            ok, info = verify_openai_provider(provider, png_bytes)
        if ok:
            working += 1
            parts.append(f"{provider}=PASS ({info})")
            if stop_on_first_success:
                parts.append("stopped after first working provider")
                break
        else:
            parts.append(f"{provider}=FAIL ({info[:160]})")
    summary = f"working={working}/{len(configured)} | " + " ; ".join(parts) if configured else "no AI providers configured"
    return working > 0, summary


def preflight_ai_providers(attempts: int = 3, retry_wait_sec: float = 25.0) -> tuple[bool, str]:
    """Pre-START gate: True once at least one configured vision provider answers a smoke-test image.

    Called before clicking START/RESUME TEST so a timed exam is never started/resumed while every
    vision provider is unavailable (the runner never blind-answers a real exam).

    Improvement 2: retries up to `attempts` times, waiting `retry_wait_sec` between tries, so a
    transient 429/5xx or a provider still inside its config.AI_PROVIDER_COOLDOWN_SEC window gets another
    chance before the exam is abandoned. Each retry re-runs the full readiness check, so a cooling
    provider is only re-tested once its cooldown has expired.
    """
    ok, info = False, "preflight not attempted"
    for attempt in range(1, max(1, attempts) + 1):
        if attempt > 1:
            ready = [p for p in _provider_sequence(prefer_fast=False) if _is_provider_ready(p)]
            print(
                f"[PREFLIGHT] Retry {attempt}/{attempts} in {retry_wait_sec:.0f}s — ready providers: "
                f"{', '.join(ready) or 'none ready (cooling/not configured)'} | last: {info[:140]}",
                flush=True,
            )
            time.sleep(retry_wait_sec)
        try:
            ok, info = verify_ai_providers(stop_on_first_success=True)
        except Exception as e:
            ok, info = False, f"preflight error: {str(e)[:180]}"
        if ok:
            if attempt > 1:
                print(f"[PREFLIGHT] PASS on attempt {attempt}/{attempts}.", flush=True)
            return True, info
    return False, info


# ---------------- ANSWER PARSING AND EXCEPTIONS ----------------


def _extract_confidence(parsed: dict) -> float:
    raw = parsed.get("confidence", 0.85)
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val > 1.0:
            val = val / 100.0
        return max(0.0, min(1.0, val))
    s = str(raw).strip().lower()
    if s in ("high", "very high", "certain", "sure"):
        return 0.95
    if s in ("medium", "moderate"):
        return 0.75
    if s in ("low", "uncertain"):
        return 0.50
    try:
        val = float(re.sub(r"[^0-9.]", "", s))
        return max(0.0, min(1.0, val / 100.0 if val > 1.0 else val))
    except Exception:
        return 0.85


def normalize_true_false_answer(answer, answer_text: str = "") -> str:
    """Maps True/False answers (words, T/F, 1/2, A/B, yes/no) to 'true'/'false' ('' if unknown)."""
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


def _canonical_answer_key(parsed: dict, ui_type: str = "") -> tuple:
    qtype = (ui_type or parsed.get("type") or "mcq_single").strip().lower()
    raw_answers = parsed.get("answers") or []
    if not isinstance(raw_answers, list):
        raw_answers = [raw_answers]
    if qtype == "mcq_single":
        if not raw_answers:
            return ()
        return (config.normalize_option_token(str(raw_answers[0]))[0],)
    if qtype == "mcq_multi":
        toks = sorted({config.normalize_option_token(str(a))[0] for a in raw_answers if str(a).strip()})
        return tuple(toks)
    if qtype == "true_false":
        if not raw_answers:
            return ()
        raw_texts = parsed.get("answer_texts") or []
        if not isinstance(raw_texts, list):
            raw_texts = [raw_texts]
        txt = str(raw_texts[0]) if raw_texts else ""
        norm = normalize_true_false_answer(str(raw_answers[0]), txt)
        return (norm or str(raw_answers[0]).strip().lower(),)
    return tuple(re.sub(r"\s+", " ", str(a).strip().lower()) for a in raw_answers if str(a).strip())


class AIProviderError(Exception):
    """HTTP/response error from an OpenAI-compatible provider (status/body kept for routing decisions)."""

    def __init__(self, message: str, status: int | None = None, body: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body


class VisionIgnoredError(Exception):
    """The model replied that it did not receive/could not see the attached image (text-only model)."""


class AIUnavailableError(RuntimeError):
    """Every configured vision provider failed; the runner refuses to blind-answer and stops the solve."""

    def __init__(self, message: str, answered: int = 0, modals_cleared: int = 0):
        super().__init__(message)
        self.answered = answered
        self.modals_cleared = modals_cleared


# ---------------- DEEPSEEK TEXT SOLVER ----------------


def _deepseek_chat(prompt: str, temperature: float = 0.0, recheck: bool = False) -> str:
    """Calls DeepSeek's OpenAI-compatible chat completions endpoint and returns the message content."""
    if recheck:
        prompt = _DEEPSEEK_RECHECK_PREFIX + prompt
        temperature = 0.15
    if not config.DEEPSEEK_API_KEY or not config.DEEPSEEK_CHAT_URL:
        raise AIProviderError("config.DEEPSEEK_API_KEY is not configured")
    payload = {
        "model": config.DEEPSEEK_MODEL,
        "temperature": temperature,
        "stream": False,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": "You are a strict CBSE Class 10 examiner. Reply with one JSON object only."},
            {"role": "user", "content": prompt},
        ],
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {config.DEEPSEEK_API_KEY}",
    }
    req = urllib.request.Request(config.DEEPSEEK_CHAT_URL, data=json.dumps(payload).encode("utf-8"), headers=headers)
    with urllib.request.urlopen(req, timeout=config.DEEPSEEK_TIMEOUT) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    try:
        data = json.loads(raw)
    except Exception as e:
        raise AIProviderError(f"invalid JSON response: {raw[:200]}") from e
    choices = data.get("choices") if isinstance(data, dict) else None
    if not choices:
        raise AIProviderError(f"no choices in response: {raw[:200]}")
    msg = choices[0].get("message") or {}
    content = msg.get("content")
    if isinstance(content, list):
        content = "".join(str(p.get("text") or p.get("content") or "") if isinstance(p, dict) else str(p) for p in content)
    return content if isinstance(content, str) else ""


def solve_with_deepseek(question_text: str, ui_type: str, temperature: float = 0.0, recheck: bool = False) -> dict | None:
    """Solves a text-only question with DeepSeek (no screenshot).

    Returns {"need_vision": True} when the model says the screen/diagram/equation must be seen,
    the standard answer dict (reasoning/type/answers/answer_texts/confidence) on success,
    or None when DeepSeek is unavailable or fails (caller falls back to Gemini Vision).
    """
    if not config.DEEPSEEK_API_KEY:
        return None
    text = (question_text or "").strip()
    if not text:
        return None
    prompt = prompts.DEEPSEEK_SOLVER_PROMPT.format(
        ui_type=(ui_type or "unknown"),
        question_text=text[:8000],
    )
    try:
        content = _deepseek_chat(prompt, temperature=temperature, recheck=recheck)
        if not content.strip():
            print("[ROUTER WARN] DeepSeek returned an empty response; falling back to Gemini Vision", flush=True)
            return None
        parsed, _ = parse_json_object(content)
        if not isinstance(parsed, dict):
            print("[ROUTER WARN] DeepSeek returned non-JSON output; falling back to Gemini Vision", flush=True)
            return None
        need_vision = parsed.get("need_vision")
        if need_vision is True or str(need_vision).strip().lower() in ("true", "yes", "1"):
            return {"need_vision": True}
        raw_answers = parsed.get("answers")
        if raw_answers is None:
            answers: list[str] = []
        elif isinstance(raw_answers, list):
            answers = [str(a).strip() for a in raw_answers if str(a).strip()]
        else:
            answers = [str(raw_answers).strip()] if str(raw_answers).strip() else []
        if not answers:
            print("[ROUTER WARN] DeepSeek returned no answers; falling back to Gemini Vision", flush=True)
            return None
        raw_texts = parsed.get("answer_texts")
        if isinstance(raw_texts, list):
            answer_texts = [str(t).strip() for t in raw_texts if str(t).strip()]
        elif raw_texts:
            answer_texts = [str(raw_texts).strip()]
        else:
            answer_texts = []
        qtype = str(parsed.get("type") or ui_type or "mcq_single").strip().lower()
        if qtype not in ("mcq_single", "mcq_multi", "true_false", "text"):
            qtype = (ui_type or "mcq_single").strip().lower()
        effective_type = (ui_type or qtype or "mcq_single").strip().lower()
        if effective_type == "mcq_single" and len(answers) != 1:
            print(f"[ROUTER WARN] DeepSeek returned {len(answers)} answers for MCQ Single; using Gemini Vision", flush=True)
            return None
        if effective_type == "true_false" and len(answers) != 1:
            print(f"[ROUTER WARN] DeepSeek returned {len(answers)} answers for True/False; using Gemini Vision", flush=True)
            return None
        return {
            "reasoning": str(parsed.get("reasoning") or ""),
            "type": qtype,
            "answers": answers,
            "answer_texts": answer_texts,
            "confidence": _extract_confidence(parsed),
            "need_vision": False,
        }
    except Exception as e:
        print(f"[ROUTER WARN] DeepSeek request failed: {str(e)[:200]}", flush=True)
        return None


# ---------------- VISION CALLERS ----------------


_MISSING_IMAGE_PATTERNS = (
    re.compile(r"\bno\s+(?:image|screenshot|picture|photo)\s+(?:(?:was|is|has\s+been)\s+)?(?:attached|provided|included|sent|given|shown|visible|received|present|available|supplied|uploaded|shared)\b", re.I),
    re.compile(r"\b(?:image|screenshot|picture|photo)\b[^.\n]{0,30}\b(?:not|wasn't|isn't|was not|is not)\s+(?:attached|provided|included|sent|given|visible|available|received|supplied|uploaded|found)\b", re.I),
    re.compile(r"\b(?:image|screenshot|picture|photo)\s+(?:(?:was|is)\s+)?(?:omitted|unavailable|ignored)\b", re.I),
    re.compile(r"\b(?:image|screenshot|picture|photo)\s+(?:(?:was|is)\s+)?missing\b(?=\s*(?:[.,;:!?\n]|from\b|$))", re.I),
    re.compile(r"\b(?:can't|cannot|can not|unable to|not able to)\s+(?:see|view|inspect|read|access|open)\s+(?:the\s+|any\s+|an?\s+)?(?:image|screenshot|picture|photo|attachment)\b", re.I),
    re.compile(r"\b(?:didn't|did not|don't|do not)\s+(?:receive|get|see)\s+(?:an?\s+|the\s+|any\s+)?(?:image|screenshot|picture|photo|attachment)\b", re.I),
    re.compile(r"\bno\s+(?:image|screenshot|picture|photo)\s+(?:data|input|content)\b", re.I),
)


def _looks_like_missing_image_notice(text: str) -> bool:
    """Detects replies like 'no image attached' / 'image omitted' from text-only models."""
    sample = (text or "")[:4000]
    return any(rx.search(sample) for rx in _MISSING_IMAGE_PATTERNS)


def _openai_vision_call(
    base_url: str,
    api_key: str,
    model: str,
    prompt: str,
    png_bytes: bytes,
    temperature: float = 0.0,
    timeout: float | None = None,
) -> dict | None:
    """OpenAI-compatible chat-completions vision call (OpenRouter / Cerebras / Groq / custom provider)."""
    b64 = base64.b64encode(png_bytes).decode("ascii")
    payload = {
        "model": model,
        "temperature": temperature,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
            ],
        }],
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(base_url, data=json.dumps(payload).encode("utf-8"), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout if timeout is not None else config.AI_REQUEST_TIMEOUT) as r:
            raw = r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", errors="replace")[:1000]
        except Exception:
            pass
        detail = body.strip() or str(e)
        raise AIProviderError(f"HTTP {e.code}: {detail[:300]}", status=e.code, body=body) from e

    try:
        data = json.loads(raw)
    except Exception as e:
        raise AIProviderError(f"invalid JSON response: {raw[:200]}") from e
    if not isinstance(data, dict):
        raise AIProviderError(f"unexpected response: {raw[:200]}")
    choices = data.get("choices") or []
    if not choices:
        err = data.get("error")
        err_msg = ""
        if isinstance(err, dict):
            err_msg = str(err.get("message") or err)
        elif err:
            err_msg = str(err)
        raise AIProviderError(f"no choices in response: {err_msg[:240]}" if err_msg else "no choices in response")
    msg = choices[0].get("message") or {}
    text = msg.get("content")
    if isinstance(text, list):  # some providers return content parts
        text = "".join(
            str(p.get("text") or p.get("content") or "") if isinstance(p, dict) else str(p)
            for p in text
        )
    reasoning = msg.get("reasoning_content") or msg.get("reasoning") or msg.get("reasoning_details") or ""
    if isinstance(reasoning, list):
        reasoning = " ".join(str(x) for x in reasoning)
    # Text-only models sometimes return JSON answers while their reasoning admits the image was missing.
    # Reject those guesses so the router switches to the next (vision-capable) provider instead of trusting them.
    signal = f"{reasoning}\n{text if isinstance(text, str) else ''}"
    if _looks_like_missing_image_notice(signal):
        raise VisionIgnoredError(f"model says it did not see the image: {reasoning or text}"[:240])
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        parsed, _ = parse_json_object(text)
    except Exception:
        return None
    return parsed


def _extract_retry_after_seconds(body: str) -> int:
    """Reads a server-provided retry_after (seconds) from an error body, e.g. WireSeal's JSON field."""
    m = re.search(r'"retry_after"\s*:\s*(\d{1,4})', body or "")
    if not m:
        m = re.search(r'retry after\s+(\d{1,4})\s*s', body or "", re.I)
    return int(m.group(1)) if m else 0


def _handle_provider_error(provider: str, model: str, err: Exception) -> None:
    """Classifies a provider failure and updates provider/model health so the router moves on quickly."""
    if not isinstance(err, AIProviderError):
        # Network timeout / connection reset / DNS failure -> provider temporarily unavailable.
        _mark_provider_down(provider, config.AI_PROVIDER_COOLDOWN_SEC, str(err))
        return
    status = err.status
    body_l = (err.body or "").lower()
    retry_after = _extract_retry_after_seconds(err.body or "")

    auth_markers = (
        "invalid api key", "incorrect api key", "invalid_api_key", "unauthorized",
        "authentication", "permission_denied", "api key not valid",
    )
    model_markers = (
        "model_not_found", "model not found", "does not exist", "no endpoints found",
        "not a valid model", "unknown model", "invalid model", "no such model", "not found",
        "combo_not_found", "combo not found",
    )
    billing_markers = (
        "insufficient credit", "insufficient_quota", "insufficient balance",
        "out of credits", "payment required", "billing",
    )
    rate_markers = (
        "rate limit", "rate_limit", "quota", "too many requests",
        "resource_exhausted", "exceeded", "limit reached",
    )

    if status in (401, 403) or any(t in body_l for t in auth_markers):
        scope_markers = ("model_not_allowed", "model not allowed", "not allowed to use", "model allowlist", "allowlist")
        if status == 403 and any(t in body_l for t in scope_markers) and not any(t in body_l for t in auth_markers):
            _mark_model_dead(provider, model)
            print(f"[ROUTER] Model blocked by key scope/allowlist: {provider}:{model} ({str(err)[:120]})", flush=True)
            return
        _disable_provider(provider, str(err))
        return
    if status == 402 or any(t in body_l for t in billing_markers):
        _disable_provider(provider, f"billing/quota: {str(err)[:130]}")
        return
    if status == 404 or any(t in body_l for t in model_markers):
        _mark_model_dead(provider, model)
        print(f"[ROUTER] Model unavailable/retired: {provider}:{model} ({str(err)[:120]})", flush=True)
        return
    if status == 429 or any(t in body_l for t in rate_markers):
        if "per-day" in body_l or "per day" in body_l or "daily" in body_l:
            _disable_provider(provider, f"daily quota/limit: {str(err)[:130]}")
        elif "all_provider_routes_rate_limited" in body_l or "all connected routes" in body_l:
            secs = min(retry_after, config.AI_PROVIDER_COOLDOWN_SEC) if retry_after else config.AI_PROVIDER_COOLDOWN_SEC
            _mark_provider_down(provider, secs, f"all routes rate-limited: {str(err)[:110]}")
        else:
            secs = min(retry_after, config.AI_MODEL_COOLDOWN_SEC) if retry_after else config.AI_MODEL_COOLDOWN_SEC
            _mark_model_cooldown(provider, model, secs, f"rate limited: {str(err)[:110]}")
        return
    if status in (400, 422) or status == 413:
        if "zdr_route_unavailable" in body_l or "zdr_online_conflict" in body_l:
            _mark_model_dead(provider, model)
            print(f"[ROUTER] Model route unavailable (ZDR/combo config): {provider}:{model} ({str(err)[:120]})", flush=True)
        elif any(t in body_l for t in ("image", "vision", "multimodal", "modality", "unsupported", "content type")):
            _mark_model_dead(provider, model)
            print(f"[ROUTER] Model cannot handle vision/payload: {provider}:{model} ({str(err)[:120]})", flush=True)
        else:
            _mark_model_cooldown(provider, model, config.AI_MODEL_COOLDOWN_SEC, f"bad request: {str(err)[:110]}")
        return
    if status is not None and status >= 500:
        secs = min(retry_after, config.AI_PROVIDER_COOLDOWN_SEC) if retry_after else config.AI_PROVIDER_COOLDOWN_SEC
        _mark_provider_down(provider, secs, str(err))
        return
    # Unknown HTTP error: cool provider down briefly instead of hammering it.
    _mark_provider_down(provider, config.AI_PROVIDER_COOLDOWN_SEC, str(err))


def _openai_provider_vision_call(provider: str, prompt: str, png_bytes: bytes, temperature: float = 0.0) -> tuple[dict | None, str]:
    spec = config.VISION_PROVIDERS.get(provider)
    if not spec or spec.get("kind") != "openai" or not _is_provider_ready(provider):
        return None, ""
    for model in spec["models"]:
        if not _is_model_ready(provider, model):
            continue
        try:
            parsed = _openai_vision_call(spec["base_url"], spec["api_key"], model, prompt, png_bytes, temperature)
        except VisionIgnoredError as e:
            print(f"[ROUTER] {provider}:{model} cannot see the image ({str(e)[:150]}); switching to the next provider", flush=True)
            _mark_model_cooldown(provider, model, config.AI_MODEL_COOLDOWN_SEC, "text-only model ignored image")
            continue
        except Exception as e:
            print(f"[ROUTER WARN] {provider}:{model} failed: {str(e)[:200]}", flush=True)
            _handle_provider_error(provider, model, e)
            if not _is_provider_ready(provider):
                return None, ""
            continue
        if parsed is not None and parsed.get("answers"):
            print(f"[ROUTER] {provider}:{model} answered", flush=True)
            return parsed, f"{provider}:{model}"
        print(f"[ROUTER WARN] {provider}:{model} returned no usable answers", flush=True)
        _mark_model_cooldown(provider, model, config.AI_MODEL_COOLDOWN_SEC, "empty/unparseable answer")
    return None, ""


def _gemini_vision_call(
    prompt: str,
    screenshot_bytes: bytes,
    prefer_fast: bool = False,
    temperature: float = 0.0,
) -> tuple[dict | None, str]:
    if not config.GEMINI_KEYS or not _is_provider_ready("gemini"):
        return None, ""

    provider_overloaded = False
    last_err = ""
    for pass_idx, api_ver in enumerate(("default", "v1beta")):
        if pass_idx == 1 and config.API_VERSION_USED == "v1beta":
            break
        if api_ver == "v1beta":
            try:
                config.client = get_client(api_version="v1beta")
                _clear_gemini_dead_models()
                ensure_models_discovered(force_refresh=True)
            except Exception as e:
                print(f"[WARN] v1beta fallback init failed: {str(e)[:160]}", flush=True)
                break

        api_client = get_client()
        tried: set[str] = set()
        saw_non_404 = False
        for include_disc in (False, True):
            models_to_try = get_candidate_models(prefer_fast=prefer_fast, include_discovered=include_disc)
            for model_name in models_to_try:
                if model_name in tried or len(tried) >= 5 or not _is_model_ready("gemini", model_name):
                    continue
                tried.add(model_name)
                for attempt in range(3):
                    try:
                        resp = api_client.models.generate_content(
                            model=model_name,
                            contents=[
                                types.Part.from_bytes(data=screenshot_bytes, mime_type="image/png"),
                                prompt,
                            ],
                            config=types.GenerateContentConfig(
                                response_mime_type="application/json",
                                temperature=temperature,
                            ),
                        )
                        parsed, _ = parse_json_object(resp.text or "")
                        if parsed is not None and parsed.get("answers"):
                            if prefer_fast and not config.VERIFIED_FAST:
                                config.VERIFIED_FAST = model_name
                            elif not prefer_fast and not config.VERIFIED_PRIMARY:
                                config.VERIFIED_PRIMARY = model_name
                            print(f"[ROUTER] gemini:{model_name} answered", flush=True)
                            return parsed, model_name
                        print(f"[ROUTER WARN] gemini:{model_name} returned no usable answers", flush=True)
                        _mark_model_cooldown("gemini", model_name, config.AI_MODEL_COOLDOWN_SEC, "empty/unparseable answer")
                        break
                    except Exception as e:
                        err_str = str(e)
                        last_err = err_str
                        print(f"[WARN] {model_name} attempt {attempt + 1} failed: {err_str[:160]}", flush=True)
                        if _is_gemini_auth_error(err_str):
                            _disable_provider("gemini", err_str[:180])
                            return None, ""
                        if "404" in err_str or "NOT_FOUND" in err_str or "not found" in err_str.lower() or "no longer available" in err_str.lower():
                            _mark_model_dead("gemini", model_name)
                            break
                        saw_non_404 = True
                        is_rate_limit = ("429" in err_str) or ("RESOURCE_EXHAUSTED" in err_str) or ("quota" in err_str.lower())
                        is_overload = any(tok in err_str for tok in ("503", "UNAVAILABLE", "500", "INTERNAL", "overloaded"))
                        if is_rate_limit or is_overload:
                            if is_rate_limit:
                                rotate_gemini_key()
                                if config.API_VERSION_USED == "v1beta":
                                    config.client = get_client(api_version="v1beta")
                                    api_client = config.client
                                else:
                                    api_client = get_client()
                            if is_overload:
                                provider_overloaded = True
                            if attempt == 2:
                                if is_rate_limit and len(config.GEMINI_KEYS) == 1:
                                    provider_overloaded = True
                                _mark_model_cooldown("gemini", model_name, config.AI_MODEL_COOLDOWN_SEC, err_str[:110])
                            else:
                                time.sleep(1.5 * (attempt + 1))
                            continue
                        break
        if saw_non_404:
            break

    if provider_overloaded:
        _mark_provider_down("gemini", config.AI_PROVIDER_COOLDOWN_SEC, last_err)
    return None, ""


def _provider_vision_attempt(
    provider: str,
    prompt: str,
    png_bytes: bytes,
    prefer_fast: bool = False,
    temperature: float = 0.0,
) -> tuple[dict | None, str]:
    spec = config.VISION_PROVIDERS.get(provider)
    if not spec or not _is_provider_ready(provider):
        return None, ""
    if spec.get("kind") == "gemini":
        return _gemini_vision_call(prompt, png_bytes, prefer_fast=prefer_fast, temperature=temperature)
    return _openai_provider_vision_call(provider, prompt, png_bytes, temperature=temperature)


def _call_vision_once(
    screenshot_bytes: bytes,
    prompt: str,
    prefer_fast: bool = False,
    temperature: float = 0.0,
    exclude_providers: set[str] | None = None,
) -> tuple[dict | None, str]:
    """Routes one vision call across all configured providers; excluded providers are only retried if alternatives fail."""
    excluded = {p for p in (exclude_providers or set()) if p}
    order = _provider_sequence(prefer_fast)
    for provider in order:
        if provider in excluded:
            continue
        parsed, label = _provider_vision_attempt(
            provider, prompt, screenshot_bytes, prefer_fast=prefer_fast, temperature=temperature,
        )
        if parsed is not None and parsed.get("answers"):
            return parsed, label
    if excluded:
        for provider in order:
            if provider not in excluded:
                continue
            parsed, label = _provider_vision_attempt(
                provider, prompt, screenshot_bytes, prefer_fast=prefer_fast, temperature=temperature,
            )
            if parsed is not None and parsed.get("answers"):
                return parsed, label
    return None, ""


def solve_current_screen(
    screenshot_bytes: bytes,
    use_primary: bool = True,
    fast_mode: bool = False,
    ui_type: str = "",
) -> tuple[dict, str]:
    """Rechecks each question with independent passes before answering/submitting.

    Standard mode: 2-3 passes. Max-effort mode (default): always at least 3 passes with the strongest models,
    and a 4th independent tie-breaker whenever the first 3 checks are not unanimous.
    """
    effective_fast = fast_mode and not config.MAX_EFFORT
    prefer_fast = ((not use_primary) or effective_fast) and not config.MAX_EFFORT
    prompt_1 = prompts.SOLVER_PROMPT + ("\nBe concise and accurate." if effective_fast else "")

    # Pass 1: Initial solve with step-by-step reasoning
    res1, mod1 = _call_vision_once(screenshot_bytes, prompt_1, prefer_fast=prefer_fast, temperature=0.0)
    if res1 is None:
        # One clean retry before ever falling back
        res1, mod1 = _call_vision_once(screenshot_bytes, prompts.RECHECK_PROMPT_2, prefer_fast=prefer_fast, temperature=0.0)
    if res1 is None:
        # Never guess an option when every vision provider is down; callers must not click anything.
        return {
            "type": ui_type or "mcq_single",
            "answers": [],
            "answer_texts": [],
            "_verify_meta": {"checks": 0, "status": "api_unavailable", "confidence": 0.0},
        }, "unavailable"

    key1 = _canonical_answer_key(res1, ui_type)
    conf1 = _extract_confidence(res1)

    # In final rush window (after 13:00), skip extra passes ONLY if Pass 1 is already >= config.SURE_CONFIDENCE.
    # Max-effort mode never takes this shortcut.
    if effective_fast and conf1 >= config.SURE_CONFIDENCE:
        res1["_verify_meta"] = {"checks": 1, "status": "rush_high_conf", "confidence": conf1}
        return res1, mod1

    # Pass 2: Independent blind verification (different prompt framing, slight temp diversity).
    # Cross-provider recheck: prefer a different AI provider than Pass 1; _call_vision_once retries the
    # Pass 1 provider automatically if every alternative provider fails/is unavailable.
    exclude_for_pass2: set[str] = set()
    if config.AI_CROSS_PROVIDER_RECHECK:
        provider1 = _provider_from_label(mod1)
        if provider1:
            exclude_for_pass2 = {provider1}
    res2, mod2 = _call_vision_once(
        screenshot_bytes,
        prompts.RECHECK_PROMPT_2,
        prefer_fast=prefer_fast,
        temperature=0.15,
        exclude_providers=exclude_for_pass2,
    )
    if res2 is None:
        res1["_verify_meta"] = {"checks": 1, "status": "pass2_unavailable", "confidence": conf1}
        return res1, mod1

    key2 = _canonical_answer_key(res2, ui_type)
    conf2 = _extract_confidence(res2)

    # Confirmed in 2 checks when both independent passes agree AND both are confident (not in max-effort mode)
    if key1 == key2 and min(conf1, conf2) >= config.SURE_CONFIDENCE and config.MIN_RECHECKS <= 2 and not config.MAX_EFFORT:
        chosen = res1 if conf1 >= conf2 else res2
        chosen["_verify_meta"] = {
            "checks": 2,
            "status": "2/2 agree",
            "confidence": round((conf1 + conf2) / 2.0, 2),
        }
        return chosen, mod2 or mod1

    # Pass 3: Strict examiner audit whenever Pass 1 & Pass 2 disagree, confidence < config.SURE_CONFIDENCE, or config.MIN_RECHECKS >= 3
    if config.MAX_RECHECKS >= 3:
        audit_prompt = prompts.AUDIT_PROMPT_3_TEMPLATE.format(
            ans1=json.dumps(res1.get("answers", [])),
            txt1=json.dumps(res1.get("answer_texts", [])),
            conf1=conf1,
            reason1=str(res1.get("reasoning", ""))[:260],
            ans2=json.dumps(res2.get("answers", [])),
            txt2=json.dumps(res2.get("answer_texts", [])),
            conf2=conf2,
            reason2=str(res2.get("reasoning", ""))[:260],
        )
        exclude_for_pass3: set[str] = set()
        if config.AI_CROSS_PROVIDER_RECHECK:
            for lbl in (mod1, mod2):
                pr = _provider_from_label(lbl)
                if pr:
                    exclude_for_pass3.add(pr)
        res3, mod3 = _call_vision_once(
            screenshot_bytes,
            audit_prompt,
            prefer_fast=False,
            temperature=0.0,
            exclude_providers=exclude_for_pass3 or None,
        )
        if res3 is not None:
            key3 = _canonical_answer_key(res3, ui_type)
            conf3 = _extract_confidence(res3)
            if key1 == key2 == key3:
                status = "3/3 confirmed"
                final_conf = round(max(conf3, (conf1 + conf2 + conf3) / 3.0), 2)
                chosen = res3
            elif key3 == key1 or key3 == key2:
                status = "2/3 consensus"
                final_conf = round(conf3, 2)
                chosen = res3
            elif key1 == key2:
                # Passes 1 & 2 agreed independently, audit dissented -> keep 2/3 majority unless audit is very sure
                if conf3 >= 0.95 and max(conf1, conf2) < 0.85:
                    status = "3/3 audit_override"
                    final_conf = round(conf3, 2)
                    chosen = res3
                else:
                    status = "2/3 majority"
                    final_conf = round((conf1 + conf2) / 2.0, 2)
                    chosen = res1 if conf1 >= conf2 else res2
            else:
                # 3-way split -> trust final examiner audit (Pass 3)
                status = "3/3 audit"
                final_conf = round(conf3, 2)
                chosen = res3

            # Pass 4 (max effort only): independent tie-breaker whenever the first 3 checks were not unanimous.
            if config.MAX_EFFORT and not (key1 == key2 == key3):
                exclude_for_pass4: set[str] = set()
                if config.AI_CROSS_PROVIDER_RECHECK:
                    for lbl in (mod1, mod2, mod3):
                        pr = _provider_from_label(lbl)
                        if pr:
                            exclude_for_pass4.add(pr)
                res4, mod4 = _call_vision_once(
                    screenshot_bytes,
                    prompts.TIEBREAK_PROMPT_4,
                    prefer_fast=False,
                    temperature=0.1,
                    exclude_providers=exclude_for_pass4 or None,
                )
                if res4 is not None:
                    key4 = _canonical_answer_key(res4, ui_type)
                    conf4 = _extract_confidence(res4)
                    entries = [
                        (key1, res1, conf1, mod1),
                        (key2, res2, conf2, mod2),
                        (key3, res3, conf3, mod3),
                        (key4, res4, conf4, mod4),
                    ]
                    votes: dict[tuple, list[int]] = {}
                    for i, entry in enumerate(entries):
                        votes.setdefault(entry[0], []).append(i)
                    counts = {k: len(v) for k, v in votes.items()}
                    top_votes = max(counts.values())
                    top_keys = [k for k, c in counts.items() if c == top_votes]
                    if top_votes >= 3:
                        chosen_key = top_keys[0]
                    elif top_votes == 2 and len(top_keys) == 2:
                        # 2-2 split: the group with the higher mean confidence wins; exact tie favors Pass 4.
                        def _group_conf(k):
                            idxs_k = votes[k]
                            return sum(float(entries[i][2]) for i in idxs_k) / len(idxs_k)

                        chosen_key = max(top_keys, key=lambda k: (_group_conf(k), key4 == k))
                    elif top_votes == 1:
                        # Four different answers: trust the most confident independent check (latest on tie).
                        best_four = max(range(len(entries)), key=lambda i: (float(entries[i][2]), i))
                        chosen_key = entries[best_four][0]
                    else:
                        # 2-1-1 split: if Pass 4 joined the 2-vote group, it breaks the tie; otherwise majority stands.
                        chosen_key = key4 if counts.get(key4) == 2 else top_keys[0]
                    idxs = votes[chosen_key]
                    best_i = max(idxs, key=lambda i: (float(entries[i][2]), i))
                    chosen = entries[best_i][1]
                    final_conf = round(max(float(entries[i][2]) for i in idxs), 2)
                    votes_for_winner = len(idxs)
                    if votes_for_winner == 4:
                        status4 = "4/4 confirmed"
                    elif votes_for_winner == 1:
                        status4 = "4/4 tiebreak decider"
                    else:
                        status4 = f"4/4 tiebreak {votes_for_winner}/4"
                    chosen["_verify_meta"] = {
                        "checks": 4,
                        "status": status4,
                        "confidence": final_conf,
                        "votes": votes_for_winner,
                    }
                    return chosen, entries[best_i][3] or mod3 or mod2 or mod1

            chosen["_verify_meta"] = {"checks": 3, "status": status, "confidence": final_conf}
            return chosen, mod3 or mod2 or mod1

    # Fallback if Pass 3 call failed: choose higher-confidence of Pass 1 / Pass 2
    chosen = res1 if conf1 >= conf2 else res2
    chosen["_verify_meta"] = {
        "checks": 2,
        "status": "2/2 agree_low_conf" if key1 == key2 else "2pass_best_conf",
        "confidence": round(max(conf1, conf2), 2),
    }
    return chosen, mod1


# ---------------- VERIFIED DEEPSEEK TEXT SOLVE ----------------


def solve_text_with_deepseek_verified(question_text: str, ui_type: str) -> tuple[dict | None, str]:
    """Two-pass verified DeepSeek text solve (no screenshot).

    Pass 1 solves normally. Under config.MAX_EFFORT or when Pass 1 confidence is below
    config.SURE_CONFIDENCE, a second independent pass (recheck framing, temperature 0.15)
    runs; DeepSeek is accepted only when both passes succeed, agree on the canonical answer
    key, and both reach config.SURE_CONFIDENCE. Otherwise the caller escalates to Gemini Vision.

    Returns (answer_dict, "deepseek") on acceptance, otherwise (ds1_or_None, "vision_fallback").
    """
    ds1 = solve_with_deepseek(question_text, ui_type)
    if ds1 is None or ds1.get("need_vision"):
        return ds1, "vision_fallback"

    if config.MAX_EFFORT or ds1["confidence"] < config.SURE_CONFIDENCE:
        ds2 = solve_with_deepseek(question_text, ui_type, temperature=0.15, recheck=True)
        if (
            ds2 is not None
            and not ds2.get("need_vision")
            and _canonical_answer_key(ds1, ui_type) == _canonical_answer_key(ds2, ui_type)
            and min(ds1["confidence"], ds2["confidence"]) >= config.SURE_CONFIDENCE
        ):
            c1, c2 = ds1["confidence"], ds2["confidence"]
            chosen = ds1 if c1 >= c2 else ds2
            chosen["_verify_meta"] = {
                "checks": 2,
                "status": "deepseek_2/2",
                "confidence": round((c1 + c2) / 2.0, 2),
            }
            return chosen, "deepseek"
        print("[ROUTER] DeepSeek low-confidence or disagreement -> escalating to Gemini Vision", flush=True)
        return None, "vision_fallback"

    return ds1, "deepseek"
