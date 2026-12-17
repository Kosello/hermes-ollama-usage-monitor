"""
Ollama Cloud Usage — backend API routes for the desktop plugin.

Mounted at /api/plugins/ollama-usage-monitor/ by the Hermes plugin backend.
Reads authenticated balance and usage. Optional settings-page bars are
accepted only for matching weekly counters.

Cookie storage (portable — works on any OS):
  - macOS Keychain  (service 'hermes-ollama-cookie', profile-scoped account)
  - or plain file   ~/.hermes/ollama_cookie.txt  (__Secure-session=<value>)
  Selection via env OLLAMA_COOKIE_SOURCE=auto|keychain|file (default: auto).
  'auto' = Keychain if a cookie is stored there, otherwise the file.
"""

from __future__ import annotations

import json
import hashlib
import math
import urllib.error
import logging
import os
import re
import sqlite3
import subprocess
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter
from pydantic import BaseModel

try:
    from hermes_constants import get_hermes_home
except ImportError:  # Offline tests and direct module use without Hermes installed.
    def get_hermes_home() -> Path:
        return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes").expanduser()


def _profile_path(filename: str | Path) -> Path:
    return Path(get_hermes_home()) / filename


def _keychain_account() -> str:
    """Keep the legacy default item; never share it implicitly with named homes."""
    explicit = os.environ.get("OLLAMA_KEYCHAIN_ACCOUNT", "").strip()
    if explicit:
        return explicit
    home = Path(get_hermes_home()).expanduser().resolve()
    if home == (Path.home() / ".hermes").resolve():
        return KEYCHAIN_ACCOUNT
    suffix = hashlib.sha256(str(home).encode()).hexdigest()[:16]
    return f"{KEYCHAIN_ACCOUNT}-{suffix}"


logger = logging.getLogger(__name__)

router = APIRouter()

COOKIE_FILE = "ollama_cookie.txt"
KEYCHAIN_SERVICE = "hermes-ollama-cookie"
KEYCHAIN_ACCOUNT = "ollama"
SETTINGS_URL = "https://ollama.com/settings"
API_KEY_FILE = "ollama_api_key.txt"
TIMEOUT = 15
CACHE_TTL_SECONDS = 60
HISTORY_FILE = "ollama-usage-history.jsonl"
HISTORY_MAX_WEEKS = 8
SESSION_FILE = "ollama-usage-sessions.jsonl"
REPORT_FILE = "ollama-usage-report.md"
REPORTS_DIR = "ollama-usage-reports"
SESSION_LOG_CAP = 500

# ── Price / token fallback chain ──────────────────────────────────────────
# Priority: manual override file  →  live OpenRouter (24h cache)  →  builtin.
PRICE_OVERRIDE_FILE = "ollama-usage-prices.json"
PRICE_CACHE_FILE = "ollama-usage-price-cache.json"
STATE_DB = "state.db"
PRICE_CACHE_TTL_SECONDS = 24 * 3600
OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"

_usage_caches: dict = {}
_price_caches: dict = {}


def _cache_for_profile() -> dict:
    key = str(Path(get_hermes_home()).expanduser().resolve())
    return _usage_caches.setdefault(key, {"ts": 0, "data": None})


def _prices_for_profile() -> dict:
    key = str(Path(get_hermes_home()).expanduser().resolve())
    return _price_caches.setdefault(key, {"ts": 0, "prices": None, "source": None})


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _relative_reset(iso_str: str) -> str:
    """Format a reset timestamp as compact relative time: '4h', '23 min', '2 days'."""
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        total_s = int((dt - _utc_now()).total_seconds())
        if total_s <= 0:
            return "now"
        minutes = total_s // 60
        if minutes < 60:
            return f"{minutes} min"
        hours = minutes // 60
        if hours < 24:
            return f"{hours}h"
        days = hours // 24
        return f"{days} day" if days == 1 else f"{days} days"
    except (ValueError, TypeError):
        return iso_str


def _cookie_source() -> str:
    """Resolve the cookie storage source: auto | keychain | file."""
    return os.environ.get("OLLAMA_COOKIE_SOURCE", "auto").strip().lower()


def _keychain_cookie() -> str | None:
    """Read cookie from macOS Keychain. Returns None if unavailable/empty."""
    if _cookie_source() == "file":
        return None
    try:
        out = subprocess.run(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE,
             "-a", _keychain_account(), "-w"],
            capture_output=True, text=True, timeout=10,
        )
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        pass  # not macOS / no security binary / timeout
    return None


def _keychain_store_cookie(cookie: str) -> bool:
    """Store cookie in macOS Keychain. Returns False on non-macOS or failure."""
    try:
        # Try delete-then-add so an expired cookie gets replaced.
        subprocess.run(
            ["security", "delete-generic-password", "-s", KEYCHAIN_SERVICE,
             "-a", _keychain_account()],
            capture_output=True, text=True, timeout=10,
        )
        add = subprocess.run(
            ["security", "add-generic-password", "-s", KEYCHAIN_SERVICE,
             "-a", _keychain_account(), "-w", cookie, "-U"],
            capture_output=True, text=True, timeout=10,
        )
        return add.returncode == 0
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        return False


def _load_cookie() -> str:
    """Read the session cookie — Keychain first (auto), then the file."""
    source = _cookie_source()
    if source in ("auto", "keychain"):
        kc = _keychain_cookie()
        if kc:
            return kc
        if source == "keychain":
            raise FileNotFoundError(
                f"No cookie in macOS Keychain ({KEYCHAIN_SERVICE}/{_keychain_account()}).\n"
                f"Store it with: security add-generic-password -s {KEYCHAIN_SERVICE} "
                f"-a {_keychain_account()} -w '<cookie>'"
            )

    if source in ("auto", "file"):
        if not _profile_path(COOKIE_FILE).exists():
            raise FileNotFoundError(
                f"Cookie file not found at {_profile_path(COOKIE_FILE)}\n"
                f"Run: echo '__Secure-session=<value>' > {_profile_path(COOKIE_FILE)}"
            )
        cookie = _profile_path(COOKIE_FILE).read_text().strip()
        if not cookie:
            raise ValueError("Cookie file is empty")
        return cookie

    raise ValueError(f"Unknown OLLAMA_COOKIE_SOURCE: {source} (use auto|keychain|file)")


def _fetch_settings_page(cookie: str) -> str:
    """Fetch the Ollama settings page with the session cookie."""
    req = urllib.request.Request(
        SETTINGS_URL,
        headers={
            "Cookie": cookie,
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:136.0) Gecko/20100101 Firefox/136.0",
            "Accept": "text/html,application/xhtml+xml",
        },
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read().decode("utf-8", errors="replace")


# ── Official API (fallback; cookie page exposes per-model quota weights) ────────────

def _load_api_key() -> str | None:
    """Read the official API key — env first, then the file."""
    env_key = os.environ.get("OLLAMA_API_KEY")
    if env_key:
        return env_key
    if os.environ.get("OLLAMA_API_KEY_SOURCE", "file") == "file" and _profile_path(API_KEY_FILE).exists():
        key = _profile_path(API_KEY_FILE).read_text().strip()
        if key and not key.startswith("__Secure-session"):
            return key
    return None


def _fetch_usage_api(api_key: str) -> dict:
    """One read-only sample. Never forward the bearer token across redirects."""
    def get(path):
        req = urllib.request.Request('https://ollama.com/api/' + path,
                                     headers={'Accept': 'application/json'})
        req.add_unredirected_header('Authorization', 'Bearer ' + api_key.strip())
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return json.load(resp)

    balance = get('balance')
    included = balance.get('included')
    if not isinstance(included, dict) or not all(k in included for k in ('session', 'weekly')):
        # Monthly credit plans have no 5h/weekly windows. Do not invent them.
        raise ValueError('Not a session/weekly plan')
    return {'included': included, 'hourly': get('usage?range=24h&group_by=model'),
            'daily': get('usage?range=7d&group_by=model')}


def _instant(value):
    if not isinstance(value, str):
        raise ValueError('Missing timestamp')
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        raise ValueError('Naive timestamp')
    return dt.astimezone(timezone.utc)


def _count(n):
    if type(n) is not int or n < 0:
        raise ValueError('Invalid counter')
    return n


def _window(series, start, reset, hourly):
    """Slice [start, as_of) only at real bucket edges, never prorate requests."""
    step = timedelta(hours=1) if hourly else timedelta(days=1)
    if (not isinstance(series, dict) or series.get('scope') != 'self'
            or series.get('group_by') != 'model'
            or series.get('range') != ('24h' if hourly else '7d')
            or series.get('granularity') != ('hour' if hourly else 'day')
            or not isinstance(series.get('buckets'), list)):
        raise ValueError('Unknown series')
    cursor, end = _instant(series.get('from')), _instant(series.get('until'))
    if not cursor <= start <= end < reset or (start - cursor) % step:
        raise ValueError('Unaligned boundary or reset during sample')
    rows = {}
    count = rolling = 0
    for bucket in series['buckets']:
        if not isinstance(bucket, dict) or _instant(bucket.get('from')) != cursor:
            raise ValueError('Missing, duplicate or reordered bucket')
        stop = _instant(bucket.get('until'))
        if stop != min(cursor + step, end) or stop <= cursor:
            raise ValueError('Inconsistent time series')
        include = cursor >= start
        cursor = stop
        groups = bucket.get('groups')
        if not isinstance(groups, list):
            raise ValueError('Missing groups')
        seen = set()
        size = 0
        for g in groups + ([bucket['remainder']] if 'remainder' in bucket else []):
            if not isinstance(g, dict):
                raise ValueError('Invalid group')
            other = g is bucket.get('remainder')
            name = 'Other (unattributed)' if other else g.get('model')
            if (not isinstance(name, str) or not name.strip() or name in seen
                    or (not other and (name == 'Other (unattributed)' or re.search(r'[<>&\x00-\x1f]', name)))):
                raise ValueError('Invalid or duplicate model')
            seen.add(name)
            n = _count(g.get('request_count'))
            size += n
            if not include or not n:
                continue
            kind = 'remainder' if other else 'web' if name in ('web_search','web_fetch') else 'model'
            row = rows.setdefault(name, dict(model=name, kind=kind, requests=0,
                                             reported_tokens=[0, 0, 0], ollama_usage_usd=0.0))
            row['requests'] += n
            # Cloud input INCLUDES cache; Hermes canonical input does not.
            fields = ('input_tokens', 'cached_input_tokens', 'output_tokens')
            if all(k in g for k in fields):
                prompt, cached, output = (_count(g[k]) for k in fields)
                tokens = [_count(prompt - cached), cached, output]
                if row['reported_tokens'] is not None:
                    row['reported_tokens'] = [a+b for a,b in zip(row['reported_tokens'], tokens)]
            else:
                row['reported_tokens'] = None
            usd = g.get('usage_usd')
            if usd is None:
                row['ollama_usage_usd'] = None
            elif type(usd) not in (int,float) or not math.isfinite(usd) or usd < 0:
                raise ValueError('Invalid usage value')
            elif row['ollama_usage_usd'] is not None:
                row['ollama_usage_usd'] += usd
        if size != _count(bucket.get('request_count')):
            raise ValueError('Grouped requests do not reconcile')
        rolling += size
        if include:
            count += size
    if cursor != end or not series['buckets'] or rolling != _count(series['totals'].get('request_count')):
        raise ValueError('Incomplete series')
    for row in rows.values():
        row['share_pct'] = round(100 * row['requests'] / count, 2)
    return sorted(rows.values(), key=lambda r:-r['requests']), end


def _observations(start, end):
    """Use exactly one source per model. Never sum overlapping hook/DB samples."""
    state = _profile_path(STATE_DB)
    queries = [
        ('Hermes events', state.with_name('ollama-usage-events.sqlite3'),
         """SELECT model, COUNT(*), SUM(uncached), SUM(cached), SUM(output)
            FROM events WHERE ts >= ? AND ts < ? GROUP BY model"""),
        ('Hermes aggregates', state,
         """SELECT model, SUM(api_call_count), SUM(input_tokens + cache_write_tokens),
                   SUM(cache_read_tokens), SUM(output_tokens)
            FROM session_model_usage WHERE billing_provider='ollama-cloud'
              AND first_seen >= ? AND last_seen < ? AND last_seen >= first_seen
              AND api_call_count > 0 AND input_tokens >= 0 AND cache_read_tokens >= 0
              AND output_tokens >= 0 AND cache_write_tokens >= 0
              AND input_tokens + cache_read_tokens + output_tokens > 0 GROUP BY model""")]
    result = {}
    for basis, path, sql in queries:
        try:
            if not path.is_file():
                continue
            db = sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=.25)
            try:
                for name, calls, uncached, cached, output in db.execute(sql, (start, end)):
                    if any(type(n) is not int or n < 0 for n in (calls, uncached, cached, output)):
                        continue
                    if calls > result.get(name, (0,))[0]:
                        result[name] = (calls, [uncached, cached, output], basis)
            finally:
                db.close()
        except (OSError, sqlite3.Error):
            continue  # older schema / locked DB: keep the gap visible
    return result


