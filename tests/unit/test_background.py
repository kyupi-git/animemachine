from __future__ import annotations

import dataclasses
import contextlib
import datetime as dt
import os
import sqlite3
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from animemachine import background as bg

P = dt.datetime(2026, 10, 1, 12, tzinfo=bg.UTC).timestamp()


class BackgroundPolicyTests(unittest.TestCase):
    def test_completed_old_subscription_exits_queries_without_removing_subscription(self):
        with tempfile.TemporaryDirectory() as raw, mock.patch.dict(os.environ, {'ANM_STATE_DIR':raw}):
            database=Path(raw)/'catalog.sqlite3'
            with contextlib.closing(sqlite3.connect(database)) as db,db:
                db.executescript('''CREATE TABLE anime_work(id INTEGER,bgm_id INTEGER,episode_count INTEGER,raw_date TEXT,media_code TEXT);
                    INSERT INTO anime_work VALUES(1,899,12,'2020-01-01','tv');
                    CREATE TABLE runtime_watch(anime_id INTEGER,state TEXT);
                    INSERT INTO runtime_watch VALUES(1,'active');
                    CREATE TABLE runtime_completeness(anime_id INTEGER,state TEXT);
                    INSERT INTO runtime_completeness VALUES(1,'complete');''')
            now=P+400*bg.HOUR
            bg.for_catalog(database).observe('ani-rss:899',bg.Work(899,total=12),12,P,now=P)
            with mock.patch.object(bg.time,'time',return_value=now):
                work=bg.catalog_work(database,1)
                self.assertTrue(work.subscribed)
                self.assertTrue(work.ended and work.complete)
                self.assertFalse(work.interested)
                evidence=bg.for_catalog(database).publication(899)
                self.assertEqual('confirmed_complete',bg.decide(work,evidence,now=now).reason)
                self.assertIsNone(bg.decide(work,evidence,now=now).due_at)
                explicit=bg.catalog_work(database,1,interested=True)
                self.assertIsNotNone(bg.decide(explicit,evidence,now=now).due_at)
            with contextlib.closing(sqlite3.connect(database)) as db:
                self.assertEqual('active',db.execute('SELECT state FROM runtime_watch').fetchone()[0])

    def test_provider_slots_serialize_processes_and_keep_spacing_across_restart(self):
        with tempfile.TemporaryDirectory() as raw:
            first = bg.Store(Path(raw) / 'schedule.db')
            second = bg.Store(first.path)
            token, delay = first.claim_provider('source', now=P)
            self.assertIsNotNone(token)
            self.assertEqual(0, delay)
            self.assertIsNone(second.claim_provider('source', now=P + 1)[0])
            self.assertIsNotNone(second.claim_provider('other-source', now=P + 1)[0])
            first.release_provider('source', token, now=P + 5)
            self.assertEqual((None, 2), second.claim_provider('source', now=P + 6))
            replacement, _ = second.claim_provider('source', now=P + 8)
            self.assertIsNotNone(replacement)
            first.release_provider('source', token, now=P + 9)
            self.assertIsNone(first.claim_provider('source', now=P + 10)[0])
            # A crash expires, and a large backwards clock adjustment cannot
            # create a multi-hour cooldown or revive the old worker's lease.
            self.assertIsNotNone(first.claim_provider('source', now=P + 189)[0])
            self.assertIsNotNone(first.claim_provider('source', now=P - bg.DAY)[0])

    def test_catalog_context_requires_end_guard_and_verified_collection_before_stopping(self):
        with tempfile.TemporaryDirectory() as folder,mock.patch.dict(os.environ,{'ANM_STATE_DIR':folder}),mock.patch.object(bg.time,'time',return_value=P):
            catalog=Path(folder)/'catalog.sqlite3'
            with contextlib.closing(sqlite3.connect(catalog)) as db,db:
                db.executescript('''CREATE TABLE anime_work(id INTEGER PRIMARY KEY,bgm_id INTEGER,episode_count INTEGER,raw_date TEXT,media_code TEXT);
                    INSERT INTO anime_work VALUES(1,123,12,'2024-01-01','tv');
                    CREATE TABLE runtime_completeness(anime_id INTEGER,state TEXT);
                    INSERT INTO runtime_completeness VALUES(1,'complete');''')
            store=bg.for_catalog(catalog)
            store.observe('ani-rss:123',bg.Work(123,total=12),12,P-30*bg.DAY,now=P-30*bg.DAY)
            context=bg.catalog_work(catalog,1)
            self.assertTrue(context.ended)
            self.assertTrue(context.complete)
            self.assertEqual('confirmed_complete',store.decision('ani-rss:123',context,now=P).reason)
            with contextlib.closing(sqlite3.connect(catalog)) as db,db:
                db.execute('UPDATE anime_work SET episode_count=13')
            context=bg.catalog_work(catalog,1)
            self.assertFalse(context.ended)
            self.assertIsNotNone(store.decision('ani-rss:123',context,now=P).due_at)

    def test_old_long_tv_requires_actual_weekly_evidence_and_keeps_running_at_archive_total(self):
        with tempfile.TemporaryDirectory() as folder,mock.patch.dict(os.environ,{'ANM_STATE_DIR':folder}),mock.patch.object(bg.time,'time',return_value=P):
            catalog=Path(folder)/'catalog.sqlite3'
            with contextlib.closing(sqlite3.connect(catalog)) as db,db:
                db.executescript('''CREATE TABLE anime_work(id INTEGER PRIMARY KEY,bgm_id INTEGER,episode_count INTEGER,raw_date TEXT,media_code TEXT);
                    INSERT INTO anime_work VALUES(1,899,1001,'1996-01-08','tv');
                    CREATE TABLE ani_rss_subscription(anime_id INTEGER,current_episode INTEGER,enabled INTEGER,deleted_at TEXT);
                    INSERT INTO ani_rss_subscription VALUES(1,1001,1,NULL);''')
            store=bg.for_catalog(catalog)
            base=bg.Work(899,total=1001)
            store.observe('ani-rss:899',base,1000,P-bg.WEEK,now=P-bg.WEEK)
            self.assertFalse(bg.catalog_work(catalog,1).continuous)
            store.observe('ani-rss:899',base,1001,P,now=P)
            context=bg.catalog_work(catalog,1)
            self.assertTrue(context.continuous)
            self.assertEqual('weekly',store.decision('ani-rss:899',context,now=P+bg.WEEK).reason)

            # A real hiatus and process restart must not turn a temporarily full
            # Archive count into proof that a continuous show has ended.
            with contextlib.closing(sqlite3.connect(catalog)) as db, db:
                db.executescript("CREATE TABLE runtime_completeness(anime_id INTEGER,state TEXT); INSERT INTO runtime_completeness VALUES(1,'complete');")
            later=P+36*bg.DAY
            with mock.patch.object(bg.time,'time',return_value=later):
                context=bg.catalog_work(catalog,1)
            self.assertTrue(context.continuous)
            self.assertFalse(context.ended)
            restarted=bg.Store(store.path)
            plan=restarted.decision('ani-rss:899',context,now=later)
            self.assertEqual('continuous_break',plan.reason)
            self.assertIsNotNone(plan.due_at)
            self.assertEqual(later+bg.WEEK,bg.decide(context,restarted.publication(899),now=later,last=later).due_at)

    def test_historical_long_series_import_does_not_prove_current_serialization(self):
        work=bg.Work(899,total=1001)
        evidence=bg.observe({},1000,P-5*bg.WEEK,work,now=P)
        evidence=bg.observe(evidence,1001,P-4*bg.WEEK,work,now=P+bg.WEEK)
        self.assertTrue(evidence.get('continuous_verified'))
        old=bg.observe({},1000,P-100*bg.WEEK,work,now=P)
        old=bg.observe(old,1001,P-99*bg.WEEK,work,now=P)
        self.assertNotIn('continuous_verified',old)

    def test_catalog_release_selection_preserves_future_and_current_volumes(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ,{'ANM_STATE_DIR':folder}):
            catalog=Path(folder)/'catalog.sqlite3'
            with contextlib.closing(sqlite3.connect(catalog)) as db,db:
                db.executescript('''CREATE TABLE anime_work(id INTEGER PRIMARY KEY,bgm_id INTEGER,episode_count INTEGER,raw_date TEXT,media_code TEXT);
                    INSERT INTO anime_work VALUES(1,123,12,'2020-01-01','tv');
                    CREATE TABLE runtime_completeness(anime_id INTEGER,state TEXT);
                    INSERT INTO runtime_completeness VALUES(1,'complete');
                    CREATE TABLE anime_release_event(anime_id INTEGER,event_type TEXT,release_date TEXT);
                    INSERT INTO anime_release_event VALUES(1,'bd','2020-06-01');
                    INSERT INTO anime_release_event VALUES(1,'bd','2026-10-03');
                    INSERT INTO anime_release_event VALUES(1,'bd','2026-11-01');''')
            store=bg.for_catalog(catalog)
            store.observe('work',bg.Work(123,total=12),12,P-30*bg.DAY,now=P-30*bg.DAY)
            release=dt.datetime(2026,10,3,tzinfo=dt.timezone(dt.timedelta(hours=9))).timestamp()
            for now, expected, pending in [(P,release,True),(release+bg.DAY,release,True),
                                           (release+7*bg.DAY,release+29*bg.DAY,True),
                                           (release+37*bg.DAY,release+29*bg.DAY,False)]:
                with self.subTest(now=now), mock.patch.object(bg.time,'time',return_value=now):
                    context=bg.catalog_work(catalog,1)
                    self.assertEqual(expected,context.release_at)
                    self.assertEqual(pending,context.pending_extras)
                    self.assertEqual(not pending,store.decision('work',context,now=now).due_at is None)

    def test_explicit_new_movie_edition_is_not_satisfied_by_existing_old_edition(self):
        work=bg.Work(1,media='movie',premiere='2020-01-01',complete=True)
        self.assertIsNone(bg.decide(work,{},now=P).due_at)
        self.assertIsNotNone(bg.decide(dataclasses.replace(work,interested=True),{},now=P).due_at)

    def test_weekly_stages_and_no_queries_before_165_hours(self):
        work = bg.Work(1, premiere='2026-10-01', total=12)
        evidence = bg.observe({}, 1, P, work, now=P)
        for hours, reason, due in [(164, 'weekly_wait', False), (165, 'weekly', True),
                                   (171, 'weekly', True), (189, 'weekly', True), (333, 'weekly', True)]:
            with self.subTest(hours=hours):
                plan = bg.decide(work, evidence, now=P + hours * bg.HOUR)
                self.assertEqual(reason, plan.reason)
                self.assertEqual(due, plan.due(P + hours * bg.HOUR))
        now = P + 165 * bg.HOUR
        self.assertEqual(now + 1800, bg.decide(work, evidence, now=now, last=now).due_at)
        now = P + 171 * bg.HOUR
        self.assertEqual(now + 4 * bg.HOUR, bg.decide(work, evidence, now=now, last=now).due_at)

    def test_shift_confirmation_includes_first_shifted_episode(self):
        work = bg.Work(1, total=12)
        first = bg.observe({}, 1, P, work, now=P)
        shifted = P + 9 * bg.DAY
        second = bg.observe(first, 2, shifted, work, now=shifted)
        self.assertEqual(P, second['anchor'])
        self.assertEqual(shifted, second['candidate'])
        third = bg.observe(second, 3, shifted + bg.WEEK, work, now=shifted + bg.WEEK)
        self.assertEqual(shifted + bg.WEEK, third['anchor'])
        self.assertIsNone(third['candidate'])
        self.assertEqual(third, bg.observe(third, 3, shifted + bg.WEEK + 300, work, now=shifted + bg.WEEK + 300))

    def test_ending_windows_have_hard_48_hour_boundaries(self):
        work = bg.Work(1, total=12)
        evidence = bg.observe({}, 12, P, work, now=P)
        for hours, reason, due in [(164, 'weekly_wait', False), (165, 'end_guard_first', True),
                                  (213, 'end_guard_gap', False), (332, 'end_guard_gap', False),
                                  (333, 'end_guard_second', True), (381, 'season_over', False)]:
            now = P + hours * bg.HOUR
            plan = bg.decide(work, evidence, now=now)
            self.assertEqual(reason, plan.reason, hours)
            self.assertEqual(due, plan.due(now), hours)
        now = P + 333 * bg.HOUR
        plan = bg.decide(work, evidence, now=now, last=now)
        self.assertEqual(now + 8 * bg.HOUR, plan.due_at)
        self.assertEqual(P + 381 * bg.HOUR, plan.deadline)

    def test_metadata_correction_does_not_restart_guard_or_truncate_observation(self):
        work = bg.Work(1, total=12)
        evidence = bg.observe({}, 12, P, work, now=P)
        changed = dataclasses.replace(work, total=13)
        self.assertEqual('end_guard_gap', bg.decide(changed, evidence, now=P + 220 * bg.HOUR).reason)
        new = bg.observe(evidence, 13, P + bg.WEEK, changed, now=P + bg.WEEK)
        self.assertEqual(P + bg.WEEK, new['end_anchor'])
        self.assertEqual(new, bg.observe(new, 12, P + bg.WEEK + 1, work, now=P + bg.WEEK + 1))

    def test_continuous_old_tv_is_not_season_over_when_count_is_temporarily_full(self):
        work = bg.Work(899, premiere='1996-01-08', total=1220, continuous=True, subscribed=True)
        evidence = bg.observe({}, 1220, P, work, now=P)
        self.assertNotIn('end_anchor', evidence)
        self.assertEqual('serial', bg.decide(work, evidence, now=P + bg.WEEK).mode)

    def test_selected_group_pending_has_two_hour_then_twelve_hour_cadence(self):
        work = bg.Work(1, total=12, selected_episode=2)
        evidence = bg.observe({}, 3, P, work, now=P)
        for hours, expected in [(1, 2), (48, 12)]:
            now = P + hours * bg.HOUR
            plan = bg.decide(work, evidence, now=now, last=now)
            self.assertEqual('selected_group_pending', plan.reason)
            self.assertEqual(now + expected * bg.HOUR, plan.due_at)

    def test_movie_calendar_windows_and_third_year(self):
        work = bg.Work(1, media='movie', premiere='2024-01-31')
        for date, hours in [('2024-06-29',72), ('2024-06-30',24), ('2025-01-31',168), ('2027-01-31',168)]:
            now = dt.datetime.fromisoformat(date).replace(tzinfo=bg.UTC).timestamp()
            self.assertEqual(now + hours * bg.HOUR, bg.decide(work, {}, now=now, last=now).due_at)
        now = dt.datetime(2027,2,1,tzinfo=bg.UTC).timestamp()
        self.assertIsNone(bg.decide(work, {}, now=now).due_at)
        self.assertIsNotNone(bg.decide(dataclasses.replace(work,interested=True), {}, now=now).due_at)
        self.assertIsNotNone(bg.decide(dataclasses.replace(work,subscribed=True), {}, now=now).due_at)
        release = now - bg.DAY
        late = dataclasses.replace(work, release_at=release)
        self.assertEqual('release_window', bg.decide(late, {}, now=now).reason)
        self.assertIsNone(bg.decide(late, {}, now=release + 7 * bg.DAY).due_at)

    def test_known_release_waits_until_date_then_overrides_previous_weekly_due(self):
        release = P + bg.DAY
        work = bg.Work(1, media='movie', premiere='2025-01-01', release_at=release)
        self.assertEqual(release, bg.decide(work, {}, now=P, last=P).due_at)
        self.assertTrue(bg.decide(work, {}, now=release, last=P).due(release))
        self.assertEqual('release_age', bg.decide(work, {}, now=release + 7 * bg.DAY).reason)

    def test_completion_needs_real_end_and_more_than_two_calendar_years(self):
        work = bg.Work(1,premiere='2024-10-01',ended=True,complete=True)
        self.assertIsNotNone(bg.decide(work,{},now=P).due_at)
        self.assertIsNone(bg.decide(work,{},now=P+bg.DAY).due_at)
        self.assertIsNotNone(bg.decide(dataclasses.replace(work,pending_extras=True),{},now=P+bg.DAY).due_at)
        self.assertIsNotNone(bg.decide(dataclasses.replace(work,ended=False),{},now=P+bg.DAY).due_at)

    def test_restart_lease_failure_and_window_expiry(self):
        with tempfile.TemporaryDirectory() as raw:
            path=Path(raw)/'schedule.db'
            first=bg.Store(path)
            work=bg.Work(1,total=12)
            first.observe('work',work,12,P,now=P)
            token=first.claim('work',work,now=P+165*bg.HOUR)
            self.assertIsNotNone(token)
            resumed=bg.Store(path)
            self.assertIsNone(resumed.claim('work',work,now=P+165*bg.HOUR+1))
            first.finish('work',token,error='timeout',now=P+165*bg.HOUR+5)
            self.assertEqual(first.evidence('work'),resumed.evidence('work'))
            self.assertIsNone(resumed.claim('work',work,now=P+220*bg.HOUR))
            token=resumed.claim('work',work,now=P+333*bg.HOUR)
            self.assertTrue(resumed.valid('work',token,now=P+333*bg.HOUR+600))
            self.assertFalse(resumed.valid('work',token,now=P+381*bg.HOUR))

    def test_clock_rollback_revokes_impossible_lease_without_replaying_requests(self):
        with tempfile.TemporaryDirectory() as raw:
            store=bg.Store(Path(raw)/'schedule.db')
            work=bg.Work(1)
            token=store.claim('work',work,now=P)
            self.assertFalse(store.valid('work',token,now=P-bg.DAY))
            replacement=store.claim('work',work,now=P-bg.DAY)
            self.assertIsNotNone(replacement)
            self.assertFalse(store.valid('work',token,now=P-bg.DAY))
            self.assertTrue(store.valid('work',replacement,now=P-bg.DAY))
            self.assertIsNone(store.claim('work',work,now=P-bg.DAY+1))


if __name__=='__main__':
    unittest.main()
