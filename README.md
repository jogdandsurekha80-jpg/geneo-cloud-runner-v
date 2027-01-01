# Geneo Cloud Runner

Automates Geneo assessments with a **multi-provider AI vision router**. Any one or more AI providers can be configured; if one is rate-limited, overloaded, or has an invalid key, the runner automatically falls back to the others.

## Required GitHub Secrets

Add these in **Settings -> Secrets and variables -> Actions -> Secrets**:

| Secret | Purpose |
|---|---|
| `GENEO_ACCOUNTS` | Multi-account login list (recommended). JSON array `[{"user":"id1","pass":"pw1"},{"user":"id2","pass":"pw2"}]`, a JSON map `{"id1":"pw1","id2":"pw2"}`, or one `user,pass` per line |
| `GENEO_USER` | Legacy single-account Geneo login user ID (used only when `GENEO_ACCOUNTS` is empty) |
| `GENEO_PASS` | Legacy single-account Geneo login password |

Plus **at least one** AI provider below.

### Multi-account sequential solving

When `GENEO_ACCOUNTS` contains several accounts, every run processes them **one after another** in list order:

1. Clear browser cookies/storage from any previous account so the next login starts clean.
2. Log in with the account's Geneo ID and password.
3. Open the **Assess** tab (`/student-homework-dash`) — `/home` defaults to the Learn tab, so tests would otherwise be missed — and solve its active assessment(s) if any (`In Progress` / `Pending` cards).
4. Save that account's debug screenshots/DOM under `debug_screenshots/` and `dom_dumps/` with an account prefix (`acct01_*.png`, `acct02_*.png`, ...), uploaded in the `debug-artifacts` artifact.
5. Move on to the next account. A login failure or error on one account is logged and the run continues with the next account.

Set the repository variable `GENEO_MAX_ACCOUNTS` (default **5**) to choose how many accounts from the list are handled per run. Accounts beyond the limit are skipped on that run. Example `GENEO_ACCOUNTS` secret:

```json
[
  {"user": "geneo_id_1", "pass": "password_1"},
  {"user": "geneo_id_2", "pass": "password_2"},
  {"user": "geneo_id_3", "pass": "password_3"}
]
```

Never put passwords in repository Variables (they are visible on a public repo); `GENEO_ACCOUNTS` must be a **Secret**. Full Geneo IDs and passwords are never printed in logs or alerts — logs show masked IDs such as `st***m` and `acct01` batch slots instead.

### Proctoring, popups, and submitting an assessment

Geneo's active assessments (`/fa-active-assessment`) run with fullscreen proctoring and can block the page with popups. The runner handles them automatically:

- **Before clicking START/RESUME TEST**, it clears any stale `localStorage['proctoring_session']` marker so Geneo's client-side multi-session detector starts clean.
- **Proctoring popups are dismissed by their visible title and exact button**, never with Escape (which breaks fullscreen) or with End Test:
  - `Multiple Sessions Detected` -> `OK`
  - `Avoid Switching Tabs` -> `OK, I UNDERSTAND`
  - `Idle for Too Long` -> `CONTINUE`
  - `Kindly Use Fullscreen Mode` -> `ENTER FULLSCREEN MODE`
  - `The allotted time for the assessment has ended.` -> `Ok` (returns to `/home`)
- **Answers are selected by Geneo's `data-id="option_1"..."option_5"` option cards** (and `option_true`/`option_false` for True/False), so badge images or math in the question stem cannot break the click.
- **True/False questions** are detected from the `True/False` badge (or the `option_true`/`option_false` cards when the badge is missing) and never mixed up with single-choice MCQs. Answers such as `True`/`False`, `T`/`F`, `1`/`2`, `A`/`B`, `yes`/`no` are normalized so cross-check passes agree (`True` == `1`, `False` == `2`) and the right card is clicked.
- **End of test:** Geneo shows "You have answered all the questions." / "Do you want to end the test?" with `END TEST` (`button[data-id='delete_yes_button']`). If any question was skipped/unanswered, Geneo replaces that text with its "You Have: Total / Answered / Not Answered ... Are you sure you want to end the test?" summary; the runner recognizes both variants, clicks `END TEST` (or the dialog-scoped `END TEST` button if the `data-id` attribute is absent), waits up to 30s for `/submitted-assessment?assessmentId=...`, and stops instead of re-counting the same multi-subject assessment.
- **Pre-START AI preflight:** before clicking START/RESUME TEST on the assessment cover page (which starts the exam timer), the runner smoke-tests the configured vision providers in priority order and stops at the first one that correctly answers a test image. If none can, it does not start/resume the exam, saves `98_ai_unavailable`, and sends a "Geneo AI Unavailable" alert (`--verify` runs also exit non-zero).
- **AI outage safeguard:** if every configured vision provider fails mid-exam (HTTP 429/503, text-only replies, etc.) the runner retries the current question a few times (`AI_UNAVAILABLE_MAX_RETRIES`, default 3) and then stops the assessment **without clicking any option or submitting**. It never blind-answers a real exam with placeholder options.
- **Important:** while a run is solving, **log out of Geneo on your phone and any other browser**. Geneo records other active sessions as proctoring violations (`multipleSessions`) in its proctoring log even when the popup is dismissed.