def _reference_price(name, prices, manual, source):
    # Never strip variants from measured counters. Only rates may be shared.
    base = name.split(':', 1)[0]
    if name in manual or base in manual:
        price, label = manual.get(name, manual.get(base)), 'manual'
    elif base in _DEEPSEEK_OFFICIAL_PEAK:
        if base == 'deepseek-v4-flash' and ':' not in name:
            base = 'deepseek-flash'
        price, label = _deepseek_official_price(base), 'DeepSeek spot'
    else:
        price, label = _lookup_price(prices, name), source
        if not price:
            price, label = _lookup_price(_BUILTIN_PRICES, name), 'builtin'
    if not price or len(price) != 3:
        return None
    a, b, c = price
    if any(type(v) not in (int,float) or not math.isfinite(v) or v < 0
           for v in (a, b, a if c is None else c)):
        return None
    return a, b, c, label


def _price_observed(row, period, tokens, n, reference):
    uncached, cached, output = tokens
    prompt = uncached + cached
    row.update(total_in_tokens=prompt, total_prompt_tokens=prompt, total_out_tokens=output,
               total_uncached_input_tokens=uncached, total_cache_read_tokens=cached,
               avg_in_tokens=round(prompt/n), avg_cache_tokens=round(cached/n),
               avg_out_tokens=round(output/n), avg_uncached_input_tokens=round(uncached/n),
               cache_hit_pct=round(100*cached/prompt, 2) if prompt else None)
    if not reference or not prompt+output:
        return None
    p_in, p_out, p_hit, label = reference
    hit = p_in if p_hit is None else p_hit
    # Price the sums, not rounded per-request averages. Round only in the UI.
    cost = math.fsum((uncached*p_in, cached*hit, output*p_out))/1e6
    row.update(api_input_per_1m=p_in, api_output_per_1m=p_out, api_cache_per_1m=hit,
               api_cache_price_published=p_hit is not None, api_cost_per_req=cost/n,
               api_effective_per_1m=cost*1e6/(prompt+output), rate_source=label,
               api_input_cost=uncached*p_in/1e6, api_cache_cost=cached*hit/1e6,
               api_output_cost=output*p_out/1e6)
    row['api_'+period+'_cost'] = cost
    row['low_usd'] = row['high_usd'] = cost
    if label == 'DeepSeek spot':
        # A session aggregate has no individual timestamps. Price two explicit
        # scenarios instead of pretending the refresh time was the time of use.
        base = row['model'].split(':', 1)[0]
        if row['model'] == 'deepseek-v4-flash':
            base = 'deepseek-flash'
        for field, rates in [('low_usd', _DEEPSEEK_OFFICIAL_OFFPEAK), ('high_usd', _DEEPSEEK_OFFICIAL_PEAK)]:
            read, write, out = rates[base]
            row[field] = math.fsum((uncached*write, cached*read, output*out))/1e6
    return cost


def _meter_costs(data):
    prices, source = _resolve_api_prices()
    overrides = _load_manual_price_overrides()['prices']
    monthly = PLAN_MONTHLY_USD.get((data.get('plan') or 'Pro').lower(), 20.0)
    fee = monthly / WEEKS_PER_MONTH
    data.update(subscription_monthly_cost=monthly, subscription_weekly_equivalent=fee,
                quota_weighted_plan_value=fee * data['weekly_used_pct']/100,
                price_source=source, token_source='observations only',
                api_assumption='Current reference rates on observed tokens; not an invoice')
    for period in ('session','weekly'):
        rows = data[period+'_models']
        local = _observations(_instant(data[period+'_start_iso']).timestamp(),
                              _instant(data[period+'_until_iso']).timestamp())
        total = sum(r['requests'] for r in rows)
        web = sum(r['requests'] for r in rows if r['kind']=='web')
        other = sum(r['requests'] for r in rows if r['kind']=='remainder')
        observed = priced = conflicts = token_total = 0
        costs, gaps = [], []
        for r in rows:
            name = r['model']
            r.update(observed_requests=0, plan_effective_per_1m=None, plan_pct_of_api=None,
                     api_break_even_cache_pct=None, token_basis='not observed')
            if r['kind'] != 'model':
                continue
            if r['reported_tokens'] is not None:
                n, tokens, basis = r['requests'], r['reported_tokens'], 'Ollama API'
            else:
                n, tokens, basis = local.get(name, (0, None, 'not observed'))
            if n > r['requests']:
                conflicts += 1
                r['token_basis'] = 'count mismatch'
                gaps.append(name)
                continue
            if not n or not tokens or not sum(tokens):
                gaps.append(name)
                continue
            r.update(observed_requests=n, token_basis=basis)
            token_total += sum(tokens)
            observed += n
            reference = _reference_price(name, prices, overrides, source)
            cost = _price_observed(r, period, tokens, n, reference)
            if cost is not None:
                priced += n
                costs.append(cost)
            if cost is None or n != r['requests']:
                gaps.append(name)
        known = math.fsum(costs) if costs else None
        complete = known if priced == total else None
        for row in rows:
            value = row.get('api_'+period+'_cost')
            if value is not None and known:
                row['priced_cost_share_pct'] = 100 * value / known
        model_calls = total - web - other
        data[period+'_meter'] = dict(requests=total, model_requests=model_calls, web_requests=web,
            other_requests=other, observed_requests=observed, priced_requests=priced,
            observed_tokens=token_total if observed else None, missing_requests=model_calls-observed,
            conflicts=conflicts, known_usd=known, complete=complete is not None,
            low_usd=math.fsum(r.get('low_usd',0) for r in rows) if costs else None,
            high_usd=math.fsum(r.get('high_usd',0) for r in rows) if costs else None)
        coverage = 100*priced/total if total else None
        if period == 'session':
            data.update(api_session_known_total=known, api_session_total=complete,
                        api_session_coverage_pct=coverage, api_session_unpriced=gaps)
        else:
            data.update(total_weekly_requests=total, api_known_window_total=known,
                        api_window_total=complete, api_weekly_total=complete,
                        api_price_coverage_pct=coverage, api_unpriced_models=gaps,
                        effective_subscription_cost_per_req=fee/total if total else None,
                        api_vs_plan_ratio=complete/fee if fee and complete is not None else None)


def _attach_bars(data, page):
    """Never interpret the model request histogram as quota weights."""
    try:
        page_rows = page['weekly_models']
        by_name = {r['model']: r for r in page_rows}
        if (_instant(page['weekly_reset_iso']) != _instant(data['weekly_reset_iso'])
                or len(page_rows) != len(by_name) or len(by_name) != len(data['weekly_models'])
                or abs(page['weekly_used_pct'] - data['weekly_used_pct']) > 0.11):
            return
        weights = {}
        for row in data['weekly_models']:
            bar = by_name[row['model']]
            if (row['kind'] == 'remainder' or row['requests'] != bar['requests']
                    or not 0 <= bar['share_pct'] <= 100):
                return
            weights[row['model']] = bar['share_pct']
        if not 99 <= sum(weights.values()) <= 101:
            return
    except (ValueError, KeyError, TypeError):
        return
    for row in data['weekly_models']:
        row['bar_share_pct'] = weights[row['model']]
    data['has_usage_bars'] = True
    amount = data['quota_weighted_plan_value']
    for row in data['weekly_models']:
        if row.get('observed_requests') != row['requests'] or row.get('bar_share_pct') is None:
            continue
        weight = row['bar_share_pct']/sum(r['bar_share_pct'] for r in data['weekly_models'])
        prompt, output = row['total_prompt_tokens'], row['total_out_tokens']
        allocation = amount*weight
        row['plan_effective_per_1m'] = allocation*1e6/(prompt+output)
        if row.get('api_weekly_cost'):
            row['plan_pct_of_api'] = 100*allocation/row['api_weekly_cost']
            p, c, o = (row[k] for k in ('api_input_per_1m','api_cache_per_1m','api_output_per_1m'))
            if prompt and p > c:
                row['api_break_even_cache_pct'] = max(0,100*(prompt*p + output*o - allocation*1e6)/(prompt*(p-c)))


def _cloud_usage(payload, plan):
    data = dict(plan=plan, source='api', meter_version=2, share_basis='requests',
                reset_estimated=False, reset_unavailable=False)
    for period, series, span in [('session','hourly',timedelta(hours=5)),
                                  ('weekly','daily',timedelta(days=7))]:
        block = payload['included'].get(period)
        remaining = block.get('remaining_percent') if isinstance(block,dict) else None
        if not isinstance(remaining, (int, float)) or isinstance(remaining, bool) or not 0 <= remaining <= 100:
            raise ValueError('Invalid remaining quota')
        iso = block.get('resets_at')
        reset = _instant(iso)
        start = reset - span
        rows, end = _window(payload.get(series), start, reset, period == 'session')
        data[period+'_models'] = rows
        data[period+'_start_iso'] = start.isoformat()
        data[period+'_until_iso'] = end.isoformat()
        data[period+'_reset_iso'] = iso
        data[period+'_reset'] = _relative_reset(iso)
        data[period+'_used_pct'] = round(100 - remaining, 8)
    if abs(_instant(data['session_until_iso']) - _instant(data['weekly_until_iso'])) > timedelta(minutes=1):
        raise ValueError('Inconsistent sample times')
    data['models'] = data['session_models']
    _meter_costs(data)
    return data


PLAN_FILE = "ollama-usage-plan.txt"
VALID_PLANS = ("free", "pro", "max")
PLAN_MONTHLY_USD = {"free": 0.0, "pro": 20.0, "max": 100.0}
WEEKS_PER_MONTH = 365.2425 / 12 / 7  # calendar-average 4.348 weeks/month


def _plan_choice(html: str | None = None, scraped_plan: str | None = None) -> tuple[str | None, str]:
    """Manual file → environment → already-fetched page → default."""
    try:
        if _profile_path(PLAN_FILE).exists():
            val = _profile_path(PLAN_FILE).read_text().strip().lower()
            if val in VALID_PLANS:
                return val.capitalize(), "config file"
    except OSError:
        pass
    env_plan = os.environ.get("OLLAMA_PLAN", "").strip().lower()
    if env_plan in VALID_PLANS:
        return env_plan.capitalize(), "environment"
    if scraped_plan and scraped_plan.lower() in VALID_PLANS:
        return scraped_plan.capitalize(), "settings page"
    if html is None:
        try:
            html = _fetch_settings_page(_load_cookie())
        except Exception:
            html = ""
    match = re.search(r'Cloud usage</span>\s*\n?\s*<span[^>]*>\s*(pro|free|max)\s*<',
                      html, re.IGNORECASE)
    if match:
        return match.group(1).capitalize(), "settings page"
    return None, "default (Pro)"


def _infer_plan(html: str | None = None, scraped_plan: str | None = None) -> str | None:
    return _plan_choice(html, scraped_plan)[0]


def _valid_usage(value, maximum: float) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and 0 <= value <= maximum and math.isfinite(value))


