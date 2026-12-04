from __future__ import annotations

import contextlib
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from animemachine.library import correction_batch as batch, corrections, external


class CorrectionBatchTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.database = self.root / 'catalog.sqlite3'
        shutil.copyfile(Path(__file__).parents[1] / 'fixtures/anime-catalog.sqlite3', self.database)
        self.folder = self.root / 'Library 日本語' / '0101-0200'
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            external.migrate(db)
            self.anime_id, self.bgm = db.execute('SELECT id,bgm_id FROM anime_work ORDER BY id LIMIT 1').fetchone()
            db.execute("INSERT INTO external_library_source VALUES('local','local',?,1,'ready','now','{}')", (str(self.folder.parent),))
            db.executemany("INSERT INTO external_media_file VALUES('local',?,5,1,?,'verified','Show',NULL,NULL,NULL,?,'{}','now')",
                [(str(self.folder / f'Episode {number:04}.mkv'), self.anime_id, number) for number in range(1, 1002)])

    def preview(self, **changes):
        return batch.preview(self.database, {'sourceId': 'local', 'directory': str(self.folder),
            'bgmId': self.bgm, 'first': 1, 'target': 101, **changes})

    def episodes(self):
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            return [row[0] for row in db.execute('SELECT episode_number FROM external_media_file ORDER BY absolute_path')]

    def test_full_folder_is_previewed_and_applied_atomically_without_media_reads(self):
        before = self.episodes()
        with mock.patch.object(Path, 'stat', side_effect=AssertionError('media stat')), \
                mock.patch.object(Path, 'open', side_effect=AssertionError('media read')):
            plan = self.preview()
            self.assertEqual(1001, plan['count'])
            self.assertEqual(100, len(plan['files']))
            self.assertEqual(before, self.episodes())
            self.assertEqual(1001, len(batch.get(self.database, plan['batchId'], full=True)['files']))
            result = batch.apply(self.database, plan)
            self.assertEqual('applied', result['state'])
            self.assertEqual([value + 100 for value in before], self.episodes())
            # Repeated saves cannot apply the offset twice.
            batch.apply(self.database, plan)
            self.assertEqual(101, self.episodes()[0])
            batch.apply(self.database, plan, undo=True)
            self.assertEqual(before, self.episodes())
            self.assertEqual('undone', batch.history(self.database)['items'][0]['state'])

    def test_one_stale_file_rolls_back_every_change(self):
        before = self.episodes()
        plan = self.preview()
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            db.execute('UPDATE external_media_file SET mtime_ns=2 WHERE absolute_path=?', (str(self.folder / 'Episode 1001.mkv'),))
        with self.assertRaisesRegex(ValueError, 'media_inventory_changed'):
            batch.apply(self.database, plan)
        self.assertEqual(before, self.episodes())
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(0, db.execute('SELECT COUNT(*) FROM external_media_override').fetchone()[0])

    def test_undo_restores_prior_manual_record_and_keeps_later_changes(self):
        file = corrections.folders(self.database, all_files=True)['items'][0]
        request = {'bgmId': self.bgm, 'files': [{'sourceId': 'local', 'path': file['absolute_path'], 'size': file['size'],
            'modified': file['mtime_ns'], 'revision': 0, 'episode': 3}]}
        corrections.update(self.database, request)
        plan = self.preview()
        batch.apply(self.database, plan)
        batch.apply(self.database, plan, undo=True)
        row = corrections.folders(self.database, all_files=True)['items'][0]
        self.assertEqual(3, row['episode_number'])
        self.assertGreater(row['revision'], 1)
        # Another correction after this batch must block its undo as a whole.
        plan = self.preview()
        batch.apply(self.database, plan)
        row = corrections.folders(self.database, all_files=True)['items'][0]
        request['files'][0].update(revision=row['revision'], episode=7)
        corrections.update(self.database, request)
        before = self.episodes()
        with self.assertRaisesRegex(ValueError, 'media_correction_conflict'):
            batch.apply(self.database, plan, undo=True)
        self.assertEqual(before, self.episodes())

    def test_unknown_numbers_are_kept_and_mixed_titles_require_individual_review(self):
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            db.execute('UPDATE external_media_file SET episode_number=NULL WHERE absolute_path=?', (str(self.folder / 'Episode 0001.mkv'),))
        plan = self.preview()
        self.assertEqual((1000, 1), (plan['count'], plan['skipped']))
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            other = db.execute('SELECT id FROM anime_work WHERE id<>? LIMIT 1', (self.anime_id,)).fetchone()[0]
            db.execute('UPDATE external_media_file SET anime_id=? WHERE absolute_path=?', (other, str(self.folder / 'Episode 0002.mkv')))
        with self.assertRaisesRegex(ValueError, 'media_batch_mixed_works'):
            self.preview()

    def test_changed_preview_expiry_and_invalid_ranges_are_rejected(self):
        for fields in ({'first': True}, {'target': -1}, {'first': 1000, 'target': 0}, {'directory': str(self.root.parent)}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.preview(**fields)
        plan = self.preview()
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            db.execute('UPDATE external_media_correction_batch SET created_at=created_at-1000')
        with self.assertRaisesRegex(ValueError, 'media_batch_expired'):
            batch.apply(self.database, plan)
        with self.assertRaisesRegex(ValueError, 'media_batch_expired'):
            batch.apply(self.database, {**plan, 'digest': 'changed'})


if __name__ == '__main__':
    unittest.main()
