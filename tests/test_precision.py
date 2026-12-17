"""Synthetic, offline metering regressions. Never read a real account."""
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import runpy
import sqlite3
import unittest
from unittest.mock import patch

base = runpy.run_path(str(Path(__file__).with_name('test_backend.py')))
m = base['mod']
UTC = timezone.utc
NOW = datetime(2026, 12, 17, 12, 30, tzinfo=UTC)

def sample():
    def series(hourly):
        step = timedelta(hours=1) if hourly else timedelta(days=1)
        start = NOW.replace(minute=0, hour=12 if hourly else 0) - (24 if hourly else 7)*step
        buckets: list[dict] = []
        t = start
        while t < NOW:
            n = 3 if t + step >= NOW else 1
            buckets.append({'from': t.isoformat(), 'until': min(t+step, NOW).isoformat(),
                            'request_count': n, 'groups': [{'model': 'demo:1214', 'request_count': n}]})
            t += step
        return {'group_by':'model', 'scope':'self', 'granularity':'hour' if hourly else 'day',
                'range':'24h' if hourly else '7d', 'from': start.isoformat(), 'until':NOW.isoformat(),
                'totals': {'request_count':sum(x['request_count'] for x in buckets)}, 'buckets': buckets}
    return {'included': {'session': {'remaining_percent':94.67,'resets_at':'2026-12-17T14:00:00Z'},
                         'weekly': {'remaining_percent':56.39,'resets_at':'2026-12-21T00:00:00Z'}},
            'hourly':series(True), 'daily':series(False)}

class Meter(unittest.TestCase):
    setUp = base['BackendTests'].setUp
    api_only = base['BackendTests'].api_only

    def test_api_contract(self):
        x = sample()
        replies = [dict(included=x['included']), x['hourly'], x['daily']]
        with patch.object(m.urllib.request, 'urlopen', side_effect=[io.BytesIO(json.dumps(r).encode()) for r in replies]) as get:
            result = m._fetch_usage_api('test')
        self.assertEqual(result,x)
        self.assertEqual([c.args[0].full_url for c in get.call_args_list], [
            'https://ollama.com/api/'+s for s in ('balance','usage?range=24h&group_by=model','usage?range=7d&group_by=model')])
        for c in get.call_args_list:
            self.assertEqual(c.args[0].get_header('Authorization'),'Bearer test')
            self.assertNotIn('Authorization',c.args[0].headers)  # never forwarded to redirects

    def test_reset_aligned_not_rolling(self):
        self.api_only(sample())
        d = m._fetch_usage()
        self.assertTrue(d['ok'])
        self.assertEqual((d['session_used_pct'],d['weekly_used_pct']),(5.33,43.61))
        self.assertEqual((d['session_models'][0]['requests'],d['weekly_models'][0]['requests']),(6,6))
        self.assertEqual(d['session_reset_iso'],'2026-12-17T14:00:00Z')
        self.assertEqual(d['share_basis'],'requests')
        self.assertEqual(d['weekly_start_iso'],'2026-12-14T00:00:00+00:00')
        self.assertEqual(d['session_start_iso'],'2026-12-17T09:00:00+00:00')
        self.assertIsNone(d['weekly_models'][0]['plan_effective_per_1m'])
        json.dumps(d,allow_nan=False)

    def test_conservation_and_top_ten(self):
        x=sample(); row=x['daily']['buckets'][-1]
        row.update(groups=[{'model':'web_fetch','request_count':1},{'model':'web_search','request_count':1}], remainder={'request_count':1})
        d=m._api_to_usage(x)
        self.assertEqual(d['total_weekly_requests'],6)
        self.assertEqual({r['kind'] for r in d['weekly_models']},{'model','web','remainder'})
        self.assertIsNone(d['api_window_total'])
        self.assertTrue(all(r.get('total_prompt_tokens') is None for r in d['weekly_models'] if r['kind']!='model'))

    def test_bad_or_unaligned_data_fails_closed(self):
        for mutate in [lambda x:x['hourly']['buckets'].pop(-2),
                       lambda x:x['daily']['buckets'][-1].update(request_count=1),
                       lambda x:x['daily']['buckets'][-1]['groups'][0].update(request_count=True),
                       lambda x:x['included']['weekly'].update(remaining_percent=float('nan')),
                       lambda x:x['included']['session'].update(resets_at='2026-12-17T14:01:00Z'),
                       lambda x:x['daily'].update(scope='team'),
                       lambda x:x['hourly'].update(until='2026-12-17T14:00:00Z')]:
            x=sample(); mutate(x)
            with self.assertRaises(ValueError): m._api_to_usage(x)

    def test_group_tokens_are_cache_inclusive(self):
        x=sample()
        for r in x['daily']['buckets']:
            r['groups'][0].update(input_tokens=100,cached_input_tokens=80,output_tokens=10,usage_usd=0.01)
        d=m._api_to_usage(x); a=d['weekly_models'][0]
        self.assertEqual(a['reported_tokens'],[80,320,40])
        self.assertEqual(a['ollama_usage_usd'],.04)
        x['daily']['buckets'][-1]['groups'][0]['cached_input_tokens']=101
        with self.assertRaises(ValueError):m._api_to_usage(x)

    def test_api_beats_cookie_and_does_not_mix_account_counts(self):
        self.api_only(sample())
        with patch.object(m,'_load_cookie',return_value='dummy'), patch.object(m,'_fetch_settings_page',return_value=self.html):
            d=m._fetch_usage()
        self.assertEqual(d['source'],'api')
        self.assertEqual(d['share_basis'],'requests')
        self.assertEqual(d['weekly_models'][0]['model'],'demo:1214')

    def test_429_cooldown_even_on_manual_refresh(self):
        self.api_only(sample())
        first=m._fetch_usage()
        exc=m.urllib.error.HTTPError('no',429,'secret',{'Retry-After':'30'},None)
        with patch.object(m,'_fetch_usage_api',side_effect=exc) as get:
            for i in range(2):
                d=m._fetch_usage(force=True)
                self.assertTrue(d['stale'])
                self.assertEqual(d['fetched_at'],first['fetched_at'])
        self.assertEqual(get.call_count,1)

if __name__ == '__main__': unittest.main()
