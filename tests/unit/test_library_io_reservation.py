import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from animemachine.library import migration, placeholders
from animemachine.torrents import mapper


class LibraryIoReservationTests(unittest.TestCase):
    def test_directory_writers_and_path_mappers_do_not_enter_an_occupied_root(self):
        with tempfile.TemporaryDirectory() as raw, mock.patch.dict(os.environ, {'ANM_STATE_DIR': raw}):
            base = Path(raw)
            root = base / 'Library'
            catalog = base / 'catalog.sqlite3'
            operational = base / 'runtime.sqlite3'
            config = {'deployment': {'libraryUncRoot': str(root)}}
            store = migration.Store(base / 'library-migration.sqlite3')
            original_stat = Path.stat

            def stat_outside_library(path, *args, **kwargs):
                if path.is_relative_to(root):
                    raise AssertionError('media accessed while root busy')
                return original_stat(path, *args, **kwargs)

            with store._lease(root), mock.patch.object(placeholders, '_create') as create, \
                    mock.patch.object(mapper, '_auto_map') as auto, \
                    mock.patch.object(mapper, '_reconcile_existing_paths') as reconcile, \
                    mock.patch.object(Path, 'stat', stat_outside_library):
                with self.assertRaisesRegex(ValueError, 'migration_busy'):
                    placeholders.create(catalog, operational, config)
                self.assertEqual(1, mapper.auto_map(catalog, operational, config)['deferred'])
                self.assertEqual(1, mapper.reconcile_existing_paths(catalog, operational, config)['deferred'])
                create.assert_not_called()
                auto.assert_not_called()
                reconcile.assert_not_called()

    def test_writers_share_nested_reservation_and_release_after_failure(self):
        with tempfile.TemporaryDirectory() as raw, mock.patch.dict(os.environ, {'ANM_STATE_DIR': raw}):
            base = Path(raw)
            root = base / 'Library'
            catalog = base / 'catalog.sqlite3'
            operational = base / 'runtime.sqlite3'
            config = {'deployment': {'libraryUncRoot': str(root)}}
            def nested(*args, **kwargs):
                with migration.scan_reservation(root, catalog) as acquired:
                    self.assertTrue(acquired)
                raise OSError('disconnected')
            with mock.patch.object(placeholders, '_create', side_effect=nested):
                with self.assertRaisesRegex(OSError, 'disconnected'):
                    placeholders.create(catalog, operational, config)
            with migration.Store(base / 'library-migration.sqlite3')._lease(root):
                pass
