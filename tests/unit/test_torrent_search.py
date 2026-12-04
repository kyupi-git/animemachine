from __future__ import annotations

import contextlib
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

from animemachine.torrents import search, scanner, collector, mapper, runtime
from animemachine.torrents.title_identity import queries
from animemachine.torrents.search_identity import SearchIdentity


def synthetic_torrent(name: str) -> bytes:
    value = name.encode("utf-8")
    return b"d4:infod6:lengthi1024e4:name" + str(len(value)).encode() + b":" + value + b"12:piece lengthi16384e6:pieces20:" + b"x" * 20 + b"ee"


class TorrentSearchTests(unittest.TestCase):
    def test_learned_english_titles_route_season_episode_and_ova_manifests(self):
        from animemachine.catalog import service

        service.ensure_catalog_features(self.database)
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            ova_id, ova_bgm = db.execute("SELECT id,bgm_id FROM anime_work WHERE id<>? LIMIT 1", (self.anime_id,)).fetchone()
            for identity, title, code, count in ((self.anime_id, '架空レース', 'tv', 12), (ova_id, '架空レース 特別短編', 'ova', 1)):
                db.execute("UPDATE anime_work SET title_ja=?,media_code=?,episode_count=?,start_month='2019-10' WHERE id=?",
                           (title, code, count, identity))
                db.execute("DELETE FROM anime_title WHERE anime_id=?", (identity,))
                db.execute("INSERT INTO anime_title(anime_id,language,title,title_type,source) VALUES(?,'ja',?,'primary','test')",
                           (identity, title))
            db.execute("""INSERT INTO anime_relation(anime_id,related_bgm_id,relation_type,relation_code,strict_group,source)
                VALUES(?,?,'side story','side_story',1,'test')""", (self.anime_id, ova_bgm))
            for number in (1, 2):
                name = f'[Group] Fictional Race - {number:02d} [1080p][WEB-DL]'
                hash_value = str(number) * 40
                db.execute("""INSERT INTO runtime_torrent(info_hash,info_name,asset_kind,scan_state,release_flags_json,metadata_state,release_unit)
                    VALUES(?,?,'torrent','candidate','[]','available','episode')""", (hash_value, name))
                db.execute("INSERT INTO runtime_torrent_work VALUES(?,?,1,'primary',1,'{}','{}')", (hash_value, self.anime_id))
        scope = SearchIdentity(self.database, self.anime_id)
        self.assertIn('Fictional Race', scope.terms())
        self.assertEqual(self.anime_id, scope.verify('[Group] Fictional Race (Season 1)', [
            f'[Group] Fictional Race S1 - {number:02d}.mkv' for number in range(1, 13)]))
        self.assertIsNone(scope.verify('[Group] Fictional Race (Season 2)', [
            f'[Group] Fictional Race S2 - {number:02d}.mkv' for number in range(1, 13)]))
        self.assertEqual(self.anime_id, scope.verify('[Fictional Race][02][720P].mp4', ['[Fictional Race][02][720P].mp4']))
        self.assertEqual(ova_id, scope.verify('[Group] (2020) Fictional Race OVA [BD 1080p]', ['[Group] Fictional Race 13.mkv']))
        self.assertIsNone(scope.verify('Fictional Race Season 1', ['Fictional Race OVA 01.mkv', 'Fictional Race 01.mkv']))

    def test_cached_search_publishes_only_its_verified_assets_and_keeps_preview(self):
        from animemachine.catalog import service

        service.ensure_catalog_features(self.database)
        cache = self.root / "cache"
        cache.mkdir()
        file = cache / "[ANi] 新世紀エヴァンゲリオン - 01 [1080p][WEB-DL].torrent"
        file.write_bytes(synthetic_torrent("[ANi] 新世紀エヴァンゲリオン - 01 [1080p][WEB-DL].mkv"))
        config_path = Path(__file__).parents[2] / "src/animemachine/resources/config.example.json"
        operational = self.root / "runtime.sqlite3"
        with mock.patch.object(sys, "argv", ["scanner", str(cache), "--db", str(operational), "--config",
                                             str(config_path), "--search-cache"]):
            self.assertEqual(0, scanner.main())
        with contextlib.closing(sqlite3.connect(operational)) as db, db:
            info_hash = db.execute("SELECT info_hash FROM torrent").fetchone()[0]
            db.execute("ALTER TABLE torrent_source ADD COLUMN legacy_field TEXT")
        duplicate = self.root / "duplicate-cache"
        duplicate.mkdir()
        (duplicate / file.name).write_bytes(file.read_bytes())
        with mock.patch.object(sys, "argv", ["scanner", str(duplicate), "--db", str(operational), "--config",
                                             str(config_path), "--search-cache"]):
            self.assertEqual(0, scanner.main())
        with contextlib.closing(sqlite3.connect(operational)) as db:
            self.assertEqual(str(file), db.execute("SELECT torrent_path FROM torrent").fetchone()[0])
            self.assertEqual(2, db.execute("SELECT COUNT(*) FROM torrent_source WHERE presence_state='present'").fetchone()[0])
        config = json.loads(config_path.read_text(encoding="utf8"))
        library = self.root / "library"
        library.mkdir()
        config["deployment"]["libraryUncRoot"] = str(library)
        pending = runtime.queue_plan(self.database, {"animeIds": [self.anime_id]})
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE download_plan SET state='preview' WHERE plan_id=?", (pending["planId"],))
        mapped = mapper.auto_map(self.database, operational, config, info_hashes={info_hash},
                                 expected_anime_id=self.anime_id)
        self.assertEqual(1, mapped["mapped"])
        for _ in range(2):
            self.assertEqual(1, runtime.publish_search_results(self.database, operational, self.anime_id, 265, {info_hash}))
        self.assertEqual("preview", runtime.get_plan(self.database, pending["planId"])["state"])
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            db.row_factory = sqlite3.Row
            self.assertEqual([info_hash], [item["infoHash"] for item in runtime.torrents_for_anime(db, self.anime_id, config)])
            self.assertEqual("ok", db.execute("PRAGMA quick_check").fetchone()[0])

    def test_native_feed_publication_advances_shared_clock_without_ani_rss(self):
        from animemachine import background
        published = background.time.time() - 3600
        def source(term, page):
            return [{'title': '[ANi] 新世紀エヴァンゲリオン - 01 [1080p][WEB-DL]',
                     'download_url': 'https://example.test/one', 'published_at': published}], False
        search.discover(self.database, self.anime_id, self.root / 'cache', sources={'source': source},
                        download=lambda *_: (synthetic_torrent('Show - 01.mkv'), 'https://example.test/one'))
        scheduler = background.for_catalog(self.database)
        evidence = scheduler.publication(265)
        self.assertEqual(1, evidence['episode'])
        self.assertEqual(published, evidence['published'])
        decision = scheduler.decision('torrent:265', background.catalog_work(self.database, self.anime_id))
        self.assertEqual(published + 165 * background.HOUR, decision.due_at)

    def test_archive_releases_and_missing_or_naive_feed_dates_do_not_move_weekly_clock(self):
        from animemachine import background
        for version, published in [('BDRip', background.time.time() - 3600), ('WEB-DL', None),
                                   ('WEB-DL', '2026-10-31T08:00:00')]:
            with self.subTest(version=version, published=published):
                def source(term, page):
                    return [{'title': f'[ANi] 新世紀エヴァンゲリオン - 01 [1080p][{version}]',
                             'download_url': 'https://example.test/one', 'published_at': published}], False
                search.discover(self.database, self.anime_id, self.root / 'cache', sources={'source': source},
                                download=lambda *_: (synthetic_torrent('Show - 01.mkv'), 'https://example.test/one'))
                self.assertFalse(background.for_catalog(self.database).publication(265))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.scheduler_state=tempfile.TemporaryDirectory()
        self.addCleanup(self.scheduler_state.cleanup)
        import os
        env=mock.patch.dict(os.environ,{'ANM_STATE_DIR':self.scheduler_state.name})
        env.start();self.addCleanup(env.stop)
        self.database = self.root / "catalog.sqlite3"
        shutil.copyfile(Path(__file__).parents[1] / "fixtures/anime-catalog.sqlite3", self.database)
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            self.anime_id = db.execute("SELECT id FROM anime_work WHERE bgm_id=265").fetchone()[0]

    def test_automatic_search_reuses_due_state_but_explicit_search_can_refresh(self):
        with mock.patch.object(search,'_discover',return_value={'found':0,'saved':0,'sourcesTotal':1,'sourcesFailed':0}) as discover:
            search.discover(self.database,self.anime_id,self.root/'cache',manual=False)
            result=search.discover(self.database,self.anime_id,self.root/'cache',manual=False)
            self.assertTrue(result['cached'])
            self.assertEqual(1,discover.call_count)
            search.discover(self.database,self.anime_id,self.root/'cache',manual=True)
            self.assertEqual(2,discover.call_count)

    def test_one_source_failure_does_not_hide_exact_candidates_and_repeat_does_not_rewrite(self):
        rows = [{"title": "[ANi] 新世紀エヴァンゲリオン - 01 [1080p][WEB-DL]", "download_url": "https://example.test/one"},
                {"title": "[ANi] Different Work - 01 [1080p][WEB-DL]", "download_url": "https://example.test/other"}]
        def healthy(term, page):
            return rows, False
        def broken(term, page):
            raise OSError("offline")
        download = mock.Mock(return_value=(synthetic_torrent("Show - 01.mkv"), "https://example.test/one"))
        cache = self.root / "cache"
        result = search.discover(self.database, self.anime_id, cache,
                                 sources={"healthy": healthy, "broken": broken}, download=download)
        self.assertEqual(1, result["saved"])
        self.assertEqual(1, result["sourcesFailed"])
        download.assert_called_once()
        path = next(cache.glob("*.torrent"))
        stamp = path.stat().st_mtime_ns
        search.discover(self.database, self.anime_id, cache, sources={"healthy": healthy}, download=download)
        self.assertEqual(stamp, path.stat().st_mtime_ns)
        self.assertEqual(["cache", "catalog.sqlite3"], sorted(path.name for path in self.root.iterdir()))

    def test_invalid_torrent_response_is_not_published(self):
        def source(term, page):
            return [{"title": "[ANi] 新世紀エヴァンゲリオン - 01 [1080p][WEB-DL]", "download_url": "https://example.test/html"}], False
        cache = self.root / "cache"
        result = search.discover(self.database, self.anime_id, cache, sources={"source": source},
                                 download=lambda *_: (b"<!doctype html>blocked", "https://example.test/html"))
        self.assertEqual(0, result["saved"])
        self.assertGreater(result["failed"], 0)
        self.assertEqual([], list(cache.iterdir()))

    def test_short_formal_titles_are_kept_as_exact_queries(self):
        self.assertIn("TO", queries("[Group] TO [BDRip 1080p]"))
        self.assertIn("ギョ", queries("[Group] ギョ [BDRip 1080p]"))
        self.assertIn("龙珠超 比鲁斯", queries("【DBFC字幕组】【龙珠超 比鲁斯】【001】【中日双语字幕】【1080P】【MP4】"))
        self.assertNotIn("001", queries("【Group】【Title】【001】"))
        self.assertIn("画完这个就去死", queries("[MingY] 画完这个就去死 / Kore Kaite Shine [12][1080p]", partial=True))

    def test_mikan_title_search_follows_public_rss_and_preserves_selected_origin(self):
        page = '<a href="/Home/Bangumi/123">Title</a><a href="/Home/Bangumi/123">Title</a>'
        rss = b'<rss><channel><item><title>Title - 01</title><link>/Home/Episode/abc</link><pubDate>Sat, 31 Oct 2026 21:00:00 +0900</pubDate><enclosure url="/Download/abc.torrent"/></item></channel></rss>'
        with mock.patch.object(collector, "get_text", return_value=(page, "https://mikan.sakiko.de/Home/Search?searchstr=Title")), \
             mock.patch.object(collector, "http_request", return_value=(rss, "application/rss+xml", "https://mikan.sakiko.de/RSS/Bangumi?bangumiId=123")) as fetch:
            rows, _ = collector.fetch_mikan("Title", 1)
        self.assertEqual(1, len(rows))
        self.assertEqual("https://mikan.sakiko.de/Download/abc.torrent", rows[0]["download_url"])
        from animemachine import background
        self.assertEqual(background.instant('2026-10-31T12:00:00Z'), rows[0]['published_at'])
        fetch.assert_called_once_with("https://mikan.sakiko.de/RSS/Bangumi?bangumiId=123")

    def test_native_html_publication_uses_explicit_epoch_and_does_not_guess_local_time(self):
        row = '<tr><td data-timestamp="1793448000">2026-10-31 12:00</td><td><a href="/view/123">Title - 01</a><a href="/download/123.torrent">Download</a></td></tr>'
        with mock.patch.object(collector, 'get_text', return_value=(row, 'https://nyaa.si/')):
            items, _ = collector.fetch_nyaa('Title', 1)
        self.assertEqual(1793448000, items[0]['published_at'])
        row = row.replace('data-timestamp="1793448000"', 'datetime="2026-10-31T12:00:00"')
        with mock.patch.object(collector, 'get_text', return_value=(row, 'https://nyaa.si/')):
            items, _ = collector.fetch_nyaa('Title', 1)
        self.assertIsNone(items[0]['published_at'])

    def test_scanning_one_root_does_not_mark_other_indexed_roots_missing(self):
        config = Path(__file__).parents[2] / "config/config.example.json"
        database = self.root / "runtime.sqlite3"
        first, second = self.root / "pool", self.root / "cache"
        for root, title in ((first, "First"), (second, "Second")):
            root.mkdir()
            (root / f"{title}.torrent").write_bytes(synthetic_torrent(f"{title}.mkv"))
        for root in (first, second, first):
            arguments = ["scanner", str(root), "--db", str(database), "--config", str(config),
                         "--queue-output", str(self.root / "queue.json")]
            with mock.patch.object(sys, "argv", arguments):
                self.assertEqual(0, scanner.main())
        with contextlib.closing(sqlite3.connect(database)) as db:
            self.assertEqual(2, db.execute("SELECT COUNT(*) FROM torrent_source WHERE presence_state='present'").fetchone()[0])
            self.assertEqual(0, db.execute("SELECT COUNT(*) FROM torrent WHERE metadata_state='missing'").fetchone()[0])
        (first / "First.torrent").unlink()
        with mock.patch.object(sys, "argv", ["scanner", str(first), "--db", str(database), "--config", str(config),
                                           "--queue-output", str(self.root / "queue.json")]):
            self.assertEqual(0, scanner.main())
        with contextlib.closing(sqlite3.connect(database)) as db:
            self.assertEqual(1, db.execute("SELECT COUNT(*) FROM torrent_source WHERE presence_state='present'").fetchone()[0])
            self.assertEqual(1, db.execute("SELECT COUNT(*) FROM torrent WHERE metadata_state='missing'").fetchone()[0])


if __name__ == "__main__":
    unittest.main()
