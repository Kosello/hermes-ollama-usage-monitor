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

    def set_rates(self):
        m._resolve_api_prices.return_value=({'demo:1214':(2,8,0.5)},'test rates')

    def backfill(self, n=4):
        with sqlite3.connect(self.home/'state.db') as db:
            db.execute('CREATE TABLE session_model_usage(model,billing_provider,api_call_count,input_tokens,cache_read_tokens,cache_write_tokens,output_tokens,first_seen,last_seen)')
            end=NOW.timestamp(); start=end-3600
            db.executemany('INSERT INTO session_model_usage VALUES(?,?,?,?,?,?,?,?,?)',[
                ('demo:1214','ollama-cloud',n,100000,500000,0,50000,start,end-1),
                ('demo:1214','ollama-cloud',100,990000,20,0,10,end-8*86400,end-1),
                ('demo:1214','openrouter',12,999,20,0,10,start,end-1),
                ('demo:1017','ollama-cloud',12,999,20,0,10,start,end-1),
                ('demo:1214','ollama-cloud',1,999,20,0,10,start,end)])

    def test_scoped_tokens_and_cost_not_extrapolated(self):
        self.set_rates();self.backfill()
        d=m._api_to_usage(sample()); a=d['weekly_models'][0]
        self.assertEqual(a['observed_requests'],4)
        self.assertEqual(a['total_prompt_tokens'],600000)
        self.assertEqual(a['total_out_tokens'],50000)
        self.assertAlmostEqual(d['api_known_window_total'],.85)
        self.assertIsNone(d['api_window_total'])
        self.assertIsNone(d.get('api_vs_plan_ratio'))
        self.assertEqual(d['weekly_meter']['missing_requests'],2)
        self.assertEqual(a['token_basis'],'Hermes aggregates')
        self.assertAlmostEqual(a['api_effective_per_1m'],.85e6/650000,places=6)

    def test_unmatched_and_unobserved_are_not_zero_or_invented(self):
        self.set_rates()
        for conflict in (False,True):
            if conflict:self.backfill(8)
            d=m._api_to_usage(sample()); a=d['weekly_models'][0]
            self.assertIsNone(d['api_known_window_total'])
            self.assertIsNone(a.get('total_prompt_tokens'))
            self.assertEqual(d['weekly_meter']['conflicts'],int(conflict))

    def test_hook_idempotent_private_and_provider_scoped(self):
        import types
        hooks={}
        runpy.run_path(str(base['ROOT']/'__init__.py'))['register'](types.SimpleNamespace(register_hook=hooks.__setitem__))
        hook=hooks['post_api_request']
        raw=dict(api_request_id='sensitive-id',session_id='private-session',model='demo:1214',
                 ended_at=NOW.timestamp()-3,assistant_message='SECRET',usage=dict(input_tokens=2,
                 cache_read_tokens=5,output_tokens=8,reasoning_tokens=4),provider='ollama-cloud')
        for args in [{},{},{'api_request_id':'local','provider':'ollama'},
                     {'api_request_id':'bad','usage':{'input_tokens':False}},
                     {'api_request_id':'end','ended_at':NOW.timestamp()}]:hook(**{**raw,**args})
        self.set_rates();d=m._api_to_usage(sample());a=d['session_models'][0]
        self.assertEqual((a['observed_requests'],a['total_prompt_tokens'],a['total_out_tokens']),(1,7,8))
        self.assertAlmostEqual(d['api_session_known_total'],.0000705,places=9)
        for path in self.home.iterdir():
            for private in (b'sensitive-id',b'private-session',b'SECRET'):
                self.assertNotIn(private,path.read_bytes())
        self.backfill();d=m._api_to_usage(sample())
        self.assertEqual(d['session_models'][0]['observed_requests'],4)  # never add both sources

    def test_complete_match_and_lifetime_are_snapshots(self):
        self.set_rates();self.backfill(6);self.api_only(sample())
        d=m._fetch_usage();self.assertEqual(d['api_window_total'],.85)
        self.assertAlmostEqual(d['api_vs_plan_ratio'],.85/(20/m.WEEKS_PER_MONTH),places=6)
        self.assertIsNone(d['weekly_models'][0]['plan_effective_per_1m'])
        m._resolve_api_prices.return_value=({'demo:1214':(9000,9000,9000)},'new')
        lifetime=m._lifetime_break_even();self.assertEqual(lifetime['api_lifetime_total'],.85)
        self.assertIsNone(lifetime['models'][0]['api_break_even_cache_pct'])

    def test_complete_source_beats_local_and_never_uses_web_tokens(self):
        self.set_rates();self.backfill(6);x=sample()
        for r in x['daily']['buckets']:
            r['groups'][0].update(input_tokens=100,cached_input_tokens=80,output_tokens=10)
        d=m._api_to_usage(x);a=d['weekly_models'][0]
        self.assertEqual((a['total_prompt_tokens'],a['total_cache_read_tokens']),(400,320))
        self.assertAlmostEqual(d['api_window_total'],.00064,places=10)
        self.assertEqual(a['token_basis'],'Ollama API')

    def test_invalid_tariffs_and_missing_cache_rate(self):
        self.backfill(6)
        for bad in (float('nan'),-1,float('inf')):
            m._resolve_api_prices.return_value=({'demo:1214':(2,8,bad)},'bad rates')
            d=m._api_to_usage(sample());self.assertIsNone(d['api_known_window_total'])
            json.dumps(d,allow_nan=False)
        m._resolve_api_prices.return_value=({'demo:1214':(2,8,None)},'no discount')
        self.assertAlmostEqual(m._api_to_usage(sample())['api_window_total'],1.6)

    def test_isolated_quota_samples_only(self):
        import copy
        d=m._api_to_usage(sample()); d['ok']=True
        m._record_history(d)
        nxt=copy.deepcopy(d)
        for period in ('session','weekly'):
            nxt[period+'_models'][0]['requests']+=2
            nxt[period+'_until_iso']=(NOW+timedelta(seconds=60)).isoformat()
            nxt[period+'_used_pct']+=0.1
        m._record_history(nxt);m._record_history(nxt)
        self.assertEqual(nxt['quota_samples']['demo:1214']['requests'],2)
        self.assertAlmostEqual(nxt['quota_samples']['demo:1214']['weekly_pp'],.1)
        for case in ('mixed','reset','rollback','remainder','gap','lag'):
            x=copy.deepcopy(nxt)
            for period in ('session','weekly'):
                x[period+'_until_iso']=(NOW+timedelta(seconds=3600 if case=='gap' else 120)).isoformat()
                x[period+'_models'][0]['requests']+=1
                x[period+'_used_pct']+=.1
            if case=='mixed':x['weekly_models'].append(dict(model='web_fetch',requests=1,kind='web'))
            if case=='remainder':x['weekly_models'].append(dict(model='Other',requests=1,kind='remainder'))
            if case=='rollback':x['weekly_used_pct']=0
            if case=='reset':x['session_reset_iso']='2026-12-17T19:00:00Z'
            if case=='lag':x['session_models'][0]['requests']-=1
            with self.subTest(case=case):self.assertIsNone(m._single_model_delta(m._counters(nxt),m._counters(x)))

    def test_same_week_never_replaced_by_a_weaker_snapshot(self):
        self.set_rates();self.backfill(6);self.api_only(sample());m._fetch_usage()
        path=self.home/m.HISTORY_FILE
        with patch.object(m,'_week_key',return_value='2026-12-14'):
            m._record_history({'ok':True,'weekly_used_pct':77,'source':'cookie','weekly_models':[]})
        self.assertEqual(json.loads(path.read_text())['weekly_meter']['priced_requests'],6)

    def test_agreed_cookie_bars_only_with_full_tokens(self):
        self.set_rates();self.backfill(6);d=m._api_to_usage(sample())
        page=dict(weekly_reset_iso=d['weekly_reset_iso'],weekly_used_pct=43.6,
                  weekly_models=[dict(model='demo:1214',requests=6,share_pct=100)])
        m._attach_bars(d,page)
        self.assertAlmostEqual(d['weekly_models'][0]['plan_pct_of_api'],100*(20/m.WEEKS_PER_MONTH)*.4361/.85)
        page['weekly_models'][0]['requests']=5
        d=m._api_to_usage(sample());m._attach_bars(d,page)
        self.assertIsNone(d['weekly_models'][0]['plan_pct_of_api'])

    def test_standalone_render_and_cli_across_partial_and_empty_coverage(self):
        import contextlib
        import os
        import importlib.util
        spec=importlib.util.spec_from_file_location('watch',base['ROOT']/'standalone'/'ollama-cloud-watch.py')
        assert spec and spec.loader
        w=importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, {'HOME':str(self.home)}):spec.loader.exec_module(w)
        w.STATE_DB = self.home/'state.db'
        w._resolve_api_prices=lambda:({'demo:1214':(2,8,0.5)},'test rates')
        for present in (False,True):
            if present:self.backfill()
            d=w._api_to_usage(sample());d['ok']=True
            w._record_history(d,w.HISTORY_FILE)
            history=w._load_history(w.HISTORY_FILE)
            with contextlib.redirect_stdout(io.StringIO()) as out, patch.object(w,'_check_for_update',return_value={}):
                w.print_usage(d); html=w._generate_html(d,history,[])
            for s in (out.getvalue(),html):
                self.assertIn('4/6' if present else '0/6',s)
                self.assertIn('43.61%',s)
                self.assertNotIn('requests × historical',s)
                if present:self.assertIn('Weekly subtotal',s)

    def test_peak_scenario_bounds_are_not_spot_invoices(self):
        x=sample()
        for r in x['daily']['buckets']:
            r['groups'][0].update(model='deepseek-v4.1-flash:1214', input_tokens=1000000,cached_input_tokens=500000,output_tokens=100000)
        with patch.object(m,'_is_deepseek_peak_now',return_value=True):
            d=m._api_to_usage(x)
        self.assertAlmostEqual(d['weekly_meter']['low_usd'],.546)
        self.assertAlmostEqual(d['weekly_meter']['high_usd'],1.092)
        self.assertAlmostEqual(d['api_known_window_total'],1.092)
        with patch.object(m,'_load_manual_price_overrides',return_value={'prices':{'deepseek-v4.1-flash':(1,1,1)},'tokens':{}}):
            d=m._api_to_usage(x)
        self.assertEqual(d['weekly_meter']['low_usd'],d['weekly_meter']['high_usd'])
        self.assertEqual(d['api_known_window_total'],4.4)

if __name__ == '__main__': unittest.main()