def _api_to_usage(api_data: dict, html: str = "") -> dict:
    """Convert the official API response into the internal usage dict shape.

    The legacy limits shape gives session/weekly usage as 0–1 floats and request
    counts, but no plan tier, exact reset timestamps, or per-model quota usage.
    We compute *request share* from request counts, never quota share. Reset
    timestamps remain unavailable. Both paths run the same cost enrichment.
    """
    if isinstance(api_data, dict) and 'included' in api_data:
        return _cloud_usage(api_data, _infer_plan(html))
    if not isinstance(api_data, dict) or not isinstance(api_data.get("limits"), dict):
        raise ValueError("Invalid API limits payload")
    limits = api_data["limits"]
    session = limits.get("session")
    weekly = limits.get("weekly")
    if any(not isinstance(block, dict) or not _valid_usage(block.get("usage"), 1)
           for block in (session, weekly)):
        raise ValueError("Missing or invalid API usage fractions")

    def _models(block: dict) -> list:
        raw_models = block.get("models", [])
        if not isinstance(raw_models, list):
            raise ValueError("Invalid API model list")
        models = []
        for model in raw_models:
            if not isinstance(model, dict):
                raise ValueError("Invalid API model record")
            name, count = model.get("name"), model.get("request_count")
            if (not isinstance(name, str) or not name.strip() or
                    not isinstance(count, int) or isinstance(count, bool) or count < 0):
                raise ValueError("Invalid API model name or request count")
            models.append({"model": name, "requests": count, "share_pct": None})
        total = sum(m["requests"] for m in models)
        if total > 0:
            for m in models:
                m["share_pct"] = round(m["requests"] / total * 100, 1)
        return models

    session_models = _models(session)
    weekly_models = _models(weekly)

    session_usage = session["usage"]
    weekly_usage = weekly["usage"]

    data = {
        "plan": _infer_plan(html),  # Reuse the cookie attempt; do not fetch it twice.
        "session_used_pct": round(session_usage * 100, 1),
        "weekly_used_pct": round(weekly_usage * 100, 1),
        "session_reset": None,
        "weekly_reset": None,
        "session_reset_iso": None,
        "weekly_reset_iso": None,
        "session_models": session_models,
        "weekly_models": weekly_models,
        "models": session_models,  # backward-compat
        "source": "api",
        "share_basis": "requests",
        "reset_estimated": False,
        "reset_unavailable": True,
    }

    # Run the same cost enrichment as the cookie path.
    _enrich_with_costs(data)
    return data


def _load_manual_price_overrides() -> dict:
    """Read manual price/token overrides from ~/.hermes/ollama-usage-prices.json.

    Format (all optional):
    {
      "models": {
        "glm-5.2": {"input": 1.40, "output": 4.40, "cache_read": 0.26},
        "deepseek-v4-flash": {"input": 0.14, "output": 0.28, "cache_read": 0.0028}
      },
      "tokens_per_request": {
        "glm-5.2": [100000, 3000, 20000]   # [in, out, cache_read]
      }
    }
    Returns {"prices": {...}, "tokens": {...}}.
    """
    result = {"prices": {}, "tokens": {}}
    try:
        if not _profile_path(PRICE_OVERRIDE_FILE).exists():
            return result
        data = json.loads(_profile_path(PRICE_OVERRIDE_FILE).read_text())

        # Normalize the documented object form to the tuple used internally.
        # Also accept a 3-item list/tuple for backward compatibility.
        for model, value in (data.get("models", {}) or {}).items():
            try:
                if isinstance(value, dict):
                    cache = value.get("cache_read")
                    result["prices"][model] = (
                        float(value["input"]),
                        float(value["output"]),
                        float(cache) if cache is not None else None,
                    )
                else:
                    result["prices"][model] = (
                        float(value[0]), float(value[1]),
                        float(value[2]) if value[2] is not None else None,
                    )
            except (KeyError, TypeError, ValueError, IndexError):
                logger.warning("ignoring invalid price override for %s", model)

        result["tokens"] = data.get("tokens_per_request", {}) or {}
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("price override file unreadable: %s", e)
    return result


