"""Geneo Cloud Runner — configuration, env helpers, and mutable runtime state.

Extracted from the monolithic geneo_runner.py (module split). This module owns:
- env/.env parsing helpers (load_dotenv_if_present, env_str, env_int, env_bool,
  env_float, _split_csv, mask_user, parse_geneo_accounts, _normalize_openai_url)
- module-level configuration constants (accounts, AI providers, timing windows,
  answer-policy constants, debug directories)
- time/window helpers (now_ist, in_active_window, send_alert)
- normalize_option_token (kept here so ai_router.py and browser.py can import it
  without import cycles)
- ALL mutable runtime state (DEBUG_PREFIX, DEBUG_SUBDIR, GEMINI_KEY_INDEX,
  provider/model cooldowns, discovery/verification flags, the gemini client, ...)
  as plain module-level globals.

MUTABLE-STATE RULE: other modules must read/write these via ``config.<VAR>``
(module attribute access) — never ``from config import <VAR>`` — so every reader
observes the same live value. ``client`` is initialized to None here; the actual
google-genai client object is assigned later by ai_router via ``config.client = ...``.

Stdlib only — zero third-party dependencies.
"""

# ---- config ----

import json
import os
import re
import urllib.parse
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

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
if _custom_name_raw in {"gemini", "openrouter", "cerebras", "groq", "bypassed", "apinex"}:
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

# apinex.bond (OpenAI-compatible). Added as an extra vision provider so the chain gains another
# fallback when the others are down or rate-limited. Model free/deepseek-v4.1-flash-1214.
APINEX_API_KEY = env_str("APINEX_API_KEY")
APINEX_BASE_URL = env_str("APINEX_BASE_URL", "https://api.apinex.bond/v1")
APINEX_MODELS = _split_csv(
    env_str("APINEX_MODELS", "")
    or env_str("APINEX_MODEL", "")
    or "free/deepseek-v4.1-flash-1214"
)
_apinex_base_url = _normalize_openai_url(APINEX_BASE_URL)
if APINEX_API_KEY and _apinex_base_url and APINEX_MODELS:
    VISION_PROVIDERS["apinex"] = {
        "kind": "openai",
        "api_key": APINEX_API_KEY,
        "base_url": _apinex_base_url,
        "models": APINEX_MODELS,
    }

# DeepSeek text solver (OpenAI-compatible chat completions): default model for text-only questions.
# Questions with an image/figure or that DeepSeek flags {"need_vision": true} fall back to Gemini Vision.
DEEPSEEK_API_KEY = env_str("DEEPSEEK_API_KEY")
DEEPSEEK_BASE_URL = env_str("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
DEEPSEEK_MODEL = env_str("DEEPSEEK_MODEL", "deepseek-chat")
DEEPSEEK_TIMEOUT = env_int("DEEPSEEK_TIMEOUT", 90, minimum=10)
DEEPSEEK_CHAT_URL = _normalize_openai_url(DEEPSEEK_BASE_URL) if DEEPSEEK_API_KEY else ""

_DEFAULT_PROVIDER_ORDER = "gemini,openrouter,cerebras,groq,custom,bypassed,apinex"
_DEFAULT_PROVIDER_ORDER_FAST = "groq,gemini,cerebras,openrouter,custom,bypassed,apinex"
AI_PROVIDER_ORDER = _split_csv(env_str("AI_PROVIDER_ORDER", _DEFAULT_PROVIDER_ORDER).lower())
AI_PROVIDER_ORDER_FAST = _split_csv(env_str("AI_PROVIDER_ORDER_FAST", _DEFAULT_PROVIDER_ORDER_FAST).lower())
AI_CROSS_PROVIDER_RECHECK = env_bool("AI_CROSS_PROVIDER_RECHECK", True)
AI_REQUEST_TIMEOUT = env_int("AI_REQUEST_TIMEOUT", 90, minimum=10)
AI_PROVIDER_COOLDOWN_SEC = env_int("AI_PROVIDER_COOLDOWN_SEC", 120, minimum=0)
AI_MODEL_COOLDOWN_SEC = env_int("AI_MODEL_COOLDOWN_SEC", 120, minimum=0)
# When every vision provider is down, retry the current question a few times, then stop the assessment
# without clicking anything (never blind-answer a real exam).
AI_UNAVAILABLE_MAX_RETRIES = env_int("AI_UNAVAILABLE_MAX_RETRIES", 3, minimum=1)

# ---- mutable runtime state (accessed by other modules as config.<VAR>) ----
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

# google-genai client instance — assigned later by ai_router via `config.client = ...`.
client = None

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
            "OPENROUTER_API_KEY, CEREBRAS_API_KEY, GROQ_API_KEY, BYPASSED_API_KEY, APINEX_API_KEY, or "
            "CUSTOM_AI_BASE_URL + CUSTOM_AI_MODELS (+ CUSTOM_AI_API_KEY if required). Set them in .env locally or "
            "Settings -> Secrets and variables -> Actions."
        )


# ---------------- TIME / WINDOW HELPERS ----------------
def now_ist() -> datetime:
    return datetime.now(IST)


def in_active_window(now: datetime | None = None) -> bool:
    t = now or now_ist()
    day = t.weekday()  # Mon=0 ... Sat=5, Sun=6
    mins = t.hour * 60 + t.minute
    grace = SCHEDULE_DELAY_GRACE_MIN
    return day <= 6 and WEEKDAY_WINDOW[0] <= mins < WEEKDAY_WINDOW[1] + grace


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