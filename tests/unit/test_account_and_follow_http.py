"""Authenticated account and release-tracking workflows through the actual handler."""
import contextlib
import datetime as dt
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

import httpx

from animemachine.api import auth
from animemachine.catalog import service
from animemachine.config.policy import ConfigStore
from animemachine.integrations import ani_rss
from animemachine.torrents import runtime
from animemachine import backup


class AccountFollowHttpTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.database = self.root / 'catalog.sqlite3'
        shutil.copyfile(Path(__file__).parents[1] / 'fixtures/anime-catalog.sqlite3', self.database)
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            runtime.migrate_overlay(db)
            ani_rss.migrate(db)
        self.initial = self.root / 'initial-admin.txt'
        self.initial.write_text('ANM_ADMIN_USERNAME=admin\nANM_ADMIN_PASSWORD=old-admin-password\n', encoding='utf-8')
        patch = mock.patch.dict(os.environ, {'ANM_AUTH_ENABLED':'true','ANM_AUTH_DB':str(self.root/'auth.sqlite3'),
            'ANM_STATE_DIR':str(self.root),'ANM_ADMIN_USERNAME':'admin','ANM_ADMIN_PASSWORD':'old-admin-password',
            'ANM_BOOTSTRAP_CREDENTIAL_FILE':str(self.initial)})
        patch.start()
        self.addCleanup(patch.stop)
        locations=mock.patch.multiple(service,STATE_DIR=self.root,RUNTIME_DB=self.root/'runtime.sqlite3')
        locations.start();self.addCleanup(locations.stop)
        config = ConfigStore(self.root/'config.json', service.EXAMPLE_CONFIG)
        handler = service.make_handler(self.database, config, start_warmup=False)
        self.server = ThreadingHTTPServer(('127.0.0.1',0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, 2)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f'http://127.0.0.1:{self.server.server_port}'
        self.users = auth.Store(self.root/'auth.sqlite3', enabled=True)
        self.users.create_user('viewer','old-viewer-password','user')

    def client(self, username, password):
        client = httpx.Client(base_url=self.base, trust_env=False)
        self.addCleanup(client.close)
        result = client.post('/api/auth/login',json={'username':username,'password':password}).raise_for_status().json()
        client.headers['X-CSRF-Token'] = result['csrfToken']
        return client

    def test_damaged_schedule_keeps_jobs_and_other_pages_accessible_without_resetting_data(self):
        client = self.client('admin', 'old-admin-password')
        path = self.root / 'background.sqlite3'
        original = b'invalid database kept for diagnosis'
        path.write_bytes(original)
        response = client.get('/api/tasks')
        self.assertEqual(200, response.status_code)
        self.assertTrue(response.json()['planningUnavailable'])
        self.assertEqual([], response.json()['planned'])
        self.assertIsInstance(response.json()['items'], list)
        self.assertEqual(original, path.read_bytes())
        self.assertEqual(200, client.get('/api/health').status_code)

    def test_uploaded_torrent_is_verified_deduplicated_and_uses_existing_preview(self):
        from animemachine.torrents import download_tasks
        from unit.test_torrent_search import synthetic_torrent

        service.ensure_catalog_features(self.database)
        client = self.client('admin', 'old-admin-password')
        library = self.root / 'library'
        library.mkdir()
        config = ConfigStore(self.root / 'config.json', service.EXAMPLE_CONFIG)
        draft = config.read()
        draft['deployment']['libraryUncRoot'] = str(library)
        draft['components']['downloadClient']['submissionEnabled'] = True
        draft['download']['requireFreeSpaceCheck'] = False
        config.write(draft)
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            anime_id = db.execute('SELECT id FROM anime_work WHERE bgm_id=265').fetchone()[0]
        endpoint = f'/api/anime/{anime_id}/torrents/upload'
        headers = {'Content-Type': 'application/x-bittorrent'}
        self.assertEqual(404, client.get(endpoint).status_code)
        self.assertEqual(403, client.post(endpoint, content=b'bad', headers={**headers, 'X-CSRF-Token': ''}).status_code)
        self.assertEqual('torrent_upload_invalid', client.post(endpoint, content=b'bad', headers=headers).json()['error'])
        wrong = synthetic_torrent('Other work - 01.mkv')
        self.assertEqual('torrent_upload_work_mismatch', client.post(endpoint, content=wrong, headers=headers).json()['error'])
        correct = synthetic_torrent('[TestGroup] 新世紀エヴァンゲリオン - 01 [1080p][WEB-DL].mkv')
        result = client.post(endpoint, content=correct, headers=headers).raise_for_status().json()
        self.assertEqual(anime_id, result['animeId'])
        candidate = result['candidate']
        self.assertTrue(candidate['targetPending'])
        hash_value = candidate['infoHash']
        duplicate = client.post(endpoint, content=correct, headers=headers).raise_for_status().json()
        self.assertEqual(hash_value, duplicate['candidate']['infoHash'])
        self.assertEqual(1, len(list((self.root / 'torrent-search' / '265').glob('*.torrent'))))
        body = {'animeIds': [anime_id], 'torrentSelections': {str(anime_id): hash_value}, 'singleTorrent': True,
                'policyOverrides': {str(anime_id): 'torrent:' + hash_value}}
        plan = client.post('/api/plans', json=body).raise_for_status().json()
        self.assertEqual(1, plan['taskCount'])
        self.assertEqual(hash_value, plan['jobs'][0]['infoHash'])
        self.assertEqual([], list(library.iterdir()))
        runtime.stage_plan_submission(self.database, plan['planId'], self.root / 'staged.json')
        runtime.finish_plan_submission(self.database, plan['planId'], success=True)
        job = plan['jobs'][0]
        task = {'hash': hash_value, 'state': 'pausedDL', 'save_path': job['savePath'], 'progress': .2,
                'category': draft['components']['downloadClient']['category'], 'tags': ','.join(job['tags']), 'auto_tmm': False}
        files = [{'index': f['index'], 'size': f['length'], 'name': f['newPath'] if f['selected'] else f['oldPath'],
                  'priority': int(f['selected']), 'progress': .2 if f['selected'] else 0} for f in job['files']]
        remote = mock.Mock()
        confirmation = []
        def get_json(route, fields):
            if route == 'torrents/info':
                self.assertEqual(hash_value, fields['hashes'])
                if remote.post.called:
                    confirmation.append(1)
                    if len(confirmation) == 3:
                        task['state'] = 'stalledDL'
                return [dict(task)]
            self.assertEqual('torrents/files', route)
            return files
        remote.get_json.side_effect = get_json
        remote.request.side_effect = lambda route, **_kwargs: '2.8.19' if route == 'app/webapiVersion' else 'v4.6.7'
        start = '/api/torrent-downloads/start'
        payload = {'hashes': [hash_value]}
        self.assertEqual(403, client.post(start, json=payload, headers={'X-CSRF-Token': ''}).status_code)
        self.assertEqual('torrent_start_selection_invalid', client.post(start, json={'hashes': ['all']}).json()['error'])
        with mock.patch.object(download_tasks, 'client_for', return_value=remote):
            live = client.get(f'/api/anime/{anime_id}/torrent-downloads').raise_for_status().json()['items']
            self.assertEqual('paused', live[0]['state'])
            bogus = 'f'*40
            self.assertEqual('torrent_start_unverified', client.post(start, json={'hashes': [bogus]}).json()['items'][0]['error'])
            task['save_path'] += '/changed'
            self.assertEqual('torrent_start_changed', client.post(start, json=payload).json()['items'][0]['error'])
            task['save_path'] = job['savePath']
            now = dt.datetime.now().astimezone()
            draft['library']['sleep'] = {'enabled': True, 'start': (now-dt.timedelta(hours=1)).strftime('%H:%M'),
                                         'end': (now+dt.timedelta(hours=1)).strftime('%H:%M')}
            config.write(draft)
            self.assertEqual('local_library_sleeping', client.post(start, json=payload).json()['error'])
            remote.post.assert_not_called()
            outcome = client.post(start, json={**payload, 'wakeLibrary': True}).raise_for_status().json()
            self.assertEqual([{'infoHash': hash_value, 'state': 'waiting'}], outcome['items'])
            self.assertEqual(3, len(confirmation))
            self.assertTrue(config.read()['library']['sleep']['enabled'])
            self.assertEqual('waiting', client.post(start, json=payload).raise_for_status().json()['items'][0]['state'])
            remote.post.assert_called_once_with('torrents/resume', {'hashes': hash_value})

    def test_cached_torrent_during_library_sleep_can_be_previewed_after_waking(self):
        from animemachine.torrents import mapper, scanner
        from unit.test_torrent_search import synthetic_torrent

        service.ensure_catalog_features(self.database)
        client = self.client('admin', 'old-admin-password')
        library = self.root / 'library'
        library.mkdir()
        cache = self.root / 'search-cache'
        cache.mkdir()
        release = '[TestGroup] 新世紀エヴァンゲリオン - 01 [1080p][WEB-DL]'
        (cache / f'{release}.torrent').write_bytes(synthetic_torrent(f'{release}.mkv'))
        source = self.root / 'runtime.sqlite3'
        with mock.patch.object(sys, 'argv', ['scanner', str(cache), '--db', str(source), '--config',
                                             str(service.EXAMPLE_CONFIG), '--search-cache']):
            self.assertEqual(0, scanner.main())
        with contextlib.closing(sqlite3.connect(source)) as db:
            info_hash = db.execute('SELECT info_hash FROM torrent').fetchone()[0]
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            anime_id = db.execute('SELECT id FROM anime_work WHERE bgm_id=265').fetchone()[0]
        config = ConfigStore(self.root / 'config.json', service.EXAMPLE_CONFIG)
        draft = config.read()
        draft['deployment']['libraryUncRoot'] = str(library)
        now = dt.datetime.now().astimezone()
        draft['components']['downloadClient']['submissionEnabled'] = True
        draft['download']['requireFreeSpaceCheck'] = False
        draft['library']['sleep'] = {'enabled': True, 'start': (now-dt.timedelta(hours=1)).strftime('%H:%M'),
                                     'end': (now+dt.timedelta(hours=1)).strftime('%H:%M')}
        config.write(draft)
        request = {'animeIds': [anime_id], 'torrentSelections': {str(anime_id): info_hash}}
        override = {**request, 'policyOverrides': {str(anime_id): f'torrent:{info_hash}'}}
        with mock.patch.object(mapper.library_layout, 'ExistingPathIndex', side_effect=AssertionError('read sleeping library')):
            identified = mapper.identify_search_candidates(self.database, source, config.read(), anime_id, {info_hash})
            self.assertEqual({info_hash}, identified)
            self.assertEqual(1, runtime.publish_search_results(self.database, source, anime_id, 265, {info_hash}, identified=identified))
            item = client.get(f'/api/anime/{anime_id}').raise_for_status().json()['torrents'][0]
            self.assertTrue(item['targetPending'])
            self.assertTrue(item['canOverride'])
            self.assertFalse(item['eligible'])
            self.assertEqual('resource_group_disabled', item['eligibilityReason'])
            self.assertEqual('torrent_selection_unavailable', client.post('/api/plans', json=request).json()['error'])
            self.assertEqual('local_library_sleeping', client.post('/api/plans', json=override).json()['error'])
            with contextlib.closing(sqlite3.connect(self.database)) as db:
                remote_id = db.execute('SELECT id FROM anime_work WHERE id<>? LIMIT 1', (anime_id,)).fetchone()[0]
            remote_job = {'animeId': remote_id, 'title': 'Ani-RSS title', 'selectedBytes': 0}
            mixed = {**override, 'animeIds': [anime_id, remote_id]}
            with mock.patch.object(ani_rss, 'partition_plan', return_value=(dict(override), [remote_job])):
                partial = client.post('/api/plans', json=mixed).raise_for_status().json()
            self.assertEqual([remote_job], partial['aniRssJobs'])
            self.assertEqual([], partial['jobs'])
            self.assertEqual(1, partial['taskCount'])
            self.assertEqual(anime_id, partial['skippedWorks'][0]['id'])
            self.assertEqual('local_library_sleeping', partial['skippedWorks'][0]['reason'])
        self.assertEqual([], list(library.iterdir()))
        awake = client.post('/api/plans', json={**override, 'wakeLibrary': True}).raise_for_status().json()
        self.assertEqual(1, awake['taskCount'])
        endpoint = f"/api/plans/{awake['planId']}"
        self.assertEqual('local_library_sleeping', client.post(endpoint + '/submit', json={'confirmStopped': True}).json()['error'])
        native_run = subprocess.run
        calls = []
        def reject_in_worker(command, *args, **kwargs):
            if 'animemachine.torrents.submit' not in command:
                return native_run(command, *args, **kwargs)
            calls.append(command)
            return subprocess.CompletedProcess(command, 3, '', 'qbittorrent_unreachable\n')
        with mock.patch.object(subprocess, 'run', side_effect=reject_in_worker):
            response = client.post(endpoint + '/submit', json={'confirmStopped': True, 'wakeLibrary': True})
            self.assertEqual(202, response.status_code, response.json())
            self.assertEqual('submitting', response.json()['state'])
            for _ in range(40):
                outcome = client.get(endpoint).raise_for_status().json()
                if outcome['state'] != 'submitting':
                    break
                threading.Event().wait(.025)
        self.assertEqual('retry', outcome['state'])
        self.assertEqual('qbittorrent_unreachable', outcome['error'])
        self.assertEqual(1, len(calls))
        self.assertIn('--wake-library-once', calls[0])
        self.assertEqual([], runtime.recoverable_plan_submissions(self.database))
        self.assertTrue(config.read()['library']['sleep']['enabled'])
        from animemachine.storage.sleep import sleeping_path
        self.assertTrue(sleeping_path(library, config.read()))
        draft['library']['sleep']['enabled'] = False
        config.write(draft)
        plan = client.post('/api/plans', json=override).raise_for_status().json()
        self.assertEqual(1, plan['taskCount'])
        self.assertEqual(info_hash, plan['jobs'][0]['infoHash'])
        self.assertTrue(plan['jobs'][0]['policyOverride'])
        self.assertEqual(['resource_group_disabled'], plan['jobs'][0]['policyReasons'])
        self.assertEqual([], list(library.iterdir()))

    def test_foreground_query_retains_priority_after_timer_and_releases_on_failure(self):
        client = self.client('admin', 'old-admin-password')
        budget = self.server.RequestHandlerClass.background_budget
        for fail in (False, True):
            def query(*_args, **_kwargs):
                with mock.patch.object(service.time, 'monotonic', return_value=10**30):
                    self.assertTrue(budget.interactive())
                if fail:
                    raise ValueError('query rejected')
                return {'items': []}
            with mock.patch.object(service, 'query_catalog', side_effect=query):
                response = client.get('/api/anime')
            self.assertEqual(400 if fail else 200, response.status_code)
            with mock.patch.object(service.time, 'monotonic', return_value=10**30):
                self.assertFalse(budget.interactive())

    def test_saving_display_preferences_keeps_live_network_pools(self):
        client = self.client('admin', 'old-admin-password')
        config = client.get('/api/config').json()
        config.setdefault('ui', {})['language'] = 'en'
        with mock.patch.object(service.transport, 'reset') as reset:
            self.assertEqual(200, client.post('/api/settings', json={'config': config}).status_code)
            self.assertEqual(200, client.put('/api/config', json=config).status_code)
            reset.assert_not_called()
            config['components']['downloadClient']['endpoint'] = 'http://127.0.0.1:9999'
            self.assertEqual(200, client.put('/api/config', json=config).status_code)
            reset.assert_called_once()

    def test_connection_changes_wait_for_library_organization(self):
        from animemachine.library import migration
        client=self.client('admin','old-admin-password')
        config=ConfigStore(self.root/'config.json',service.EXAMPLE_CONFIG)
        before=config.read()
        import copy
        draft=copy.deepcopy(before)
        draft['deployment']['libraryUncRoot']=str(self.root/'Another Library')
        store=migration.Store(self.root/'library-migration.sqlite3')
        with store._lease(Path(before['deployment']['libraryUncRoot'])):
            result=client.post('/api/settings',json={'config':draft})
            self.assertEqual(400,result.status_code)
            self.assertEqual('migration_busy',result.json()['error'])
            self.assertEqual(before['deployment'],config.read()['deployment'])

    def test_both_roles_change_password_with_csrf_and_keep_current_session(self):
        for username, old in [('admin','old-admin-password'),('viewer','old-viewer-password')]:
            with self.subTest(username=username):
                client = self.client(username, old)
                other = self.client(username, old)
                body = {'currentPassword':old,'newPassword':'new-account-password'}
                self.assertEqual(403, client.post('/api/auth/password', json=body, headers={'X-CSRF-Token':''}).status_code)
                wrong = client.post('/api/auth/password', json={**body,'currentPassword':'wrong'})
                self.assertEqual('current_password_incorrect',wrong.json()['error'])
                self.assertEqual(200,client.post('/api/auth/password',json=body).status_code)
                self.assertEqual(200,client.get('/api/auth/session').status_code)
                self.assertEqual(401,other.get('/api/auth/session').status_code)
                self.assertIsNone(self.users.login(username,old))
                self.assertIsNotNone(self.users.login(username,'new-account-password'))
        self.assertFalse(self.initial.exists())

    def test_notice_and_maintenance_actions_enforce_account_and_admin_boundaries(self):
        admin=self.client('admin','old-admin-password')
        viewer=self.client('viewer','old-viewer-password')
        self.assertFalse(admin.get('/api/auth/notice').json()['accepted'])
        self.assertEqual(403,admin.post('/api/auth/notice',json={'accepted':True},headers={'X-CSRF-Token':''}).status_code)
        self.assertEqual(400,admin.post('/api/auth/notice',json={'accepted':True}).status_code)
        with contextlib.closing(sqlite3.connect(self.users.path)) as db,db:
            db.execute('UPDATE usage_notice SET shown_at=shown_at-6 WHERE user_id=1')
        self.assertTrue(admin.post('/api/auth/notice',json={'accepted':True}).raise_for_status().json()['accepted'])
        self.assertFalse(viewer.get('/api/auth/notice').json()['accepted'])
        for path in ('/api/tasks','/api/backup','/api/backup/status','/api/library/corrections','/api/library/migration','/api/library/editions','/api/library/review'):
            self.assertEqual(403,viewer.get(path).status_code,path)
        for path in ('/api/tasks/retry','/api/backup/preview','/api/backup/restore','/api/library/corrections','/api/library/migration','/api/library/editions'):
            self.assertEqual(403,viewer.post(path,json={}).status_code,path)
        self.assertEqual(200,admin.get('/api/tasks').status_code)
        self.assertEqual(409,admin.post('/api/tasks/retry',json={'id':[]}).status_code)
        raw=admin.get('/api/backup').raise_for_status().content
        self.assertEqual({'accounts','viewing','follows'},set(backup.read_package(raw)['stores']))
        self.assertEqual(400,admin.post('/api/backup/preview',content=b'invalid').status_code)
        preview=admin.post('/api/backup/preview',content=raw).raise_for_status().json()
        self.assertEqual(2,preview['users'])
        result=admin.post('/api/backup/restore',json={'token':preview['token'],'confirm':True})
        self.assertEqual(409,result.status_code)
        self.assertEqual('backup_restart_unavailable',result.json()['error'])
        self.assertFalse(backup.pending(self.root))

    def test_release_tracking_is_account_scoped_and_stale_edits_conflict(self):
        admin = self.client('admin','old-admin-password')
        viewer = self.client('viewer','old-viewer-password')
        with contextlib.closing(sqlite3.connect(self.database)) as db:
            identity = db.execute('SELECT id,bgm_id FROM anime_work ORDER BY id LIMIT 1').fetchone()
        path = f'/api/anime/{identity[0]}/follow'
        body = {'mode':'serial','revision':0,'groups':{'kirara-fantasia':['Baha']}}
        self.assertEqual(202,viewer.post(path,json=body).status_code)
        self.assertEqual(409,viewer.post(path,json=body).status_code)
        self.assertEqual([],admin.get('/api/follows').json()['items'])
        record = viewer.get('/api/follows').json()['items'][0]
        self.assertEqual(identity[1],record['bgmId'])
        detail = viewer.get(f'/api/anime/{identity[0]}').raise_for_status().json()
        self.assertEqual('pending',detail['follows'][0]['state'])
        self.assertEqual(200,viewer.post(path,json={'mode':'serial','cancel':True,'revision':1}).status_code)
        self.assertEqual('cancelled',viewer.get('/api/follows').json()['items'][0]['state'])
        for mode in [[],None,True,'invalid']:
            self.assertEqual(400,viewer.post(path,json={**body,'mode':mode}).status_code)

    def test_connection_path_feedback_reuses_cached_read_only_health_and_is_admin_only(self):
        admin = self.client('admin', 'old-admin-password')
        viewer = self.client('viewer', 'old-viewer-password')
        storage = {'library': {'path': '/Library', 'state': 'sleeping', 'access': 'rw'}}
        with mock.patch.object(service.storage_preflight, 'check_config', return_value=storage) as check:
            first = admin.get('/api/system/health').raise_for_status().json()
            second = admin.get('/api/system/health').raise_for_status().json()
            self.assertEqual(storage, first['storage'])
            self.assertEqual(storage, second['storage'])
            check.assert_called_once()
            self.assertFalse(check.call_args.kwargs.get('verify_write', False))
            self.assertEqual(403, viewer.get('/api/system/health').status_code)

    def test_health_separates_expected_idle_states_from_unavailable_storage(self):
        admin = self.client('admin', 'old-admin-password')
        with mock.patch.object(service.network_diagnostics, 'snapshot', return_value={'items':[]}), \
                mock.patch.object(service.network_connectivity, 'is_offline', return_value=False), \
                mock.patch.object(service.ani_rss, 'state', return_value={'connection_state':'unconfigured','credentialConfigured':False}), \
                mock.patch.object(service.storage_preflight, 'check_config', return_value={'library':{'state':'not_configured'}}):
            payload = admin.get('/api/system/health').raise_for_status().json()
        self.assertEqual('normal',payload['status'])
        items = {item['id']:item for item in payload['items']}
        for name in ('network','aniRss','qbittorrent','storage'):
            self.assertEqual('info',items[name]['status'],name)
        self.server.RequestHandlerClass.set_runtime_health('qbittorrent',status='info',detail='unknown')
        with mock.patch.object(service.storage_preflight, 'check_config', return_value={'library':{'state':'share_not_found'}}):
            payload = admin.get('/api/system/health').raise_for_status().json()
        self.assertEqual('info',next(item for item in payload['items'] if item['id']=='storage')['status'])
        with contextlib.closing(sqlite3.connect(self.database)) as db, db:
            db.execute("""INSERT INTO external_media_file(source_id,absolute_path,size,mtime_ns,anime_id,
                match_state,title_hint,evidence_json,last_seen_at) VALUES('local:test','/Library/Show/01.mkv',1,1,1,
                'verified','Show','{}','2026-11-07')""")
        self.server.RequestHandlerClass.set_runtime_health('qbittorrent',status='info',detail='unknown')
        with mock.patch.object(service.storage_preflight, 'check_config', return_value={'library':{'state':'share_not_found'}}):
            payload = admin.get('/api/system/health').raise_for_status().json()
        self.assertEqual('warning',next(item for item in payload['items'] if item['id']=='storage')['status'])
        self.server.RequestHandlerClass.set_runtime_health('qbittorrent',status='info',detail='unknown')
        with mock.patch.object(service.storage_preflight, 'check_config', return_value={'library':{'state':'permission_denied'}}):
            payload = admin.get('/api/system/health').raise_for_status().json()
        self.assertEqual('warning',next(item for item in payload['items'] if item['id']=='storage')['status'])
