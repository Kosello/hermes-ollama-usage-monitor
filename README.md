# Hermes Ollama Usage Monitor

> **⚠️ WORK IN PROGRESS — expect bugs.** This plugin is under active development.
> The core usage scraper and desktop chip/pane work, but you may hit rough edges
> (stale cache, parser breakage when Ollama changes their HTML, price-chain
> mismatches). If something breaks, [open an issue](https://github.com/Kosello/hermes-ollama-usage-monitor/issues).

Live Ollama Cloud usage in Hermes Agent — session & weekly quotas, per-model request counts, weekly history, honest subscription/API comparisons with cache break-even analysis, and threshold alerts, right in the desktop app. Plus a **standalone CLI** that works without Hermes.

![Ollama Cloud](https://img.shields.io/badge/ollama-cloud-000000?logo=ollama&logoColor=white)
![CI](https://github.com/Kosello/hermes-ollama-usage-monitor/actions/workflows/ci.yml/badge.svg)

![Plugin pane screenshot](docs/screenshot-plugin.png)

## Quick install

```bash
hermes plugins install Kosello/hermes-ollama-usage-monitor
```

The repository now includes a unified-package manifest, Desktop module and API entry point for current Hermes installers. Enable the plugin if prompted, set up an API key or the optional cookie fallback (see [Install](#install)), and **fully quit and relaunch Hermes Desktop** to mount the Python backend routes. JavaScript-only updates can use ⌘K → Reload desktop plugins. The split backend/Desktop layout below remains available for manual installs.

## What it shows

- **Statusbar chip** — always-visible `Pro S25% W35%` summary, color-coded (yellow ≥75%, red ≥90%)
- **Desktop pane** — full details, each section toggleable via ⚙:
  - Session & weekly usage % + reset times
  - **Per-model breakdown** — request counts and Ollama usage-bar share (session + weekly)
  - **API-equivalent cost** — recorded-token subtotals by model with explicit missing-call counts.
  - **Plan vs API** — estimated Ollama $/1M versus real API $/1M for each model, plus Ollama/API percentage
  - **Cache break-even** — per model, the cache hit rate at which the API becomes cheaper than the subscription. Shows your **real API cache rate** from other provider keys (DeepSeek, OpenRouter, etc.)
  - **Saved costs** — weekly snapshots and measured lifetime subtotals; legacy comparisons stay separate.
  - **API usage percentage** — compact Ollama/API ratio per model
  - **Price comparison** — raw $/1M numbers side by side
  - **Weekly history** — last 8 weeks of usage snapshots with trend arrow (↑/↓/→)
- **Threshold alerts** — macOS notification when weekly usage crosses 75% (warning) / 90% (critical), once per threshold per week
- **Daily usage line** — one short summary in chat every morning (`📊 Ollama Cloud: weekly 44.7% · session 81.6% · top: glm-5.2`)
- Auto-refreshes every 60s; chip click, pane refresh, and the ⌘K command all bypass the backend cache.
- Freshness is explicit: last successful fetch time is preserved, and failed requests visibly mark retained readings stale. Invalid payloads never become a fabricated 0% or enter history.

## Why

Use the official API for balances, exact resets and grouped requests. A settings cookie is optional for matched usage bars. See [measured mode](#measured-mode-what-the-numbers-mean) below.

## Install

### 1. Backend (Python plugin)

```bash
mkdir -p ~/.hermes/plugins/ollama-usage-monitor
cp plugin.yaml __init__.py ~/.hermes/plugins/ollama-usage-monitor/
cp -r backend dashboard desktop ~/.hermes/plugins/ollama-usage-monitor/
hermes plugins enable ollama-usage-monitor
```

### 2. Desktop plugin

```bash
mkdir -p ~/.hermes/desktop-plugins/ollama-usage-monitor
cp desktop/plugin.js ~/.hermes/desktop-plugins/ollama-usage-monitor/
```

Then in the app: **⌘K → Reload desktop plugins**

### 3. Optional cookie (usage bars or fallback)

- **macOS Keychain** (recommended on macOS):
  ```bash
  security add-generic-password -s hermes-ollama-cookie -a ollama -w '<cookie>' -U
  ```
- **or a plain file** (works on any OS):
  ```bash
  echo '__Secure-session=<value>' > ~/.hermes/ollama_cookie.txt
  chmod 600 ~/.hermes/ollama_cookie.txt
  ```

Get `__Secure-session` from the browser's DevTools → Application/Storage → Cookies → `https://ollama.com`. It is an HttpOnly login token; keep it private. The plugin uses it to fetch the settings page because that page includes the per-model usage-bar shares required for Ollama $/1M estimates.

Storage selection via `OLLAMA_COOKIE_SOURCE`: `auto` (default), `keychain`, or `file`.

### 4. Plan tier (optional — defaults to Pro)

The API doesn't expose your plan tier (Pro/Free/Max), which affects budget calculations. Three ways to set it:

- **In the desktop pane** — click ⚙ → choose Free / Pro / Max. Persists to `~/.hermes/ollama-usage-plan.txt`.
- **Config file:**
  ```bash
  echo 'pro' > ~/.hermes/ollama-usage-plan.txt
  ```
- **Environment variable:** `export OLLAMA_PLAN=pro`

Precedence is **config file → environment → scraped plan → Pro default**, consistently for both cookie and API data. A manually selected tier overrides the scraped tier before economics are calculated.

### 5. API key (recommended)

Configure `OLLAMA_API_KEY` in the backend environment, or use `ollama_api_key.txt` in the active Hermes home with mode 600. The environment wins. No browser cookie is required for metered mode. The monitor retries after rate limits and marks retained data stale when a refresh fails. The optional CLI cron scripts use `/api/balance` with a key, otherwise the settings page.

### 6. Restart

**Fully quit and relaunch Hermes Desktop** (⌘Q, not just close the window) after installing or changing the Python backend. `hermes gateway restart` does not reload Desktop's API server. For JavaScript-only changes, use **⌘K → Reload desktop plugins** if the file watcher does not pick them up. Current builds manage enable/disable decisions under **Capabilities → Plugins**; older builds may differ.

### Profiles and privacy

The Python backend resolves files through Hermes's `get_hermes_home()` on each call, including request-local profile overrides. Cookie/API-key files, plan choices, accounting (`state.db`), prices, histories, reports, and memory caches are profile-isolated. The paths shown above assume the default profile; use your active `HERMES_HOME` for a named profile. Renderer quota caches are also scoped by profile and connection.

The default macOS profile keeps the legacy Keychain account `ollama`. A named home uses `ollama-<first 16 hex characters of SHA-256 of its resolved home path>` under the same service. A profile-local cookie file is the simplest portable setup. Set `OLLAMA_KEYCHAIN_ACCOUNT` only when you **deliberately want a shared Keychain item**. Environment credentials (`OLLAMA_API_KEY`) and plan overrides (`OLLAMA_PLAN`) are explicit process-level configuration, not implicit credential copying. The optional one-shot cron helpers also honor their launch-time Hermes home and Keychain identity. The standalone script uses its own credentials or the default Hermes API-key file; it does not switch with the Desktop profile.

Tokens and cookies stay in the backend. Failure responses carry sanitized source/status messages, never raw exception URLs or authorization headers. This is not affiliated with Ollama or Nous Research.

### 7. Optional: alerts + daily line (cron)

```bash
# copy the helper scripts
cp scripts/ollama_usage_watch.py ~/.hermes/scripts/
cp scripts/ollama_usage_daily.py ~/.hermes/scripts/

# then in Hermes:
#   cronjob create:  ollama-usage-watchdog  → 30m → no_agent → ollama_usage_watch.py
#   cronjob create:  ollama-usage-daily     → 0 9 * * * → no_agent → ollama_usage_daily.py
```

The watchdog is **silent** until a threshold is crossed (no token cost, no spam). It also snapshots weekly usage into the history file, so history is recorded even when the desktop app is closed.

## Measured mode: what the numbers mean

This version targets **session/weekly plans**, not monthly credit balances. With a key, a refresh reads [balance](https://docs.ollama.com/api/balance) and [cloud usage](https://docs.ollama.com/api/cloud-usage) (24h/hourly and 7d/daily, both `group_by=model`, scope `self`). No inference call is made. Allowance used is `100 − remaining_percent`. The provider's rolling totals are **not** the current quota windows: only whole buckets from reset minus 5 hours or 7 days to each response's `until` are counted, including the current partial bucket. Misaligned, incomplete or inconsistent series are rejected. Web search/fetch and the top-ten remainder stay visible but are not model tokens. Usage can arrive late.

**Token coverage** is measured calls / named model requests. Cloud group totals win if complete. Otherwise, for each exact model ID the larger of two *overlapping* local samples is used, never their sum: timestamped Hermes events (preferred on ties), or `ollama-cloud` usage aggregates wholly inside the window. An aggregate straddling a boundary is excluded. More local calls than cloud requests is a conflict, not 100% coverage. This is a count comparison, not a join on provider request IDs. Use one Ollama account per profile; changing the account requires a fresh profile. Different machines or non-Hermes clients can create gaps.

**API equivalent** = `(uncached × input rate + cache reads × cache rate + output × output rate) / 1,000,000`. Ollama's `input_tokens` includes cache hits; Hermes canonical input excludes them. Cache writes are treated as ordinary input. Reasoning is not added a second time. Without a published cache discount the regular input price applies. Rates are reference prices at refresh, not historical invoices. Manual rates take precedence; DeepSeek shows [direct pricing](https://api-docs.deepseek.com/quick_start/pricing) with a weekday UTC schedule and alternative all-off-peak vs all-peak scenarios (no holiday calendar). Other models use OpenRouter references or built-ins. Service fees and tax are excluded.

**Relative cost** compares each observed model subtotal with the sum of priced subtotals, not with request share or quota share. The weekly subscription reference is `monthly price × 12 × 7 / 365.2425`. An incomplete sample is never presented as full savings. When a matching settings page is available, weekly bar allocation requires the same reset, counts, model set, near-identical utilization and a full model token sample. Quota-weighted plan value is an estimate, never a charge. A quota sample requires two successful snapshots at most 180 seconds apart with identical resets, nondecreasing gauges, no remainder and the same single model request increase in both windows. These are **percentage points (pp)**, not an official model price. Rounding and reporting lag remain possible. No extrapolation to unsampled traffic.

History contains the last observed snapshot per week, not a claim that every week was complete. Once metered records exist, lifetime cost uses their stored subtotals and excludes older estimated-only rows. The legacy cookie-only estimator still works without a key. Only that mode uses average token profiles, `tokens_per_request`, and hypothetical cache rates. Keep credentials and usage files private.

### Hermes event collector

Enable the unified plugin in the Hermes process making the calls, not just the Desktop pane. On compatible builds its `post_api_request` hook writes `ollama-usage-events.sqlite3` in the active Hermes home, with timestamp, requested model, canonical token counts and a hashed request ID for deduplication. No prompts, completions, session IDs, URLs or keys are saved. The ledger grows locally until archived. Access to `state.db` is read-only. Without hooks or complete rows the dashboard still shows balances and request counts. Calls outside this profile are not automatically captured. Refreshing the dashboard does not enable recording on other hosts.

## Legacy estimator (settings page only)

The following average-based calculations apply only to the non-metered display.

### Estimated Ollama $/1M

```text
allocated plan value = 7-day plan equivalent × observed weekly quota fraction × normalized model usage-bar share
Ollama $/1M          = allocated plan value / estimated model tokens × 1,000,000
```

This is an effective plan-price estimate—not an Ollama token tariff. The fixed 7-day plan equivalent is scaled by the observed weekly quota fraction (so a week that's only 3% used doesn't get the full plan fee), then allocated across models by Ollama's own usage-bar shares, normalized so rounded bars reconcile exactly. Token volume comes from historical Hermes averages because Ollama does not expose current-window tokens or cache reads. A bar rounded to `0.0%` is reported as unavailable rather than guessed. API-only mode also reports per-model Ollama $/1M as unavailable because request share is not quota share.

### API-equivalent cost

```text
$/req = uncached_input × input_rate
      + cached_input   × cache_rate
      + output         × output_rate
```

In this mode, the API equivalent is a hypothetical cost using historic average token counts, not measured window tokens.

```text
$/req (cached) = prompt × (1 − cache_rate) × input_rate
               + prompt × cache_rate       × cache_rate
               + output                   × output_rate
```

Real cache rates are resolved per model from Hermes `state.db` (`billing_provider != 'ollama-cloud'`). When the same model was used via several providers, the rate from the provider with the most recorded calls wins (largest sample). OpenRouter is the fallback — native provider keys (DeepSeek, xAI, OpenAI, etc.) take priority because their cache rates reflect real platform behavior.

### Cache break-even

```text
break-even cache % = the cache hit rate at which API cost = subscription allocation per request
```

For each model, the break-even is the cache hit rate where the pay-per-token API cost equals the model's subscription allocation. Above it, the API is cheaper; below it, the subscription wins. `>100%` means even perfect caching can't make the API cheaper. The section also shows your **real API cache rate** from other providers — so you can see at a glance whether you're above or below the threshold with your actual usage patterns.

### Lifetime break-even

Aggregates all saved weekly history records: per-model request counts, usage-bar shares, and plan allocations across all recorded weeks. Applies the same break-even math with today's resolved API prices and token profiles. Shows which models were consistently plan-wins versus borderline over the full recorded period.

### Plan vs API table

The **Plan vs API** table compares each model's estimated Ollama effective $/1M with its real pay-per-token API effective $/1M. `Ollama/API` shows the Ollama estimate as a percentage of the API estimate; lower means better subscription value. API input/cache/output component rates are displayed separately.

Historical Hermes usage stores uncached input and cache-read input as separate canonical buckets. Request counts come from Ollama. Token mix comes from historical Hermes `session_model_usage` averages; an unknown model uses the request-weighted all-model average, then a 1000-input/500-output fallback when no local data exists. Prices use this per-model chain:

| Level | Prices (per 1M tokens) | Tokens per request |
|---|---|---|
| 1 | **Manual override** for that model in `~/.hermes/ollama-usage-prices.json` | **Manual override** for that model (`tokens_per_request`) |
| 2 | **Live OpenRouter fetch** (cached 24h) | **Hermes state.db** per-model average |
| 3 | Builtin defaults (bundled table) | Request-weighted all-model `state.db` average |
| 4 | — | 1000 in + 500 out assumption |

The pane shows which source was used: `Prices: OpenRouter (live) · Tokens: Hermes state.db`. To pin prices yourself, copy `ollama-usage-prices.example.json` → `~/.hermes/ollama-usage-prices.json` and edit; delete the file to revert to automatic.

Manual entries merge on top of automatic data; a partial override does not hide other models. Cache-hit input uses the published cache rate. If no cache rate is published, the normal input rate is used — missing pricing never means free cache.

## Caveats

- Cookie scraping is brittle. Keep the cookie private; matching bars are optional.
- API equivalents are not Ollama charges, regardless of coverage.
- Works only in the Hermes **desktop** app (the backend loads in the Desktop API server; the chip/pane need the desktop UI). The `/ollama` slash command from the [community plugin](https://github.com/3L0935/hermes-plugins) covers CLI/TUI. For non-Hermes users, see the **Standalone CLI** below.

## Standalone CLI (no Hermes needed)

`standalone/ollama-cloud-watch.py` — a single Python file, zero dependencies (stdlib only). Works on macOS, Linux, Windows.

```bash
# Print current usage once
python standalone/ollama-cloud-watch.py

# Poll every 30 minutes, record history, fire threshold alerts
python standalone/ollama-cloud-watch.py --watch

# Record one snapshot (good for cron)
python standalone/ollama-cloud-watch.py --history

# Silent alert if threshold crossed (cron watchdog)
python standalone/ollama-cloud-watch.py --alert

# Generate full stats MD report
python standalone/ollama-cloud-watch.py --report --open

# Serve the self-contained dashboard
python standalone/ollama-cloud-watch.py --serve

# When Hermes API already uses IPv4 port 8642, keep it working and bind the
# dashboard to IPv6 loopback at the same localhost URL:
python standalone/ollama-cloud-watch.py --serve --host ::1 --port 8642
```

**Recommended API-key setup:**
```bash
(umask 077; touch ~/.ollama-cloud-api-key.txt) && chmod 600 ~/.ollama-cloud-api-key.txt
# Paste the key into that file, or export OLLAMA_API_KEY.
```

The cookie/Keychain setup remains available as a fallback if the official API
cannot be used.

**Cron examples (non-macOS or without Hermes):**
```bash
# Watchdog every 30 min
*/30 * * * * python /path/to/ollama-cloud-watch.py --alert
# Daily summary at 9am
0 9 * * * python /path/to/ollama-cloud-watch.py --history
```

History is written to `~/.ollama-cloud-history.jsonl` and sessions to `~/.ollama-cloud-sessions.jsonl` — independent from the Hermes plugin's files.

## Development

```bash
python -I tests/test_parser.py
python -I tests/test_backend.py
python -I tests/test_cron.py
python -I tests/test_precision.py
node --check desktop/plugin.js
node tests/test_frontend.mjs
```

CI runs the offline suites and syntax checks on every main-branch push and pull request. Backend/cron tests use temporary profiles; the Desktop harness mocks React and the SDK to exercise actual handlers, **not to prove visual activation**. Tests require Python 3.10+ and Node 20+, no credentials and no third-party Python dependencies.

## Files

```
plugin.yaml                   # unified-package manifest for hermes plugins install
dashboard/
  manifest.json               # unified API manifest (same as backend copy)
  plugin_api.py               # forwards to the authoritative backend source
backend/
  plugin.yaml                 # Hermes plugin manifest
  dashboard/
    manifest.json             # backend API manifest
    plugin_api.py             # FastAPI router → scrapes ollama.com/settings
desktop/
  plugin.js                   # desktop plugin (statusbar chip + pane)
standalone/
  ollama-cloud-watch.py       # standalone CLI (no Hermes needed, stdlib only)
scripts/
  ollama_usage_watch.py       # threshold watchdog (Hermes cron, silent unless crossed)
  ollama_usage_daily.py       # daily one-line usage summary (Hermes cron)
tests/
  test_parser.py              # parser/pricing smoke test
  test_backend.py             # validation, source fallback, profiles, freshness
  test_cron.py                # cron storage safety and stdout contracts
  test_frontend.mjs           # mocked SDK handler/state regressions
  fixtures/settings_page.html # saved page snapshot for CI
```

## License

MIT