def _fetch_openrouter_prices() -> dict:
    """Fetch API reference prices from OpenRouter's public model list.

    Returns {model_id: (input_per_1M, output_per_1M, cache_read_per_1M)}.
    OpenRouter route rates can differ from direct vendor pricing.
    Raises on network/parse failure so callers fall through the chain.
    """
    req = urllib.request.Request(
        OPENROUTER_MODELS_URL,
        headers={"User-Agent": "ollama-usage-monitor/1.1"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        payload = json.loads(resp.read().decode())
    prices = {}
    for m in payload.get("data", []):
        pid = m.get("id", "")
        pricing = m.get("pricing", {}) or {}
        inp = pricing.get("prompt")
        out = pricing.get("completion")
        cache = pricing.get("input_cache_read") or pricing.get("cache_read")
        try:
            # OpenRouter reports per-token prices; our internal convention is
            # USD per 1M tokens (matches the builtin table) — normalize here.
            prices[pid] = (float(inp) * 1e6, float(out) * 1e6,
                           float(cache) * 1e6 if cache is not None else None)
        except (TypeError, ValueError):
            continue
    if not prices:
        raise RuntimeError("OpenRouter model list returned no pricing")
    return prices


def _resolve_api_prices() -> tuple[dict, str]:
    """Resolve per-1M-token prices with per-model manual overrides.

    Automatic base: live OpenRouter (24h cache) → builtin defaults.
    Manual entries from ~/.hermes/ollama-usage-prices.json are merged on top,
    so a partial override does not make every other model disappear.
    """
    manual = _load_manual_price_overrides()["prices"]

    def _with_manual(base: dict, source: str) -> tuple[dict, str]:
        if not manual:
            return base, source
        merged = dict(base)
        merged.update(manual)
        return merged, f"{source} + manual overrides"

    now = time.time()
    if _prices_for_profile()["prices"] and (now - _prices_for_profile()["ts"]) < PRICE_CACHE_TTL_SECONDS:
        return _with_manual(_prices_for_profile()["prices"], _prices_for_profile()["source"])
    if _profile_path(PRICE_CACHE_FILE).exists():
        try:
            cached = json.loads(_profile_path(PRICE_CACHE_FILE).read_text())
            age = now - cached.get("fetched_at", 0)
            if age < PRICE_CACHE_TTL_SECONDS and cached.get("prices"):
                _prices_for_profile()["ts"] = now
                _prices_for_profile()["prices"] = cached["prices"]
                _prices_for_profile()["source"] = "OpenRouter (cached)"
                return _with_manual(cached["prices"], "OpenRouter (cached)")
        except (json.JSONDecodeError, OSError):
            pass
    try:
        live = _fetch_openrouter_prices()
        _prices_for_profile()["ts"] = now
        _prices_for_profile()["prices"] = live
        _prices_for_profile()["source"] = "OpenRouter (live)"
        try:
            _profile_path(PRICE_CACHE_FILE).write_text(json.dumps(
                {"fetched_at": now, "prices": live}, indent=2))
        except OSError:
            pass
        return _with_manual(live, "OpenRouter (live)")
    except Exception as e:
        logger.warning("OpenRouter price fetch failed: %s", e)

    return _with_manual(_BUILTIN_PRICES, "builtin defaults")


_BUILTIN_PRICES = {
    # USD per 1M tokens: input, output, cached input (OpenRouter snapshot Aug 2026).
    "deepseek-v4.1-flash": (0.15, 0.60, 0.003),
    "deepseek-v4.1-flash:cloud": (0.15, 0.60, 0.003),
    "deepseek-flash": (0.15, 0.60, 0.003),
    "glm-5.3": (1.40, 4.40, 0.26),
    "glm-5.3-flash": (0.15, 0.50, 0.03),
    "glm-5.2": (0.07, 0.22, 0.013),
    "glm-5.2:cloud": (0.07, 0.22, 0.013),
    "glm-5": (1.40, 4.40, 0.26),
    "deepseek-v4-flash:0731": (0.09, 0.18, 0.018),
    "deepseek-v4-flash": (0.14, 0.28, 0.028),
    "deepseek-v4-pro": (0.435, 0.87, 0.003625),
    "kimi-k3": (3.00, 15.00, 0.30),
    "minimax-m3": (0.30, 1.20, 0.06),
    "gemma4:31b": (0.10, 0.34, 0.10),
    "kimi-k2.7-code": (0.70, 3.50, 0.15),
    "kimi-k2.6": (0.95, 4.00, 0.16),
    "gpt-5.5": (5.00, 30.00, 0.50),
    "gpt-oss:120b": (0.037, 0.17, None),
    "nemotron-3-ultra": (0.60, 3.60, 0.20),
    "nemotron-3-super": (0.30, 0.90, None),
}


# ── Official DeepSeek-V4 API pricing (effective 2026-08-16 16:00 UTC) ──────
# Peak hours: 01:00–04:00 and 06:00–10:00 UTC, Monday–Friday; all other hours
# (including all weekend) are off-peak.
# USD per 1M tokens: input (cache hit), input (cache miss), output.
_DEEPSEEK_OFFICIAL_PEAK = {
    "deepseek-v4.1-flash": (0.006, 0.30, 1.20),
    "deepseek-flash": (0.006, 0.30, 1.20),
    "deepseek-v4-flash": (0.014, 0.44, 1.32),
    "deepseek-v4-pro": (0.044, 1.32, 3.96),
}
_DEEPSEEK_OFFICIAL_OFFPEAK = {
    "deepseek-v4.1-flash": (0.003, 0.15, 0.60),
    "deepseek-flash": (0.003, 0.15, 0.60),
    "deepseek-v4-flash": (0.007, 0.22, 0.66),
    "deepseek-v4-pro": (0.022, 0.66, 1.98),
}
# Peak windows: (start_hour, end_hour) inclusive-exclusive, UTC, Monday–Friday.
_DEEPSEEK_PEAK_WINDOWS = ((1, 4), (6, 10))
_DEEPSEEK_PRICING_EFFECTIVE_TS = 1786896000  # 2026-08-16 16:00 UTC


def _is_deepseek_peak_now() -> bool:
    """True if the current UTC time falls in a DeepSeek peak window.

    Peak runs Monday–Friday only — weekends are off-peak all day.
    """
    now = datetime.now(timezone.utc)
    if now.weekday() >= 5:
        return False
    return any(start <= now.hour < end for start, end in _DEEPSEEK_PEAK_WINDOWS)


def _deepseek_official_price(model: str) -> tuple | None:
    """Official DeepSeek-V4 (cache-hit, cache-miss, output) rate per 1M tokens.

    Applies the new official pricing when the current UTC time is past the
    effective timestamp (2026-08-16 16:00 UTC) and the model is one of the
    two DeepSeek-V4 models. Returns a 3-tuple matching the plugin convention
    ``(input, output, cached_input)`` where input is the cache-miss rate.
    """
    base = model.split(":", 1)[0]
    if base not in _DEEPSEEK_OFFICIAL_PEAK:
        return None
    if time.time() < _DEEPSEEK_PRICING_EFFECTIVE_TS:
        return None
    rates = _DEEPSEEK_OFFICIAL_PEAK if _is_deepseek_peak_now() else _DEEPSEEK_OFFICIAL_OFFPEAK
    cache_hit, cache_miss, output = rates[base]
    return (cache_miss, output, cache_hit)


def _lookup_price(API_PRICES: dict, model: str) -> tuple | None:
    """Resolve a dashboard model name to a price tuple.

    Matching order (first hit wins):
    0. Manual override key (``_resolve_api_prices`` merges these into the dict)
    1. Exact key match
    2. Official DeepSeek-V4 pricing (cache-hit, cache-miss, output) when the
       model is DeepSeek-V4 and the new official rates are effective — these
       beat stale OpenRouter snapshots.
    3. OpenRouter suffix match with ':' → '-' conversion
       (e.g. 'deepseek-v4-flash:0731' → 'deepseek-v4-flash-0731'
        matches 'deepseek/deepseek-v4-flash-0731')
    4. Normalized suffix match (strip separators, ignore '-it' suffix)
       (e.g. 'gemma4:31b' → 'gemma431b' matches 'google/gemma-4-31b-it')
    5. Base name (strip ':variant') exact + suffix
       (e.g. 'deepseek-v4-flash:0731' → 'deepseek-v4-flash'
        matches 'deepseek/deepseek-v4-flash')
    """
    if model in API_PRICES:
        return API_PRICES[model]

    # Official DeepSeek-V4 rates beat stale OpenRouter snapshots, but never
    # manual overrides (those are already merged into API_PRICES above).
    official = _deepseek_official_price(model)
    if official:
        return official

    # Ollama sometimes omits architecture/parameter suffixes used by
    # OpenRouter. Keep these explicit rather than fuzzy-matching the wrong SKU.
    aliases = {
        "nemotron-3-ultra": "nvidia/nemotron-3-ultra-550b-a55b",
        "nemotron-3-super": "nvidia/nemotron-3-super-120b-a12b",
    }
    alias = aliases.get(model)
    if alias and alias in API_PRICES:
        return API_PRICES[alias]

    # Ollama uses ':' for variants (e.g. 'model:0731'), OpenRouter uses '-'.
    hyphen_model = model.replace(":", "-")

    # 2. Try the full model name with ':' → '-' before stripping the variant.
    for key, val in API_PRICES.items():
        if key.endswith(f"/{hyphen_model}"):
            return val

    # 3. Normalized match: strip all separators, ignore common OpenRouter suffixes.
    def _norm(s: str) -> str:
        s = s.lower().replace("-", "").replace(":", "").replace(".", "")
        s = s.replace("_", "")
        # Strip OpenRouter trailing tags like ':free', '-it', '-instruct'
        for tag in ("it", "instruct", "free", "latest"):
            if s.endswith(tag):
                s = s[: -len(tag)]
        return s
    norm_model = _norm(hyphen_model)
    for key, val in API_PRICES.items():
        key_base = key.rsplit("/", 1)[-1] if "/" in key else key
        if _norm(key_base) == norm_model:
            return val

    # 4. Strip the variant and try base name.
    base = model.split(":")[0]
    if base in API_PRICES:
        return API_PRICES[base]
    for key, val in API_PRICES.items():
        if key.endswith(f"/{base}"):
            return val
    # Final offline gap-fill. Live/manual data still wins every earlier match.
    return _BUILTIN_PRICES.get(model) or _BUILTIN_PRICES.get(base)


def _resolve_token_averages(overrides: dict) -> tuple[dict, str]:
    """Resolve per-model average tokens/request.

    Hermes state.db is the automatic base. Manual entries are merged on top
    per model, so a partial override does not discard real data for all other
    models. The caller uses a weighted global state.db average for unknown
    models, then a fixed 1000/500 fallback only when no local data exists.
    """
    from_db = _real_token_averages()
    merged = dict(from_db)
    manual = {}
    for model, value in (overrides.get("tokens") or {}).items():
        try:
            manual[model] = (float(value[0]), float(value[1]), float(value[2]))
        except (TypeError, ValueError, IndexError):
            logger.warning("ignoring invalid token override for %s", model)
    merged.update(manual)

    if manual and from_db:
        return merged, "Hermes state.db + manual overrides"
    if manual:
        return merged, "manual overrides"
    if from_db:
        return merged, "Hermes state.db"
    return {}, "no token data"


def _parse_usage(html: str) -> dict:
    """Parse the settings page HTML for usage data."""
    result = {
        "plan": None,
        "session_used_pct": None,
        "session_reset": None,
        "weekly_used_pct": None,
        "weekly_reset": None,
        "models": [],
        "source": "cookie",
        "share_basis": "ollama_usage_bar",
        "reset_estimated": False,
    }

    # Plan tier
    plan_match = re.search(
        r'Cloud usage</span>\s*\n?\s*<span[^>]*>\s*(pro|free|max)\s*<',
        html, re.IGNORECASE
    )
    if plan_match:
        result["plan"] = plan_match.group(1).capitalize()
    else:
        fallback = re.search(r'(Pro|Free|Max)[^<]*Cloud usage', html, re.IGNORECASE)
        if fallback:
            result["plan"] = fallback.group(1).capitalize()
        else:
            plans = re.findall(r'\b(Pro|Free|Max)\b', html)
            if plans:
                result["plan"] = max(set(plans), key=plans.count)

    # Session usage %
    session_pct = re.search(r'Session usage\s+([0-9.]+)%', html)
    if session_pct:
        result["session_used_pct"] = float(session_pct.group(1))

    # Weekly usage %
    weekly_pct = re.search(r'Weekly usage\s+([0-9.]+)%', html)
    if weekly_pct:
        result["weekly_used_pct"] = float(weekly_pct.group(1))

    # Reset timestamps — data-time attributes, first two are session then weekly.
    # Stored as compact relative time for display ('4h', '2 days'), raw ISO
    # kept in session_reset_iso / weekly_reset_iso for the history week-key.
    resets = re.findall(r'data-time="([^"]*)"', html)
    if len(resets) >= 1:
        result["session_reset"] = _relative_reset(resets[0])
        result["session_reset_iso"] = resets[0]
    if len(resets) >= 2:
        result["weekly_reset"] = _relative_reset(resets[1])
        result["weekly_reset_iso"] = resets[1]

    # Per-model usage segments — the usage bars are segmented per model:
    # <div data-usage-segment data-model="glm-5.2" data-requests="33"
    #      style="width: 87.7%" aria-label="glm-5.2: 33 requests">
    # Session segments appear first, then weekly segments.
    weekly_pos = html.find("Weekly usage")
    session_segs = []
    weekly_segs = []
    for m in re.finditer(
        r'<button[^>]*data-usage-segment[^>]*>',
        html,
    ):
        tag = m.group(0)
        model_m = re.search(r'data-model="([^"]+)"', tag)
        req_m = re.search(r'data-requests="(\d+)"', tag)
        width_m = re.search(r'width:\s*([0-9.]+)%', tag)
        if not model_m or not req_m:
            continue
        seg = {
            "model": model_m.group(1),
            "requests": int(req_m.group(1)),
            "share_pct": float(width_m.group(1)) if width_m else None,
        }
        if weekly_pos != -1 and m.start() > weekly_pos:
            weekly_segs.append(seg)
        else:
            session_segs.append(seg)

    result["session_models"] = session_segs
    result["weekly_models"] = weekly_segs
    result["models"] = session_segs  # backward-compat: session segments

    result["plan"] = _infer_plan(html, result.get("plan"))
    for key in ("session_used_pct", "weekly_used_pct"):
        if result[key] is not None and not _valid_usage(result[key], 100):
            raise ValueError("Invalid settings-page usage percentage")
    _enrich_with_costs(result)
    return result


def _enrich_with_costs(data: dict) -> None:
    """Add honest subscription and pay-per-token estimates in place.

    Ollama quota percentage is not money spent. The fixed subscription is
    therefore represented only as a monthly price and its 7-day equivalent.
    API-equivalent values use request counts from Ollama, historical average
    token mix from Hermes, and per-token prices from the configured resolver.
    """
    weekly_segs = data.get("weekly_models") or []
    total_reqs = sum(max(int(s.get("requests") or 0), 0) for s in weekly_segs)

    # Fixed subscription economics. Never multiply the fee by quota usage:
    # 80% quota used does not mean 80% of the subscription fee was consumed.
    plan_key = (data.get("plan") or "pro").lower()
    monthly_cost = PLAN_MONTHLY_USD.get(plan_key, PLAN_MONTHLY_USD["pro"])
    weekly_equivalent = monthly_cost / WEEKS_PER_MONTH
    effective_sub_cpr = weekly_equivalent / total_reqs if total_reqs else 0.0

    data["subscription_monthly_cost"] = round(monthly_cost, 2)
    data["subscription_weekly_equivalent"] = round(weekly_equivalent, 4)
    data["effective_subscription_cost_per_req"] = round(effective_sub_cpr, 6)
    data["total_weekly_requests"] = total_reqs
    # Backward-compatible names for older frontends/history records.
    data["est_weekly_budget"] = round(weekly_equivalent, 2)
    data["est_cost_consumed"] = round(weekly_equivalent, 2)
    data["est_avg_cost_per_req"] = round(effective_sub_cpr, 6)
    data["quota_weighted_plan_value"] = round(
        weekly_equivalent * ((data.get("weekly_used_pct") or 0.0) / 100.0), 2
    )

    for seg in weekly_segs:
        reqs = max(int(seg.get("requests") or 0), 0)
        request_share = reqs / total_reqs if total_reqs else 0.0
        seg["request_share_pct"] = round(request_share * 100.0, 1)
        seg["est_cost"] = round(weekly_equivalent * request_share, 4)
        seg["est_cost_per_req"] = round(effective_sub_cpr, 6) if reqs else 0.0
        # Per-model quota cost is not exposed by Ollama; do not invent it.
        seg["est_cost_per_req_pct"] = None

    api_prices, price_source = _resolve_api_prices()
    overrides = _load_manual_price_overrides()
    token_avgs, token_source = _resolve_token_averages(overrides)

    fallback_avg = _real_global_token_average()
    fallback_basis = "request-weighted all-model history" if fallback_avg else None
    if fallback_avg is None and token_avgs:
        vals = list(token_avgs.values())
        fallback_avg = (
            round(sum(v[0] for v in vals) / len(vals)),
            round(sum(v[1] for v in vals) / len(vals)),
            round(sum(v[2] for v in vals) / len(vals)),
        )
        fallback_basis = "cross-model mean"

    api_total_raw = 0.0
    priced_requests = 0
    unpriced_models = []
    token_bases = set()
    manual_token_models = set(overrides.get("tokens", {}))

    def _token_profile(model: str):
        avg = token_avgs.get(model)
        if avg and model in manual_token_models:
            basis = "manual model override"
        elif avg:
            basis = "model history"
        elif fallback_avg:
            avg = fallback_avg
            basis = fallback_basis
        else:
            avg = (1000.0, 500.0, 0.0)
            basis = "fixed fallback"
        return (
            max(float(avg[0] or 0), 0.0),
            max(float(avg[1] or 0), 0.0),
            max(float(avg[2] or 0), 0.0),
            basis,
        )

    for seg in weekly_segs:
        reqs = max(int(seg.get("requests") or 0), 0)
        if seg.get("kind", "model") != "model":
            unpriced_models.append(seg["model"])
            continue
        in_t, out_t, cache_t, token_basis = _token_profile(seg["model"])
        prompt_t = in_t + cache_t
        token_bases.add(token_basis)
        seg["token_estimate_basis"] = token_basis
        seg["avg_uncached_input_tokens"] = round(in_t)
        seg["avg_cache_tokens"] = round(cache_t)
        seg["avg_prompt_tokens"] = round(prompt_t)
        seg["avg_in_tokens"] = round(prompt_t)
        seg["avg_out_tokens"] = round(out_t)
        seg["cache_hit_pct"] = round(cache_t / prompt_t * 100.0, 1) if prompt_t > 0 else None
        seg["total_uncached_input_tokens"] = round(in_t * reqs)
        seg["total_cache_read_tokens"] = round(cache_t * reqs)
        seg["total_prompt_tokens"] = round(prompt_t * reqs)
        seg["total_in_tokens"] = round(prompt_t * reqs)
        seg["total_out_tokens"] = round(out_t * reqs)

        prices = _lookup_price(api_prices, seg["model"])
        if not prices:
            unpriced_models.append(seg["model"])
            for field in (
                "api_cost_per_req", "api_effective_per_1m", "api_weekly_cost",
                "api_cost_pct", "api_input_cost", "api_cache_cost",
                "api_output_cost", "api_input_per_1m", "api_output_per_1m",
                "api_cache_per_1m",
            ):
                seg[field] = None
            continue

        p_in, p_out, p_cache_published = prices
        p_in = float(p_in)
        p_out = float(p_out)
        # Missing cache pricing means no published discount, not free input.
        p_cache = p_in if p_cache_published is None else float(p_cache_published)

        # Real provider cache rate (state.db, non-Ollama providers; largest
        # sample wins, OpenRouter last). Used for the cache-aware cost line.
        real_cache = _cache_rate_for(seg["model"], _real_provider_cache_hits())
        seg["api_real_cache_pct"] = real_cache

        per_req = (
            (in_t / 1e6) * p_in
            + (cache_t / 1e6) * p_cache
            + (out_t / 1e6) * p_out
        )
        processed_per_req = prompt_t + out_t
        effective_per_1m = (
            per_req * 1e6 / processed_per_req if processed_per_req > 0 else None
        )
        model_window_cost = per_req * reqs
        api_total_raw += model_window_cost
        priced_requests += reqs

        seg["api_cost_per_req"] = round(per_req, 6)
        seg["api_effective_per_1m"] = round(effective_per_1m, 6) if effective_per_1m is not None else None
        seg["api_weekly_cost"] = round(model_window_cost, 4)  # compatibility/internal totals
        seg["api_cost_pct"] = None  # per-model subscription comparison is unknowable
        seg["api_input_per_1m"] = round(p_in, 6)
        seg["api_output_per_1m"] = round(p_out, 6)
        seg["api_cache_per_1m"] = round(p_cache, 6)
        seg["api_cache_price_published"] = p_cache_published is not None
        seg["api_input_cost"] = round((in_t / 1e6) * p_in * reqs, 4)
        seg["api_cache_cost"] = round((cache_t / 1e6) * p_cache * reqs, 4)
        seg["api_output_cost"] = round((out_t / 1e6) * p_out * reqs, 4)

        # Cache-aware second line: same requests priced with the real provider
        # cache hit rate applied to the prompt tokens.
        if real_cache is not None and prompt_t > 0:
            uncached_t = prompt_t * (1.0 - real_cache / 100.0)
            cached_t = prompt_t * (real_cache / 100.0)
            per_req_cached = (
                (uncached_t / 1e6) * p_in
                + (cached_t / 1e6) * p_cache
                + (out_t / 1e6) * p_out
            )
            seg["api_cost_per_req_cached"] = round(per_req_cached, 6)
            seg["api_weekly_cost_cached"] = round(per_req_cached * reqs, 4)
        else:
            seg["api_cost_per_req_cached"] = None
            seg["api_weekly_cost_cached"] = None

    api_known_window_total = round(api_total_raw, 4) if priced_requests else None
    pricing_complete = bool(total_reqs) and priced_requests == total_reqs
    api_window_total = api_known_window_total if pricing_complete else None
    data["api_known_window_total"] = api_known_window_total
    data["api_window_total"] = api_window_total
    data["api_weekly_total"] = api_window_total  # backward compatibility: complete totals only
    data["api_price_coverage_pct"] = round(
        priced_requests / total_reqs * 100.0, 2
    ) if total_reqs else None
    data["api_unpriced_models"] = unpriced_models
    data["api_assumption"] = (
        "Token estimate basis: " + ", ".join(sorted(token_bases))
        if token_bases else "No priced requests"
    )
    data["price_source"] = price_source
    data["token_source"] = token_source
    data["ollama_monthly"] = round(monthly_cost, 2)

    # ── session-level API equivalent cost ──
    session_segs = data.get("session_models") or []
    session_api_total = 0.0
    session_priced_requests = 0
    session_unpriced = []
    for seg in session_segs:
        reqs = max(int(seg.get("requests") or 0), 0)
        if seg.get("kind", "model") != "model":
            session_unpriced.append(seg["model"])
            continue
        in_t, out_t, cache_t, _ = _token_profile(seg["model"])
        prompt_t = in_t + cache_t
        seg["avg_uncached_input_tokens"] = round(in_t)
        seg["avg_cache_tokens"] = round(cache_t)
        seg["avg_prompt_tokens"] = round(prompt_t)
        seg["avg_in_tokens"] = round(prompt_t)
        seg["avg_out_tokens"] = round(out_t)
        seg["total_uncached_input_tokens"] = round(in_t * reqs)
        seg["total_cache_read_tokens"] = round(cache_t * reqs)
        seg["total_prompt_tokens"] = round(prompt_t * reqs)
        seg["total_in_tokens"] = round(prompt_t * reqs)
        seg["total_out_tokens"] = round(out_t * reqs)

        prices = _lookup_price(api_prices, seg["model"])
        if not prices:
            session_unpriced.append(seg["model"])
            seg["api_session_cost"] = None
            continue
        p_in, p_out, p_cache_published = prices
        p_in = float(p_in)
        p_out = float(p_out)
        p_cache = p_in if p_cache_published is None else float(p_cache_published)
        per_req = (in_t / 1e6) * p_in + (cache_t / 1e6) * p_cache + (out_t / 1e6) * p_out
        model_session_cost = per_req * reqs
        session_api_total += model_session_cost
        session_priced_requests += reqs
        seg["api_session_cost"] = round(model_session_cost, 4)

        # Cache-aware second line for the session window.
        real_cache = _cache_rate_for(seg["model"], _real_provider_cache_hits())
        seg["api_real_cache_pct"] = real_cache
        if real_cache is not None and prompt_t > 0:
            uncached_t = prompt_t * (1.0 - real_cache / 100.0)
            cached_t = prompt_t * (real_cache / 100.0)
            per_req_cached = (
                (uncached_t / 1e6) * p_in
                + (cached_t / 1e6) * p_cache
                + (out_t / 1e6) * p_out
            )
            seg["api_session_cost_cached"] = round(per_req_cached * reqs, 4)
        else:
            seg["api_session_cost_cached"] = None

    total_session_reqs = sum(max(int(s.get("requests") or 0), 0) for s in session_segs)
    session_complete = bool(total_session_reqs) and session_priced_requests == total_session_reqs
    data["api_session_known_total"] = round(session_api_total, 4) if session_priced_requests else None
    data["api_session_total"] = data["api_session_known_total"] if session_complete else None
    data["api_session_coverage_pct"] = round(
        session_priced_requests / total_session_reqs * 100.0, 2
    ) if total_session_reqs else None
    data["api_session_unpriced"] = session_unpriced

    # Per-model Ollama effective $/1M. The settings page exposes each model's
    # share of the weekly usage bar. Allocate the fixed 7-day plan equivalent
    # by that share, then divide by estimated model tokens. The official API
    # lacks usage-bar shares,
    # so API-only mode must not fabricate per-model Ollama prices.
    is_cookie = data.get("source") == "cookie"
    positive_share_total = sum(
        max(float(seg.get("share_pct") or 0), 0.0) for seg in weekly_segs
    )

    weekly_used_fraction = max(float(data.get("weekly_used_pct") or 0), 0.0) / 100.0

    for seg in weekly_segs:
        seg["plan_rate_basis"] = None
        if is_cookie:
            gpu_share = seg.get("share_pct")
            reqs = max(int(seg.get("requests") or 0), 0)
            if gpu_share is not None and gpu_share > 0 and reqs > 0 and positive_share_total > 0:
                model_tokens = (
                    seg.get("avg_uncached_input_tokens", 0)
                    + seg.get("avg_cache_tokens", 0)
                    + seg.get("avg_out_tokens", 0)
                )
                seg["plan_effective_per_1m"] = round(
                    weekly_equivalent * weekly_used_fraction * (gpu_share / positive_share_total)
                    / (model_tokens * reqs) * 1e6,
                    9,
                ) if model_tokens > 0 else None
                seg["plan_rate_basis"] = "ollama_usage_bar+historical_tokens"
            else:
                seg["plan_effective_per_1m"] = None
        else:
            seg["plan_effective_per_1m"] = None
        if seg.get("plan_effective_per_1m") is not None and seg.get("api_effective_per_1m"):
            seg["plan_pct_of_api"] = round(
                seg["plan_effective_per_1m"] / seg["api_effective_per_1m"] * 100, 1
            )
        else:
            seg["plan_pct_of_api"] = None
        # Cache break-even: the cache hit rate at which the pay-per-token API
        # cost equals this model's subscription allocation. Always reported as
        # a percentage — above 100% means even a 100% cache hit cannot make
        # the API cheaper (plan always wins); 0% means the API wins even with
        # no caching.
        seg["api_break_even_cache_pct"] = None
        seg["api_real_cache_pct"] = None
        if seg.get("plan_effective_per_1m") is not None and seg.get("api_input_per_1m") is not None:
            p_in = float(seg["api_input_per_1m"])
            p_cache = float(seg["api_cache_per_1m"])
            p_out = float(seg["api_output_per_1m"])
            in_t = float(seg.get("avg_uncached_input_tokens") or 0)
            cache_t = float(seg.get("avg_cache_tokens") or 0)
            out_t = float(seg.get("avg_out_tokens") or 0)
            prompt_t = in_t + cache_t
            tokens_per_req = prompt_t + out_t
            sub_per_req = seg["plan_effective_per_1m"] * tokens_per_req / 1e6
            if sub_per_req > 0 and prompt_t > 0:
                api_at_0 = (prompt_t * p_in + out_t * p_out) / 1e6
                if p_cache >= p_in:
                    # Caching does not reduce the API cost; the break-even is
                    # either 0% (API cheaper even uncached) or 100%+ (plan wins).
                    seg["api_break_even_cache_pct"] = 0.0 if sub_per_req >= api_at_0 else 100.0
                else:
                    denom = prompt_t * (p_cache - p_in)
                    h = (sub_per_req * 1e6 - prompt_t * p_in - out_t * p_out) / denom
                    seg["api_break_even_cache_pct"] = round(max(h, 0.0) * 100.0, 1)
                # Real provider cache rate (state.db, non-Ollama providers).
                seg["api_real_cache_pct"] = _cache_rate_for(
                    seg["model"], _real_provider_cache_hits()
                )
                # Cache-aware API effective $/1M: prompt tokens split by the
                # real provider cache rate, priced at input/cache rates.
                seg["api_effective_per_1m_cached"] = None
                seg["plan_pct_of_api_cached"] = None
                real_cache = seg["api_real_cache_pct"]
                if real_cache is not None and prompt_t > 0:
                    uncached_t = prompt_t * (1.0 - real_cache / 100.0)
                    cached_t = prompt_t * (real_cache / 100.0)
                    per_req_cached = (
                        (uncached_t / 1e6) * p_in
                        + (cached_t / 1e6) * p_cache
                        + (out_t / 1e6) * p_out
                    )
                    api_eff_cached = per_req_cached * 1e6 / tokens_per_req
                    seg["api_effective_per_1m_cached"] = round(api_eff_cached, 6)
                    if seg.get("plan_effective_per_1m") is not None and api_eff_cached > 0:
                        seg["plan_pct_of_api_cached"] = round(
                            seg["plan_effective_per_1m"] / api_eff_cached * 100, 1
                        )
    data["plan_rate_allocation_basis"] = (
        "7-day plan equivalent × observed weekly quota fraction × normalized usage-bar share, "
        "divided by estimated model tokens"
        if is_cookie else
        "Unavailable in API-only mode: /api/usage has no per-model quota weights"
    )

    if api_window_total is not None and api_window_total > 0:
        savings = api_window_total - weekly_equivalent
        data["api_savings_vs_plan"] = round(savings, 2)
        data["api_savings"] = round(savings, 2)  # compatibility
        data["api_monthly_proj"] = None
        data["api_monthly_projection_reason"] = "weekly elapsed time is not exposed by the API"
        data["api_total_pct"] = round(weekly_equivalent / api_window_total * 100.0, 1)
        data["api_vs_plan_ratio"] = (
            round(api_window_total / weekly_equivalent, 3) if weekly_equivalent > 0 else None
        )
        data["break_even_usage_multiple"] = round(weekly_equivalent / api_window_total, 3)
        data["break_even_pct"] = round(weekly_equivalent / api_window_total * 100.0, 1)
    else:
        for field in (
            "api_savings_vs_plan", "api_savings", "api_monthly_proj",
            "api_total_pct", "api_vs_plan_ratio", "break_even_usage_multiple",
            "break_even_pct",
        ):
            data[field] = None


def _real_token_averages() -> dict:
    """Canonical per-model averages from Hermes usage accounting.

    ``input_tokens`` is uncached input; ``cache_read_tokens`` is a separate
    bucket. Modern ``session_model_usage`` is authoritative because one chat
    may route calls to several models. Older Hermes schemas fall back to the
    aggregate ``sessions`` table.
    """
    state_db = _profile_path(STATE_DB)
    if not state_db.exists():
        return {}
    try:
        conn = sqlite3.connect(f"file:{state_db}?mode=ro", uri=True, timeout=5)
        try:
            for table in ("session_model_usage", "sessions"):
                try:
                    rows = conn.execute(
                        f"""
                        SELECT model,
                               ROUND(SUM(input_tokens)*1.0/SUM(api_call_count), 0),
                               ROUND(SUM(output_tokens)*1.0/SUM(api_call_count), 0),
                               ROUND(SUM(cache_read_tokens)*1.0/SUM(api_call_count), 0)
                        FROM {table}
                        WHERE billing_provider = 'ollama-cloud'
                          AND api_call_count > 0
                          AND (input_tokens > 0 OR cache_read_tokens > 0 OR output_tokens > 0)
                        GROUP BY model
                        """,
                    ).fetchall()
                    if rows or table == "sessions":
                        return {r[0]: (r[1] or 0, r[2] or 0, r[3] or 0) for r in rows if r[0]}
                except sqlite3.Error:
                    if table == "sessions":
                        raise
            return {}
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return {}


def _real_global_token_average() -> tuple | None:
    """Request-weighted canonical average, modern schema first."""
    state_db = _profile_path(STATE_DB)
    if not state_db.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{state_db}?mode=ro", uri=True, timeout=5)
        try:
            for table in ("session_model_usage", "sessions"):
                try:
                    row = conn.execute(
                        f"""
                        SELECT ROUND(SUM(input_tokens)*1.0/SUM(api_call_count), 0),
                               ROUND(SUM(output_tokens)*1.0/SUM(api_call_count), 0),
                               ROUND(SUM(cache_read_tokens)*1.0/SUM(api_call_count), 0)
                        FROM {table}
                        WHERE billing_provider = 'ollama-cloud'
                          AND api_call_count > 0
                          AND (input_tokens > 0 OR cache_read_tokens > 0 OR output_tokens > 0)
                        """,
                    ).fetchone()
                    if row and row[0] is not None:
                        return (row[0] or 0, row[1] or 0, row[2] or 0)
                except sqlite3.Error:
                    if table == "sessions":
                        raise
            return None
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return None


def _real_provider_cache_hits() -> dict:
    """Real per-model cache hit rates from Hermes usage accounting.

    Rows for any billing provider (deepseek, openrouter, …) record actual
    native-API usage outside Ollama Cloud. Cache hit rate is
    cache_read / (uncached_input + cache_read) per model — the same canonical
    bucket semantics used everywhere else. Model names are stored with their
    provider prefix (e.g. ``minimax/minimax-m3``, ``deepseek-v4-pro``).
    When the same model was used via several providers, the rate from the
    provider with the most recorded calls wins (largest sample).
    """
    state_db = _profile_path(STATE_DB)
    if not state_db.exists():
        return {}
    try:
        conn = sqlite3.connect(f"file:{state_db}?mode=ro", uri=True, timeout=5)
        try:
            for table in ("session_model_usage", "sessions"):
                try:
                    rows = conn.execute(
                        f"""
                        SELECT billing_provider,
                               model,
                               SUM(api_call_count),
                               SUM(input_tokens),
                               SUM(cache_read_tokens)
                        FROM {table}
                        WHERE billing_provider != 'ollama-cloud'
                          AND api_call_count > 0
                          AND (input_tokens > 0 OR cache_read_tokens > 0 OR output_tokens > 0)
                        GROUP BY billing_provider, model
                        """,
                    ).fetchall()
                    if rows or table == "sessions":
                        best: dict[str, tuple[int, float]] = {}
                        for _provider, model, calls, inp, cache in rows:
                            inp = float(inp or 0)
                            cache = float(cache or 0)
                            if inp + cache > 0:
                                rate = round(cache / (inp + cache) * 100.0, 1)
                                # Merge Ollama build-variant suffixes
                                # (e.g. 'deepseek-v4-flash:0731') into the base
                                # model name so the largest sample wins across
                                # variants — a 1-call row with 0 cache must not
                                # beat 361 calls with 97.8% cache.
                                key = model
                                if ":" in model:
                                    base, _, variant = model.partition(":")
                                    if variant and variant.isdigit():
                                        key = base
                                if key not in best or calls > best[key][0]:
                                    best[key] = (calls, rate)
                        return {m: r for m, (_c, r) in best.items()}
                except sqlite3.Error:
                    if table == "sessions":
                        raise
            return {}
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return {}


def _cache_rate_for(model: str, hits: dict) -> float | None:
    """Match an Ollama model name to a real provider cache rate.

    Uses the same 4-step matching as ``_lookup_price``: exact key, ``:``→``-``
    suffix match, normalized match (strip separators + common tags), then base
    name without the variant. Provider prefixes (``minimax/minimax-m3``) are
    handled by the suffix/normalized steps.
    """
    if not hits:
        return None
    if model in hits:
        return hits[model]
    hyphen_model = model.replace(":", "-")
    for key, val in hits.items():
        if key.endswith(f"/{hyphen_model}"):
            return val

    def _norm(s: str) -> str:
        s = s.lower().replace("-", "").replace(":", "").replace(".", "")
        s = s.replace("_", "")
        for tag in ("it", "instruct", "free", "latest"):
            if s.endswith(tag):
                s = s[: -len(tag)]
        return s

    norm_model = _norm(hyphen_model)
    for key, val in hits.items():
        key_base = key.rsplit("/", 1)[-1] if "/" in key else key
        if _norm(key_base) == norm_model:
            return val
    base = model.split(":", 1)[0]
    if base in hits:
        return hits[base]
    for key, val in hits.items():
        if key.endswith(f"/{base}"):
            return val
    return None


def _week_key(_reset_iso: str | None = None) -> str:
    """Current observation week's Monday; never key by a future reset date."""
    dt = _utc_now()
    monday = dt - timedelta(days=dt.weekday())
    return monday.date().isoformat()


def _counters(data):
    return {period: dict(reset=data[period+'_reset_iso'], until=data[period+'_until_iso'],
                         used=data[period+'_used_pct'],
                         counts={r['model']: [r['requests'], r['kind']] for r in data[period+'_models']})
            for period in ('session', 'weekly')}


def _single_model_delta(before, after):
    """Evidence, not billing: usage can lag and the quota gauges are rounded."""
    if not before:
        return None
    candidate = None
    changes = {}
    for period in ('session', 'weekly'):
        a, b = before[period], after[period]
        elapsed = (_instant(b['until']) - _instant(a['until'])).total_seconds()
        if a['reset'] != b['reset'] or not 0 < elapsed <= 180 or a['used'] > b['used']:
            return None
        old, new = a['counts'], b['counts']
        if not old.keys() <= new.keys():
            return None
        changed = []
        for name, (calls, kind) in new.items():
            diff = calls - old.get(name, [0])[0]
            if diff < 0 or kind == 'remainder' or (diff and kind != 'model'):
                return None
            if diff:
                changed.append((name, diff))
        if len(changed) != 1 or (candidate and changed[0] != candidate):
            return None
        candidate = changed[0]
        changes[period+'_pp'] = round(b['used'] - a['used'], 8)
    if candidate is None:
        return None
    return dict(model=candidate[0], requests=candidate[1], **changes)


def _track_samples(data, previous, record):
    current = _counters(data)
    prior = previous.get('counters')
    samples = previous.get('quota_samples', {}) if prior and prior['weekly']['reset']==current['weekly']['reset'] else {}
    delta = _single_model_delta(prior, current)
    if delta:
        model = delta.pop('model')
        group = samples.setdefault(model, dict(requests=0, intervals=0, weekly_pp=0., session_pp=0.))
        group['intervals'] += 1
        for key, value in delta.items():
            group[key] = round(group[key]+value, 8)
    record.update(counters=current, quota_samples=samples)
    data['quota_samples'] = samples


def _write_snapshot(path, lines):
    # Same-directory replacement: readers see the old or the complete new log.
    import tempfile
    with tempfile.NamedTemporaryFile('w', dir=path.parent, encoding='utf-8', delete=False) as out:
        try:
            out.write('\n'.join(lines)+'\n')
            out.flush()
            os.fsync(out.fileno())
            out.close()
            os.replace(out.name, path)
        finally:
            if not out.closed:
                out.close()
            Path(out.name).unlink(missing_ok=True)


def _record_history(data: dict) -> None:
    """Append one snapshot per ISO week to the JSONL history file."""
    if not data.get("ok") or data.get("weekly_used_pct") is None:
        return
    week = (data.get('weekly_start_iso') or '')[:10] or _week_key(data.get("weekly_reset_iso"))
    if not week:
        return
    try:
        _profile_path(HISTORY_FILE).parent.mkdir(parents=True, exist_ok=True)
        # Dedupe: rewrite file without an existing record for this week,
        # keeping the latest snapshot per week (Ollama resets weekly).
        previous = {}
        kept = []
        if _profile_path(HISTORY_FILE).exists():
            for line in _profile_path(HISTORY_FILE).read_text().splitlines():
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    kept.append(line)
                    continue
                if rec.get("week") != week:
                    kept.append(line)
                else:
                    previous = rec
        if previous.get('weekly_meter'):
            if not data.get('weekly_meter') or _instant(previous['weekly_until_iso']) > _instant(data['weekly_until_iso']):
                return
        record = {
            "week": week,
            "ts": _utc_now().isoformat(timespec="seconds"),
            "weekly_used_pct": data.get("weekly_used_pct"),
            "session_used_pct": data.get("session_used_pct"),
            "plan": data.get("plan"),
            "subscription_monthly_cost": data.get("subscription_monthly_cost"),
            "subscription_weekly_equivalent": data.get("subscription_weekly_equivalent"),
            "effective_subscription_cost_per_req": data.get("effective_subscription_cost_per_req"),
            # Legacy keys retained so old readers can still open new records.
            "est_cost_consumed": data.get("subscription_weekly_equivalent"),
            "est_weekly_budget": data.get("subscription_weekly_equivalent"),
            "models": [
                {"model": m.get("model"), "requests": m.get("requests"),
                 "share_pct": m.get("share_pct"),
                 "est_cost_per_req": m.get("est_cost_per_req"),
                 "est_cost_per_req_pct": m.get("est_cost_per_req_pct")}
                for m in (data.get("weekly_models") or [])
            ],
        }
        record['share_basis'] = data.get('share_basis')
        if data.get('weekly_meter'):
            _track_samples(data, previous, record)
            record.update(weekly_meter=data['weekly_meter'], models=data['weekly_models'],
                          weekly_start_iso=data['weekly_start_iso'], weekly_until_iso=data['weekly_until_iso'])
        kept.append(json.dumps(record, allow_nan=False))
        _write_snapshot(_profile_path(HISTORY_FILE), kept)
        # NOTE: no trimming here — the full log is the lifetime source.
        # Display slicing to HISTORY_MAX_WEEKS happens in _history().
    except OSError as e:
        logger.warning("Could not write history: %s", e)


def _record_session(data: dict) -> None:
    """Append one snapshot per 5h session window to the JSONL session file.

    Dedupes on the session reset ISO (the 5h window id) — keeps the LATEST
    snapshot per window, so each 5h session ends up with one row showing its
    peak usage.
    """
    if not data.get("ok") or data.get("session_used_pct") is None:
        return
    win = data.get("session_reset_iso")
    if not win:
        now = _utc_now()
        bucket_epoch = int(now.timestamp()) // (5 * 3600) * (5 * 3600)
        win = datetime.fromtimestamp(bucket_epoch, tz=timezone.utc).isoformat()
    try:
        _profile_path(SESSION_FILE).parent.mkdir(parents=True, exist_ok=True)
        kept = []
        if _profile_path(SESSION_FILE).exists():
            for line in _profile_path(SESSION_FILE).read_text().splitlines():
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("window") != win:
                    kept.append(line)
        record = {
            "window": win,
            "ts": _utc_now().isoformat(timespec="seconds"),
            "session_used_pct": data.get("session_used_pct"),
            "weekly_used_pct": data.get("weekly_used_pct"),
            "session_models": [
                {"model": m.get("model"), "requests": m.get("requests"),
                 "share_pct": m.get("share_pct")}
                for m in (data.get("session_models") or [])
            ],
            "weekly_models": [
                {"model": m.get("model"), "requests": m.get("requests"),
                 "share_pct": m.get("share_pct")}
                for m in (data.get("weekly_models") or [])
            ],
        }
        kept.append(json.dumps(record))
        _profile_path(SESSION_FILE).write_text("\n".join(kept) + "\n")
        lines = _profile_path(SESSION_FILE).read_text().splitlines()
        if len(lines) > SESSION_LOG_CAP:
            _profile_path(SESSION_FILE).write_text("\n".join(lines[-SESSION_LOG_CAP:]) + "\n")
    except OSError as e:
        logger.warning("Could not write session log: %s", e)


def _generate_report() -> str:
    """Write the full stats MD report (weeks + all 5h sessions) to disk.

    Returns the report file path. The report is regenerated on every call
    from the two JSONL logs, so it always reflects everything captured.
    Also generates per-month reports and a lifetime report.
    """
    weeks = []
    if _profile_path(HISTORY_FILE).exists():
        for line in _profile_path(HISTORY_FILE).read_text().splitlines():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            weeks.append(rec)
    weeks.sort(key=lambda w: w.get("week") or "")

    sessions = []
    if _profile_path(SESSION_FILE).exists():
        for line in _profile_path(SESSION_FILE).read_text().splitlines():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            sessions.append(rec)
    sessions.sort(key=lambda s: s.get("ts") or "")

    # Generate main report
    _write_main_report(weeks, sessions)
    # Generate per-month reports
    _write_monthly_reports(weeks, sessions)
    # Generate lifetime report
    _write_lifetime_report(weeks, sessions)
    return str(_profile_path(REPORT_FILE))


def _write_main_report(weeks: list, sessions: list) -> None:
    lines = [
        "# Ollama Cloud Usage Stats",
        "",
        f"_Generated {_utc_now().strftime('%Y-%m-%d %H:%M UTC')}_",
        "",
        "## Weekly overview",
        "",
    ]
    if weeks:
        lines.append("| Week | Weekly used | Plan equivalent | Top model | Requests |")
        lines.append("|------|-------------|-----------------|-----------|----------|")
        for w in weeks:
            models = w.get("models") or []
            top = max(models, key=lambda m: m.get("share_pct") or 0) if models else {}
            total = sum(m.get("requests") or 0 for m in models)
            cost = (w.get("subscription_weekly_equivalent")
                    if w.get("subscription_weekly_equivalent") is not None
                    else w.get("est_weekly_budget"))
            cost_s = f"${cost:.2f}" if cost is not None else "?"
            lines.append(f"| {w.get('week')} | {w.get('weekly_used_pct')}% | {cost_s} | {top.get('model') or '-'} | {total} |")
    else:
        lines.append("_No weekly snapshots yet._")
    lines += ["", "## All 5h sessions", ""]
    if sessions:
        for s in reversed(sessions[-50:]):
            ts = s.get("ts", "")[:16].replace("T", " ")
            lines.append(f"### {ts} — session {s.get('session_used_pct')}% · weekly {s.get('weekly_used_pct')}%")
            lines.append("")
            for label, key in [("Session", "session_models"), ("Weekly", "weekly_models")]:
                mods = s.get(key) or []
                if mods:
                    lines += [f"{label} per model:", "", "| Model | Requests | Share |", "|-------|----------|-------|"]
                    for m in mods:
                        lines.append(f"| {m.get('model')} | {m.get('requests')} | {m.get('share_pct')}% |")
                    lines.append("")
    else:
        lines.append("_No session snapshots yet._")
        lines.append("")
    _profile_path(REPORT_FILE).parent.mkdir(parents=True, exist_ok=True)
    _profile_path(REPORT_FILE).write_text("\n".join(lines))


def _write_monthly_reports(weeks: list, sessions: list) -> list:
    """Generate one MD file per month in ~/.hermes/ollama-usage-reports/.
    Returns list of {month, path} for the pane to link to."""
    _profile_path(REPORTS_DIR).mkdir(parents=True, exist_ok=True)

    # Group weeks by month (week key is YYYY-MM-DD, month is YYYY-MM)
    months_w: dict[str, list] = {}
    for w in weeks:
        wk = w.get("week") or ""
        month = wk[:7]  # YYYY-MM
        if month:
            months_w.setdefault(month, []).append(w)

    # Group sessions by month (ts starts with YYYY-MM)
    months_s: dict[str, list] = {}
    for s in sessions:
        ts = s.get("ts") or ""
        month = ts[:7]
        if month:
            months_s.setdefault(month, []).append(s)

    all_months = sorted(set(list(months_w.keys()) + list(months_s.keys())), reverse=True)
    result = []
    for month in all_months:
        mw = months_w.get(month, [])
        ms = months_s.get(month, [])
        lines = [
            f"# Ollama Cloud Usage — {month}",
            "",
            f"_Generated {_utc_now().strftime('%Y-%m-%d %H:%M UTC')}_",
            "",
            "## Weekly overview",
            "",
        ]
        if mw:
            lines.append("| Week | Weekly used | Plan equivalent | Top model | Requests |")
            lines.append("|------|-------------|-----------------|-----------|----------|")
            for w in mw:
                models = w.get("models") or []
                top = max(models, key=lambda m: m.get("share_pct") or 0) if models else {}
                total = sum(m.get("requests") or 0 for m in models)
                cost = (w.get("subscription_weekly_equivalent")
                    if w.get("subscription_weekly_equivalent") is not None
                    else w.get("est_weekly_budget"))
                cost_s = f"${cost:.2f}" if cost is not None else "?"
                lines.append(f"| {w.get('week')} | {w.get('weekly_used_pct')}% | {cost_s} | {top.get('model') or '-'} | {total} |")
        else:
            lines.append("_No weekly snapshots._")
        lines += ["", "## 5h sessions", ""]
        if ms:
            for s in ms:
                ts = s.get("ts", "")[:16].replace("T", " ")
                lines.append(f"### {ts} — session {s.get('session_used_pct')}% · weekly {s.get('weekly_used_pct')}%")
                lines.append("")
                for label, key in [("Session", "session_models"), ("Weekly", "weekly_models")]:
                    mods = s.get(key) or []
                    if mods:
                        lines += [f"{label} per model:", "", "| Model | Requests | Share |", "|-------|----------|-------|"]
                        for m in mods:
                            lines.append(f"| {m.get('model')} | {m.get('requests')} | {m.get('share_pct')}% |")
                        lines.append("")
        else:
            lines.append("_No session snapshots._")
            lines.append("")

        filepath = _profile_path(REPORTS_DIR) / f"{month}.md"
        filepath.write_text("\n".join(lines))
        result.append({"month": month, "path": str(filepath)})

    return result


def _write_lifetime_report(weeks: list, sessions: list) -> str:
    """Generate a lifetime report without inventing per-model quota cost."""
    lt = _lifetime_from_records(weeks)
    lines = [
        "# Ollama Cloud Usage — Lifetime Stats",
        "",
        f"_Generated {_utc_now().strftime('%Y-%m-%d %H:%M UTC')}_",
        "",
        f"**{lt.get('weeks_count', 0)} weeks recorded · {lt.get('total_requests', 0)} total requests**",
        "",
        "## Effective subscription cost",
        "",
        f"- Recorded plan equivalent: **${lt.get('subscription_total_equivalent', 0):.2f}**",
        f"- Effective average: **${lt.get('effective_subscription_cost_per_req', 0):.4f}/request**",
        "- This allocates the fixed subscription price across recorded requests; Ollama does not expose per-model quota cost.",
        "",
        "## Requests by model",
        "",
    ]
    models = lt.get("models") or []
    if models:
        lines.append("| Model | Requests |")
        lines.append("|-------|----------|")
        for model_row in models:
            lines.append(f"| {model_row['model']} | {model_row['requests']} |")
        lines.append("")
    else:
        lines += ["_No data yet._", ""]

    # Monthly summary table
    months_w: dict[str, list] = {}
    for w in weeks:
        month = (w.get("week") or "")[:7]
        if month:
            months_w.setdefault(month, []).append(w)
    if months_w:
        lines += ["## Monthly summary", "", "| Month | Weeks | Total requests | Avg weekly used | Plan equivalent |", "|-------|-------|----------------|-----------------|-----------------|"]
        for month in sorted(months_w.keys(), reverse=True):
            mw = months_w[month]
            reqs = sum(sum((m.get("requests") or 0) for m in (w.get("models") or [])) for w in mw)
            valid_used = [float(w["weekly_used_pct"]) for w in mw if isinstance(w.get("weekly_used_pct"), (int, float))]
            avg_used = sum(valid_used) / len(valid_used) if valid_used else 0
            cost = sum(
                (w.get("subscription_weekly_equivalent")
                 if w.get("subscription_weekly_equivalent") is not None
                 else w.get("est_weekly_budget") or 0)
                for w in mw
            )
            lines.append(f"| {month} | {len(mw)} | {reqs} | {avg_used:.1f}% | ${cost:.2f} |")
        lines.append("")

    filepath = _profile_path(REPORTS_DIR) / "lifetime.md"
    _profile_path(REPORTS_DIR).mkdir(parents=True, exist_ok=True)
    filepath.write_text("\n".join(lines))
    return str(filepath)


def _lifetime_from_records(weeks: list) -> dict:
    """Aggregate effective fixed-plan economics from saved weekly windows."""
    if not weeks:
        return {"ok": True, "weeks_count": 0, "models": []}

    model_reqs: dict[str, int] = {}
    total_plan_equivalent = 0.0
    for rec in weeks:
        weekly_equivalent = rec.get("subscription_weekly_equivalent")
        if weekly_equivalent is None:
            # Old records stored the full plan allocation under this key.
            weekly_equivalent = rec.get("est_weekly_budget")
        if weekly_equivalent is None:
            weekly_equivalent = rec.get("est_cost_consumed") or 0.0
        total_plan_equivalent += float(weekly_equivalent or 0.0)

        for model_row in rec.get("models") or []:
            model = model_row.get("model")
            reqs = int(model_row.get("requests") or 0)
            if model and reqs > 0:
                model_reqs[model] = model_reqs.get(model, 0) + reqs

    total_reqs = sum(model_reqs.values())
    effective_cpr = total_plan_equivalent / total_reqs if total_reqs else 0.0
    models = [
        {"model": model, "requests": reqs}
        for model, reqs in sorted(model_reqs.items(), key=lambda item: item[1], reverse=True)
    ]
    return {
        "ok": True,
        "weeks_count": len(weeks),
        "total_requests": total_reqs,
        "subscription_total_equivalent": round(total_plan_equivalent, 4),
        "effective_subscription_cost_per_req": round(effective_cpr, 6),
        # Backward-compatible summary names.
        "est_total_cost": round(total_plan_equivalent, 4),
        "est_avg_cost_per_req": round(effective_cpr, 6),
        "est_avg_cost_per_req_pct": None,
        "models": models,
    }


def _history() -> dict:
    """Aggregate weekly history for the pane (newest first, max 8 weeks)."""
    if not _profile_path(HISTORY_FILE).exists():
        return {"ok": True, "weeks": []}
    weeks = []
    for line in _profile_path(HISTORY_FILE).read_text().splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        top = None
        if rec.get("models"):
            top = max(rec["models"], key=lambda m: m.get("share_pct") or 0)
        weeks.append({
            "week": rec.get("week"),
            "weekly_used_pct": rec.get("weekly_used_pct"),
            "subscription_weekly_equivalent": (
                rec.get("subscription_weekly_equivalent")
                if rec.get("subscription_weekly_equivalent") is not None
                else rec.get("est_weekly_budget")
            ),
            "est_cost_consumed": (
                rec.get("subscription_weekly_equivalent")
                if rec.get("subscription_weekly_equivalent") is not None
                else rec.get("est_weekly_budget")
            ),
            "top_model": top.get("model") if top else None,
            "total_requests": sum(m.get("requests") or 0 for m in (rec.get("models") or [])),
        })
    weeks.sort(key=lambda w: w.get("week") or "", reverse=True)
    return {"ok": True, "weeks": weeks[:HISTORY_MAX_WEEKS]}


def _lifetime_stats() -> dict:
    """Aggregate all saved weekly records with current honest semantics."""
    if not _profile_path(HISTORY_FILE).exists():
        return {"ok": True, "weeks_count": 0, "models": []}
    weeks = []
    for line in _profile_path(HISTORY_FILE).read_text().splitlines():
        try:
            weeks.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return _lifetime_from_records(weeks)


def _fetch_error(exc: Exception) -> str:
    """Never expose raw exceptions: their URLs/headers may contain credentials."""
    if isinstance(exc, FileNotFoundError):
        return "not configured"
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, (ValueError, TypeError, KeyError)):
        return "invalid usage data"
    return "request failed"


def _fetch_usage(force: bool = False) -> dict:
    """Prefer current API telemetry; use settings bars only after reconciliation."""
    now = time.time()
    cache = _cache_for_profile()
    if not force and cache["data"] and (now - cache["ts"]) < CACHE_TTL_SECONDS:
        return {**cache["data"], "cached": True}

    def success(data: dict) -> dict:
        for key in ("session_used_pct", "weekly_used_pct"):
            if not _valid_usage(data.get(key), 100):
                raise ValueError("Missing or invalid usage percentage")
        data.update(cached=False, stale=False, fetched_at=_utc_now().isoformat(timespec="seconds"), ok=True)
        cache.update(ts=now, data=data)
        _record_history(data)
        _record_session(data)
        return data

    errors = {}
    html = ""
    cookie_data = None
    try:
        html = _fetch_settings_page(_load_cookie())
        cookie_data = _parse_usage(html)
    except Exception as exc:
        errors["cookie"] = _fetch_error(exc)

    try:
        api_key = _load_api_key()
        if api_key and now < cache.get('api_retry_at', 0):
            errors['api'] = 'HTTP 429'
        elif api_key:
            data = _api_to_usage(_fetch_usage_api(api_key), html=html)
            if data.get('meter_version') and cookie_data:
                _attach_bars(data, cookie_data)
            return success(data)
        else:
            errors['api'] = 'not configured'
    except Exception as exc:
        errors['api'] = _fetch_error(exc)
        if isinstance(exc, urllib.error.HTTPError) and exc.code == 429:
            delay = (exc.headers or {}).get('Retry-After', '')
            cache['api_retry_at'] = time.time() + (max(1,int(delay)) if delay.isdigit() else 60)

    if cookie_data and not (cache.get('data') or {}).get('meter_version'):
        if errors.get('api') != 'not configured':
            cookie_data['api_warning'] = errors.get('api')
        try:
            return success(cookie_data)
        except ValueError as exc:
            errors['cookie'] = _fetch_error(exc)

    failure = {
        "error": "fetch_failed",
        "detail": "; ".join(f"{source}: {status}" for source, status in errors.items()),
        "source_errors": errors,
    }
    if cache["data"]:
        cache["ts"] = 0  # Retry instead of presenting old data as a fresh cache hit.
        # Keep the original acquisition timestamp. Failed reads never write history.
        return {**cache["data"], **failure, "cached": True, "stale": True}
    return {"ok": False, **failure}


def _saved_costs(weeks):
    """Metered snapshots use their own prices. Don't reprice them using today's averages."""
    totals = {}
    complete = True
    priced = requests = 0
    for w in weeks:
        meter = w.get('weekly_meter') or {}
        complete = complete and bool(meter.get('complete'))
        for row in w.get('models') or []:
            requests += row.get('requests') or 0
            if not meter or row.get('api_weekly_cost') is None:
                continue
            name = row['model']
            target = totals.setdefault(name, dict(model=name, requests=0, api_lifetime_cost=0.,
                total_estimated_tokens=0, api_break_even_cache_pct=None, api_real_cache_pct=None))
            target['requests'] += row['observed_requests']
            target['api_lifetime_cost'] += row['api_weekly_cost']
            target['total_estimated_tokens'] += row['total_prompt_tokens'] + row['total_out_tokens']
            priced += row['observed_requests']
    for r in totals.values():
        r['api_effective_per_1m'] = 1e6*r['api_lifetime_cost']/r['total_estimated_tokens']
    known = math.fsum(r['api_lifetime_cost'] for r in totals.values()) if totals else None
    return dict(ok=True, weeks_count=len(weeks), total_requests=requests, priced_requests=priced,
                subscription_total_equivalent=sum(w.get('subscription_weekly_equivalent') or 0 for w in weeks),
                api_lifetime_known_total=known, api_lifetime_total=known if complete else None,
                api_lifetime_total_cached=None, models=list(totals.values()),
                price_source='saved weekly snapshots', token_source='recorded only; legacy estimates excluded')


def _lifetime_break_even() -> dict:
    """Aggregate cache break-even + plan/API economics across all saved weeks.

    The saved weekly records carry per-model request counts and usage-bar
    shares. We aggregate those, attach today's resolved API prices and token
    profiles, and reuse the same break-even math as the live view so the
    lifetime section answers: over the whole recorded period, at what cache
    hit rate would the API have been cheaper for each model?
    """
    if not _profile_path(HISTORY_FILE).exists():
        return {"ok": True, "weeks_count": 0, "models": []}
    weeks = []
    for line in _profile_path(HISTORY_FILE).read_text().splitlines():
        try:
            weeks.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    if not weeks:
        return {"ok": True, "weeks_count": 0, "models": []}

    if any(w.get('weekly_meter') for w in weeks):
        return _saved_costs(weeks)
    model_agg: dict[str, dict] = {}
    total_plan_equivalent = 0.0
    for rec in weeks:
        weekly_equivalent = rec.get("subscription_weekly_equivalent")
        if weekly_equivalent is None:
            weekly_equivalent = rec.get("est_weekly_budget")
        if weekly_equivalent is None:
            weekly_equivalent = rec.get("est_cost_consumed") or 0.0
        weekly_equivalent = float(weekly_equivalent or 0.0)
        total_plan_equivalent += weekly_equivalent
        week_rows = [r for r in (rec.get("models") or []) if int(r.get("requests") or 0) > 0]
        if not week_rows:
            continue
        # Same normalization as the live view: positive usage-bar shares only.
        share_total = sum(
            max(float(r.get("share_pct") or 0.0), 0.0) for r in week_rows
        )
        weekly_used_fraction = max(float(rec.get("weekly_used_pct") or 0.0), 0.0) / 100.0
        for row in week_rows:
            model = row.get("model")
            reqs = int(row.get("requests") or 0)
            share = float(row.get("share_pct") or 0.0)
            if not model or reqs <= 0:
                continue
            agg = model_agg.setdefault(
                model, {"requests": 0, "allocated": 0.0, "share_weighted": 0.0}
            )
            agg["requests"] += reqs
            agg["share_weighted"] += share * reqs
            if share > 0 and share_total > 0 and weekly_used_fraction > 0:
                agg["allocated"] += (
                    weekly_equivalent * weekly_used_fraction * (share / share_total)
                )

    api_prices, price_source = _resolve_api_prices()
    overrides = _load_manual_price_overrides()
    token_avgs, token_source = _resolve_token_averages(overrides)
    fallback_avg = _real_global_token_average()
    fallback_basis = "request-weighted all-model history" if fallback_avg else None
    if fallback_avg is None and token_avgs:
        vals = list(token_avgs.values())
        fallback_avg = (
            round(sum(v[0] for v in vals) / len(vals)),
            round(sum(v[1] for v in vals) / len(vals)),
            round(sum(v[2] for v in vals) / len(vals)),
        )
        fallback_basis = "cross-model mean"

    total_reqs = sum(a["requests"] for a in model_agg.values())
    models = []
    for model, agg in sorted(
        model_agg.items(), key=lambda kv: kv[1]["requests"], reverse=True
    ):
        entry: dict = {
            "model": model,
            "requests": agg["requests"],
            "share_pct": round(agg["share_weighted"] / agg["requests"], 1)
            if agg["requests"] else None,
        }
        avg = token_avgs.get(model)
        if avg:
            basis = "model history"
        elif fallback_avg:
            avg = fallback_avg
            basis = fallback_basis
        else:
            avg = (1000.0, 500.0, 0.0)
            basis = "fixed fallback"
        entry["token_estimate_basis"] = basis
        in_t = max(float(avg[0] or 0), 0.0)
        out_t = max(float(avg[1] or 0), 0.0)
        cache_t = max(float(avg[2] or 0), 0.0)
        prompt_t = in_t + cache_t
        tokens_per_req = prompt_t + out_t
        entry["avg_uncached_input_tokens"] = round(in_t)
        entry["avg_cache_tokens"] = round(cache_t)
        entry["avg_out_tokens"] = round(out_t)
        entry["total_estimated_tokens"] = round(tokens_per_req * agg["requests"])
        entry["api_effective_per_1m"] = None
        entry["api_break_even_cache_pct"] = None
        entry["api_real_cache_pct"] = None

        prices = _lookup_price(api_prices, model)
        if prices and tokens_per_req > 0:
            p_in, p_out, p_cache_published = prices
            p_in = float(p_in)
            p_out = float(p_out)
            p_cache = p_in if p_cache_published is None else float(p_cache_published)
            per_req = (in_t / 1e6) * p_in + (cache_t / 1e6) * p_cache + (out_t / 1e6) * p_out
            entry["api_effective_per_1m"] = round(per_req * 1e6 / tokens_per_req, 6)
            entry["api_input_per_1m"] = round(p_in, 6)
            entry["api_cache_per_1m"] = round(p_cache, 6)
            entry["api_output_per_1m"] = round(p_out, 6)
            entry["api_cache_price_published"] = p_cache_published is not None
            entry["api_lifetime_cost"] = round(per_req * agg["requests"], 4)

            # Cache-aware lifetime cost using the real provider cache rate.
            real_cache = _cache_rate_for(model, _real_provider_cache_hits())
            entry["api_real_cache_pct"] = real_cache
            if real_cache is not None and prompt_t > 0:
                uncached_t = prompt_t * (1.0 - real_cache / 100.0)
                cached_t = prompt_t * (real_cache / 100.0)
                per_req_cached = (
                    (uncached_t / 1e6) * p_in
                    + (cached_t / 1e6) * p_cache
                    + (out_t / 1e6) * p_out
                )
                entry["api_lifetime_cost_cached"] = round(per_req_cached * agg["requests"], 4)
            else:
                entry["api_lifetime_cost_cached"] = None

            # Per-model subscription allocation: the model's own share of the
            # weekly plan fee across the recorded weeks, per request. This is
            # the same math as the live view — never a blended average.
            sub_per_req = (agg["allocated"] / agg["requests"]) if agg["requests"] else 0.0
            if sub_per_req > 0 and prompt_t > 0:
                api_at_0 = (prompt_t * p_in + out_t * p_out) / 1e6
                if p_cache >= p_in:
                    entry["api_break_even_cache_pct"] = (
                        0.0 if sub_per_req >= api_at_0 else 100.0
                    )
                else:
                    denom = prompt_t * (p_cache - p_in)
                    h = (sub_per_req * 1e6 - prompt_t * p_in - out_t * p_out) / denom
                    entry["api_break_even_cache_pct"] = round(max(h, 0.0) * 100.0, 1)
        models.append(entry)

    priced = [m for m in models if m.get("api_lifetime_cost") is not None]
    return {
        "ok": True,
        "weeks_count": len(weeks),
        "total_requests": total_reqs,
        "subscription_total_equivalent": round(total_plan_equivalent, 4),
        "api_lifetime_total": round(sum(m["api_lifetime_cost"] for m in priced), 4) if priced else None,
        "api_lifetime_total_cached": round(
            sum(m["api_lifetime_cost_cached"] for m in priced if m.get("api_lifetime_cost_cached") is not None), 4
        ) if any(m.get("api_lifetime_cost_cached") is not None for m in priced) else None,
        "price_source": price_source,
        "token_source": token_source,
        "models": models,
    }


@router.get("/usage")
async def usage():
    """Full usage snapshot for the desktop plugin."""
    return _fetch_usage()


@router.get("/usage/refresh")
async def usage_refresh():
    """Force-refresh (bypass cache)."""
    # Do not erase the last successful reading when a forced fetch fails.
    return _fetch_usage(force=True)


@router.get("/usage/history")
async def usage_history():
    """Weekly history aggregation (newest first, max 8 weeks)."""
    return _history()


@router.get("/usage/lifetime")
async def usage_lifetime():
    """Lifetime stats — all history records aggregated."""
    return _lifetime_stats()


@router.get("/usage/lifetime-break-even")
async def usage_lifetime_break_even():
    """Lifetime cache break-even + plan/API comparison across saved weeks."""
    return _lifetime_break_even()


@router.get("/usage/report")
async def usage_report():
    """Generate (or refresh) all reports; returns paths."""
    _generate_report()
    # Build the response with monthly + lifetime paths
    reports_dir = _profile_path(REPORTS_DIR)
    months = []
    if reports_dir.exists():
        for f in sorted(reports_dir.glob("*.md"), reverse=True):
            if f.name != "lifetime.md":
                months.append({"month": f.stem, "path": str(f)})
    lifetime_path = str(reports_dir / "lifetime.md") if (reports_dir / "lifetime.md").exists() else None
    return {"ok": True, "path": str(_profile_path(REPORT_FILE)), "months": months, "lifetime_path": lifetime_path}


@router.post("/usage/report/open")
async def usage_report_open():
    """Generate all reports and open the main one in the default app."""
    _generate_report()
    try:
        import subprocess as _sp
        _sp.Popen(["open", str(_profile_path(REPORT_FILE))])
        return {"ok": True, "path": str(_profile_path(REPORT_FILE)), "opened": True}
    except (OSError, FileNotFoundError):
        return {"ok": True, "path": str(_profile_path(REPORT_FILE)), "opened": False}


@router.post("/usage/report/open-month")
async def usage_report_open_month(path: str = ""):
    """Open a specific monthly or lifetime report by path."""
    if not path:
        return {"ok": False, "error": "no path"}
    try:
        import subprocess as _sp
        _sp.Popen(["open", path])
        return {"ok": True, "path": path, "opened": True}
    except (OSError, FileNotFoundError):
        return {"ok": True, "path": path, "opened": False}


class _PlanBody(BaseModel):
    plan: str = ""


@router.get("/usage/plan")
async def usage_get_plan():
    """Return the current plan tier and its source."""
    plan, source = _plan_choice()
    return {"ok": True, "plan": plan or "Pro", "source": source}


@router.post("/usage/plan")
async def usage_set_plan(body: _PlanBody):
    """Set the plan tier manually. Valid values: free, pro, max."""
    plan_lower = body.plan.strip().lower()
    if plan_lower not in VALID_PLANS:
        return {"ok": False, "error": "invalid_plan",
                "detail": f"Must be one of: {', '.join(VALID_PLANS)}"}
    try:
        _profile_path(PLAN_FILE).parent.mkdir(parents=True, exist_ok=True)
        _profile_path(PLAN_FILE).write_text(plan_lower + "\n")
        # Invalidate cache so next fetch uses the new plan
        _cache_for_profile()["ts"] = 0
        _cache_for_profile()["data"] = None
        return {"ok": True, "plan": plan_lower.capitalize(),
                "source": "config file"}
    except OSError as e:
        return {"ok": False, "error": "write_failed", "detail": str(e)}
