import unittest
import contextlib
import os
import sqlite3
import tempfile
from pathlib import Path
from unittest import mock
from animemachine.api.tasks import snapshot
from animemachine import background
from animemachine.api import tasks
from animemachine.integrations import ani_rss, catchup
from animemachine.network.diagnostics import health_summary


class BackgroundTaskTests(unittest.TestCase):
    def test_retry_status_counts_failures_and_only_recovers_after_a_real_refresh(self):
        status = tasks.refresh_status({}, failed=True, refreshed=False, next_check=100)
        status = tasks.refresh_status(status, failed=True, refreshed=True, next_check=200)
        status = tasks.refresh_status(status, failed=False, refreshed=False, next_check=300)
        result = snapshot({'aniRssRefresh': status}, {}, {}, {}, {})['items']
        self.assertEqual(1, len(result))
        self.assertEqual('retrying', result[0]['state'])
        self.assertEqual(2, result[0]['failed'])
        self.assertEqual(300, result[0]['nextCheckAt'])
        self.assertFalse(result[0]['retryable'])
        with mock.patch.object(tasks.time, 'time', return_value=350):
            status = tasks.refresh_status(status, failed=False, refreshed=True, next_check=400)
            result = snapshot({'aniRssRefresh': status}, {}, {}, {}, {})['items'][0]
            self.assertEqual('recovered', result['state'])
            self.assertEqual(350, result['recoveredAt'])
        with mock.patch.object(tasks.time, 'time', return_value=4000):
            self.assertEqual([], snapshot({'aniRssRefresh': status}, {}, {}, {}, {})['items'])
        self.assertEqual(1, tasks.refresh_status(status, failed=True, refreshed=False, next_check=4100)['failed'])

    def test_partial_completion_is_not_reported_as_success(self):
        result = snapshot({}, {}, {}, {'state':'complete','done':5,'total':5,'failed':1}, {})
        self.assertEqual('partial', result['items'][0]['state'])
        self.assertTrue(result['items'][0]['retryable'])
        self.assertEqual(1, result['items'][0]['failed'])

    def test_excluded_work_is_never_due_even_with_old_plan_or_manual_claim(self):
        with tempfile.TemporaryDirectory() as raw, mock.patch.dict(os.environ, {'ANM_STATE_DIR':raw}):
            database = Path(raw)/'catalog.sqlite3'
            with contextlib.closing(sqlite3.connect(database)) as db, db:
                db.executescript('''CREATE TABLE anime_work(id INTEGER,bgm_id INTEGER,media_code TEXT,
                    title_ja TEXT,title_zh_hans TEXT,title_en TEXT,start_month TEXT,is_nsfw INTEGER);
                    INSERT INTO anime_work VALUES(1,101,'tv','Allowed','Allowed','Allowed','2026-10',0);
                    INSERT INTO anime_work VALUES(2,102,'tv','Excluded','Excluded','Excluded','2026-10',1);
                    INSERT INTO anime_work VALUES(3,103,'tv','Tagged','Tagged','Tagged','2026-10',0);
                    CREATE TABLE anime_tag(anime_id INTEGER,tag TEXT);
                    INSERT INTO anime_tag VALUES(3,'NSFW');''')
            store = background.for_catalog(database)
            for number in (101,102,103):
                work = background.Work(number)
                token = store.claim(f'ani-rss:{number}',work,manual=True)
                store.finish(f'ani-rss:{number}',token)
            self.assertEqual([1], ani_rss.automatic_search_ids(database))
            for identity in (2,3):
                work = background.catalog_work(database,identity)
                self.assertTrue(work.excluded)
                self.assertIsNone(store.decision(f'ani-rss:{work.bgm_id}',work).due_at)
                self.assertIsNone(store.claim(f'ani-rss:{work.bgm_id}',work,manual=True))
                self.assertFalse(ani_rss.background_search_due(database,identity,{}))
            self.assertEqual([101], [row['bgmId'] for row in tasks.planned(database)])
            background.refresh_catalog_policy(database)
            for row in store.snapshot():
                if row['task_key'] in {'ani-rss:102','ani-rss:103'}:
                    self.assertEqual('content_excluded',row['reason'])
                    self.assertIsNone(row['next_due'])
            # Exclusion does not erase the user's catalog or past task records.
            self.assertEqual(3, len(store.snapshot()))
            excluded = background.Work(999,excluded=True)
            store.observe('torrent:999',excluded,1,background.time.time())
            store.seed_attempt('torrent:999',excluded,background.time.time())
            self.assertEqual(3,len(store.snapshot()))
            with contextlib.closing(sqlite3.connect(database)) as db, db:
                db.execute('UPDATE anime_work SET is_nsfw=0 WHERE id=2')
            restored = background.catalog_work(database,2)
            self.assertFalse(restored.excluded)
            self.assertIsNotNone(store.claim('ani-rss:102',restored,manual=True))

    def test_long_running_opt_in_is_carried_into_queue_selection(self):
        request = {'from':'2026-09','to':'2026-11'}
        self.assertNotIn('include_continuing', catchup.season_params(request))
        self.assertEqual(['1'], catchup.season_params({**request,'includeContinuing':True})['include_continuing'])
        self.assertEqual(['1'], catchup.season_params({**request,'continuingOnly':True})['continuing'])

    def test_network_health_uses_fallbacks_and_recent_evidence(self):
        now = 20000
        def endpoint(service='bangumi_api', **extra):
            return {'service':service,'samples':4,'recentSuccessRate':0,'lastUpdated':now,**extra}
        for rows, expected in [([], 'info'), ([endpoint(samples=1)], 'info'),
            ([endpoint()], 'warning'), ([endpoint(),endpoint('bangumi_subject_cache',recentSuccessRate=1)], 'normal'),
            ([endpoint(lastUpdated=1)], 'info'),
            ([endpoint(routeHealth={'environment_proxy':endpoint(recentSuccessRate=1)})], 'normal')]:
            with self.subTest(rows=rows):
                self.assertEqual(expected, health_summary({'items':rows}, now=now)['status'])
        self.assertEqual('warning',health_summary({},now=now,offline=True)['status'])

    def test_aggregate_keeps_failures_actionable_and_does_not_echo_provider_urls(self):
        value=snapshot({'library':{'state':'failed','error':'ConnectError: https://key@example.test'},
                        'images':{'state':'idle'},'torrentSearch':{'42':{'state':'running','done':2,'total':3}}},
                       {'state':'checking'},{'state':'warm','overallDone':12,'overallTotal':12},{},{})
        self.assertEqual(2,value['running'])
        self.assertEqual('library',value['items'][0]['id'])
        self.assertTrue(value['items'][0]['retryable'])
        self.assertEqual('ConnectError',value['items'][0]['error'])
        self.assertNotIn('example.test',str(value))
        self.assertEqual('complete',next(row for row in value['items'] if row['id']=='preload')['state'])


if __name__=='__main__':
    unittest.main()
