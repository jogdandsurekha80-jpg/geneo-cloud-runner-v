import base64
import json
import os
import queue
import random
import re
import struct
import sys
import threading
import zlib
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from google import genai
from google.genai import types
from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

# ---------------- CONFIG ----------------
IST = ZoneInfo("Asia/Kolkata")
HOME_URL = "https://learn.geneo.in/home"
# /home opens on the Learn tab. Active assessments live behind the Assess tab, which navigates here.
ASSESS_DASH_URL = "https://learn.geneo.in/student-homework-dash"
PROFILE_DIR = os.path.abspath("./geneo_chrome_profile")
DEBUG_DIR = os.path.abspath("./debug_screenshots")
DOM_DIR = os.path.abspath("./dom_dumps")
os.makedirs(DEBUG_DIR, exist_ok=True)
os.makedirs(DOM_DIR, exist_ok=True)


def load_dotenv_if_present() -> None:
    env_path = os.path.abspath(".env")
    if not os.path.exists(env_path):
        return
    with open(env_path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v


load_dotenv_if_present()

GENEO_USER = os.environ.get("GENEO_USER", "").strip()
GENEO_PASS = os.environ.get("GENEO_PASS", "").strip()


def env_str(name: str, default: str = "") -> str:
    """Reads an env var, treating empty/whitespace values as unset (workflow vars often pass '')."""
    return (os.environ.get(name) or "").strip() or default


def env_int(name: str, default: int, minimum: int = 0) -> int:
    raw = env_str(name, "")
    try:
        value = int(raw) if raw else default
    except ValueError:
        value = default
    return max(minimum, value)


def env_bool(name: str, default: bool = True) -> bool:
    raw = env_str(name, "")
    if not raw:
        return default
    return raw.lower() in ("1", "true", "yes", "on", "y")


def env_float(name: str, default: float) -> float:
    """Reads a float env var, falling back to default on empty or malformed values."""
    raw = env_str(name, "")
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def _split_csv(raw: str) -> list[str]:
    return [item.strip() for item in (raw or "").split(",") if item.strip()]


def mask_user(user: str) -> str:
    """Masks a Geneo user ID for public Actions logs."""
    u = (user or "").strip()
    if len(u) <= 2:
        return "**"
    if len(u) <= 5:
        return f"{u[0]}***"
    return f"{u[:2]}***{u[-1]}"


def parse_geneo_accounts(raw: str, source_name: str = "GENEO_ACCOUNTS") -> list[tuple[str, str]]:
    """Parses a Geneo accounts secret into ordered (user, password) pairs.

    Accepted formats:
    - JSON array of objects: [{"user": "id1", "pass": "pw1"}, ...]
      (aliases: username/geneo_id/id/email and password)
    - JSON object map: {"id1": "pw1", "id2": "pw2"}
    - Plain lines: "user,pass" or "user:pass" (one account per line, # comments allowed)
    Duplicate user IDs are ignored (first entry wins).
    """
    text = (raw or "").strip()
    if not text:
        return []
    entries: list[tuple[str, str]] = []
    if text[0] in "[{":
        try:
            data = json.loads(text)
        except Exception as e:
            raise ValueError(f"{source_name} is not valid JSON: {e}") from e
        if isinstance(data, dict):
            if any(k in data for k in ("user", "username", "geneo_id", "id", "email", "pass", "password")):
                data = [data]
            else:
                data = [{"user": k, "pass": v} for k, v in data.items()]
        if not isinstance(data, list):
            raise ValueError(f"{source_name} JSON must be a list of {{user, pass}} objects or an object map")
        for item in data:
            if isinstance(item, dict):
                user = str(
                    item.get("user") or item.get("username") or item.get("geneo_id")
                    or item.get("id") or item.get("email") or ""
                ).strip()
                pwd = str(item.get("pass") or item.get("password") or "").strip()
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                user, pwd = str(item[0]).strip(), str(item[1]).strip()
            else:
                continue
            if user and pwd:
                entries.append((user, pwd))
    else:
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if "\t" in line:
                user, pwd = line.split("\t", 1)
            elif "," in line:
                user, pwd = line.split(",", 1)
            elif ":" in line:
                user, pwd = line.split(":", 1)
            else:
                continue
            user, pwd = user.strip(), pwd.strip()
            if user and pwd:
                entries.append((user, pwd))

    unique: list[tuple[str, str]] = []
    seen: set[str] = set()
    for user, pwd in entries:
        key = user.lower()
        if key in seen:
            print(f"[ACCOUNTS WARN] Duplicate Geneo user ignored: {mask_user(user)}", flush=True)
            continue
        seen.add(key)
        unique.append((user, pwd))
    return unique


# Primary multi-account secret: GENEO_ACCOUNTS_JSON = JSON list [{"user":"id1","pass":"pw1"}, ...].
# Legacy GENEO_ACCOUNTS (same JSON / map / "user,pass" lines) is still read when the new secret is empty.
# If neither is set, fall back to the single legacy GENEO_USER + GENEO_PASS pair.
GENEO_ACCOUNTS_JSON_RAW = env_str("GENEO_ACCOUNTS_JSON", "")
GENEO_ACCOUNTS_LEGACY_RAW = env_str("GENEO_ACCOUNTS", "")
GENEO_ACCOUNTS_RAW = GENEO_ACCOUNTS_JSON_RAW or GENEO_ACCOUNTS_LEGACY_RAW
GENEO_ACCOUNTS_ERROR = ""
try:
    GENEO_ACCOUNTS = parse_geneo_accounts(
        GENEO_ACCOUNTS_RAW,
        source_name="GENEO_ACCOUNTS_JSON" if GENEO_ACCOUNTS_JSON_RAW else "GENEO_ACCOUNTS",
    )
except ValueError as exc:
    GENEO_ACCOUNTS = []
    GENEO_ACCOUNTS_ERROR = str(exc)
if not GENEO_ACCOUNTS and not GENEO_ACCOUNTS_ERROR and GENEO_USER and GENEO_PASS:
    GENEO_ACCOUNTS = [(GENEO_USER, GENEO_PASS)]
# Sequential multi-account cap: solve at most this many accounts per run (in list order).
# MAX_ACCOUNTS is the documented variable; GENEO_MAX_ACCOUNTS is the legacy alias.
MAX_ACCOUNTS = (
    env_int("MAX_ACCOUNTS", 5, minimum=1)
    if env_str("MAX_ACCOUNTS", "")
    else env_int("GENEO_MAX_ACCOUNTS", 5, minimum=1)
)
GENEO_MAX_ACCOUNTS = MAX_ACCOUNTS  # backward-compatible alias


# --- AI router: multi-provider vision routing with fallback + cross-provider recheck ---
# Provider priority can be changed with AI_PROVIDER_ORDER / AI_PROVIDER_ORDER_FAST, e.g.
#   AI_PROVIDER_ORDER="openrouter,gemini,cerebras,groq,custom"
# Every configured provider is always kept in the chain (unlisted ones are appended).

# Gemini key pool: GEMINI_KEYS = comma-separated keys (multiple Google accounts = multiple free tiers);
# falls back to the single GEMINI_API_KEY when unset.
GEMINI_API_KEY = env_str("GEMINI_API_KEY")
GEMINI_KEYS = _split_csv(env_str("GEMINI_KEYS", ""))
if not GEMINI_KEYS and GEMINI_API_KEY:
    GEMINI_KEYS = [GEMINI_API_KEY]
GEMINI_KEY_INDEX = 0

# Verified Gemini model chain (all free-tier): gemini-helium (smartest) -> gemini-4-hydrogen (smart fallback) -> gemini-3.5-flash-lite (fast)
# For paid tiers, set GEMINI_MODEL_PRIMARY=gemini-4-carbon or gemini-4-neon.
MODEL_PRIMARY = env_str("GEMINI_MODEL_PRIMARY", "gemini-helium")
MODEL_FAST = env_str("GEMINI_MODEL_FAST", "gemini-3.5-flash-lite")
MODEL_FALLBACK = env_str("GEMINI_MODEL_FALLBACK", "gemini-4-hydrogen")

# OpenRouter: multiple models tried in order (legacy OPENROUTER_MODEL still honored).
OPENROUTER_API_KEY = env_str("OPENROUTER_API_KEY")
OPENROUTER_MODELS = _split_csv(
    env_str("OPENROUTER_MODELS", "")
    or env_str("OPENROUTER_MODEL", "")
    or "nvidia/nemotron-3.5-super-vl:free,google/gemma-4-31b-it:free,nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"
)
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1/chat/completions"

# Cerebras (free trial): qwen-3.8-27b supports text + base64 PNG/JPEG.
CEREBRAS_API_KEY = env_str("CEREBRAS_API_KEY")
CEREBRAS_MODELS = _split_csv(env_str("CEREBRAS_MODELS", "") or "qwen-3.8-27b")
CEREBRAS_BASE_URL = "https://api.cerebras.ai/v1/chat/completions"

# Groq: qwen/qwen3.8-27b is the current vision model (legacy GROQ_MODEL still honored).
GROQ_API_KEY = env_str("GROQ_API_KEY")
GROQ_MODELS = _split_csv(
    env_str("GROQ_MODELS", "")
    or env_str("GROQ_MODEL", "")
    or "qwen/qwen3.8-27b"
)
GROQ_BASE_URL = "https://api.groq.com/openai/v1/chat/completions"

# Generic OpenAI-compatible provider (Together, Fireworks, NVIDIA NIM, Hugging Face router, local vLLM, ...).
# Configure CUSTOM_AI_BASE_URL + CUSTOM_AI_MODELS (+ CUSTOM_AI_API_KEY if the endpoint needs auth).
_custom_name_raw = re.sub(r"[^a-z0-9_-]+", "-", env_str("CUSTOM_AI_NAME", "custom").lower()).strip("-") or "custom"
if _custom_name_raw in {"gemini", "openrouter", "cerebras", "groq", "bypassed"}:
    _custom_name_raw = f"{_custom_name_raw}-custom"
CUSTOM_AI_NAME = _custom_name_raw
CUSTOM_AI_API_KEY = env_str("CUSTOM_AI_API_KEY")
CUSTOM_AI_BASE_URL = env_str("CUSTOM_AI_BASE_URL")
CUSTOM_AI_MODELS = _split_csv(env_str("CUSTOM_AI_MODELS", "") or env_str("CUSTOM_AI_MODEL", ""))


def _normalize_openai_url(base_url: str) -> str:
    """Accepts either a full .../chat/completions URL or a base like https://host/v1."""
    url = (base_url or "").strip().rstrip("/")
    if not url:
        return ""
    path = urllib.parse.urlsplit(url).path.rstrip("/")
    if path.endswith("/chat/completions"):
        return url
    if path.endswith("/openai") or re.search(r"/v\d+(?:beta)?$", path):
        return url + "/chat/completions"
    return url + "/v1/chat/completions"


VISION_PROVIDERS: dict[str, dict] = {}
if GEMINI_KEYS:
    VISION_PROVIDERS["gemini"] = {"kind": "gemini", "models": [MODEL_PRIMARY, MODEL_FALLBACK, MODEL_FAST]}
if OPENROUTER_API_KEY and OPENROUTER_MODELS:
    VISION_PROVIDERS["openrouter"] = {
        "kind": "openai",
        "api_key": OPENROUTER_API_KEY,
        "base_url": OPENROUTER_BASE_URL,
        "models": OPENROUTER_MODELS,
    }
if CEREBRAS_API_KEY and CEREBRAS_MODELS:
    VISION_PROVIDERS["cerebras"] = {
        "kind": "openai",
        "api_key": CEREBRAS_API_KEY,
        "base_url": CEREBRAS_BASE_URL,
        "models": CEREBRAS_MODELS,
    }
if GROQ_API_KEY and GROQ_MODELS:
    VISION_PROVIDERS["groq"] = {
        "kind": "openai",
        "api_key": GROQ_API_KEY,
        "base_url": GROQ_BASE_URL,
        "models": GROQ_MODELS,
    }
_custom_base_url = _normalize_openai_url(CUSTOM_AI_BASE_URL)
if _custom_base_url and CUSTOM_AI_MODELS:
    VISION_PROVIDERS[CUSTOM_AI_NAME] = {
        "kind": "openai",
        "api_key": CUSTOM_AI_API_KEY,
        "base_url": _custom_base_url,
        "models": CUSTOM_AI_MODELS,
    }

# bypassed.sh (OpenAI-compatible). Free-pass model deepseek-v4.1-flash-unlocked-free is documented
# as text-only; paid unlocked models (e.g. deepseek-v4.1-flash-unlocked) can accept image input.
BYPASSED_API_KEY = env_str("BYPASSED_API_KEY")
BYPASSED_BASE_URL = env_str("BYPASSED_BASE_URL", "https://api.bypassed.sh/v1")
BYPASSED_MODELS = _split_csv(
    env_str("BYPASSED_MODELS", "")
    or env_str("BYPASSED_MODEL", "")
    or "deepseek-v4.1-flash-unlocked-free"
)
_bypassed_base_url = _normalize_openai_url(BYPASSED_BASE_URL)
if BYPASSED_API_KEY and _bypassed_base_url and BYPASSED_MODELS:
    VISION_PROVIDERS["bypassed"] = {
        "kind": "openai",
        "api_key": BYPASSED_API_KEY,
        "base_url": _bypassed_base_url,
        "models": BYPASSED_MODELS,
    }

# DeepSeek text solver (OpenAI-compatible chat completions): default model for text-only questions.
# Questions with an image/figure or that DeepSeek flags {"need_vision": true} fall back to Gemini Vision.
DEEPSEEK_API_KEY = env_str("DEEPSEEK_API_KEY")
DEEPSEEK_BASE_URL = env_str("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
DEEPSEEK_MODEL = env_str("DEEPSEEK_MODEL", "deepseek-chat")
DEEPSEEK_TIMEOUT = env_int("DEEPSEEK_TIMEOUT", 90, minimum=10)
DEEPSEEK_CHAT_URL = _normalize_openai_url(DEEPSEEK_BASE_URL) if DEEPSEEK_API_KEY else ""

_DEFAULT_PROVIDER_ORDER = "gemini,openrouter,cerebras,groq,custom,bypassed"
_DEFAULT_PROVIDER_ORDER_FAST = "groq,gemini,cerebras,openrouter,custom,bypassed"
AI_PROVIDER_ORDER = _split_csv(env_str("AI_PROVIDER_ORDER", _DEFAULT_PROVIDER_ORDER).lower())
AI_PROVIDER_ORDER_FAST = _split_csv(env_str("AI_PROVIDER_ORDER_FAST", _DEFAULT_PROVIDER_ORDER_FAST).lower())
AI_CROSS_PROVIDER_RECHECK = env_bool("AI_CROSS_PROVIDER_RECHECK", True)
AI_REQUEST_TIMEOUT = env_int("AI_REQUEST_TIMEOUT", 90, minimum=10)
AI_PROVIDER_COOLDOWN_SEC = env_int("AI_PROVIDER_COOLDOWN_SEC", 120, minimum=0)
AI_MODEL_COOLDOWN_SEC = env_int("AI_MODEL_COOLDOWN_SEC", 120, minimum=0)
# When every vision provider is down, retry the current question a few times, then stop the assessment
# without clicking anything (never blind-answer a real exam).
AI_UNAVAILABLE_MAX_RETRIES = env_int("AI_UNAVAILABLE_MAX_RETRIES", 3, minimum=1)

DISABLED_PROVIDERS: dict[str, str] = {}
PROVIDER_COOLDOWN_UNTIL: dict[str, float] = {}
MODEL_COOLDOWN_UNTIL: dict[str, float] = {}
DEAD_PROVIDER_MODELS: set[str] = set()
DEAD_MODELS: set[str] = set()
DISCOVERED_PRIMARY: list[str] = []
DISCOVERED_FAST: list[str] = []
DISCOVERED_DONE = False
VERIFIED_PRIMARY = ""
VERIFIED_FAST = ""
API_VERSION_USED = "default"

DISCORD_WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

# Active solve windows (IST, minutes from midnight) — keep in sync with the cron schedule in
# .github/workflows/geneo.yml. The grace period lets runs that GitHub scheduled slightly late still execute.
SCHEDULE_DELAY_GRACE_MIN = 15
WEEKDAY_WINDOW = (10 * 60, 14 * 60)          # Mon-Sun 10:00 - 14:00
POLL_SECONDS = 300        # 5 minutes (local loop mode)
PRIMARY_CUTOFF_SEC = 600  # 10:00 -> switch from primary to flash-lite
RUSH_THRESHOLD_SEC = 780  # 13:00 -> minimal delay, rapid mode
# Per-account assessment budget before force-submitting (minutes). Geneo's pre-board assessments can
# run for up to 60 minutes, so max-effort solving needs far more than the old 15-minute cap.
HARD_LIMIT_MIN = env_int("GENEO_EXAM_BUDGET_MIN", 50, minimum=5)
HARD_LIMIT_SEC = HARD_LIMIT_MIN * 60
MAX_DAILY_RUNS = env_int("MAX_DAILY_RUNS", 55, minimum=1)  # free-tier minutes guard
# Max-effort mode (default ON): never take the rush/downgrade shortcuts. Every question gets the full
# multi-pass verification with the strongest models, and non-unanimous checks get a 4th tie-breaker pass.
MAX_EFFORT = env_bool("GENEO_MAX_EFFORT", True)
_env_min_rechecks = env_int("GENEO_MIN_RECHECKS", 2)
_env_max_rechecks = env_int("GENEO_MAX_RECHECKS", 3)
MIN_RECHECKS = max(3 if MAX_EFFORT else 2, _env_min_rechecks)
MAX_RECHECKS = max(MIN_RECHECKS, 4 if MAX_EFFORT else 0, _env_max_rechecks)
SURE_CONFIDENCE = env_float("GENEO_SURE_CONFIDENCE", 0.90)
ANSWER_CACHE_PATH = os.path.abspath("./answer_cache.json")  # persistent per-question decision cache
AUTO_CONFIRM_SEC = env_float("GENEO_AUTO_CONFIRM_SEC", 3.0)  # --auto-confirm wait
DEBUG_PREFIX = ""   # optional filename prefix kept for legacy/single-account callers
DEBUG_SUBDIR = ""   # per-account debug folder (e.g. "acc_01_student") while solving a multi-account batch


def safe_account_slug(user: str, max_len: int = 24) -> str:
    """Builds a filesystem-safe folder token from a Geneo user ID (keeps the local part before '@')."""
    base = (user or "").strip().split("@")[0].lower()
    slug = re.sub(r"[^a-z0-9_-]+", "_", base).strip("_-")
    return (slug[:max_len].rstrip("_-") or "account")


def active_debug_dir(base_dir: str) -> str:
    """Returns the active debug output directory (per-account subfolder when DEBUG_SUBDIR is set)."""
    out = os.path.join(base_dir, DEBUG_SUBDIR) if DEBUG_SUBDIR else base_dir
    os.makedirs(out, exist_ok=True)
    return out

LETTER_TO_NUM = {"A": "1", "B": "2", "C": "3", "D": "4", "E": "5"}
NUM_TO_LETTER = {"1": "A", "2": "B", "3": "C", "4": "D", "5": "E"}


def validate_secrets() -> None:
    if GENEO_ACCOUNTS_ERROR:
        raise RuntimeError(
            f"Invalid Geneo accounts secret: {GENEO_ACCOUNTS_ERROR}. "
            'Set GENEO_ACCOUNTS_JSON to a JSON list like [{"user":"id1","pass":"pw1"},{"user":"id2","pass":"pw2"}] '
            "in Settings -> Secrets and variables -> Actions -> Secrets."
        )
    if not GENEO_ACCOUNTS:
        raise RuntimeError(
            "Missing required GitHub Secrets / .env vars: set GENEO_ACCOUNTS_JSON (JSON list of "
            '[{"user":"...","pass":"..."}]) for one or more accounts, or the '
            "legacy GENEO_USER + GENEO_PASS pair. Add them in .env locally or "
            "Settings -> Secrets and variables -> Actions -> Secrets."
        )
    if not VISION_PROVIDERS:
        raise RuntimeError(
            "No AI provider configured. Add at least one provider: GEMINI_API_KEY (or GEMINI_KEYS), "
            "OPENROUTER_API_KEY, CEREBRAS_API_KEY, GROQ_API_KEY, BYPASSED_API_KEY, or CUSTOM_AI_BASE_URL + "
            "CUSTOM_AI_MODELS (+ CUSTOM_AI_API_KEY if required). Set them in .env locally or "
            "Settings -> Secrets and variables -> Actions."
        )


def _provider_sequence(prefer_fast: bool = False) -> list[str]:
    """Configured providers in priority order; unlisted configured providers are appended as extra fallbacks."""
    raw_order = AI_PROVIDER_ORDER_FAST if prefer_fast else AI_PROVIDER_ORDER
    result: list[str] = []
    for token in raw_order:
        name = CUSTOM_AI_NAME if token == "custom" else token
        if name in VISION_PROVIDERS and name not in result:
            result.append(name)
    for name in VISION_PROVIDERS:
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
    if provider not in DISABLED_PROVIDERS:
        DISABLED_PROVIDERS[provider] = reason
        print(f"[ROUTER] Disabled provider {provider} for this run: {reason[:160]}", flush=True)


def _mark_provider_down(provider: str, seconds: int, reason: str = "") -> None:
    if seconds <= 0:
        return
    until = time.time() + seconds
    if until > PROVIDER_COOLDOWN_UNTIL.get(provider, 0.0):
        PROVIDER_COOLDOWN_UNTIL[provider] = until
    print(
        f"[ROUTER] Cooling down provider {provider} for {seconds}s"
        + (f": {reason[:140]}" if reason else ""),
        flush=True,
    )


def _is_provider_ready(provider: str) -> bool:
    if provider in DISABLED_PROVIDERS:
        return False
    return time.time() >= PROVIDER_COOLDOWN_UNTIL.get(provider, 0.0)


def _mark_model_dead(provider: str, model: str) -> None:
    DEAD_PROVIDER_MODELS.add(_model_key(provider, model))
    if provider == "gemini":
        DEAD_MODELS.add(model)


def _mark_model_cooldown(provider: str, model: str, seconds: int, reason: str = "") -> None:
    if seconds <= 0:
        return
    key = _model_key(provider, model)
    until = time.time() + seconds
    if until > MODEL_COOLDOWN_UNTIL.get(key, 0.0):
        MODEL_COOLDOWN_UNTIL[key] = until
    print(
        f"[ROUTER] Cooling down {key} for {seconds}s"
        + (f": {reason[:120]}" if reason else ""),
        flush=True,
    )


def _is_model_ready(provider: str, model: str) -> bool:
    if _model_key(provider, model) in DEAD_PROVIDER_MODELS:
        return False
    if provider == "gemini" and model in DEAD_MODELS:
        return False
    return time.time() >= MODEL_COOLDOWN_UNTIL.get(_model_key(provider, model), 0.0)


client = None


def current_gemini_key() -> str:
    if GEMINI_KEYS:
        return GEMINI_KEYS[GEMINI_KEY_INDEX % len(GEMINI_KEYS)]
    return GEMINI_API_KEY


def rotate_gemini_key() -> None:
    """Round-robin to the next key in the pool (used on 429/RESOURCE_EXHAUSTED)."""
    global GEMINI_KEY_INDEX, client
    if len(GEMINI_KEYS) > 1:
        GEMINI_KEY_INDEX = (GEMINI_KEY_INDEX + 1) % len(GEMINI_KEYS)
        client = None


def get_client(api_version: str = ""):
    global client, API_VERSION_USED
    api_key = current_gemini_key()
    if api_version:
        API_VERSION_USED = api_version
        return genai.Client(api_key=api_key, http_options={"api_version": api_version})
    if client is None:
        client = genai.Client(api_key=api_key)
    return client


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
    global DISCOVERED_PRIMARY, DISCOVERED_FAST, DISCOVERED_DONE, client
    if DISCOVERED_DONE and not force_refresh:
        return DISCOVERED_PRIMARY, DISCOVERED_FAST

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
                client = beta_client
                print("[MODELS] Switched to API version v1beta.", flush=True)
        except Exception as e:
            print(f"[MODELS WARN] v1beta ListModels failed: {str(e)[:160]}", flush=True)

    DISCOVERED_PRIMARY = sorted(found, key=lambda n: _rank_model(n, prefer_lite=False), reverse=True)
    DISCOVERED_FAST = sorted(found, key=lambda n: _rank_model(n, prefer_lite=True), reverse=True)
    DISCOVERED_DONE = True

    if DISCOVERED_PRIMARY:
        print(f"[MODELS] Auto-discovered {len(DISCOVERED_PRIMARY)} usable model(s); top candidates: {DISCOVERED_PRIMARY[:6]}", flush=True)
    else:
        print("[MODELS WARN] ListModels returned 0 usable Gemini models.", flush=True)
    return DISCOVERED_PRIMARY, DISCOVERED_FAST


def get_configured_models(prefer_fast: bool = False) -> list[str]:
    if prefer_fast:
        ordered = [VERIFIED_FAST, MODEL_FAST, VERIFIED_PRIMARY, MODEL_PRIMARY, MODEL_FALLBACK]
    else:
        ordered = [VERIFIED_PRIMARY, MODEL_PRIMARY, MODEL_FALLBACK, VERIFIED_FAST, MODEL_FAST]
    result: list[str] = []
    for m in ordered:
        nm = _normalize_model_name(m)
        if nm and nm not in DEAD_MODELS and nm not in result:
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
        if nm and nm not in DEAD_MODELS and nm not in result:
            result.append(nm)
    return result


# ---------------- UTILITIES ----------------
def now_ist() -> datetime:
    return datetime.now(IST)


def in_active_window(now: datetime | None = None) -> bool:
    t = now or now_ist()
    day = t.weekday()  # Mon=0 ... Sat=5, Sun=6
    mins = t.hour * 60 + t.minute
    grace = SCHEDULE_DELAY_GRACE_MIN
    return day <= 6 and WEEKDAY_WINDOW[0] <= mins < WEEKDAY_WINDOW[1] + grace


def daily_runs_guard() -> bool:
    """Free-tier minutes guard: skips the run when today's Actions run count is at/over MAX_DAILY_RUNS.
    Only active when GITHUB_REPOSITORY + GITHUB_TOKEN are present (i.e. inside Actions)."""
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("GITHUB_TOKEN", "").strip() or os.environ.get("GH_TOKEN", "").strip()
    if not repo or not token:
        return True
    try:
        ist_midnight = now_ist().replace(hour=0, minute=0, second=0, microsecond=0)
        since = ist_midnight.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        url = f"https://api.github.com/repos/{repo}/actions/runs?created>={since}&per_page=1"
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
    if count >= MAX_DAILY_RUNS:
        print(f"[GUARD] Minutes guard: {count} runs today >= {MAX_DAILY_RUNS} cap. Skipping.", flush=True)
        return False
    return True


def load_answer_cache() -> dict:
    """Persistent per-question decision cache (key = question signature) — saves Gemini minutes on re-runs."""
    try:
        with open(ANSWER_CACHE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_answer_cache(cache: dict) -> None:
    try:
        with open(ANSWER_CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
    except Exception:
        pass


_stdin_queue: "queue.Queue[str]" = queue.Queue()
_stdin_reader_started = False


def _stdin_reader() -> None:
    for line in sys.stdin:
        _stdin_queue.put(line)


def supervised_input(prompt: str, auto_confirm: bool = False, timeout_s: float = AUTO_CONFIRM_SEC) -> str:
    """Reads one terminal line. With --auto-confirm, waits timeout_s seconds then accepts the
    default (empty string = Enter). A persistent reader thread keeps late keystrokes queued
    for the next prompt instead of crashing the run."""
    global _stdin_reader_started
    if not _stdin_reader_started:
        _stdin_reader_started = True
        threading.Thread(target=_stdin_reader, daemon=True).start()
    sys.stdout.write(prompt)
    sys.stdout.flush()
    try:
        return _stdin_queue.get(timeout=None if not auto_confirm else timeout_s).rstrip("\n").strip()
    except queue.Empty:
        print("(auto-confirmed)")
        return ""
    except Exception:
        return ""


def save_debug(page, name: str) -> None:
    try:
        path = os.path.join(active_debug_dir(DEBUG_DIR), f"{DEBUG_PREFIX}{name}.png")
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
        out = os.path.join(active_debug_dir(DOM_DIR), f"{DEBUG_PREFIX}{stage}.json")
        blob = json.dumps(data, indent=2, ensure_ascii=False)
        # Sanitize control chars and cap at 30 KB
        blob = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", blob)
        if len(blob) > 30720:
            blob = blob[:30720] + "\n...TRUNCATED (30 KB cap)...\n}"
        with open(out, "w", encoding="utf-8") as f:
            f.write(blob)
    except Exception:
        pass


def send_alert(text: str) -> None:
    print(f"\n[ALERT] {text}\n", flush=True)
    if DISCORD_WEBHOOK:
        try:
            payload = json.dumps({"content": text}).encode("utf-8")
            req = urllib.request.Request(
                DISCORD_WEBHOOK,
                data=payload,
                headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
            )
            urllib.request.urlopen(req, timeout=10)
        except Exception as e:
            print(f"[WARN] Discord alert failed: {e}", flush=True)

    if TG_TOKEN and TG_CHAT_ID:
        try:
            url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
            data = urllib.parse.urlencode({"chat_id": TG_CHAT_ID, "text": text}).encode("utf-8")
            urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=10)
        except Exception as e:
            print(f"[WARN] Telegram alert failed: {e}", flush=True)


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
    DEAD_MODELS.clear()
    for key in [k for k in DEAD_PROVIDER_MODELS if k.startswith("gemini:")]:
        DEAD_PROVIDER_MODELS.discard(key)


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
    global VERIFIED_PRIMARY, VERIFIED_FAST, client
    if not GEMINI_KEYS:
        return False, "no Gemini key configured"
    if not _is_provider_ready("gemini"):
        return False, DISABLED_PROVIDERS.get("gemini", "gemini cooling down")
    png_bytes = make_verify_png()
    last_err = "no models configured"

    for pass_idx, api_ver in enumerate(("default", "v1beta")):
        if pass_idx == 1 and API_VERSION_USED == "v1beta":
            break
        if api_ver == "v1beta":
            try:
                client = get_client(api_version="v1beta")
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
                    VERIFIED_PRIMARY = model_name
                    return True, f"{info}, api={API_VERSION_USED}"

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
    spec = VISION_PROVIDERS.get(provider)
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
                temperature=0.0, timeout=min(AI_REQUEST_TIMEOUT, 60),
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
        _mark_model_cooldown(provider, model, AI_MODEL_COOLDOWN_SEC, "verification failed")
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
            reason = DISABLED_PROVIDERS.get(provider, "cooling down")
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
    transient 429/5xx or a provider still inside its AI_PROVIDER_COOLDOWN_SEC window gets another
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
        page.goto(HOME_URL, wait_until="domcontentloaded", timeout=25000)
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
    login_user = (GENEO_USER if user is None else user).strip()
    login_pass = GENEO_PASS if password is None else password
    page.goto(HOME_URL, wait_until="domcontentloaded", timeout=35000)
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
            try:
                url = page.url or ""
            except Exception:
                url = ""
            if "student-homework-dash" in url:
                return True
            txt = _safe_body_text(page)
            return bool(re.search(r"Your\s+Assessments|No\s+Active\s+Assessments|Active\s+Assessments", txt, re.I))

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
                f"(url={getattr(page, 'url', '?')}) - loading {ASSESS_DASH_URL} directly...",
                flush=True,
            )
            try:
                page.goto(ASSESS_DASH_URL, wait_until="domcontentloaded", timeout=30000)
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


# ---------------- STATELESS VISION SOLVER (2-3x RECHECK CONSENSUS) ----------------
SOLVER_PROMPT = """<role>
You are a strict CBSE Class 10 (NCERT) examiner solving an assessment question from a screenshot.
</role>

<rules>
1. TRANSCRIBE FIRST: Read the exact question stem, boxed extract, equation, diagram labels, and all options (numbered 1, 2, 3, 4 by the green circular badges—NEVER A, B, C, D).
2. MATCH QUESTION TYPE: Read the top-left blue badge:
   - "MCQ Single" -> type="mcq_single" (return EXACTLY 1 option number).
   - "MCQ Multiple" -> type="mcq_multi" (test EVERY option 1-4 individually as TRUE/FALSE; include ONLY strictly correct options).
   - True/False -> type="true_false" (return ["True"] or ["False"]).
   - Text/Blank -> type="text" (return one concise NCERT keyword/value).
3. TRAP CHECK: Explicitly check for negations ("NOT", "incorrect", "false", "except"), subject-verb agreement ("We has" is WRONG), sign errors, powers/roots, and unit conversions.
4. MATH PROOF: For math/physics/chemistry, write the formula, substitute values, and compute the exact result in "reasoning" BEFORE choosing an option.
5. BADGE CHECK: Verify the green circular number ("1", "2", "3", "4") aligns with the exact visible text in "answer_texts".
</rules>

<output_format>
Return ONLY a single raw JSON object (no markdown fences, no wrapping array):
{
  "reasoning": "1) Traps/question goal. 2) Step-by-step calculation or per-option audit (1: ..., 2: ..., 3: ..., 4: ...). 3) Verified final choice.",
  "type": "mcq_single" | "mcq_multi" | "true_false" | "text",
  "answers": ["1"],
  "answer_texts": ["exact visible text of each chosen option"],
  "confidence": 0.95
}
Set "confidence" honestly (0.0 to 1.0); use >= 0.92 ONLY when 100% certain.
</output_format>"""

RECHECK_PROMPT_2 = """<role>
You are an independent CBSE Class 10 auditor performing a blind second verification of this screenshot.
</role>

<rules>
1. Re-read the question and every option from scratch without rushing.
2. Re-compute every algebraic step, sign, fraction, root, or grammar rule independently.
3. For MCQ Multiple, evaluate options 1, 2, 3, and 4 one by one and reject any option with even a minor grammatical, factual, or mathematical flaw.
4. Confirm the green circular badge number ("1", "2", "3", "4") matches the exact text in "answer_texts".
</rules>

<output_format>
Return ONLY a single raw JSON object (not an array):
{
  "reasoning": "Independent calculation or per-option TRUE/FALSE check (1..4).",
  "type": "mcq_single" | "mcq_multi" | "true_false" | "text",
  "answers": ["1"],
  "answer_texts": ["exact visible text of each chosen option"],
  "confidence": 0.95
}
</output_format>"""

AUDIT_PROMPT_3_TEMPLATE = """<role>
You are a senior CBSE Class 10 examiner performing the FINAL tie-breaker audit.
</role>

<prior_checks>
- Check 1: answers={ans1}, texts={txt1}, confidence={conf1:.2f}, reasoning={reason1}
- Check 2: answers={ans2}, texts={txt2}, confidence={conf2:.2f}, reasoning={reason2}
</prior_checks>

<rules>
1. Inspect the screenshot directly—do NOT blindly trust Check 1 or Check 2.
2. Identify the exact mistake if they disagree (missed "NOT", sign/arithmetic error, wrong green badge number, or an invalid option included in MCQ Multiple).
3. Prove the winning option(s) using the exact NCERT rule or step-by-step math.
</rules>

<output_format>
Return ONLY a single raw JSON object (not an array):
{{
  "reasoning": "Exact error found in competing answer(s) + final proof for the chosen option(s).",
  "type": "mcq_single" | "mcq_multi" | "true_false" | "text",
  "answers": ["1"],
  "answer_texts": ["exact visible text of each chosen option"],
  "confidence": 0.98
}}
</output_format>"""

TIEBREAK_PROMPT_4 = RECHECK_PROMPT_2 + """
A panel of earlier independent checks did not reach a unanimous answer. You are the independent tie-breaker:
ignore the panel completely, solve the question from first principles, and double-check every calculation,
negation, unit, diagram label, and green option badge number before answering.
Return ONLY the single valid JSON object."""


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
        return (normalize_option_token(str(raw_answers[0]))[0],)
    if qtype == "mcq_multi":
        toks = sorted({normalize_option_token(str(a))[0] for a in raw_answers if str(a).strip()})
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


ROUTER_VISION_FALLBACK_MSG = "[ROUTER] Image/diagram detected -> switching to Gemini Vision for this question"

DEEPSEEK_SOLVER_PROMPT = """<role>
You are a strict CBSE Class 10 (NCERT) examiner solving an assessment question from TEXT extracted from the left question pane.
</role>

<question>
Question type badge: {ui_type}
Text extracted from the screen (question + options):
---
{question_text}
---
</question>

<vision_check>
If the question mentions or requires a figure, diagram, graph, chart, table, map, picture or image, OR the extracted text/equations are incomplete or broken (for example missing symbols, fractions, superscripts, roots, or math that only makes sense on screen), you MUST return ONLY:
{{"need_vision": true}}
Never guess or reconstruct a missing figure or broken equation from text.
</vision_check>

<rules>
1. Match the question type: "mcq_single" -> EXACTLY 1 option number ("1".."4"); "mcq_multi" -> evaluate EVERY option and return only strictly correct option numbers; "true_false" -> ["True"] or ["False"]; "text" -> one concise NCERT keyword/value.
2. Options are numbered 1, 2, 3, 4 (green circular badges) - NEVER A, B, C, D.
3. Check negations ("NOT", "incorrect", "except"), subject-verb agreement, signs, units and powers. For math/physics/chemistry write the formula and calculation in "reasoning" before choosing.
4. "answer_texts" must quote the exact visible text of each chosen option.
5. If the badge says "unknown", infer the type from the options/text and set "type" accurately.
</rules>

<output_format>
Return ONLY one raw JSON object (no markdown fences, no prose).
For a solvable text question:
{{"reasoning": "1) Goal/traps. 2) Step-by-step calculation or per-option audit. 3) Final verified choice.", "type": "mcq_single" | "mcq_multi" | "true_false" | "text", "answers": ["1"], "answer_texts": ["exact visible text"], "confidence": 0.95}}

If seeing the screen is required:
{{"need_vision": true}}
</output_format>"""


def _deepseek_chat(prompt: str) -> str:
    """Calls DeepSeek's OpenAI-compatible chat completions endpoint and returns the message content."""
    if not DEEPSEEK_API_KEY or not DEEPSEEK_CHAT_URL:
        raise AIProviderError("DEEPSEEK_API_KEY is not configured")
    payload = {
        "model": DEEPSEEK_MODEL,
        "temperature": 0.0,
        "stream": False,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": "You are a strict CBSE Class 10 examiner. Reply with one JSON object only."},
            {"role": "user", "content": prompt},
        ],
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
    }
    req = urllib.request.Request(DEEPSEEK_CHAT_URL, data=json.dumps(payload).encode("utf-8"), headers=headers)
    with urllib.request.urlopen(req, timeout=DEEPSEEK_TIMEOUT) as resp:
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


def solve_with_deepseek(question_text: str, ui_type: str) -> dict | None:
    """Solves a text-only question with DeepSeek (no screenshot).

    Returns {"need_vision": True} when the model says the screen/diagram/equation must be seen,
    the standard answer dict (reasoning/type/answers/answer_texts/confidence) on success,
    or None when DeepSeek is unavailable or fails (caller falls back to Gemini Vision).
    """
    if not DEEPSEEK_API_KEY:
        return None
    text = (question_text or "").strip()
    if not text:
        return None
    prompt = DEEPSEEK_SOLVER_PROMPT.format(
        ui_type=(ui_type or "unknown"),
        question_text=text[:8000],
    )
    try:
        content = _deepseek_chat(prompt)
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
        with urllib.request.urlopen(req, timeout=timeout if timeout is not None else AI_REQUEST_TIMEOUT) as r:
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
        _mark_provider_down(provider, AI_PROVIDER_COOLDOWN_SEC, str(err))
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
            secs = min(retry_after, AI_PROVIDER_COOLDOWN_SEC) if retry_after else AI_PROVIDER_COOLDOWN_SEC
            _mark_provider_down(provider, secs, f"all routes rate-limited: {str(err)[:110]}")
        else:
            secs = min(retry_after, AI_MODEL_COOLDOWN_SEC) if retry_after else AI_MODEL_COOLDOWN_SEC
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
            _mark_model_cooldown(provider, model, AI_MODEL_COOLDOWN_SEC, f"bad request: {str(err)[:110]}")
        return
    if status is not None and status >= 500:
        secs = min(retry_after, AI_PROVIDER_COOLDOWN_SEC) if retry_after else AI_PROVIDER_COOLDOWN_SEC
        _mark_provider_down(provider, secs, str(err))
        return
    # Unknown HTTP error: cool provider down briefly instead of hammering it.
    _mark_provider_down(provider, AI_PROVIDER_COOLDOWN_SEC, str(err))


def _openai_provider_vision_call(provider: str, prompt: str, png_bytes: bytes, temperature: float = 0.0) -> tuple[dict | None, str]:
    spec = VISION_PROVIDERS.get(provider)
    if not spec or spec.get("kind") != "openai" or not _is_provider_ready(provider):
        return None, ""
    for model in spec["models"]:
        if not _is_model_ready(provider, model):
            continue
        try:
            parsed = _openai_vision_call(spec["base_url"], spec["api_key"], model, prompt, png_bytes, temperature)
        except VisionIgnoredError as e:
            print(f"[ROUTER] {provider}:{model} cannot see the image ({str(e)[:150]}); switching to the next provider", flush=True)
            _mark_model_cooldown(provider, model, AI_MODEL_COOLDOWN_SEC, "text-only model ignored image")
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
        _mark_model_cooldown(provider, model, AI_MODEL_COOLDOWN_SEC, "empty/unparseable answer")
    return None, ""


def _gemini_vision_call(
    prompt: str,
    screenshot_bytes: bytes,
    prefer_fast: bool = False,
    temperature: float = 0.0,
) -> tuple[dict | None, str]:
    global VERIFIED_PRIMARY, VERIFIED_FAST, client
    if not GEMINI_KEYS or not _is_provider_ready("gemini"):
        return None, ""

    provider_overloaded = False
    last_err = ""
    for pass_idx, api_ver in enumerate(("default", "v1beta")):
        if pass_idx == 1 and API_VERSION_USED == "v1beta":
            break
        if api_ver == "v1beta":
            try:
                client = get_client(api_version="v1beta")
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
                            if prefer_fast and not VERIFIED_FAST:
                                VERIFIED_FAST = model_name
                            elif not prefer_fast and not VERIFIED_PRIMARY:
                                VERIFIED_PRIMARY = model_name
                            print(f"[ROUTER] gemini:{model_name} answered", flush=True)
                            return parsed, model_name
                        print(f"[ROUTER WARN] gemini:{model_name} returned no usable answers", flush=True)
                        _mark_model_cooldown("gemini", model_name, AI_MODEL_COOLDOWN_SEC, "empty/unparseable answer")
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
                                if API_VERSION_USED == "v1beta":
                                    client = get_client(api_version="v1beta")
                                    api_client = client
                                else:
                                    api_client = get_client()
                            if is_overload:
                                provider_overloaded = True
                            if attempt == 2:
                                if is_rate_limit and len(GEMINI_KEYS) == 1:
                                    provider_overloaded = True
                                _mark_model_cooldown("gemini", model_name, AI_MODEL_COOLDOWN_SEC, err_str[:110])
                            else:
                                time.sleep(1.5 * (attempt + 1))
                            continue
                        break
        if saw_non_404:
            break

    if provider_overloaded:
        _mark_provider_down("gemini", AI_PROVIDER_COOLDOWN_SEC, last_err)
    return None, ""


def _provider_vision_attempt(
    provider: str,
    prompt: str,
    png_bytes: bytes,
    prefer_fast: bool = False,
    temperature: float = 0.0,
) -> tuple[dict | None, str]:
    spec = VISION_PROVIDERS.get(provider)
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
    effective_fast = fast_mode and not MAX_EFFORT
    prefer_fast = ((not use_primary) or effective_fast) and not MAX_EFFORT
    prompt_1 = SOLVER_PROMPT + ("\nBe concise and accurate." if effective_fast else "")

    # Pass 1: Initial solve with step-by-step reasoning
    res1, mod1 = _call_vision_once(screenshot_bytes, prompt_1, prefer_fast=prefer_fast, temperature=0.0)
    if res1 is None:
        # One clean retry before ever falling back
        res1, mod1 = _call_vision_once(screenshot_bytes, RECHECK_PROMPT_2, prefer_fast=prefer_fast, temperature=0.0)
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

    # In final rush window (after 13:00), skip extra passes ONLY if Pass 1 is already >= SURE_CONFIDENCE.
    # Max-effort mode never takes this shortcut.
    if effective_fast and conf1 >= SURE_CONFIDENCE:
        res1["_verify_meta"] = {"checks": 1, "status": "rush_high_conf", "confidence": conf1}
        return res1, mod1

    # Pass 2: Independent blind verification (different prompt framing, slight temp diversity).
    # Cross-provider recheck: prefer a different AI provider than Pass 1; _call_vision_once retries the
    # Pass 1 provider automatically if every alternative provider fails/is unavailable.
    exclude_for_pass2: set[str] = set()
    if AI_CROSS_PROVIDER_RECHECK:
        provider1 = _provider_from_label(mod1)
        if provider1:
            exclude_for_pass2 = {provider1}
    res2, mod2 = _call_vision_once(
        screenshot_bytes,
        RECHECK_PROMPT_2,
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
    if key1 == key2 and min(conf1, conf2) >= SURE_CONFIDENCE and MIN_RECHECKS <= 2 and not MAX_EFFORT:
        chosen = res1 if conf1 >= conf2 else res2
        chosen["_verify_meta"] = {
            "checks": 2,
            "status": "2/2 agree",
            "confidence": round((conf1 + conf2) / 2.0, 2),
        }
        return chosen, mod2 or mod1

    # Pass 3: Strict examiner audit whenever Pass 1 & Pass 2 disagree, confidence < SURE_CONFIDENCE, or MIN_RECHECKS >= 3
    if MAX_RECHECKS >= 3:
        audit_prompt = AUDIT_PROMPT_3_TEMPLATE.format(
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
        if AI_CROSS_PROVIDER_RECHECK:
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
            if MAX_EFFORT and not (key1 == key2 == key3):
                exclude_for_pass4: set[str] = set()
                if AI_CROSS_PROVIDER_RECHECK:
                    for lbl in (mod1, mod2, mod3):
                        pr = _provider_from_label(lbl)
                        if pr:
                            exclude_for_pass4.add(pr)
                res4, mod4 = _call_vision_once(
                    screenshot_bytes,
                    TIEBREAK_PROMPT_4,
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


# ---------------- QUESTION EXECUTION ----------------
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


def normalize_option_token(raw_ans: str) -> tuple[str, str]:
    tok = str(raw_ans).strip().upper()
    if tok in NUM_TO_LETTER:
        return tok, NUM_TO_LETTER[tok]
    if tok[:1] in LETTER_TO_NUM:
        return LETTER_TO_NUM[tok[:1]], tok[:1]
    m = re.search(r"([1-5])", tok)
    if m:
        num = m.group(1)
        return num, NUM_TO_LETTER.get(num, "")
    return "1", "A"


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
    larger than 60x60 px. On extraction failure returns ("", True) so the caller uses Vision.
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
    num_label, letter_label = normalize_option_token(raw_ans)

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


def solve_active_subject(page, start_ts: float, total_q_hint: int, supervised: bool = False) -> tuple[int, int]:
    answered = 0
    modals_cleared = 0
    stuck_streak = 0
    verified_2pass = 0
    verified_3pass = 0
    ai_unavailable_attempts = 0
    last_solved_sig = ""
    cached_decision = None
    base_delay = max(0.4, min(2.0, (720 / max(total_q_hint, 1)) - 4.0))

    while True:
        elapsed = time.time() - start_ts

        if not wait_for_question_ready(page, timeout_ms=16000):
            break

        if dismiss_blocking_modal(page):
            modals_cleared += 1

        # Check the end dialog on EVERY pass (including a resumed exam already showing it before any answer).
        if try_submit_popup(page, force_any_submit=False, supervised=supervised):
            break

        # Hard cutoff at the configured budget -> click End Test / END TEST so chosen answers are submitted
        if elapsed >= HARD_LIMIT_SEC:
            if not try_submit_popup(page, force_any_submit=True, supervised=supervised):
                if click_first_visible([
                    page.get_by_role("button", name=re.compile(r"^(end\s+test|submit(\s+test)?|finish)$", re.I)),
                    page.get_by_text(re.compile(r"^(end\s+test|submit(\s+test)?|finish)$", re.I)),
                ], use_last=True, require_enabled=False):
                    page.wait_for_timeout(1500)
                    try_submit_popup(page, force_any_submit=True, supervised=supervised)
            break

        # Max-effort mode keeps the strongest models and full verification passes for the entire assessment.
        use_primary = True if MAX_EFFORT else elapsed < PRIMARY_CUTOFF_SEC
        fast_mode = False if MAX_EFFORT else elapsed >= RUSH_THRESHOLD_SEC
        before_sig = get_question_signature(page)
        ui_type = detect_ui_question_type(page)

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
                save_debug(page, "02_first_question")
                dump_dom(page, "02_first_question")
            # Text-only questions go to DeepSeek first; images or a DeepSeek need_vision fall back to Gemini Vision.
            ds_result = None
            if DEEPSEEK_API_KEY:
                qtext, has_image = extract_question_text_and_has_image(page)
                if has_image:
                    print(f"  {ROUTER_VISION_FALLBACK_MSG}", flush=True)
                if not has_image and qtext.strip():
                    ds_result = solve_with_deepseek(qtext, ui_type or "")
            if ds_result is not None and not ds_result.get("need_vision"):
                ds_result["_verify_meta"] = {"checks": 1, "status": "deepseek_text", "confidence": ds_result.get("confidence", 0.0)}
                result = ds_result
                used_model = "deepseek"
            else:
                if ds_result is not None and ds_result.get("need_vision"):
                    print("[ROUTER] DeepSeek needs the image -> Gemini Vision for this question.", flush=True)
                # IMPORTANT: full_page=False prevents CDP viewport resizing from breaking Fullscreen Proctoring!
                png = page.screenshot(full_page=False)
                result, used_model = solve_current_screen(png, use_primary=use_primary, fast_mode=fast_mode, ui_type=ui_type)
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
                    if u in NUM_TO_LETTER or u[:1] in LETTER_TO_NUM or bool(re.search(r"[1-5]", u)):
                        tok = normalize_option_token(raw_str)[0]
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
                    f"(attempt {ai_unavailable_attempts}/{AI_UNAVAILABLE_MAX_RETRIES}); refusing to guess.",
                    flush=True,
                )
                if ai_unavailable_attempts >= AI_UNAVAILABLE_MAX_RETRIES:
                    save_debug(page, "98_ai_unavailable")
                    dump_dom(page, "98_ai_unavailable")
                    raise AIUnavailableError(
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
                    num_l, let_l = normalize_option_token(ans)
                    el = locate_option_element(page, num_l, let_l, answer_texts[i])
                    if el:
                        highlight_element(el)
            cmd = input("  [Enter=Accept | 1-4 or 1,3=Override | s=Skip | p=Pause]: ").strip()
            # Switching to terminal breaks fullscreen -> re-enter fullscreen BEFORE clicking options!
            if ensure_fullscreen_modal_cleared(page):
                modals_cleared += 1
            if cmd.lower() == "p":
                input("  [PAUSED] Press Enter to resume...")
                ensure_fullscreen_modal_cleared(page)
                continue
            if cmd.lower() == "s":
                # 's' = Skip: advance past this question without selecting anything.
                # Click Skip Question (if present) or Next/Save&Next to move on, then continue.
                click_first_visible([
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
                if select_option(page, ans, answer_texts[i], is_multi=is_multi, supervised=supervised, retry_attempt=stuck_streak):
                    acted = True
                page.wait_for_timeout(280)
        elif qtype == "true_false":
            acted = select_true_false(page, answers[0], answer_texts[0] if answer_texts else "")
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
            click_first_visible([
                page.get_by_role("button", name=re.compile(r"^(next|save\s*&\s*next|finish)$", re.I)),
                page.get_by_text(re.compile(r"^(next|save\s*&\s*next|finish)$", re.I)),
            ], use_last=False, require_enabled=True)

        # Wait up to 12s for 3-sparkle loading overlay + new question (only 1.5s if click didn't register)
        advanced = False
        submitted = False
        wait_until = time.time() + (12.0 if acted else 1.5)
        while time.time() < wait_until:
            page.wait_for_timeout(350)
            if dismiss_blocking_modal(page):
                modals_cleared += 1
            if try_submit_popup(page, force_any_submit=False, supervised=supervised):
                submitted = True
                advanced = True
                break
            if is_exam_finished_url(page):
                submitted = True
                advanced = True
                break
            if is_loading_overlay_visible(page):
                continue
            sig_now = get_question_signature(page)
            if sig_now != before_sig and re.search(r"Q\.\s*\d+", sig_now):
                advanced = True
                break

        if submitted or is_exam_finished_url(page) or try_submit_popup(page, force_any_submit=False, supervised=supervised):
            break

        if not advanced:
            click_first_visible([
                page.get_by_role("button", name=re.compile(r"^(next|save\s*&\s*next|finish)$", re.I)),
                page.get_by_text(re.compile(r"^(next|save\s*&\s*next|finish)$", re.I)),
            ], use_last=False, require_enabled=True)
            page.wait_for_timeout(1500)

            if get_question_signature(page) == before_sig:
                stuck_streak += 1
                if stuck_streak >= 3:
                    save_debug(page, "99_stuck_screen")
                    dump_dom(page, "99_stuck_screen")
                    if not try_submit_popup(page, force_any_submit=False, supervised=supervised):
                        click_first_visible([page.get_by_text(re.compile(r"^skip\s+question$", re.I))], require_enabled=False)
                        page.wait_for_timeout(2000)
                        stuck_streak = 0
                        if get_question_signature(page) == before_sig:
                            break
            else:
                stuck_streak = 0
        else:
            stuck_streak = 0

        if not fast_mode and not supervised:
            time.sleep(random.uniform(0.6, min(2.5, base_delay)))

    print(f"[RECHECK SUMMARY] Answered={answered} | 2-pass verified={verified_2pass} | 3-pass audited={verified_3pass}", flush=True)
    return answered, modals_cleared


# ---------------- MAIN CYCLE ----------------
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


def run_cycle(
    page,
    supervised: bool = False,
    verify: bool = False,
    user: str | None = None,
    password: str | None = None,
) -> dict:
    if not ensure_logged_in(page, user=user, password=password):
        # Improvement 3: a single failed login is often transient (cookie modal, slow redirect, stale
        # session). Reset storage + cookies and retry once before declaring the account dead.
        print("[LOGIN] Attempt 1 failed — resetting session and retrying once...", flush=True)
        try:
            reset_browser_session(page)
        except Exception as e:
            print(f"[WARN] Session reset before login retry failed: {str(e)[:120]}", flush=True)
        page.wait_for_timeout(3000)
        if not ensure_logged_in(page, user=user, password=password):
            acct_tag = f"[{DEBUG_PREFIX.rstrip('_')}] " if DEBUG_PREFIX else ""
            send_alert(f"Geneo Login Failed {acct_tag}— check {DEBUG_PREFIX}01_after_login.png in artifacts.")
            return {"login_ok": False, "dashboard_status": "login_failed", "subjects_done": 0, "answered": 0}
        print("[LOGIN] Attempt 2 succeeded after session reset.", flush=True)

    body_text = wait_for_dashboard_ready(page, timeout_s=15.0)
    save_debug(page, "01a_dashboard_ready")
    if verify:
        dump_dom(page, "01a_dashboard_ready")

    # /home starts on the Learn tab; active assessments are on the Assess tab (/student-homework-dash).
    assess_ok = False
    try:
        assess_ok = open_assess_tab(page)
    except Exception as e:
        print(f"[WARN] Assess tab navigation error: {str(e)[:140]}", flush=True)
    if assess_ok:
        body_text = wait_for_assessments_loaded(page, timeout_s=25.0)
        save_debug(page, "01b_assess_ready")
        if verify:
            dump_dom(page, "01b_assess_ready")

    if re.search(r"No\s+Active\s+Assessments", body_text, re.I):
        print(f"[{now_ist().strftime('%H:%M:%S')}] Login OK — 0 active assessments (Assess tab).", flush=True)
        return {"login_ok": True, "dashboard_status": "0 active assessments", "subjects_done": 0, "answered": 0}

    if re.search(r"Error\s+Occured|Error\s+Occurred", body_text, re.I):
        print(f"[{now_ist().strftime('%H:%M:%S')}] Assess dashboard showed an error while loading assessments.", flush=True)
        save_debug(page, "01b_assess_error")
        dump_dom(page, "01b_assess_error")
        return {"login_ok": True, "dashboard_status": "assess dashboard error", "subjects_done": 0, "answered": 0}

    if assess_ok:
        badge, label = find_actionable_on_assess_pages(page)
    else:
        # Last-resort compatibility: older/alternate dashboards may expose cards directly on /home
        badge, label = find_actionable_card_badge(page)

    if badge is None:
        print(f"[{now_ist().strftime('%H:%M:%S')}] Dashboard loaded — no pending/resume card found (url={page.url}).", flush=True)
        save_debug(page, "01a_dashboard_no_card")
        dump_dom(page, "01a_dashboard_no_card")
        return {"login_ok": True, "dashboard_status": "dashboard loaded (no pending card)", "subjects_done": 0, "answered": 0}

    m_q = re.search(r"(\d+)\s+Questions", body_text, re.I)
    total_q_hint = int(m_q.group(1)) if m_q else 50

    print(f"[{now_ist().strftime('%H:%M:%S')}] Card found ({label}, ~{total_q_hint} Qs). Opening...", flush=True)
    opened = click_assessment_card(page, badge)
    if not opened:
        popup_text = ""
        try:
            popup_text = page.locator("[role='dialog'], .MuiDialog-root, .MuiModal-root").first.inner_text(timeout=1000)
        except Exception:
            pass
        print(
            f"[{now_ist().strftime('%H:%M:%S')}] Card '{label}' click did not open the test "
            f"(url={page.url}, popup={popup_text[:120]!r}).",
            flush=True,
        )
        save_debug(page, "01a_card_popup")
        dump_dom(page, "01a_card_popup")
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
    print(f"[{now_ist().strftime('%H:%M:%S')}] Opened assessment page: {card_url}", flush=True)
    save_debug(page, "01b_subjects_page")

    # Pre-START AI preflight: START/RESUME TEST starts the exam timer, so never click it unless at
    # least one vision provider can actually answer a smoke-test image right now.
    try:
        preflight_ok, preflight_info = preflight_ai_providers()
    except Exception as e:
        preflight_ok, preflight_info = False, f"preflight error: {str(e)[:180]}"
    print(
        f"[{now_ist().strftime('%H:%M:%S')}] AI preflight before START/RESUME TEST: "
        f"{'PASS' if preflight_ok else 'FAIL'} ({preflight_info})",
        flush=True,
    )
    if not preflight_ok:
        reason = f"preflight failed: {preflight_info}"
        print(
            f"[{now_ist().strftime('%H:%M:%S')}] Not starting/resuming '{label}' — {reason}",
            flush=True,
        )
        save_debug(page, "98_ai_unavailable")
        dump_dom(page, "98_ai_unavailable")
        send_alert(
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

    while (time.time() - start_ts) < HARD_LIMIT_SEC:
        dismiss_blocking_modal(page)
        # Drop any stale Geneo proctoring tab marker before START/RESUME TEST so its multi-session hook
        # starts clean (avoids the 'Multiple Sessions Detected' popup over Q1).
        clear_proctoring_session_key(page)
        clicked_subj = click_first_visible([
            page.get_by_role("button", name=subj_rx),
            page.get_by_text(subj_rx),
        ], require_enabled=True)
        if not clicked_subj:
            break

        page.wait_for_timeout(2500)
        dismiss_blocking_modal(page)

        try:
            ans, mods = solve_active_subject(page, start_ts, total_q_hint, supervised=supervised)
        except AIUnavailableError as e:
            # No vision provider available: stop this assessment/cycle instead of re-entering it blindly.
            total_answered += getattr(e, "answered", 0)
            total_modals += getattr(e, "modals_cleared", 0)
            ai_unavailable_reason = str(e)
            print(f"[{now_ist().strftime('%H:%M:%S')}] [AI UNAVAILABLE] Stopping cycle: {ai_unavailable_reason}", flush=True)
            save_debug(page, "98_ai_unavailable")
            dump_dom(page, "98_ai_unavailable")
            break
        total_answered += ans
        total_modals += mods
        subjects_done += 1

        if is_submitted_url(page):
            # One multi-subject FA assessment is now fully submitted; do not re-enter its subject loop.
            print(f"[{now_ist().strftime('%H:%M:%S')}] Assessment submitted — {page.url}", flush=True)
            save_debug(page, "03_submitted")
            break

        return_to_subject_list(page, card_url)

    if ai_unavailable_reason:
        print(f"[{now_ist().strftime('%H:%M:%S')}] Opened '{label}' card but stopped: {ai_unavailable_reason}", flush=True)
        send_alert(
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
        print(f"[{now_ist().strftime('%H:%M:%S')}] Opened '{label}' card but no START TEST / RESUME TEST buttons were active.", flush=True)
        save_debug(page, "02_no_start_button")
        dump_dom(page, "02_no_start_button")
        return {"login_ok": True, "dashboard_status": f"card '{label}' opened (no active START/RESUME button)", "subjects_done": 0, "answered": 0}

    elapsed_sec = int(time.time() - start_ts)
    mm, ss = divmod(elapsed_sec, 60)
    cap_mm, cap_ss = divmod(HARD_LIMIT_SEC, 60)
    acct_note = f"\n- Account batch slot: {DEBUG_PREFIX.rstrip('_')}" if DEBUG_PREFIX else ""
    send_alert(
        f"Geneo Auto-Run Complete\n"
        f"- Subjects Submitted: {subjects_done}\n"
        f"- Questions Processed: {total_answered}\n"
        f"- Total Time: {mm:02d}:{ss:02d} (Cap: {cap_mm:02d}:{cap_ss:02d})\n"
        f"- Modals Cleared: {total_modals}"
        f"{acct_note}"
    )
    return {"login_ok": True, "dashboard_status": f"solved {subjects_done} subject(s), {total_answered} Q(s)", "subjects_done": subjects_done, "answered": total_answered}


def run_all_accounts(page, supervised: bool = False, verify: bool = False) -> list[dict]:
    """Logs in to each configured Geneo account in order (up to GENEO_MAX_ACCOUNTS), solves its active
    assessments, saves per-account debug screenshots (debug_screenshots/acctNN_*.png), clears the browser
    session, and moves on to the next account. A failure in one account never stops the remaining accounts."""
    global DEBUG_PREFIX
    accounts = GENEO_ACCOUNTS[:GENEO_MAX_ACCOUNTS]
    total = len(accounts)
    results: list[dict] = []
    print(
        f"[ACCOUNTS] Sequential run: {total} of {len(GENEO_ACCOUNTS)} configured account(s) "
        f"(GENEO_MAX_ACCOUNTS={GENEO_MAX_ACCOUNTS}) | max_effort={'on' if MAX_EFFORT else 'off'} | "
        f"passes={MIN_RECHECKS}-{MAX_RECHECKS}",
        flush=True,
    )
    for idx, (user, password) in enumerate(accounts, start=1):
        DEBUG_PREFIX = f"acct{idx:02d}_"
        label = f"Account {idx}/{total} ({mask_user(user)})"
        print(f"\n[{now_ist().strftime('%H:%M:%S')}] ===== {label} =====\n", flush=True)
        t0 = time.time()
        try:
            reset_browser_session(page)
            status = run_cycle(page, supervised=supervised, verify=verify, user=user, password=password)
        except Exception as e:
            print(f"[ERROR] {label}: {e}", flush=True)
            try:
                save_debug(page, "99_error")
                dump_dom(page, "99_error")
            except Exception:
                pass
            send_alert(f"Geneo Runner Error ({label}): {e}")
            status = {
                "login_ok": False,
                "dashboard_status": f"error: {str(e)[:160]}",
                "subjects_done": 0,
                "answered": 0,
            }
        status = dict(status or {})
        status["account"] = idx
        status["user_masked"] = mask_user(user)
        status["elapsed_sec"] = int(time.time() - t0)
        try:
            save_debug(page, "09_account_end")
        except Exception:
            pass
        results.append(status)
        print(
            f"[{now_ist().strftime('%H:%M:%S')}] ===== {label} done in {status['elapsed_sec']}s | "
            f"login_ok={status.get('login_ok')} | {status.get('dashboard_status')} | "
            f"debug={DEBUG_PREFIX}*.png =====\n",
            flush=True,
        )

    DEBUG_PREFIX = ""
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
        send_alert("\n".join(lines))
    return results


def main() -> None:
    validate_secrets()
    normal_order = _provider_sequence(prefer_fast=False)
    fast_order = _provider_sequence(prefer_fast=True)
    model_counts = []
    if GEMINI_KEYS:
        model_counts.append(f"gemini_keys={len(GEMINI_KEYS)}")
    if "openrouter" in VISION_PROVIDERS:
        model_counts.append(f"openrouter_models={len(OPENROUTER_MODELS)}")
    if "cerebras" in VISION_PROVIDERS:
        model_counts.append(f"cerebras_models={len(CEREBRAS_MODELS)}")
    if "groq" in VISION_PROVIDERS:
        model_counts.append(f"groq_models={len(GROQ_MODELS)}")
    if CUSTOM_AI_NAME in VISION_PROVIDERS:
        model_counts.append(f"{CUSTOM_AI_NAME}_models={len(CUSTOM_AI_MODELS)}")
    if "bypassed" in VISION_PROVIDERS:
        model_counts.append(f"bypassed_models={len(BYPASSED_MODELS)}")
    print(
        f"[ROUTER] Providers: {' -> '.join(normal_order) or 'none'} | fast: {' -> '.join(fast_order) or 'none'} | "
        f"cross-provider recheck={'on' if AI_CROSS_PROVIDER_RECHECK else 'off'} | {', '.join(model_counts)}",
        flush=True,
    )
    if CUSTOM_AI_NAME in VISION_PROVIDERS and not CUSTOM_AI_API_KEY:
        print(
            f"[ROUTER WARN] CUSTOM_AI_API_KEY is empty for provider '{CUSTOM_AI_NAME}'. Requests will be sent without "
            "an Authorization header and hosted endpoints (e.g. WireSeal) will reject them with 401 missing_api_key. "
            "Add CUSTOM_AI_API_KEY under Settings -> Secrets and variables -> Actions -> Secrets "
            "(repository secret, not a Variable).",
            flush=True,
        )
    if "bypassed" in VISION_PROVIDERS and all(m == "deepseek-v4.1-flash-unlocked-free" for m in BYPASSED_MODELS):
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
    if run_once and not (force or verify or supervised) and not daily_runs_guard():
        print("[GUARD] Minutes guard: today's Actions run count is at the cap; skipping this scheduled run.", flush=True)
        return

    print(
        f"[EFFORT] {'MAX' if MAX_EFFORT else 'standard'} | recheck passes {MIN_RECHECKS}-{MAX_RECHECKS} | "
        f"primary cutoff={'disabled' if MAX_EFFORT else f'{PRIMARY_CUTOFF_SEC}s'} | "
        f"rush mode={'disabled' if MAX_EFFORT else f'after {RUSH_THRESHOLD_SEC}s'} | "
        f"assessment budget={HARD_LIMIT_MIN}m | "
        f"accounts={len(GENEO_ACCOUNTS)} (limit {GENEO_MAX_ACCOUNTS})",
        flush=True,
    )

    ai_ok = True
    ai_info = "skipped"
    if verify:
        print(f"[VERIFY] Running live verification at {now_ist().strftime('%Y-%m-%d %H:%M:%S IST')}...", flush=True)
        ai_ok, ai_info = verify_ai_providers()
        print(f"[VERIFY] 1/3 AI API Vision: {'PASS' if ai_ok else 'FAIL'} ({ai_info})", flush=True)

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=PROFILE_DIR,
            headless=False,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--disable-notifications",
                "--window-size=1366,900",
                "--no-sandbox",
                "--disable-dev-shm-usage",
            ],
            viewport={"width": 1366, "height": 900},
            permissions=[],
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        if run_once or supervised or verify:
            exit_code = 0
            if force or supervised or verify or in_active_window():
                try:
                    results = run_all_accounts(page, supervised=supervised, verify=verify)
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
                    save_debug(page, "99_error")
                    dump_dom(page, "99_error")
                    send_alert(f"Geneo Runner Error: {e}")
                    raise
            else:
                print(f"[{now_ist().strftime('%H:%M:%S')}] Outside active IST window (Mon-Sun 10:00-14:15 IST). Skipping.", flush=True)
            ctx.close()
            if exit_code:
                sys.exit(exit_code)
            return

        while True:
            if in_active_window():
                try:
                    run_all_accounts(page, supervised=False)
                except Exception as e:
                    save_debug(page, "99_error")
                    send_alert(f"Geneo Runner Error: {e}")
                time.sleep(POLL_SECONDS + random.randint(5, 15))
            else:
                time.sleep(60)


if __name__ == "__main__":
    main()
