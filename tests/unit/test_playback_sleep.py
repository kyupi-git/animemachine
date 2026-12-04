import os
import shutil
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import httpx

from animemachine.integrations import playback
from animemachine.storage import sleep, path_policy


class PlaybackSleepTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.one = self.root / '01.mkv'
        self.two = self.root / '02.mkv'
        self.one.write_bytes(b'first episode')
        self.two.write_bytes(b'next episode')
        self.config = {'deployment': {'libraryUncRoot': str(self.root)},
                       'library': {'sleep': {'enabled': True}}}
        self.registry = playback.MediaTokenRegistry()
        self.tokens = self.registry.issue_many([playback.MediaLocator.local(self.one),
                                               playback.MediaLocator.local(self.two)], 600, 3600)
        self.now = 1000.
        self.clock = mock.patch.object(playback.time, 'monotonic', side_effect=lambda: self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.current = mock.patch.object(sleep, 'current_config', return_value=self.config)
        self.current.start()
        self.addCleanup(self.current.stop)

    def test_current_stream_finishes_and_ranges_continue_but_next_episode_is_blocked_before_io(self):
        with mock.patch.object(sleep, 'sleeping', return_value=False):
            with self.registry.open_local(self.tokens[0], self.config) as (stream, path, info):
                self.assertEqual(b'first', stream.read(5))
                self.registry.transferred(self.tokens[0], info)
                with mock.patch.object(sleep, 'sleeping', return_value=True):
                    self.assertEqual(b' episode', stream.read())
                    self.assertTrue(self.registry.sleep_pending(self.config))
        with mock.patch.object(sleep, 'sleeping', return_value=True):
            with self.registry.open_local(self.tokens[0], self.config) as (stream, _, __):
                self.assertEqual(b'first episode', stream.read())
                with self.assertRaises(sleep.StorageSleepingError):
                    sleep.require_awake(self.two, self.config)
                # The scoped authorization does not exempt another file.
                with self.assertRaises(path_policy.PathAuthorizationError):
                    path_policy.authorize_existing(self.two, [self.root], config=self.config)
            with mock.patch.object(Path, 'resolve', side_effect=AssertionError('sleeping disk touched')):
                with self.assertRaises(path_policy.PathAuthorizationError):
                    with self.registry.open_local(self.tokens[1], self.config):
                        self.fail('next episode opened')
            with self.assertRaises(sleep.StorageSleepingError):
                sleep.require_awake(self.one, self.config)
            self.now += 601
            self.assertFalse(self.registry.sleep_pending(self.config))
            with self.registry.open_local(self.tokens[0], self.config) as (stream, _, __):
                self.assertEqual(b'first episode', stream.read())
            with mock.patch.object(playback.time, 'time', return_value=time.time()+601), \
                    mock.patch.object(Path, 'resolve', side_effect=AssertionError('expired continuation touched disk')):
                with self.assertRaises(path_policy.PathAuthorizationError):
                    with self.registry.open_local(self.tokens[0], self.config):
                        self.fail('expired continuation opened')

    def test_playing_another_episode_revokes_old_episode_continuation(self):
        with mock.patch.object(sleep, 'sleeping', return_value=False):
            for token in self.tokens:
                with self.registry.open_local(token, self.config) as (_, __, info):
                    self.registry.transferred(token, info)
        with mock.patch.object(sleep, 'sleeping', return_value=True):
            with self.registry.open_local(self.tokens[1], self.config) as (stream, _, __):
                self.assertEqual(b'next episode', stream.read())
            with mock.patch.object(Path, 'resolve', side_effect=AssertionError('old episode touched disk')):
                with self.assertRaises(path_policy.PathAuthorizationError):
                    with self.registry.open_local(self.tokens[0], self.config):
                        self.fail('old episode still current')

    def test_head_and_open_without_transfer_do_not_establish_continuation(self):
        with mock.patch.object(sleep, 'sleeping', return_value=False):
            for head_only in (True, False):
                with self.registry.open_local(self.tokens[0], self.config, head_only=head_only):
                    pass
        with mock.patch.object(sleep, 'sleeping', return_value=True), \
                mock.patch.object(Path, 'resolve', side_effect=AssertionError('sleeping disk touched')):
            self.assertFalse(self.registry.sleep_pending(self.config))
            with self.assertRaises(path_policy.PathAuthorizationError):
                with self.registry.open_local(self.tokens[0], self.config):
                    self.fail('HEAD kept disk awake')

    def test_changed_file_and_removed_configuration_never_inherit_continuation(self):
        with mock.patch.object(sleep, 'sleeping', return_value=False):
            with self.registry.open_local(self.tokens[0], self.config) as (_, __, info):
                self.registry.transferred(self.tokens[0], info)
        self.one.write_bytes(b'changed')
        with mock.patch.object(sleep, 'sleeping', return_value=True):
            with self.assertRaises(path_policy.PathAuthorizationError):
                with self.registry.open_local(self.tokens[0], self.config):
                    self.fail('changed file accepted')
            with self.assertRaises(path_policy.PathAuthorizationError):
                with self.registry.open_local(self.tokens[0], {'deployment': {}}):
                    self.fail('removed media root accepted')

    def test_failed_authorization_clears_scoped_permission(self):
        with mock.patch.object(sleep, 'sleeping', return_value=False):
            with self.registry.open_local(self.tokens[0], self.config) as (_, __, info):
                self.registry.transferred(self.tokens[0], info)
        self.one.unlink()
        with mock.patch.object(sleep, 'sleeping', return_value=True):
            with self.assertRaises(path_policy.PathAuthorizationError):
                with self.registry.open_local(self.tokens[0], self.config):
                    self.fail('missing file opened')
            with self.assertRaises(sleep.StorageSleepingError):
                sleep.require_awake(self.root, self.config)

    def test_external_media_remains_available_during_local_quiet_hours(self):
        with tempfile.TemporaryDirectory() as raw:
            external = Path(raw).resolve()
            path = external / 'external.mkv'
            path.write_bytes(b'external')
            self.config['externalLibraries'] = [{'path': str(external), 'enabled': True, 'readOnly': True}]
            token = self.registry.issue_many([playback.MediaLocator.local(path)], 600, 3600)[0]
            with mock.patch.object(sleep, 'sleeping', return_value=True):
                with self.registry.open_local(token, self.config) as (stream, _, info):
                    self.assertEqual(b'external', stream.read())
                    self.registry.transferred(token, info)
                self.assertFalse(self.registry.sleep_pending(self.config))

    def test_actual_http_ranges_and_heads_preserve_quiet_hour_boundary(self):
        from animemachine.catalog import service
        from animemachine.config.policy import ConfigStore
        database = self.root / 'catalog.sqlite3'
        shutil.copyfile(Path(__file__).parents[1] / 'fixtures/anime-catalog.sqlite3', database)
        with mock.patch.dict(os.environ, {'ANM_STATE_DIR': str(self.root / 'state'),
                                         'ANM_AUTH_ENABLED': 'false',
                                         'ANM_AUTH_DB': str(self.root / 'auth.sqlite3')}), \
                mock.patch.multiple(service, STATE_DIR=self.root / 'state', RUNTIME_DB=self.root / 'runtime.sqlite3'):
            config = ConfigStore(self.root / 'config.json', service.EXAMPLE_CONFIG)
            draft = config.read()
            draft['deployment']['libraryUncRoot'] = str(self.root)
            config.write(draft)
            with mock.patch.object(playback, 'MediaTokenRegistry', return_value=self.registry):
                handler = service.make_handler(database, config, start_warmup=False)
            server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with httpx.Client(base_url=f'http://127.0.0.1:{server.server_port}', trust_env=False) as client:
                    url = f'/api/playback/media/{self.tokens[0]}/episode.mkv'
                    next_url = f'/api/playback/media/{self.tokens[1]}/episode.mkv'
                    with mock.patch.object(sleep, 'sleeping', return_value=False):
                        response = client.get(url, headers={'Range': 'bytes=0-4'})
                        self.assertEqual(206, response.status_code)
                        self.assertEqual(b'first', response.content)
                    with mock.patch.object(sleep, 'sleeping', return_value=True):
                        self.assertEqual(200, client.head(url).status_code)
                        response = client.get(url, headers={'Range': 'bytes=5-'})
                        self.assertEqual(206, response.status_code)
                        self.assertEqual(b' episode', response.content)
                        self.assertEqual(423, client.head(next_url).status_code)
                        self.assertEqual(423, client.get(next_url).status_code)
                        capabilities = client.get('/api/capabilities').raise_for_status().json()
                        self.assertFalse(capabilities['librarySleepPending'])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(2)