## Supported AI Providers

| Provider | Secret(s) to add | Default models (free tier) | Get a key |
|---|---|---|---|
| **Gemini** (primary, smartest) | `GEMINI_API_KEY`, or `GEMINI_KEYS` with comma-separated keys for a multi-account pool | `gemini-helium`, fallback `gemini-4-hydrogen`, fast `gemini-3.5-flash-lite` | https://aistudio.google.com/apikey |
| **OpenRouter** | `OPENROUTER_API_KEY` | `nvidia/nemotron-3.5-super-vl:free`, `google/gemma-4-31b-it:free`, `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free` | https://openrouter.ai/keys |
| **Cerebras** | `CEREBRAS_API_KEY` | `qwen-3.8-27b` | https://cloud.cerebras.ai |
| **Groq** (fast) | `GROQ_API_KEY` | `qwen/qwen3.8-27b` | https://console.groq.com/keys |
| **Custom OpenAI-compatible** | Secret: `CUSTOM_AI_API_KEY` (required for hosted endpoints like WireSeal). Variables: `CUSTOM_AI_BASE_URL`, `CUSTOM_AI_MODELS`, optional `CUSTOM_AI_NAME` | Any vision models supported by that endpoint | Together, Fireworks, NVIDIA NIM, Hugging Face router, self-hosted vLLM, etc. |
| **bypassed.sh** | Secret: `BYPASSED_API_KEY`. Optional variables: `BYPASSED_MODELS` (default `deepseek-v4.1-flash-unlocked-free`), `BYPASSED_BASE_URL` (default `https://api.bypassed.sh/v1`) | `deepseek-v4.1-flash-unlocked-free` (free pass), or paid `deepseek-v4.1-flash-unlocked` / `deepseek-v4.1-flash-unlocked-fast` | https://bypassed.sh (get a key in the dashboard / Keys page) |

`CUSTOM_AI_BASE_URL` may be either a base URL (e.g. `https://api.together.xyz/v1`) or a full `.../chat/completions` URL. `CUSTOM_AI_MODELS` is a comma-separated list. `CUSTOM_AI_API_KEY` is read **only from repository Secrets**; putting it in Variables leaves it empty in the workflow and leaks it on a public repo.

### Example: WireSeal as a custom provider

WireSeal is OpenAI-compatible at `https://api.wireseal.dev/v1`.

Add this **repository secret** (Secrets tab, not Variables):

