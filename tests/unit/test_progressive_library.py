import contextlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from animemachine.library import external, corrections
from animemachine.library.inventory import ScanDeferred


class ProgressiveLibraryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.media = self.root / 'Library'
        self.media.mkdir()
        self.database = self.root / 'catalog.sqlite3'
        self.source = external.local_source({'deployment': {'libraryUncRoot': str(self.media)}})
        with self.connect() as db, db:
            db.executescript('''CREATE TABLE anime_work(id INTEGER PRIMARY KEY,bgm_id INTEGER,
                title_ja TEXT,title_zh_hans TEXT,title_en TEXT,start_month TEXT,media_code TEXT,
                episode_count INTEGER,episode_start_number INTEGER);
                CREATE TABLE anime_title(anime_id INTEGER,title TEXT);
                INSERT INTO anime_work VALUES(1,101,'Goal Show',NULL,NULL,'2008-01','tv',1000,1);
                INSERT INTO anime_work VALUES(2,102,'Sequel',NULL,NULL,'2010-01','tv',12,13);
                CREATE TABLE test_writer(value INTEGER);''')
            external.migrate(db)
            corrections.migrate(db)

    def connect(self):
        return contextlib.closing(sqlite3.connect(self.database, timeout=.2))

    def records(self, count=501, title='Goal Show'):
        return [(self.media / title / f'{title} - {i:04}.mkv', 100, 200) for i in range(1, count+1)]

    def test_initial_results_are_committed_before_scan_finishes_and_writers_are_free(self):
        records = self.records()
        def scan(*args, **kwargs):
            for i, record in enumerate(records):
                if i == 250:
                    with self.connect() as db, db:
                        self.assertEqual(250, db.execute('SELECT count(*) FROM external_media_file').fetchone()[0])
                        state, evidence = db.execute('SELECT scan_state,evidence_json FROM external_library_source').fetchone()
                        self.assertEqual('scanning', state)
                        self.assertEqual(250, json.loads(evidence)['checkpointFiles'])
                        state = external.status(db, 1)
                        self.assertEqual('available', state['storageState'])
                        self.assertTrue(state['indexing'])
                        db.execute('INSERT INTO test_writer VALUES(1)')
                yield record
        with mock.patch.object(external, '_media_records', side_effect=scan):
            result = external.scan(self.database, [self.source])
        self.assertEqual(501, result['verified'])
        with self.connect() as db:
            self.assertEqual('ready', db.execute('SELECT scan_state FROM external_library_source').fetchone()[0])
            self.assertEqual(501, db.execute('SELECT count(*) FROM external_media_file').fetchone()[0])

    def test_checkpoint_survives_interruption_and_restart_reuses_matches_without_deleting_unvisited(self):
        records = self.records()
        def interrupted(*args, **kwargs):
            yield from records[:250]
            raise ScanDeferred('migration requested')
        with mock.patch.object(external, '_media_records', side_effect=interrupted):
            self.assertEqual(1, external.scan(self.database, [self.source])['deferred'])
        with self.connect() as db:
            self.assertEqual(250, db.execute('SELECT count(*) FROM external_media_file').fetchone()[0])
        def unavailable(*args, **kwargs):
            yield from records[:1]
            raise OSError('share lost')
        with mock.patch.object(external, '_media_records', side_effect=unavailable):
            self.assertEqual(1, external.scan(self.database, [self.source])['unavailable'])
        with self.connect() as db:
            self.assertEqual(250, db.execute('SELECT count(*) FROM external_media_file').fetchone()[0])
        with mock.patch.object(external, '_media_records', return_value=iter(records[:200])), \
                mock.patch.object(external, '_title_index', side_effect=AssertionError('checkpoint already matched')):
            result = external.scan(self.database, [self.source])
        self.assertEqual(200, result['unchanged'])
        with self.connect() as db:
            self.assertEqual(200, db.execute('SELECT count(*) FROM external_media_file').fetchone()[0])

    def test_manual_correction_survives_later_checkpoint_and_final_publication(self):
        records = self.records()
        def scan(*args, **kwargs):
            for i, record in enumerate(records):
                if i == 250:
                    corrections.update(self.database, {'bgmId': 101, 'files': [
                        {'sourceId': self.source['id'], 'path': str(records[0][0]),
                         'size': '100', 'modified': '200', 'episode': 99, 'revision': 0}]})
                yield record
        with mock.patch.object(external, '_media_records', side_effect=scan):
            external.scan(self.database, [self.source])
        with self.connect() as db:
            row = db.execute('SELECT episode_number FROM external_media_file WHERE absolute_path=?', (str(records[0][0]),)).fetchone()
            self.assertEqual(99, row[0])
            original = json.loads(db.execute('SELECT original_json FROM external_media_override').fetchone()[0])
            self.assertEqual(1, original['episode_number'])

    def test_sequel_numbering_waits_for_all_folders(self):
        records = [(self.media / 'Sequel' / f'Sequel - {i:02}.mkv', 100, 200) for i in range(13,25)]
        others = self.records(250)
        def scan(*args, **kwargs):
            yield from records
            yield from others[:238]
            with self.connect() as db:
                self.assertEqual(0, db.execute('SELECT count(*) FROM external_media_file WHERE anime_id=2').fetchone()[0])
            yield from others[238:]
        with mock.patch.object(external, '_media_records', side_effect=scan):
            external.scan(self.database, [self.source])
        with self.connect() as db:
            self.assertEqual(list(range(1,13)), [row[0] for row in db.execute(
                'SELECT episode_number FROM external_media_file WHERE anime_id=2 ORDER BY absolute_path')])
