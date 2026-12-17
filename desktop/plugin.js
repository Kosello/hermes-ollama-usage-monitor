/**
 * Ollama Cloud Usage — Hermes desktop plugin.
 *
 * Shows Ollama Cloud session/weekly usage in a statusbar chip and a pane.
 * Official balance and usage provide counters. Matched settings bars are
 * optional allocation estimates. Credentials stay in the plugin backend.
 */

import { atom, cn, haptic, host, PALETTE_AREA, queryClient, Tip, useQuery, useQueryClient, useValue } from '@hermes/plugin-sdk'
import { useEffect, useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'ollama-usage-monitor'
const REFRESH_MS = 60000
const SETTINGS_VERSION = 2

// ── section settings (persisted via ctx.storage) ──────────────────────────
const SECTION_KEYS = [
  'savings', 'limits', 'session_models', 'weekly_models',
  'cache_hit', 'token_volume',
  'api_cost', 'cost_efficiency', 'cost_efficiency_cached',
  'usage_pct', 'price_comparison', 'cache_break_even', 'lifetime_break_even',
  'history', 'reports',
]
const SECTION_LABELS = {
  savings:        'Subscription vs API headline',
  limits:         'Limits',
  session_models:'Session — per model',
  weekly_models: 'Weekly — per model',
  cache_hit:      'Cache hit % per model',
  token_volume:   'Estimated token volume',
  api_cost:       'API equivalent cost',
  cost_efficiency:'Plan vs API',
  cost_efficiency_cached:'Plan vs API with cache',
  usage_pct:      'API usage percentage',
  price_comparison:'Price comparison',
  cache_break_even:'Cache break-even',
  lifetime_break_even:'Lifetime break-even & price comparison',
  history:        'Weekly history',
  reports:        'Reports',
}
const DEFAULT_SETTINGS = Object.fromEntries(SECTION_KEYS.map(k => [k, true]))

function normalizeSettings(value) {
  if (!value || value._version !== SETTINGS_VERSION) {
    return { ...DEFAULT_SETTINGS, _version: SETTINGS_VERSION }
  }
  return { ...DEFAULT_SETTINGS, ...value, _version: SETTINGS_VERSION }
}

// ── data hooks and shared refresh ─────────────────────────────────────────
const REFRESH_TIMEOUT_MS = 90000
const CONNECTION_ERROR = 'Could not reach the Ollama usage backend. Check the connection and try again.'
const refreshes = new Map()
const pendingRefreshes = atom(new Set())

function queryKey(scope, name) {
  return [...scope, name]
}

function currentScope(ctx) {
  return [ctx.source, host.state.profile.get(), (host.state.connectionId || host.state.profile).get()]
}

function useQueryScope(ctx) {
  const profile = useValue(host.state.profile)
  const connection = useValue(host.state.connectionId || host.state.profile)
  return [ctx.source, profile, connection]
}

function scopedRest(ctx, scope, path, options) {
  // React Query may retry/invalidate an old owner after the user has switched.
  // The SDK REST door is ambient: never fetch the new owner into an old key.
  if (JSON.stringify(scope) !== JSON.stringify(currentScope(ctx))) {
    return Promise.reject(new Error('Ollama usage owner changed'))
  }
  return ctx.rest(path, options)
}

function useRefreshPending(ctx) {
  const scope = useQueryScope(ctx)
  const pending = useValue(pendingRefreshes)
  return pending.has(JSON.stringify(scope))
}

function usageError(data) {
  // `detail` is sanitized by the backend; never display transport exceptions.
  if (typeof data?.detail === 'string' && data.detail.trim()) return data.detail
  if (data?.error === 'cookie_not_configured') {
    return 'Cookie not configured — add __Secure-session to ~/.hermes/ollama_cookie.txt'
  }
  return 'Could not fetch fresh Ollama usage. Check the usage source and try again.'
}

function usageIsStale(data, failed) {
  return data?.ok === true && Boolean(data.stale || failed)
}

function freshnessText(data, failed) {
  if (!data || data.ok !== true) return 'Freshness: unavailable'
  if (usageIsStale(data, failed)) return 'Freshness: stale — showing the last successful snapshot'
  return data.cached ? 'Freshness: cached snapshot' : 'Freshness: latest successful snapshot'
}

// All entrypoints share one request, cache update, notification and pending state.
// Capture the owner at click time: a later profile switch must not move the result.
function forceRefresh(ctx, qc = queryClient) {
  const scope = currentScope(ctx)
  const owner = JSON.stringify(scope)
  if (refreshes.has(owner)) return refreshes.get(owner)

  haptic('tap')
  pendingRefreshes.set(new Set([...pendingRefreshes.get(), owner]))
  const usageKey = queryKey(scope, 'usage')
  const task = (async () => {
    let response
    try {
      // Cancel polling before it can overwrite the forced result. Start REST
      // synchronously so the SDK binds the same active owner as the cache key.
      const [, result] = await Promise.all([
        qc.cancelQueries({ queryKey: usageKey, exact: true }),
        ctx.rest('/usage/refresh', { method: 'GET', timeoutMs: REFRESH_TIMEOUT_MS })
      ])
      response = result
    } catch {
      response = { ok: false, error: 'fetch_failed', detail: CONNECTION_ERROR }
    }

    const success = response?.ok === true && !response.stale
    const detail = success ? null : usageError(response)
    qc.setQueryData(usageKey, previous => {
      if (response?.ok === true) return response
      // A transport/empty failure must not erase an already useful snapshot.
      if (previous?.ok === true) return { ...previous, stale: true, error: 'fetch_failed', detail }
      return response || { ok: false, error: 'fetch_failed', detail }
    })
    if (success) {
      await Promise.allSettled(['history', 'lifetime', 'lifetime-break-even'].map(name =>
        qc.invalidateQueries({ queryKey: queryKey(scope, name), exact: true })
      ))
    }
    host.notify({
      kind: success ? 'info' : 'warning',
      message: success ? 'Ollama usage refreshed' : `Ollama usage refresh failed: ${detail}`
    })
    return response
  })().finally(() => {
    refreshes.delete(owner)
    const pending = new Set(pendingRefreshes.get())
    pending.delete(owner)
    pendingRefreshes.set(pending)
  })
  refreshes.set(owner, task)
  return task
}

function useUsage(ctx) {
  const scope = useQueryScope(ctx)
  return useQuery({
    queryKey: queryKey(scope, 'usage'),
    queryFn: () => scopedRest(ctx, scope, '/usage', { timeoutMs: REFRESH_TIMEOUT_MS }),
    refetchInterval: REFRESH_MS,
    staleTime: 30000,
    retry: 1
  })
}
function useHistory(ctx) {
  const scope = useQueryScope(ctx)
  return useQuery({
    queryKey: queryKey(scope, 'history'),
    queryFn: () => scopedRest(ctx, scope, '/usage/history'),
    staleTime: 300000,
    retry: 1
  })
}
function useLifetime(ctx) {
  const scope = useQueryScope(ctx)
  return useQuery({
    queryKey: queryKey(scope, 'lifetime'),
    queryFn: () => scopedRest(ctx, scope, '/usage/lifetime'),
    staleTime: 300000,
    retry: 1
  })
}
function useLifetimeBreakEven(ctx) {
  const scope = useQueryScope(ctx)
  return useQuery({
    queryKey: queryKey(scope, 'lifetime-break-even'),
    queryFn: () => scopedRest(ctx, scope, '/usage/lifetime-break-even'),
    staleTime: 300000,
    retry: 1
  })
}

// ── helpers ───────────────────────────────────────────────────────────────
function pctColor(p) {
  if (p == null) return 'text-(--ui-text-tertiary)'
  if (p >= 90) return 'text-(--ui-badge-error)'
  if (p >= 75) return 'text-(--ui-badge-warning)'
  return 'text-(--ui-text-secondary)'
}

function trendArrow(weeks) {
  if (!weeks || weeks.length < 2) return null
  const cur = weeks[0]?.weekly_used_pct
  const prev = weeks[1]?.weekly_used_pct
  if (cur == null || prev == null) return null
  if (cur > prev) return '↑'
  if (cur < prev) return '↓'
  return '→'
}

function fmtTokens(n) {
  if (n == null) return '?'
  if (n >= 1e6) return `${(n / 1e6).toFixed(1)}M`
  if (n >= 1e3) return `${(n / 1e3).toFixed(0)}K`
  return String(n)
}

function fmtUsd(n, digits = 4) {
  if (n == null) return '?'
  const d = Math.abs(n) < 0.0001 && n !== 0 ? 6 : digits
  return Number(n).toFixed(d)
}

function amount(n) {
  return n > 0 && n < 0.0001 ? '<$0.0001' : `$${n.toFixed(4)}`
}

function fmtPerMillion(n) {
  if (n == null) return '?'
  if (Math.abs(n) >= 10) return Number(n).toFixed(1)
  if (Math.abs(n) >= 1) return Number(n).toFixed(2)
  return Number(n).toFixed(3)
}

// ── collapsible section ───────────────────────────────────────────────────
function Collapsible({ title, defaultOpen = false, children }) {
  const [open, setOpen] = useState(defaultOpen)
  return jsxs('div', {
    className: 'mt-2',
    children: [
      jsx('button', {
        type: 'button',
        className: cn(
          'flex w-full items-center justify-between gap-2 rounded px-1 py-0.5 text-left',
          'font-medium text-xs text-(--ui-text-secondary) hover:bg-(--chrome-action-hover)'
        ),
        onClick: () => { haptic('tap'); setOpen(o => !o) },
        children: [
          jsx('span', { className: 'truncate', children: title }),
          jsx('span', { className: 'shrink-0 text-(--ui-text-quaternary) transition-transform', children: open ? '▾' : '▸' })
        ]
      }),
      open ? jsx('div', { className: 'mt-1 flex flex-col gap-0.5 text-xs', children }) : null
    ]
  })
}

// ── settings toggle ──────────────────────────────────────────────────────
function Toggle({ label, checked, onChange }) {
  return jsxs('button', {
    type: 'button',
    'aria-pressed': checked,
    className: 'flex items-center gap-2 px-1 py-0.5 text-left hover:bg-(--chrome-action-hover) rounded w-full',
    onClick: () => { haptic('tap'); onChange(!checked) },
    children: [
      jsx('span', {
        className: cn(
          'inline-flex h-3.5 w-6 shrink-0 items-center rounded-full transition-colors'
        ),
        style: {
          backgroundColor: checked ? 'var(--ui-accent)' : 'var(--ui-stroke-secondary)',
          border: '1px solid var(--ui-stroke-secondary)'
        },
        children: jsx('span', {
          className: cn(
            'inline-block h-2.5 w-2.5 rounded-full bg-white transition-transform'
          ),
          style: { transform: checked ? 'translateX(12px)' : 'translateX(2px)' }
        })
      }),
      jsx('span', { className: 'min-w-0 flex-1 truncate text-xs text-(--ui-text-secondary)', children: label }),
      jsx('span', {
        className: 'shrink-0 text-[0.625rem] text-(--ui-text-quaternary)',
        children: checked ? 'On' : 'Off'
      })
    ]
  })
}

// Separate from section settings: never migrate/reset the user's section choices.
const compactStores = new WeakMap()
function compactStore(ctx) {
  if (compactStores.has(ctx)) return compactStores.get(ctx)
  const state = atom(true)
  let revision = 0
  let writes = Promise.resolve()
  const store = {
    state,
    toggle() {
      revision++
      const next = !state.get()
      state.set(next)
      // Serialize writes so slow older saves cannot overwrite the latest toggle.
      writes = writes.then(() => ctx.storage?.set?.('compactStatusBar', next))
        .catch(() => host.notify({ kind: 'warning', message: 'Could not save Ollama status-bar setting' }))
      return writes
    }
  }
  compactStores.set(ctx, store)
  try {
    const loaded = ctx.storage?.get?.('compactStatusBar')
    Promise.resolve(loaded).then(value => {
      // A delayed initial read must not undo an interaction.
      if (revision === 0 && typeof value === 'boolean') state.set(value)
    }).catch(() => {})
  } catch (_) { /* Keep the compact default if storage is unavailable. */ }
  return store
}

// ── statusbar chip ────────────────────────────────────────────────────────
function UsageChip({ ctx }) {
  const compact = useValue(compactStore(ctx).state)
  const { data, isLoading, isError, error } = useUsage(ctx)
  const qc = useQueryClient()
  const pending = useRefreshPending(ctx)
  const failed = Boolean(isError || error)
  const stale = usageIsStale(data, failed)
  const session = data?.session_used_pct
  const weekly = data?.weekly_used_pct
  const plan = data?.plan

  let label = compact ? '…' : 'Ollama: …'
  if (data) {
    if (data.ok === false) {
      label = compact ? 'n/a' : 'Ollama: n/a'
    } else {
      const s = Number.isFinite(session) ? `${Math.round(session)}%` : 'n/a'
      const w = Number.isFinite(weekly) ? `${Math.round(weekly)}%` : 'n/a'
      label = `${compact ? `${s} / ${w}` : `Ollama${plan ? ' ' + plan : ''} · S ${s} / W ${w}`}${stale ? ' ⚠' : ''}`
    }
  } else if (failed || !isLoading) {
    label = compact ? 'n/a' : 'Ollama: n/a'
  }

  const tooltip = [
    'Ollama Cloud',
    `Plan: ${plan || 'unknown'}`,
    `Session used: ${Number.isFinite(session) ? `${Math.round(session)}%` : 'n/a'}`,
    `Weekly used: ${Number.isFinite(weekly) ? `${Math.round(weekly)}%` : 'n/a'}`,
    freshnessText(data, failed),
    `Fetched: ${data?.fetched_at || 'unknown'}`,
    pending ? 'Refreshing…' : null,
    stale || data?.ok === false || failed
      ? (failed ? CONNECTION_ERROR : usageError(data))
      : null,
    data?.reset_unavailable ? 'Reset timestamps are not exposed by the usage API' : null,
    data?.session_reset ? `Session resets ${data.session_reset}` : null,
    data?.weekly_reset ? `Weekly resets ${data.weekly_reset}` : null
  ].filter(Boolean).join('\n')

  return jsx(Tip, {
    // Tip paints an inline background; nested flex/gap leaves transparent strips.
    label: jsx('span', { className: 'whitespace-pre-line text-xs', children: tooltip }),
    children: jsx('button', {
      style: {
        height: '100%', padding: '0 6px', fontSize: '11px', whiteSpace: 'nowrap',
        color: stale || failed || data?.ok === false
          ? 'var(--ui-badge-warning)'
          : data ? 'var(--ui-text-secondary)' : 'var(--ui-text-tertiary)'
      },
      type: 'button',
      title: pending ? 'Refreshing Ollama Cloud usage…' : 'Ollama Cloud usage — click to refresh',
      disabled: pending,
      'aria-busy': pending,
      'aria-label': `Ollama Cloud ${plan || ''}, ${label}, percentages used (session / weekly)`,
      onClick: () => forceRefresh(ctx, qc),
      children: label
    })
  })
}

// ── pane ──────────────────────────────────────────────────────────────────
function UsagePane({ ctx }) {
  const compact = useValue(compactStore(ctx).state)
  const scope = useQueryScope(ctx)
  const { data, isLoading, isError, error } = useUsage(ctx)
  const pending = useRefreshPending(ctx)
  const failed = Boolean(isError || error)
  const stale = usageIsStale(data, failed)
  const { data: hist } = useHistory(ctx)
  const { data: lifetime } = useLifetime(ctx)
  const { data: lifetimeBE } = useLifetimeBreakEven(ctx)
  const [reports, setReports] = useState(null)
  const qc = useQueryClient()

  // Load settings from storage (persists across reloads)
  const [settings, setSettings] = useState(null)
  const [showSettings, setShowSettings] = useState(false)
  const [planOverride, setPlanOverride] = useState(null)

  // Reload owner-specific metadata on profile/connection changes; ignore late replies.
  useEffect(() => {
    let done = false
    setReports(null)
    setPlanOverride(null)
    const loadSettings = () => {
      try {
        const raw = localStorage.getItem('ollama-usage-settings')
        if (raw) return normalizeSettings(JSON.parse(raw))
      } catch (e) { /* ignore */ }
      return normalizeSettings(null)
    }
    if (ctx.storage && typeof ctx.storage.get === 'function') {
      const result = ctx.storage.get('settings')
      if (result && typeof result.then === 'function') {
        result.then(s => {
          if (!done) setSettings(normalizeSettings(s))
        }).catch(() => {
          if (!done) setSettings(loadSettings())
        })
      } else {
        setSettings(normalizeSettings(result))
      }
    } else {
      setSettings(loadSettings())
    }
    // Also load reports
    scopedRest(ctx, scope, '/usage/report').then(r => {
      if (!done && r?.ok) setReports(r)
    }).catch(() => {})
    // Load current plan
    scopedRest(ctx, scope, '/usage/plan').then(r => {
      if (!done && r?.ok) setPlanOverride(r.plan)
    }).catch(() => {})
    return () => { done = true }
  }, [scope[1], scope[2]])

  const saveSettings = next => {
    const normalized = { ...next, _version: SETTINGS_VERSION }
    setSettings(normalized)
    try {
      if (ctx.storage && typeof ctx.storage.set === 'function') {
        ctx.storage.set('settings', normalized)
      }
      localStorage.setItem('ollama-usage-settings', JSON.stringify(normalized))
    } catch (e) { /* ignore */ }
  }

  const saveSetting = (key, val) => saveSettings({ ...settings, [key]: val })

  const setAllSections = enabled => {
    saveSettings({
      ...settings,
      ...Object.fromEntries(SECTION_KEYS.map(key => [key, enabled]))
    })
  }

  const refresh = () => forceRefresh(ctx, qc)

  if (!settings) return jsx('div', { className: 'p-3 text-(--ui-text-quaternary)', children: 'Loading…' })

  const rows = []

  // ── settings panel ──
  if (showSettings) {
    rows.push(jsxs('div', {
      className: 'mt-2 border border-(--ui-stroke-secondary) rounded p-2 flex flex-col gap-0.5',
      children: [
        // Plan selector
        jsx(Toggle, {
          label: 'Compact status bar (percentages only)',
          checked: compact,
          onChange: () => compactStore(ctx).toggle()
        }),
        jsxs('div', {
          className: 'flex items-center justify-between gap-2 py-1',
          children: [
            jsx('span', { className: 'text-xs text-(--ui-text-secondary)', children: 'Plan' }),
            jsxs('div', { className: 'flex gap-0.5', children: [
              ...['Free', 'Pro', 'Max'].map(p =>
                jsx('button', {
                  type: 'button',
                  className: cn(
                    'rounded px-2 py-0.5 text-xs transition-colors',
                    (planOverride || 'Pro') === p
                      ? 'bg-(--ui-accent) text-white'
                      : 'bg-(--ui-stroke-secondary) text-(--ui-text-secondary) hover:bg-(--chrome-action-hover)'
                  ),
                  onClick: () => {
                    haptic('tap')
                    setPlanOverride(p)
                    ctx.rest('/usage/plan', { method: 'POST', body: { plan: p.toLowerCase() } })
                      .then(r => { if (r?.ok) { setPlanOverride(r.plan); refresh() } })
                      .catch(() => {})
                  },
                  children: p
                }, p)
              )
            ]})
          ]
        }),
        jsx('div', { className: 'h-px bg-(--ui-stroke-secondary) my-1' }),
        jsxs('div', {
          className: 'mb-1 flex items-center justify-between gap-2',
          children: [
            jsx('div', { className: 'font-medium text-xs', children: 'Sections' }),
            jsxs('div', { className: 'flex gap-2', children: [
              jsx('button', {
                type: 'button',
                className: 'text-xs text-(--ui-accent) hover:underline',
                onClick: () => setAllSections(true),
                children: 'Show all'
              }),
              jsx('button', {
                type: 'button',
                className: 'text-xs text-(--ui-text-quaternary) hover:underline',
                onClick: () => setAllSections(false),
                children: 'Hide all'
              })
            ]})
          ]
        }),
        ...SECTION_KEYS.map(k =>
          jsx(Toggle, {
            label: SECTION_LABELS[k],
            checked: settings[k] ?? true,
            onChange: v => saveSetting(k, v)
          }, k)
        ),
        jsx('button', {
          className: 'mt-1 text-xs text-(--ui-accent) hover:underline self-end',
          onClick: () => { haptic('tap'); setShowSettings(false) },
          children: 'Done'
        })
      ]
    }))
  }

  if (isLoading && !data) {
    rows.push(jsx('div', { className: 'text-(--ui-text-quaternary)', children: 'Loading…' }))
  } else if (!data || data.ok === false) {
    const msg = failed ? CONNECTION_ERROR : data?.detail || (data?.error === 'cookie_not_configured'
      ? 'Cookie not configured.\n\nRun:\n  echo \'__Secure-session=<value>\' > ~/.hermes/ollama_cookie.txt'
      : usageError(data))
    rows.push(jsx('div', {
      className: 'whitespace-pre-wrap text-(--ui-text-secondary) text-xs',
      children: msg
    }))
  } else {
    const s = data.session_used_pct
    const w = data.weekly_used_pct
    const planEquivalent = Number(data.subscription_weekly_equivalent ?? 0)
    const apiComparisonTotal = data.api_window_total ?? data.api_known_window_total
    const apiComparisonComplete = data.api_window_total != null

    // ── header + settings button ──
    rows.push(jsxs('div', {
      className: 'flex items-center justify-between',
      children: [
        jsx('div', { className: 'font-medium', children: `Ollama Cloud — ${data.plan || 'Unknown'} plan` }),
        jsx('button', {
          className: 'text-xs text-(--ui-text-quaternary) hover:text-(--ui-text-secondary) px-1',
          onClick: () => { haptic('tap'); setShowSettings(s2 => !s2) },
          children: '⚙'
        })
      ]
    }))

    if (stale) {
      rows.push(jsx('div', {
        role: 'status',
        className: 'whitespace-pre-line text-xs text-(--ui-badge-warning)',
        children: `Stale — showing the last successful snapshot\nFetched: ${data.fetched_at || 'unknown'}\n${failed ? CONNECTION_ERROR : usageError(data)}`
      }))
    }

    // ── subscription vs API headline ──
    if (settings.savings && apiComparisonTotal != null && (!data.weekly_meter || apiComparisonComplete)) {
      const difference = apiComparisonTotal - planEquivalent
      const subscriptionWins = difference >= 0
      const title = apiComparisonComplete
        ? (subscriptionWins ? 'Plan equivalent below API estimate' : 'API estimate below plan equivalent so far')
        : (subscriptionWins ? 'Plan equivalent below known API subtotal' : 'API comparison is incomplete')
      rows.push(jsxs('div', {
        className: 'mt-2 border border-(--ui-stroke-secondary) rounded p-2 text-xs',
        children: [
          jsxs('div', {
            className: 'flex items-center justify-between',
            children: [
              jsx('span', {
                className: 'text-(--ui-text-secondary)',
                children: title
              }),
              jsx('span', {
                className: 'font-bold text-(--ui-text-primary)',
                children: subscriptionWins
                  ? `${apiComparisonComplete ? '' : '≥ '}$${Math.abs(difference).toFixed(2)}`
                  : `$${Math.abs(difference).toFixed(2)}`
              })
            ]
          }),
          jsx('div', {
            className: 'text-(--ui-text-quaternary) mt-0.5',
            children: `${apiComparisonComplete ? 'API estimate' : 'Known API subtotal'} $${apiComparisonTotal.toFixed(2)} · ${data.plan || 'Plan'} 7-day equivalent $${planEquivalent.toFixed(2)}${apiComparisonComplete ? '' : ` · ${data.api_price_coverage_pct?.toFixed(2) ?? '?'}% price coverage`}`
          })
        ]
      }))
    }

    // ── limits ──
    if (settings.limits) {
      rows.push(jsx(Collapsible, {
        title: SECTION_LABELS.limits,
        defaultOpen: true,
        children: [
          jsx('div', { className: 'flex items-center justify-between gap-2', children: [
            jsxs('span', { className: 'truncate', children: [
              'Session',
              data.reset_unavailable
                ? jsx('span', { className: 'text-(--ui-text-quaternary)', children: ' · reset not exposed' })
                : jsx('span', { className: 'text-(--ui-text-quaternary)', children: ` · ${data.reset_estimated ? 'est. reset in' : 'resets in'} ${data.session_reset || '?'}` })
            ]}),
            jsx('span', { className: pctColor(s), children: s != null ? `${s.toFixed(data.meter_version ? 2 : 1)}% used` : 'n/a' })
          ]}),
          jsx('div', { className: 'flex items-center justify-between gap-2', children: [
            jsxs('span', { className: 'truncate', children: [
              'Weekly',
              data.reset_unavailable
                ? jsx('span', { className: 'text-(--ui-text-quaternary)', children: ' · reset not exposed' })
                : jsx('span', { className: 'text-(--ui-text-quaternary)', children: ` · ${data.reset_estimated ? 'est. reset in' : 'resets in'} ${data.weekly_reset || '?'}` })
            ]}),
            jsx('span', { className: pctColor(w), children: w != null ? `${w.toFixed(data.meter_version ? 2 : 1)}% used` : 'n/a' })
          ]})
        ]
      }))
    }

    // Keep counters and assumptions separate from the dollars-only section.
    if (data.weekly_meter && settings.limits) {
      const meter = data.weekly_meter
      const lines = []
      for (const [label, m] of [['Session', data.session_meter], ['Week', meter]]) {
        if (!m) continue
        lines.push(`${label}: ${m.observed_requests}/${m.model_requests} model calls metered · ${m.web_requests} web` +
          (m.other_requests ? ` · ${m.other_requests} unattributed` : '') +
          (m.conflicts ? ` · ${m.conflicts} count conflicts` : ''))
      }
      lines.push(`${meter.priced_requests} priced · ${data.plan || 'Assumed Pro'} $${planEquivalent.toFixed(2)}/week`)
      for (const r of data.weekly_models || []) {
        if (r.kind !== 'model') continue
        const share = r.priced_cost_share_pct == null ? 'not priced' : `${Number(r.priced_cost_share_pct.toFixed(1))}% of priced cost`
        lines.push(`${r.model}: ${r.observed_requests}/${r.requests} · ${share}` +
          `\n${r.token_basis}${r.rate_source ? ` · ${r.rate_source}` : ''}`)
      }
      if (meter.low_usd != null && meter.high_usd > meter.low_usd) {
        lines.push(`Week · DeepSeek off-peak vs peak: ${amount(meter.low_usd)} – ${amount(meter.high_usd)}`)
      }
      lines.push('Current rates on recorded tokens, not a bill. Account counts may lag.')
      if (!meter.complete) lines.push('Partial comparison. Missing calls are not estimated.')
      rows.push(jsx(Collapsible, {
        title: 'Measurement coverage', defaultOpen: true,
        children: jsx('div', { className: 'whitespace-pre-line text-xs text-(--ui-text-secondary) tabular-nums', children: lines.join('\n') })
      }))
      const samples = Object.entries(data.quota_samples || {})
      if (samples.length) rows.push(jsx(Collapsible, {
        title: 'Weekly quota samples', defaultOpen: true,
        children: [
          ...samples.map(([name, v]) => jsx('div', {
            className: 'text-xs tabular-nums',
            children: `${name} · ${v.requests} calls · ${v.weekly_pp} pp` +
              (v.weekly_pp > 0 ? ` · ~${(1000*v.weekly_pp/v.requests).toFixed(2)} pp/1k calls` : ' · below resolution')
          }, name)),
          jsx('div', { className: 'text-(--ui-text-quaternary) text-xs',
            children: 'Percentage points during single-model intervals only. Rounded, possibly delayed, not a tariff.' })
        ]
      }))
    } else if (data.source === 'cookie' && settings.limits) {
      rows.push(jsx('div', { className: 'text-xs text-(--ui-text-secondary)',
        children: 'Settings page only. Token counts and costs use historical estimates.' }))
    }

    // ── session per model ──
    if (settings.session_models && data.session_models && data.session_models.length > 0) {
      rows.push(jsx(Collapsible, {
        title: SECTION_LABELS.session_models,
        defaultOpen: true,
        children: data.session_models.map(m =>
          jsx('div', {
            className: 'flex items-center justify-between gap-2',
            children: [
              jsx('span', { className: 'truncate', children: m.model }),
              jsxs('span', { className: 'text-(--ui-text-secondary) shrink-0 tabular-nums', children: [
                `${m.requests} req · ${m.share_pct != null ? m.share_pct.toFixed(1) : '?'}% ${data.share_basis === 'ollama_usage_bar' ? 'usage bar' : 'req share'}`
              ]})
            ]
          }, m.model)
        )
      }))
    }

    // ── weekly per model ──
    if (settings.weekly_models && data.weekly_models && data.weekly_models.length > 0) {
      rows.push(jsx(Collapsible, {
        title: SECTION_LABELS.weekly_models,
        defaultOpen: true,
        children: data.weekly_models.map(m =>
          jsx('div', {
            className: 'flex items-center justify-between gap-2',
            children: [
              jsx('span', { className: 'truncate', children: m.model }),
              jsxs('span', { className: 'text-(--ui-text-secondary) shrink-0 tabular-nums', children: [
                `${m.requests} req · ${m.share_pct != null ? m.share_pct.toFixed(1) : '?'}% ${data.share_basis === 'ollama_usage_bar' ? 'usage bar' : 'req share'}`
              ]})
            ]
          }, m.model)
        )
      }))
    }

    // ── effective subscription cost for current quota window ──
    // ── cache hit % ──
    if (settings.cache_hit && data.weekly_models && data.weekly_models.length > 0) {
      const known = data.weekly_models.filter(m => m.cache_hit_pct != null)
      if (known.length > 0) {
        rows.push(jsx(Collapsible, {
          title: SECTION_LABELS.cache_hit,
          defaultOpen: false,
          children: [
            known.map(m =>
              jsxs('div', {
                className: 'flex items-center justify-between gap-2',
                children: [
                  jsx('span', { className: 'truncate', children: m.model }),
                  jsxs('span', { className: 'text-(--ui-text-secondary) shrink-0', children: [
                    m.cache_hit_pct != null ? `${m.cache_hit_pct.toFixed(0)}% cache hit` : '?',
                    ' · ', fmtTokens(m.avg_in_tokens), ' in · ', fmtTokens(m.avg_cache_tokens), ' cached'
                  ]})
                ]
              }, m.model)
            ),
            jsx('div', {
              className: 'text-(--ui-text-quaternary) mt-1',
              children: data.meter_version ? 'Recorded prompt tokens include cache reads. Missing cache prices use the input rate.' : 'Historical Hermes averages, not current-window Ollama telemetry. Missing cache prices use the normal input rate.'
            })
          ]
        }))
      }
    }

    // ── token volume ──
    if (settings.token_volume && data.weekly_models && data.weekly_models.length > 0) {
      const known = data.weekly_models.filter(m => m.total_in_tokens != null)
      if (known.length > 0) {
        rows.push(jsx(Collapsible, {
          title: data.meter_version ? 'Recorded token volume' : SECTION_LABELS.token_volume,
          defaultOpen: false,
          children: [
            known.map(m =>
              jsxs('div', {
                className: 'flex items-center justify-between gap-2 tabular-nums',
                children: [
                  jsx('span', { className: 'truncate', children: m.model }),
                  jsxs('span', { className: 'text-(--ui-text-secondary) shrink-0', children: [
                    fmtTokens(m.total_in_tokens), ' in · ', fmtTokens(m.total_out_tokens), ' out'
                  ]})
                ]
              }, m.model)
            ),
            jsx('div', {
              className: 'text-(--ui-text-quaternary) mt-1',
              children: data.meter_version ? 'Recorded volume only. Input includes cache reads.' : 'Estimated current quota-window volume: Ollama requests × historical average tokens/request'
            })
          ]
        }))
      }
    }

    // ── API equivalent cost ──
    const sessionTotal = data.api_session_total ?? data.api_session_known_total
    const weeklyTotal = data.api_window_total ?? data.api_known_window_total
    if (settings.api_cost && (sessionTotal != null || weeklyTotal != null)) {
      const weeklyModels = (data.weekly_models || []).filter(m => m.api_weekly_cost != null)
      const sessionModels = (data.session_models || []).filter(m => m.api_session_cost != null)
      rows.push(jsx(Collapsible, {
        title: SECTION_LABELS.api_cost,
        defaultOpen: true,
        children: jsxs('div', { className: 'space-y-1', children: [
          sessionTotal != null ? jsx('div', {
            className: 'text-(--ui-text-primary) tabular-nums text-sm',
            children: `${data.session_meter && !data.session_meter.complete ? 'Session subtotal' : 'Session'}: ${amount(sessionTotal)}`
          }) : null,
          sessionModels.length > 0 ? jsxs('div', { className: 'space-y-0.5 ml-2', children: [
            ...sessionModels.map(m => jsxs('div', {
              className: 'flex items-center justify-between gap-2 tabular-nums',
              children: [
                jsx('span', { className: 'truncate text-(--ui-text-quaternary)', children: m.model }),
                jsxs('span', { className: 'shrink-0 text-(--ui-text-secondary) text-right', children: [
                  amount(m.api_session_cost),
                  m.api_session_cost_cached != null ? jsx('div', {
                    className: 'text-(--ui-text-quaternary) text-[0.625rem]',
                    children: `with cache (${m.api_real_cache_pct != null ? m.api_real_cache_pct.toFixed(0) : '?'}%): $${m.api_session_cost_cached.toFixed(4)}`
                  }) : null
                ]})
              ]
            }, 's-' + m.model))
          ]}) : null,
          weeklyTotal != null ? jsx('div', {
            className: 'text-(--ui-text-primary) tabular-nums text-sm',
            children: `${data.weekly_meter && !data.weekly_meter.complete ? 'Weekly subtotal' : 'Weekly'}:  ${amount(weeklyTotal)}`
          }) : null,
          weeklyModels.length > 0 ? jsxs('div', { className: 'space-y-0.5 ml-2', children: [
            ...weeklyModels.map(m => jsxs('div', {
              className: 'flex items-center justify-between gap-2 tabular-nums',
              children: [
                jsx('span', { className: 'truncate text-(--ui-text-quaternary)', children: m.model }),
                jsxs('span', { className: 'shrink-0 text-(--ui-text-secondary) text-right', children: [
                  amount(m.api_weekly_cost),
                  m.api_weekly_cost_cached != null ? jsx('div', {
                    className: 'text-(--ui-text-quaternary) text-[0.625rem]',
                    children: `with cache (${m.api_real_cache_pct != null ? m.api_real_cache_pct.toFixed(0) : '?'}%): $${m.api_weekly_cost_cached.toFixed(4)}`
                  }) : null
                ]})
              ]
            }, 'w-' + m.model))
          ]}) : null,
          lifetimeBE?.api_lifetime_known_total != null && lifetimeBE.api_lifetime_total == null ? jsx('div', {
            className: 'text-(--ui-text-primary) tabular-nums text-sm',
            children: `Lifetime subtotal: ${amount(lifetimeBE.api_lifetime_known_total)}`
          }) : null,
          lifetimeBE && lifetimeBE.api_lifetime_total != null ? jsx('div', {
            className: 'text-(--ui-text-primary) tabular-nums text-sm',
            children: `Lifetime: $${lifetimeBE.api_lifetime_total.toFixed(4)}${lifetimeBE.api_lifetime_total_cached != null ? ` (with cache: $${lifetimeBE.api_lifetime_total_cached.toFixed(4)})` : ''}`
          }) : null,
          lifetimeBE && (lifetimeBE.models || []).some(m => m.api_lifetime_cost != null) ? jsxs('div', { className: 'space-y-0.5 ml-2', children: [
            ...(lifetimeBE.models || []).filter(m => m.api_lifetime_cost != null).map(m => jsxs('div', {
              className: 'flex items-center justify-between gap-2 tabular-nums',
              children: [
                jsx('span', { className: 'truncate text-(--ui-text-quaternary)', children: m.model }),
                jsxs('span', { className: 'shrink-0 text-(--ui-text-secondary) text-right', children: [
                  amount(m.api_lifetime_cost),
                  m.api_lifetime_cost_cached != null ? jsx('div', {
                    className: 'text-(--ui-text-quaternary) text-[0.625rem]',
                    children: `with cache (${m.api_real_cache_pct != null ? m.api_real_cache_pct.toFixed(0) : '?'}%): $${m.api_lifetime_cost_cached.toFixed(4)}`
                  }) : null
                ]})
              ]
            }, 'lt-' + m.model))
          ]}) : null,
          jsx('div', {
            className: 'text-(--ui-text-quaternary) text-[0.6875rem] mt-1',
            children: 'API equivalent at reference rates, not a charge.'
          })
        ]})
      }))
    }

    // ── Plan vs API: compact per-model $/1M comparison ──
    if (settings.cost_efficiency && apiComparisonTotal != null) {
      const pricedModels = (data.weekly_models || []).filter(
        m => m.api_effective_per_1m != null
      )
      rows.push(jsx(Collapsible, {
        title: SECTION_LABELS.cost_efficiency,
        defaultOpen: true,
        children: jsxs('div', { className: 'space-y-1', children: [
          jsx('div', {
            className: 'text-(--ui-text-quaternary) text-xs',
            children: (data.source === 'cookie' || data.has_usage_bars)
              ? `Settings usage bars · ${pricedModels.length} API-priced models`
              : 'No matched usage bars · per-model Ollama price unavailable'
          }),
          jsx('div', {
            className: 'rounded border border-(--ui-stroke-secondary) overflow-hidden',
            children: pricedModels.map(m => {
              const inP = m.api_input_per_1m != null ? `$${fmtPerMillion(m.api_input_per_1m)}` : '?'
              const cacheP = m.api_cache_per_1m != null ? `$${fmtPerMillion(m.api_cache_per_1m)}` : 'n/a'
              const cacheN = m.api_cache_price_published ? '' : '*'
              const outP = m.api_output_per_1m != null ? `$${fmtPerMillion(m.api_output_per_1m)}` : '?'
              const ollamaP = m.plan_effective_per_1m != null ? `$${fmtPerMillion(m.plan_effective_per_1m)}` : 'n/a'
              const pct = m.plan_pct_of_api != null ? `${m.plan_pct_of_api.toFixed(0)}%` : 'n/a'
              return jsxs('div', {
                className: 'px-2 py-1.5 border-b last:border-b-0 border-(--ui-stroke-secondary) tabular-nums',
                children: [
                  jsxs('div', {
                    className: 'flex items-center justify-between gap-2',
                    children: [
                      jsx('span', { className: 'truncate text-(--ui-text-secondary)', children: m.model }),
                      jsxs('span', { className: 'shrink-0 text-(--ui-text-secondary)', children: [
                        'Ollama ', ollamaP, ' · API $', fmtPerMillion(m.api_effective_per_1m), ' · ',
                        jsx('b', { className: m.plan_pct_of_api != null && m.plan_pct_of_api < 20 ? 'text-(--ui-badge-success)' : '', children: pct })
                      ]})
                    ]
                  }),
                  jsx('div', { className: 'text-right text-(--ui-text-quaternary) text-[0.625rem]', children: `API input/cache/output: ${inP} / ${cacheP}${cacheN} / ${outP}` })
                ]
              }, m.model)
            })
          }),
          jsx('div', { className: 'text-(--ui-text-quaternary) text-[0.625rem]', children: 'Ollama $/1M = 7-day plan price × observed quota fraction × normalized bar share ÷ model tokens. * cache discount not published.' })
        ]})
      }))
    }

    // ── Plan vs API with cache: same comparison, API priced at real cache rate ──
    if (settings.cost_efficiency_cached && (data.source === 'cookie' || data.has_usage_bars)) {
      const cachedModels = (data.weekly_models || []).filter(
        m => m.api_effective_per_1m_cached != null
      )
      if (cachedModels.length > 0) {
        rows.push(jsx(Collapsible, {
          title: SECTION_LABELS.cost_efficiency_cached,
          defaultOpen: false,
          children: jsxs('div', { className: 'space-y-1', children: [
            jsx('div', {
              className: 'text-(--ui-text-quaternary) text-xs',
              children: `API side priced at your real provider cache rate · ${cachedModels.length} models with cache data`
            }),
            jsx('div', {
              className: 'rounded border border-(--ui-stroke-secondary) overflow-hidden',
              children: cachedModels.map(m => {
                const inP = m.api_input_per_1m != null ? `$${fmtPerMillion(m.api_input_per_1m)}` : '?'
                const cacheP = m.api_cache_per_1m != null ? `$${fmtPerMillion(m.api_cache_per_1m)}` : 'n/a'
                const cacheN = m.api_cache_price_published ? '' : '*'
                const outP = m.api_output_per_1m != null ? `$${fmtPerMillion(m.api_output_per_1m)}` : '?'
                const ollamaP = m.plan_effective_per_1m != null ? `$${fmtPerMillion(m.plan_effective_per_1m)}` : 'n/a'
                const pct = m.plan_pct_of_api_cached != null ? `${m.plan_pct_of_api_cached.toFixed(0)}%` : 'n/a'
                const realRate = m.api_real_cache_pct != null ? `${m.api_real_cache_pct.toFixed(0)}%` : '?'
                return jsxs('div', {
                  className: 'px-2 py-1.5 border-b last:border-b-0 border-(--ui-stroke-secondary) tabular-nums',
                  children: [
                    jsxs('div', {
                      className: 'flex items-center justify-between gap-2',
                      children: [
                        jsx('span', { className: 'truncate text-(--ui-text-secondary)', children: m.model }),
                        jsxs('span', { className: 'shrink-0 text-(--ui-text-secondary)', children: [
                          'Ollama ', ollamaP, ' · API (', realRate, ' cache) $', fmtPerMillion(m.api_effective_per_1m_cached), ' · ',
                          jsx('b', { className: m.plan_pct_of_api_cached != null && m.plan_pct_of_api_cached < 20 ? 'text-(--ui-badge-success)' : '', children: pct })
                        ]})
                      ]
                    }),
                    jsx('div', { className: 'text-right text-(--ui-text-quaternary) text-[0.625rem]', children: `API input/cache/output: ${inP} / ${cacheP}${cacheN} / ${outP}` })
                  ]
                }, m.model)
              })
            }),
            jsx('div', { className: 'text-(--ui-text-quaternary) text-[0.625rem]', children: 'Same as Plan vs API, but the API $/1M is computed with prompt tokens split by your real provider cache rate (largest sample wins, OpenRouter fallback).' })
          ]})
        }))
      }
    }

    // ── API usage percentage: just the Ollama/API ratio per model ──
    if (settings.usage_pct && (data.source === 'cookie' || data.has_usage_bars)) {
      const pricedModels = (data.weekly_models || []).filter(
        m => m.plan_pct_of_api != null
      )
      rows.push(jsx(Collapsible, {
        title: SECTION_LABELS.usage_pct,
        defaultOpen: false,
        children: jsxs('div', { className: 'space-y-1', children: [
          jsx('div', {
            className: 'text-(--ui-text-quaternary) text-xs',
            children: 'How much of the API pay-per-token price you effectively pay via the subscription'
          }),
          jsx('div', {
            className: 'rounded border border-(--ui-stroke-secondary) overflow-hidden',
            children: pricedModels.map(m => {
              const pct = m.plan_pct_of_api != null ? m.plan_pct_of_api.toFixed(0) : '?'
              const pctNum = m.plan_pct_of_api
              return jsxs('div', {
                className: 'px-2 py-1.5 border-b last:border-b-0 border-(--ui-stroke-secondary) tabular-nums flex items-center justify-between gap-2',
                children: [
                  jsx('span', { className: 'truncate text-(--ui-text-secondary)', children: m.model }),
                  jsxs('span', { className: 'shrink-0 text-(--ui-text-secondary)', children: [
                    jsx('b', { className: pctNum != null && pctNum < 20 ? 'text-(--ui-badge-success)' : pctNum != null && pctNum > 80 ? 'text-(--ui-badge-warning)' : '', children: `${pct}%` }),
                    ' of API'
                  ]})
                ]
              }, m.model)
            })
          }),
          jsx('div', { className: 'text-(--ui-text-quaternary) text-[0.625rem]', children: 'Lower = better subscription value. <20% green, >80% yellow.' })
        ]})
      }))
    }

    // ── Price comparison: raw $/1M numbers side by side ──
    if (settings.price_comparison) {
      const pricedModels = (data.weekly_models || []).filter(
        m => m.api_effective_per_1m != null
      )
      rows.push(jsx(Collapsible, {
        title: SECTION_LABELS.price_comparison,
        defaultOpen: false,
        children: jsxs('div', { className: 'space-y-1', children: [
          jsx('div', {
            className: 'text-(--ui-text-quaternary) text-xs',
            children: (data.source === 'cookie' || data.has_usage_bars)
              ? 'Effective $/1M — subscription allocation vs pay-per-token API'
              : 'No matched usage bars — per-model Ollama price unavailable'
          }),
          jsx('div', {
            className: 'rounded border border-(--ui-stroke-secondary) overflow-hidden',
            children: pricedModels.map(m => {
              const ollamaP = m.plan_effective_per_1m != null ? `$${fmtPerMillion(m.plan_effective_per_1m)}` : 'n/a'
              return jsxs('div', {
                className: 'px-2 py-1.5 border-b last:border-b-0 border-(--ui-stroke-secondary) tabular-nums',
                children: [
                  jsxs('div', {
                    className: 'flex items-center justify-between gap-2',
                    children: [
                      jsx('span', { className: 'truncate text-(--ui-text-secondary)', children: m.model }),
                      jsxs('span', { className: 'shrink-0 text-(--ui-text-secondary)', children: [
                        'Ollama ', ollamaP, ' · API $', fmtPerMillion(m.api_effective_per_1m)
                      ]})
                    ]
                  }, m.model),
                  jsx('div', { className: 'text-right text-(--ui-text-quaternary) text-[0.625rem]', children: '/1M tokens estimated' })
                ]
              })
            })
          }),
          jsx('div', { className: 'text-(--ui-text-quaternary) text-[0.625rem]', children: 'Ollama: allocation only when usage bars match. API: pay-per-token estimate.' })
        ]})
      }))
    }

    // ── Cache break-even: at what cache hit rate does the API get cheaper? ──
    if (settings.cache_break_even && (data.source === 'cookie' || data.has_usage_bars)) {
      const beRows = (data.weekly_models || []).filter(m => m.api_break_even_cache_pct != null)
      if (beRows.length > 0) {
        rows.push(jsx(Collapsible, {
          title: SECTION_LABELS.cache_break_even,
          defaultOpen: false,
          children: jsxs('div', { className: 'space-y-1', children: [
            jsx('div', {
              className: 'text-(--ui-text-quaternary) text-xs',
              children: 'Cache hit rate at which the pay-per-token API becomes cheaper than the subscription, per model'
            }),
            jsx('div', {
              className: 'rounded border border-(--ui-stroke-secondary) overflow-hidden',
              children: beRows.map(m => {
                const be = m.api_break_even_cache_pct
                const cur = m.cache_hit_pct
                const realRate = m.api_real_cache_pct
                let line
                if (be > 100) line = '>100% (plan always cheaper)'
                else if (be <= 0) line = '0% (API always cheaper)'
                else line = `API cheaper above ${be.toFixed(0)}% cache hit`
                if (cur != null && be > 0 && be <= 100) line += ` · you: ${cur.toFixed(0)}%`
                if (realRate != null) line += ` · real API: ${realRate.toFixed(0)}%`
                return jsxs('div', {
                  className: 'px-2 py-1.5 border-b last:border-b-0 border-(--ui-stroke-secondary) tabular-nums flex items-center justify-between gap-2',
                  children: [
                    jsx('span', { className: 'truncate text-(--ui-text-secondary)', children: m.model }),
                    jsx('span', { className: 'shrink-0 text-(--ui-text-secondary)', children: line })
                  ]
                }, m.model)
              })
            }),
            jsx('div', { className: 'text-(--ui-text-quaternary) text-[0.625rem]', children: 'Above the break-even, the API is cheaper for that model; below it, the subscription wins. Uses your observed cache hit rate.' })
          ]})
        }))
      }
    }

    // ── Lifetime break-even & price comparison (aggregated saved weeks) ──
    if (settings.lifetime_break_even && lifetimeBE && lifetimeBE.ok !== false && (lifetimeBE.models || []).length > 0) {
      const ltModels = (lifetimeBE.models || []).filter(m => m.api_break_even_cache_pct != null || m.api_effective_per_1m != null)
      rows.push(jsx(Collapsible, {
        title: SECTION_LABELS.lifetime_break_even,
        defaultOpen: false,
        children: jsxs('div', { className: 'space-y-1', children: [
          jsx('div', {
            className: 'text-(--ui-text-quaternary) text-xs',
            children: `Aggregated over ${lifetimeBE.weeks_count ?? 0} saved week(s) · ${fmtTokens(lifetimeBE.total_requests ?? 0)} requests · $${(lifetimeBE.subscription_total_equivalent ?? 0).toFixed(2)} plan equivalent`
          }),
          jsx('div', {
            className: 'rounded border border-(--ui-stroke-secondary) overflow-hidden',
            children: ltModels.map(m => {
              const be = m.api_break_even_cache_pct
              let beLine
              if (be == null) beLine = 'Break-even unavailable'
              else if (be > 100) beLine = '>100% (plan always cheaper)'
              else if (be <= 0) beLine = '0% (API always cheaper)'
              else beLine = `API cheaper above ${be.toFixed(0)}% cache hit`
              if (m.api_real_cache_pct != null) beLine += ` · real API: ${m.api_real_cache_pct.toFixed(0)}%`
              const apiLine = m.api_effective_per_1m != null ? `$${fmtPerMillion(m.api_effective_per_1m)}/1M` : 'n/a'
              return jsxs('div', {
                className: 'px-2 py-1.5 border-b last:border-b-0 border-(--ui-stroke-secondary) tabular-nums',
                children: [
                  jsxs('div', {
                    className: 'flex items-center justify-between gap-2',
                    children: [
                      jsx('span', { className: 'truncate text-(--ui-text-secondary)', children: m.model }),
                      jsxs('span', { className: 'shrink-0 text-(--ui-text-secondary)', children: [
                        fmtTokens(m.requests ?? 0), ' req · API ', apiLine
                      ]})
                    ]
                  }),
                  jsx('div', { className: 'text-right text-(--ui-text-quaternary) text-[0.625rem]', children: beLine })
                ]
              }, m.model)
            })
          }),
          jsx('div', { className: 'text-(--ui-text-quaternary) text-[0.625rem]', children: `Prices: ${lifetimeBE.price_source || 'builtin'} · Tokens: ${lifetimeBE.token_source || 'unknown'}. Break-even = cache hit rate at which the API would have been cheaper over the recorded period.` })
        ]})
      }))
    }

  }

  // ── weekly history (outside the ok check — works even if fetch fails) ──
  const weeks = hist?.weeks || []
  if (settings.history && weeks.length > 0) {
    const arrow = trendArrow(weeks)
    rows.push(jsx(Collapsible, {
      title: SECTION_LABELS.history,
      defaultOpen: false,
      children: [
        weeks.map((w, i) => {
          const pct = w.weekly_used_pct
          const isCur = i === 0
          return jsxs('div', {
            className: 'flex items-center justify-between gap-2 tabular-nums',
            children: [
              jsxs('span', { className: 'truncate', children: [
                w.week,
                isCur && arrow ? jsx('span', { className: 'ml-1', children: arrow }) : null
              ]}),
              jsxs('span', { className: 'shrink-0 text-(--ui-text-secondary)', children: [
                pct != null ? `${pct.toFixed(1)}%` : '?',
                ' · $', String((w.subscription_weekly_equivalent ?? w.est_cost_consumed) != null ? (w.subscription_weekly_equivalent ?? w.est_cost_consumed).toFixed(2) : '?'),
                ' plan eq.',
                w.top_model ? ` · ${w.top_model}` : ''
              ]})
            ]
          }, w.week + i)
        }),
        jsx('div', { className: 'text-(--ui-text-quaternary) mt-1', children: 'Weekly snapshots — kept locally, survives Ollama resets' })
      ]
    }))
  }

  // ── reports (monthly + lifetime links) ──
  if (settings.reports && reports && reports.ok !== false) {
    const months = reports.months || []
    rows.push(jsx(Collapsible, {
      title: 'Reports',
      defaultOpen: false,
      children: [
        months.length > 0 ? months.map(m =>
          jsxs('div', {
            className: 'flex items-center justify-between gap-2',
            children: [
              jsx('span', { className: 'truncate', children: m.month }),
              jsx('button', {
                className: 'text-xs text-(--ui-accent) hover:underline shrink-0',
                onClick: () => {
                  haptic('tap')
                  ctx.rest('/usage/report/open-month', { method: 'POST', body: { path: m.path } }).then(r => {
                    host.notify({ kind: r?.opened ? 'info' : 'warning', message: r?.opened ? `Opened ${m.month}` : m.path })
                  }).catch(() => host.notify({ kind: 'warning', message: 'Could not open' }))
                },
                children: 'Open'
              })
            ]
          }, m.month)
        ) : jsx('div', { className: 'text-(--ui-text-quaternary)', children: 'No monthly reports yet' }),
        reports.lifetime_path ? jsxs('div', {
          className: 'flex items-center justify-between gap-2 border-t border-(--ui-stroke-secondary) pt-1 mt-1',
          children: [
            jsx('span', { className: 'font-medium', children: 'Lifetime' }),
            jsx('button', {
              className: 'text-xs text-(--ui-accent) hover:underline shrink-0',
              onClick: () => {
                haptic('tap')
                ctx.rest('/usage/report/open-month', { method: 'POST', body: { path: reports.lifetime_path } }).then(r => {
                  host.notify({ kind: r?.opened ? 'info' : 'warning', message: r?.opened ? 'Opened lifetime' : reports.lifetime_path })
                }).catch(() => host.notify({ kind: 'warning', message: 'Could not open' }))
              },
              children: 'Open'
            })
          ]
        }) : null
      ]
    }))
  }

  rows.push(jsxs('div', {
    className: 'mt-3 flex items-center gap-2',
    children: [
      jsx('button', {
        className: cn(
          'rounded-md border px-2 py-1 text-xs',
          'border-(--ui-stroke-secondary) text-(--ui-text-secondary) hover:bg-(--chrome-action-hover) disabled:opacity-50'
        ),
        type: 'button',
        disabled: pending,
        'aria-busy': pending,
        onClick: refresh,
        children: pending ? 'Refreshing…' : 'Refresh'
      }),
      jsx('button', {
        className: cn(
          'rounded-md border px-2 py-1 text-xs',
          'border-(--ui-stroke-secondary) text-(--ui-text-secondary) hover:bg-(--chrome-action-hover)'
        ),
        type: 'button',
        onClick: () => {
          haptic('tap')
          ctx.os.openExternal('http://localhost:8642/')
        },
        children: 'Dashboard ↗'
      })
    ]
  }))

  return jsx('div', { className: 'flex h-full flex-col gap-2 overflow-y-auto p-3 text-sm', children: rows })
}

export default {
  id: ID,
  name: 'Ollama Usage',
  register(ctx) {
    compactStore(ctx)
    ctx.register({
      id: 'toggle-compact',
      area: PALETTE_AREA,
      data: {
        id: 'ollama-usage.toggle-compact',
        label: 'Toggle Ollama compact status bar',
        keywords: ['ollama', 'usage', 'percentages', 'compact', 'status bar'],
        run: () => compactStore(ctx).toggle()
      }
    })

    ctx.register({
      id: 'pane',
      area: 'panes',
      title: 'Ollama Usage',
      data: { placement: 'right', width: '240px' },
      render: () => jsx(UsagePane, { ctx })
    })
    ctx.register({
      id: 'chip',
      area: 'statusBar.right',
      order: 130,
      render: () => jsx(UsageChip, { ctx })
    })
    ctx.register({
      id: 'refresh',
      area: PALETTE_AREA,
      data: {
        id: 'ollama-usage.refresh',
        label: 'Refresh Ollama Cloud usage',
        keywords: ['ollama', 'usage', 'quota'],
        run: () => forceRefresh(ctx)
      }
    })
  }
}