# Geneo Cloud Runner

Automates Geneo assessments with a **multi-provider AI vision router**. Any one or more AI providers can be configured; if one is rate-limited, overloaded, or has an invalid key, the runner automatically falls back to the others.

## Required GitHub Secrets

Add these in **Settings -> Secrets and variables -> Actions**:

| Secret | Purpose |
|---|---|
| `GENEO_USER` | Geneo login user ID |
| `GENEO_PASS` | Geneo login password |

Plus **at least one** AI provider below.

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
- `CUSTOM_AI_MODELS` = `wireseal/never-stop,wireseal/vision,google/gemini-helium`

WireSeal's `wireseal/never-stop` model already fails over across its eligible upstream providers, and its vision routes accept image input. Append `:fast` or `:zdr` to a WireSeal model ID if desired (e.g. `wireseal/never-stop:fast`).

**WireSeal combos:** `wireseal/combo/<slug>` in `CUSTOM_AI_MODELS` resolves against combos saved in **your** WireSeal account (up to 10 combos, 8 steps each). WireSeal documents starter presets named `endless-flagship`, `endless-coding`, `subagent-swarm`, and `strict-zdr`, but they must exist as saved combos for the account or the gateway returns `404 combo_not_found`. A combo such as `wireseal/combo/someone` works only after it is created in your account and its steps can actually run: a ZDR-only combo returns `422 zdr_route_unavailable` when its required ZDR providers (for example `vaaya` and `munito`) are not connected. The runner marks such models dead for the run and moves on to the other entries, so put known-good models first, e.g.:

```text
CUSTOM_AI_MODELS = wireseal/vision,wireseal/never-stop,wireseal/flagship,wireseal/combo/someone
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
- **Cross-provider recheck (on by default):** Pass 2 of every question is answered by a *different* provider than Pass 1 when one is available, then Pass 3 audits any disagreement. If every alternative fails, it retries the Pass 1 provider instead of giving up.

## Optional Repository Variables

Set these under **Settings -> Secrets and variables -> Actions -> Variables** (empty = built-in default):

| Variable | Default | Purpose |
|---|---|---|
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

Every configured provider stays in the chain even if it is not listed in `AI_PROVIDER_ORDER`; unlisted providers are appended as extra fallbacks.

## Unattended / Scheduled Runs

The workflow runs automatically using the cron schedule in `.github/workflows/geneo.yml` (all times **IST**, via `timezone: Asia/Kolkata`):

- **Mon-Sat 11:30-15:00 IST** — every 10-15 minutes
- **Sat 18:00-19:00 IST** — every 10-15 minutes
- **Sun 13:00-14:00 IST** — every 10-15 minutes

Scheduled runs execute `python geneo_runner.py --once` (without `--verify`/`--force`). The runner's `in_active_window()` matches those windows and adds a 15-minute grace period so a run that GitHub starts late (scheduled workflows can be delayed at busy times) still executes.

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