- `CUSTOM_AI_API_KEY` = your WireSeal key (`wsl_live_...`, create one at https://wireseal.dev/keys)

Add these **repository variables**:

- `CUSTOM_AI_NAME` = `wireseal`
- `CUSTOM_AI_BASE_URL` = `https://api.wireseal.dev/v1`
- `CUSTOM_AI_MODELS` = `wireseal/never-stop,google/gemini-helium`

WireSeal's `wireseal/never-stop` model already fails over across its eligible upstream providers, and its vision routes accept image input. Append `:fast` or `:zdr` to a WireSeal model ID if desired (e.g. `wireseal/never-stop:fast`).

**WireSeal combos:** `wireseal/combo/<slug>` in `CUSTOM_AI_MODELS` resolves against combos saved in **your** WireSeal account (up to 10 combos, 8 steps each). WireSeal documents starter presets named `endless-flagship`, `endless-coding`, `subagent-swarm`, and `strict-zdr`, but they must exist as saved combos for the account or the gateway returns `404 combo_not_found`. A combo such as `wireseal/combo/someone` works only after it is created in your account and its steps can actually run: a ZDR-only combo returns `422 zdr_route_unavailable` when its required ZDR providers (for example `vaaya` and `munito`) are not connected. The runner marks such models dead for the run and moves on to the other entries, so put known-good models first, e.g.:

```text
CUSTOM_AI_MODELS = wireseal/never-stop,wireseal/flagship,wireseal/combo/someone
```

WireSeal's free pools can also return `429` with `retry_after` (for example when Kilo Gateway is cooling down); the runner honors that short cooldown and retries. For reliable exam solving, configure at least one additional independent provider (Gemini, Groq, OpenRouter, or Cerebras) as a fallback.

**Troubleshooting WireSeal errors:**
- `401 missing_api_key` — no `Authorization` header was sent, meaning `CUSTOM_AI_API_KEY` was empty. Re-check that it is saved as a **repository secret** with exactly that name and belongs to the same account as the models/combos.
- `401 invalid_api_key` — the key is wrong, expired, or revoked; create a fresh key at https://wireseal.dev/keys.
- `404 combo_not_found` — that `wireseal/combo/<slug>` is not saved in your WireSeal account.
- `422 zdr_route_unavailable` — the combo requires ZDR routes that are not connected. Edit the combo to disable ZDR-only or use connected models, or connect the required providers (e.g. Vaaya, Munito) at https://wireseal.dev/keys.

### Example: bypassed.sh as an additional provider

Add the secret:

- `BYPASSED_API_KEY` = your bypassed.sh API key

Optional variables (defaults shown):

- `BYPASSED_BASE_URL` = `https://api.bypassed.sh/v1`
- `BYPASSED_MODELS` = `deepseek-v4.1-flash-unlocked-free`

**Important — free-pass model is text-only:** bypassed.sh documents `deepseek-v4.1-flash-unlocked-free` as a text-only free pass (no image input, no paid fallbacks, max two concurrent requests across keys). Tested live: it answers text prompts correctly but silently ignores screenshots (replies as if no image was attached). The Geneo runner sends a screenshot with every AI request, so the free model cannot drive vision answers and will be skipped/marked unavailable. Paid models `deepseek-v4.1-flash-unlocked` and `deepseek-v4.1-flash-unlocked-fast` (prepaid, per-token billing) list image input when enabled on the active route; to try them, set `BYPASSED_MODELS` to `deepseek-v4.1-flash-unlocked` (or `deepseek-v4.1-flash-unlocked-fast`). The provider only activates when `BYPASSED_API_KEY` is set and sits last in the default provider order.

## How Routing Works

- **Normal order:** `gemini -> openrouter -> cerebras -> groq -> custom -> bypassed`
- **Fast/rush order:** `groq -> gemini -> cerebras -> openrouter -> custom -> bypassed`
- **Fallback + health tracking:**
  - Invalid key / auth error: provider disabled for the current run.
  - Missing/retired model (404) or vision-unsupported model: model marked dead for the run.
  - Rate limit / bad JSON: model cooled down, then other models/providers are tried.
  - 5xx / timeout: provider cooled down briefly.
  - Daily quota / billing error: provider disabled for the current run.
- **Cross-provider recheck (on by default):** Pass 2 of every question is answered by a *different* provider than Pass 1 when one is available, Pass 3 audits with yet another provider when available, and in max-effort mode a non-unanimous result gets a 4th independent tie-breaker pass. If every alternative fails, excluded providers are retried instead of giving up.
- **Text-only model detection (DeepSeek-style fallback):** if a model's `content` or `reasoning_content` says it did not receive/cannot see the image (e.g. "no image attached", "image omitted", "cannot see the screenshot"), the runner raises `VisionIgnoredError`, rejects even a hallucinated JSON answer, cools that model down (default 120 s via `AI_MODEL_COOLDOWN_SEC`), and immediately switches to the next provider in the order — Gemini if configured. During the cooldown the next questions skip that model and go straight to the vision provider; after the cooldown the router tries the configured order again (so DeepSeek is retried first only if you explicitly put it first). Every Geneo question is a screenshot, so a text-only model like bypassed.sh's free `deepseek-v4.1-flash-unlocked-free` can never actually solve a Geneo question — configure a vision provider such as `GEMINI_API_KEY` (or a paid/vision bypassed.sh model). Default order already puts Gemini before bypassed.sh; to try DeepSeek first and fall back to Gemini per question, set `AI_PROVIDER_ORDER=bypassed,gemini,openrouter,cerebras,groq,custom` and keep a Gemini key configured.

## Max-Effort Solving

Max-effort mode is **ON by default** (`GENEO_MAX_EFFORT=true`; set the variable to `false` to opt out):

- **Always 3 independent passes** per question: initial solve, blind recheck from a different provider, and strict examiner audit. Pass 1's "high confidence" never skips rechecks.
- **4th tie-breaker pass** whenever the first three checks are not unanimous (2-1 split, 2-2 split, or 3-way split); majority/confidence resolves the vote.
- **Strongest models throughout:** no downgrade to fast models after 10 minutes and no rush-mode shortcuts after 13 minutes. `GENEO_MIN_RECHECKS`/`GENEO_MAX_RECHECKS` cannot lower the 3–4 pass floor while max effort is on.
- Max effort applies the full verification to every account in a multi-account run. The per-assessment budget (`GENEO_EXAM_BUDGET_MIN`, default 50:00) force-submits through Geneo's `End Test` -> `END TEST` dialog so answers already chosen are not lost; Geneo's own exam timer can still end the test earlier when it expires.

To restore the older speed shortcuts (skip pass 3 when Pass 1 is very confident, switch to fast models at 10:00, skip passes in the last minutes when confident), set the repository variable `GENEO_MAX_EFFORT` to `false`.

## Optional Repository Variables

Set these under **Settings -> Secrets and variables -> Actions -> Variables** (empty = built-in default):

| Variable | Default | Purpose |
|---|---|---|
| `GENEO_MAX_ACCOUNTS` | `5` | Maximum number of accounts from `GENEO_ACCOUNTS` solved sequentially per run |
| `GENEO_EXAM_BUDGET_MIN` | `50` | Per-account assessment time budget in minutes before force-submitting (`End Test` -> `END TEST`) |
| `GENEO_MAX_EFFORT` | `true` | Max-effort verification (3 passes + 4th tie-breaker, strongest models, no rush shortcuts) |
| `GENEO_MIN_RECHECKS` | `2` (raised to 3 in max effort) | Minimum passes per question |
| `GENEO_MAX_RECHECKS` | `3` (raised to 4 in max effort) | Maximum passes per question (including tie-breaker) |
| `GENEO_SURE_CONFIDENCE` | `0.90` | Confidence threshold used by standard-mode shortcuts and confidence scoring |
| `AI_PROVIDER_ORDER` | `gemini,openrouter,cerebras,groq,custom,bypassed` | Provider priority for normal passes |
| `AI_PROVIDER_ORDER_FAST` | `groq,gemini,cerebras,openrouter,custom,bypassed` | Provider priority after the fast/rush cutoff |
| `AI_CROSS_PROVIDER_RECHECK` | `true` | Set `false` to disable cross-provider Pass 2 |
| `GEMINI_MODEL_PRIMARY` | `gemini-helium` | Gemini primary model (e.g. `gemini-4-carbon` on a paid tier) |
| `GEMINI_MODEL_FALLBACK` | `gemini-4-hydrogen` | Gemini smart fallback |
| `GEMINI_MODEL_FAST` | `gemini-3.5-flash-lite` | Gemini fast/rush model |
| `OPENROUTER_MODELS` | 3 free vision models (see table) | Comma-separated OpenRouter models |
| `CEREBRAS_MODELS` | `qwen-3.8-27b` | Comma-separated Cerebras models |
| `GROQ_MODELS` | `qwen/qwen3.8-27b` | Comma-separated Groq models |
| `CUSTOM_AI_NAME` | `custom` | Label for the custom provider in logs |
| `BYPASSED_BASE_URL` | `https://api.bypassed.sh/v1` | bypassed.sh API base URL |
| `BYPASSED_MODELS` | `deepseek-v4.1-flash-unlocked-free` | Comma-separated bypassed.sh model IDs |
| `AI_REQUEST_TIMEOUT` | `90` | Per-request timeout in seconds |
| `AI_PROVIDER_COOLDOWN_SEC` | `120` | Provider cooldown after 5xx/network errors |
| `AI_MODEL_COOLDOWN_SEC` | `120` | Model cooldown after 429/bad responses |
| `AI_UNAVAILABLE_MAX_RETRIES` | `3` | Attempts per question when all vision providers are down before stopping without clicking/submitting |

Every configured provider stays in the chain even if it is not listed in `AI_PROVIDER_ORDER`; unlisted providers are appended as extra fallbacks.

## Unattended / Scheduled Runs

The workflow runs automatically using plain **UTC** cron entries in `.github/workflows/geneo.yml` (IST = UTC+5:30):

- **Daily (Mon-Sun)** — 10:00, 10:10, 10:20, 10:30, 10:40, 10:50, 11:00, 11:15 IST, then every 5 minutes 11:30-13:00, then every 10 minutes 13:10-13:50 IST (04:30-08:20 UTC)

Scheduled runs execute `python geneo_runner.py --once` (without `--verify`/`--force`). The runner's `in_active_window()` accepts 10:00-14:00 IST (Mon-Sun) and adds a 15-minute grace period so a run that GitHub starts late (scheduled workflows can be delayed at busy times) still executes. Scheduled runs also stop starting once today's Actions run count reaches `MAX_DAILY_RUNS` (default 55).

> **GitHub cron reliability:** on a brand-new repository GitHub can delay or defer `schedule` ticks by hours while its scheduler warms up (check with `GET /repos/{owner}/{repo}/actions/workflows/geneo.yml/runs?event=schedule`). Until schedule runs appear reliably, trigger runs with **Actions -> Geneo Cloud Runner -> Run workflow** or the mobile `/run` command, or point an external cron service (e.g. cron-job.org) at the GitHub `workflow_dispatch` API for this workflow during the IST window. Public repositories have free standard-runner minutes, so extra dispatch runs are not billed.

Each triggered run works through the accounts in `GENEO_ACCOUNTS` up to `GENEO_MAX_ACCOUNTS` (default 5), in order. Each account can spend up to `GENEO_EXAM_BUDGET_MIN` (default 50) minutes on its assessment, so the workflow job timeout is **300 minutes**; the runner moves to the next account as soon as an assessment is submitted. If you set `GENEO_MAX_ACCOUNTS` much higher than about 5 or raise the budget, raise `timeout-minutes` in `.github/workflows/geneo.yml` (GitHub's maximum is 360). Runs are serialized by the `geneo-single-run` concurrency group. Debug screenshots for every account are uploaded as the `debug-artifacts` artifact (`acct01_*.png`, `acct02_*.png`, ...).

Keep these points in mind for hands-off operation:

- Scheduled workflows only run from the repository's **default branch** (`main`) and require Actions to stay enabled for the repository.
- In a **public repository**, GitHub automatically disables scheduled workflows after **60 days without repository activity**. Make a commit (or re-enable the workflow from the Actions tab) before then, or add an external keepalive trigger.
- Every scheduled run needs at least one working **vision-capable** AI provider in repository Secrets/Variables. A provider that returns HTTP 200 but ignores the screenshot does **not** count: verification now sends a 4-quadrant color test image and requires `top_left=red` and `bottom_right=yellow`, so text-only models fail the smoke test.
- Repository secrets persist across runs; never store API keys in Variables on a public repo.

## Mobile Control (GitHub Mobile)

Open the pinned issue **Geneo Mobile Control** (#1) from the GitHub Mobile app (or mobile browser) and comment one of these commands:

- `/status` — show schedule workflow state and the last 5 runs
- `/run` — run Geneo now (`--force --verify`; solves if an assessment is active)
- `/pause` — disable automatic scheduled runs
- `/resume` — re-enable automatic scheduled runs (also use this if GitHub auto-disabled the schedule after 60 days)
- `/help` — show the command list

Commands are handled by `.github/workflows/mobile-control.yml`. Only comments from the repository owner on an issue labelled `geneo-control` are accepted; the bot replies on the same issue.

## Verification

Manually run the workflow from **Actions -> Geneo Cloud Runner -> Run workflow**. It runs with `--force --verify`, smoke-tests **all** configured AI providers with the color-quadrant vision check, and passes if **at least one** works (it also checks Geneo login and dashboard access). Scheduled runs do not pass `--force` or `--verify`.

Locally:

```bash
python geneo_runner.py --once --force --verify
```

Never commit API keys. Keep them in GitHub Actions secrets or a local `.env` file (git-ignored).
