from __future__ import annotations

import contextlib
import os
import sqlite3
import subprocess
import sys
import threading
import time
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from animemachine import background
from animemachine.library import audit, inventory, migration
from animemachine.storage.sleep import StorageSleepingError


class LibraryInventoryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.database = self.root / 'catalog.sqlite3'
        self.media = self.root / 'Library'
        self.media.mkdir()
        self.config = {'deployment': {'libraryUncRoot': str(self.media)}}
        self.environment = mock.patch.dict(os.environ, {'ANM_STATE_DIR': str(self.root / 'Data')})
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def test_local_maintenance_import_does_not_require_downloader_configuration(self):
        environment = {**os.environ, 'ANM_CONFIG_PATH': str(self.root / 'not-created.json')}
        result = subprocess.run([sys.executable, '-c',
            'from animemachine.library.migration import Store; from animemachine.library import inventory'],
            env=environment, capture_output=True, text=True, timeout=15)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_rolling_checks_deep_directories_and_reuses_unchanged_file_metadata(self):
        deepest = self.media / 'Show' / 'BDRip' / 'Disc 1'
        deepest.mkdir(parents=True)
        (deepest / '01.mkv').write_bytes(b'media')
        def scan():
            return list(inventory.walk_metadata(self.media, db_path=self.database, config=self.config))
        first = scan()
        self.assertEqual(1, len(first))
        with mock.patch.object(inventory.os, 'scandir', side_effect=AssertionError('unchanged directory enumerated')):
            self.assertEqual(first, scan())
        root_time = self.media.stat()
        (deepest / '02.mkv').write_bytes(b'new-media')
        os.utime(self.media, ns=(root_time.st_atime_ns, root_time.st_mtime_ns))
        with mock.patch.object(inventory.os, 'scandir', wraps=os.scandir) as scans:
            changed = scan()
        self.assertEqual({'01.mkv', '02.mkv'}, {Path(item['path']).name for item in changed})
        scanned = {Path(call.args[0]).resolve() for call in scans.call_args_list}
        self.assertIn(deepest.resolve(), scanned)
        # POSIX utime also changes ctime, so the explicitly touched root may
        # need a fresh listing; untouched intermediate folders never do.
        self.assertLessEqual(scanned, {self.media.resolve(), deepest.resolve()})

    def test_deep_check_and_explicit_refresh_detect_in_place_file_changes(self):
        file = self.media / '01.mkv'
        file.write_bytes(b'first')
        def scan(**options):
            return list(inventory.walk_metadata(self.media, db_path=self.database, config=self.config, **options))[0]['bytes']
        self.assertEqual(5, scan())
        before = self.media.stat()
        file.write_bytes(b'changed-size')
        os.utime(self.media, ns=(before.st_atime_ns, before.st_mtime_ns))
        store = background.for_catalog(self.database)
        with contextlib.closing(store.connect()) as db, db:
            db.execute('UPDATE io_directory SET verified_at=verified_at-?', (14 * background.DAY,))
        self.assertEqual(12, scan())
        file.write_bytes(b'new')
        self.assertEqual(3, scan(force=True))

    def test_quiet_hours_precede_all_media_filesystem_checks(self):
        self.config['library'] = {'sleep': {'enabled': True, 'start': '00:00', 'end': '00:00'}}
        with mock.patch.object(Path, 'lstat', side_effect=AssertionError('sleeping disk touched')):
            with self.assertRaises(StorageSleepingError):
                list(inventory.walk_metadata(self.media, db_path=self.database, config=self.config))

    def test_completion_event_survives_defer_restart_and_catalog_id_change(self):
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            db.execute('CREATE TABLE anime_work(id INTEGER PRIMARY KEY,bgm_id INTEGER)')
            db.execute('INSERT INTO anime_work VALUES(1,100)')
            audit.enqueue(self.database, [1], db=db)
        store = background.Store(background.for_catalog(self.database).path)
        with mock.patch.object(audit, 'audit', return_value={'updated': 0, 'deferred': 1}):
            self.assertEqual(0, audit.process_pending(self.database, self.config))
        with contextlib.closing(store.connect()) as db, db:
            self.assertEqual(1, db.execute('SELECT failures FROM io_pending').fetchone()[0])
            db.execute('UPDATE io_pending SET retry_at=0')
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            db.execute('UPDATE anime_work SET id=2')
        with mock.patch.object(audit, 'audit', return_value={'updated': 1}) as scan:
            self.assertEqual(1, audit.process_pending(self.database, self.config))
        self.assertEqual([2], scan.call_args.kwargs['anime_ids'])
        self.assertFalse(scan.call_args.kwargs['verify_hashes'])
        self.assertEqual([], store.pending('library-audit:'))

    def test_finishing_old_event_does_not_discard_a_new_completion(self):
        store = background.for_catalog(self.database)
        store.enqueue('library-audit:1', {'bgmId': 1})
        old = store.pending('library-audit:')[0]
        store.enqueue('library-audit:1', {'bgmId': 1})
        store.settle(old['event_key'], old['revision'])
        self.assertEqual(1, len(store.pending('library-audit:')))

    def test_confirmed_move_cooperatively_stops_the_existing_scanner_before_files_change(self):
        entered, finished = threading.Event(), threading.Event()
        deferred = []
        def scanner():
            try:
                with migration.scan_reservation(self.media, self.database) as acquired:
                    self.assertTrue(acquired)
                    self.assertFalse(migration.active(self.media, self.database))
                    entered.set()
                    while not finished.wait(.01):
                        migration.read_checkpoint()
            except inventory.ScanDeferred:
                deferred.append(True)
            finally:
                finished.set()
        thread = threading.Thread(target=scanner)
        thread.start()
        try:
            self.assertTrue(entered.wait(3))
            store = migration.Store(self.root / 'Data/library-migration.sqlite3')
            with store._lease(self.media):
                self.assertTrue(finished.is_set())
                self.assertTrue(migration.active(self.media, self.database))
                self.assertEqual([True], deferred)
        finally:
            finished.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertFalse(migration.active(self.media, self.database))

    def test_another_scanner_defers_but_other_roots_and_nested_reads_remain_independent(self):
        results = []
        with migration.scan_reservation(self.media, self.database) as acquired:
            self.assertTrue(acquired)
            with migration.scan_reservation(self.media, self.database) as nested:
                self.assertTrue(nested)
            def other():
                with migration.scan_reservation(self.media, self.database) as same:
                    results.append(same)
                with migration.scan_reservation(self.root / 'External', self.database) as separate:
                    results.append(separate)
            thread = threading.Thread(target=other)
            thread.start()
            thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertEqual([False, True], results)
            # A stale heartbeat cannot let the previous scanner publish after
            # another owner has acquired the root.
            with contextlib.closing(sqlite3.connect(self.root / 'Data/library-migration.sqlite3')) as db, db:
                db.execute('UPDATE library_migration_lease SET expires=?', (time.time() - 1,))
            with mock.patch.object(migration.time, 'monotonic', return_value=time.monotonic() + 1):
                with self.assertRaises(inventory.ScanDeferred):
                    migration.read_checkpoint()

    def test_separate_process_cannot_scan_the_same_root_and_clock_rollback_recovers(self):
        with migration.scan_reservation(self.media, self.database) as acquired:
            self.assertTrue(acquired)
            result = subprocess.run([sys.executable, '-c',
                'import sys; from pathlib import Path; from animemachine.library.migration import scan_reservation; '
                'ctx=scan_reservation(Path(sys.argv[1]),Path(sys.argv[2])); '
                'value=ctx.__enter__(); print(value); ctx.__exit__(None,None,None)',
                str(self.media), str(self.database)], capture_output=True, text=True, timeout=15)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual('False', result.stdout.strip())
        journal = self.root / 'Data/library-migration.sqlite3'
        with contextlib.closing(sqlite3.connect(journal)) as db, db:
            db.execute('INSERT INTO library_migration_lease(root_key,token,expires,purpose) VALUES(?,?,?,?)',
                       (migration._key(self.media), 'crashed-before-clock-correction', time.time() + 3600, 'scan'))
        with migration.Store(journal)._lease(self.media):
            self.assertTrue(migration.active(self.media, self.database))


if __name__ == '__main__':
    unittest.main()
