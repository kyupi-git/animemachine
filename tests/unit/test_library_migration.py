from __future__ import annotations

import contextlib
import errno
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from animemachine.library import migration
from animemachine.integrations import viewing,relocation


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base=Path(self.temp.name)
        self.root=self.base/'Library 日本語 & space'
        self.root.mkdir()
        self.config={'deployment':{'libraryUncRoot':str(self.root)}}
        self.db=self.base/'catalog.sqlite3'
        with contextlib.closing(sqlite3.connect(self.db)) as db,db:
            db.execute('CREATE TABLE anime_work(id INTEGER PRIMARY KEY,bgm_id INTEGER UNIQUE)')
            db.executemany('INSERT INTO anime_work VALUES(?,?)',[(1,899),(2,123)])
        self.store=migration.Store(self.base/'state/migrations.sqlite3')

    def file(self,relative,content=b'media'):
        path=self.root/relative
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(content)
        return path

    def prepare(self,source,target,**options):
        return self.store.prepare(self.db,self.config,[{'source':str(source),'target':str(target),'bgmId':899,**options}])

    def test_ani_owned_directory_without_qbt_is_retained_until_paths_can_be_verified(self):
        source = self.file('Ani-owned/Show - 01.mkv')
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            db.executescript('''CREATE TABLE runtime_work(anime_id INTEGER,target_unc TEXT);
                CREATE TABLE ani_rss_subscription(anime_id INTEGER,deleted_at TEXT);''')
            db.execute('INSERT INTO runtime_work VALUES(1,?)', (str(source.parent),))
            db.execute('INSERT INTO ani_rss_subscription VALUES(1,NULL)')
        with self.assertRaisesRegex(ValueError, 'migration_downloader_uses_path'):
            self.prepare(source.parent, self.root / 'Organized')
        copied = self.prepare(source.parent, self.root / 'Organized', operation='copy')
        self.store.execute(copied['planId'], copied['digest'], self.db, self.config)
        self.assertTrue(source.is_file())
        self.assertEqual(b'media', (self.root / 'Organized' / source.name).read_bytes())

    def test_merge_preserves_unique_files_and_updates_playable_identity(self):
        source=self.file('Old/1001-1100/[Group] Conan - 1001.mkv')
        prior=self.file('New/1001-1100/[Group] Conan - 1000.mkv',b'prior')
        plan=self.prepare(self.root/'Old',self.root/'New')
        result=self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertEqual('complete',result['state'])
        self.assertEqual(b'prior',prior.read_bytes())
        target=self.root/'New/1001-1100'/source.name
        self.assertEqual(b'media',target.read_bytes())
        self.assertFalse(source.exists())
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            self.assertEqual((str(target),1,1001),db.execute('SELECT absolute_path,anime_id,episode_number FROM external_media_file').fetchone())
            self.assertEqual('move',db.execute('SELECT operation FROM library_history_event').fetchone()[0])

    def indexes(self,source,target=None):
        self.operational=self.base/'state/runtime.sqlite3'
        self.store=migration.Store(self.store.path,runtime_db=self.operational)
        with contextlib.closing(sqlite3.connect(self.db)) as db,db:
            db.executescript('''CREATE TABLE runtime_work(private_work_id INTEGER PRIMARY KEY,anime_id INTEGER,target_unc TEXT UNIQUE,directory_name TEXT,updated_at TEXT);
                CREATE TABLE runtime_torrent_work(info_hash TEXT,private_work_id INTEGER,anime_id INTEGER,PRIMARY KEY(info_hash,private_work_id));
                CREATE TABLE runtime_asset(asset_id INTEGER PRIMARY KEY,final_path TEXT UNIQUE,owner_path TEXT);
                CREATE TABLE runtime_local_file(owner_path TEXT,absolute_path TEXT,size INTEGER,file_kind TEXT,mtime REAL,PRIMARY KEY(owner_path,absolute_path));
                CREATE TABLE runtime_file_map(info_hash TEXT,file_index INTEGER,target_relative_path TEXT,PRIMARY KEY(info_hash,file_index));''')
            db.execute('INSERT INTO runtime_work VALUES(10,1,?,?,?)',(str(source.parent),source.parent.name,'original'))
            db.execute("INSERT INTO runtime_torrent_work VALUES('hash',10,1)")
            db.execute('INSERT INTO runtime_asset VALUES(1,?,?)',(str(source),str(source.parent)))
            db.execute("INSERT INTO runtime_local_file VALUES(?,?,5,'main_video',1)",(str(source.parent),str(source)))
            db.execute("INSERT INTO runtime_file_map VALUES('hash',0,?)",(str(source.relative_to(self.root)),))
            if target:
                db.execute('INSERT INTO runtime_work VALUES(20,1,?,?,?)',(str(target),target.name,'destination'))
        with contextlib.closing(sqlite3.connect(self.operational)) as db,db:
            db.executescript('''CREATE TABLE anime_work(work_id INTEGER PRIMARY KEY,target_unc TEXT UNIQUE,directory_name TEXT,evidence_json TEXT);
                CREATE TABLE torrent_work(info_hash TEXT,work_id INTEGER,PRIMARY KEY(info_hash,work_id));
                CREATE TABLE asset_provenance(asset_id INTEGER PRIMARY KEY,final_path TEXT UNIQUE,owner_path TEXT);
                CREATE TABLE file_map(info_hash TEXT,file_index INTEGER,target_relative_path TEXT,PRIMARY KEY(info_hash,file_index));
                CREATE TABLE catalog_meta(key TEXT PRIMARY KEY,value TEXT,updated_at TEXT);''')
            db.execute('INSERT INTO anime_work VALUES(10,?,?,?)',(str(source.parent),source.parent.name,'{"bangumiSubjectId":899}'))
            db.execute("INSERT INTO torrent_work VALUES('hash',10)")
            db.execute('INSERT INTO asset_provenance VALUES(1,?,?)',(str(source),str(source.parent)))
            db.execute("INSERT INTO file_map VALUES('hash',0,?)",(str(source.relative_to(self.root)),))
            if target:
                db.execute('INSERT INTO anime_work VALUES(20,?,?,?)',(str(target),target.name,'{"bangumiSubjectId":899}'))

    def test_rename_updates_both_indexes_and_undo_restores_owner_and_file_paths(self):
        source=self.file('Old/Show - 01.mkv')
        self.indexes(source)
        target=self.root/'New'
        plan=self.prepare(source.parent,target)
        self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        for path,table,file_table in [(self.db,'runtime_work','runtime_asset'),(self.operational,'anime_work','asset_provenance')]:
            with contextlib.closing(sqlite3.connect(path)) as db:
                self.assertEqual(str(target),db.execute(f'SELECT target_unc FROM {table}').fetchone()[0])
                self.assertEqual((str(target/source.name),str(target)),db.execute(f'SELECT final_path,owner_path FROM {file_table}').fetchone())
        reopened=migration.Store(self.store.path,runtime_db=self.operational)
        reopened.rollback(plan['planId'],plan['digest'],self.db,self.config)
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            self.assertEqual((str(source.parent),str(source)),db.execute('SELECT owner_path,absolute_path FROM runtime_local_file').fetchone())
        for path,table,file_table in [(self.db,'runtime_work','runtime_asset'),(self.operational,'anime_work','asset_provenance')]:
            with contextlib.closing(sqlite3.connect(path)) as db:
                self.assertEqual(str(source.parent),db.execute(f'SELECT target_unc FROM {table}').fetchone()[0])
                self.assertEqual((str(source),str(source.parent)),db.execute(f'SELECT final_path,owner_path FROM {file_table}').fetchone())
                mapping='file_map' if path==self.operational else 'runtime_file_map'
                self.assertEqual(str(source.relative_to(self.root)),db.execute(f'SELECT target_relative_path FROM {mapping}').fetchone()[0])

    def test_merge_undo_restores_only_affected_work_and_links(self):
        source=self.file('Old/Show - 01.mkv')
        target=self.file('New/Show - 02.mkv',b'keep').parent
        self.indexes(source,target)
        plan=self.prepare(source.parent,target)
        self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        for path,table,links,id_column in [(self.db,'runtime_work','runtime_torrent_work','private_work_id'),(self.operational,'anime_work','torrent_work','work_id')]:
            with contextlib.closing(sqlite3.connect(path)) as db,db:
                self.assertEqual([(20,)],db.execute(f'SELECT {id_column} FROM {table}').fetchall())
                self.assertEqual(20,db.execute(f'SELECT {id_column} FROM {links}').fetchone()[0])
                db.execute(f'UPDATE {table} SET directory_name=? WHERE {id_column}=20',('unrelated later title',))
        self.store.rollback(plan['planId'],plan['digest'],self.db,self.config)
        for path,table,links,id_column in [(self.db,'runtime_work','runtime_torrent_work','private_work_id'),(self.operational,'anime_work','torrent_work','work_id')]:
            with contextlib.closing(sqlite3.connect(path)) as db:
                self.assertEqual(2,db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0])
                self.assertEqual(10,db.execute(f'SELECT {id_column} FROM {links}').fetchone()[0])
                self.assertEqual('unrelated later title',db.execute(f'SELECT directory_name FROM {table} WHERE {id_column}=20').fetchone()[0])
        self.assertTrue((target/'Show - 02.mkv').exists())

    def test_index_publication_interruption_replays_without_repeating_file_moves(self):
        source=self.file('Old/Show - 01.mkv')
        self.indexes(source)
        plan=self.prepare(source.parent,self.root/'New')
        publish=self.store._publish_scopes
        def interrupted(*args,**kwargs):
            if not kwargs.get('validate_only'):
                raise OSError('interrupted before scope publication')
            return publish(*args,**kwargs)
        with mock.patch.object(self.store,'_publish_scopes',side_effect=interrupted),self.assertRaises(OSError):
            self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertFalse(source.exists())
        self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        with contextlib.closing(sqlite3.connect(self.operational)) as db:
            self.assertEqual(str(self.root/'New'),db.execute('SELECT target_unc FROM anime_work').fetchone()[0])

    def test_later_owner_change_blocks_undo_before_any_file_is_moved(self):
        source=self.file('Old/Show - 01.mkv')
        self.indexes(source)
        plan=self.prepare(source.parent,self.root/'New')
        self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        with contextlib.closing(sqlite3.connect(self.operational)) as db,db:
            db.execute("UPDATE anime_work SET target_unc='a later independent location'")
        with self.assertRaisesRegex(ValueError,'index_changed'):
            self.store.rollback(plan['planId'],plan['digest'],self.db,self.config)
        self.assertFalse(source.exists())
        self.assertTrue((self.root/'New'/source.name).exists())

    def test_verified_move_keeps_account_positions_without_touching_manual_resets(self):
        source=self.file('Old/Show - 01.mkv')
        anchors=viewing.Store(self.base/'state/viewing.sqlite3')
        self.store.viewing_store=anchors
        old_key=migration.hashlib.sha256(f'local:{source}:5'.encode()).hexdigest()
        anchors.started(1,899,1,0,1,'potplayer',position_ms=123000,duration_ms=140000,media_key=old_key)
        anchors.correct(2,899,1,0)
        plan=self.prepare(source.parent,self.root/'New')
        self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertEqual(123000,anchors.get(1,899)['positionMs'])
        self.assertNotEqual(old_key,anchors.get(1,899)['mediaKey'])
        self.assertEqual('',anchors.get(2,899)['mediaKey'])
        self.store.rollback(plan['planId'],plan['digest'],self.db,self.config)
        self.assertEqual(old_key,anchors.get(1,899)['mediaKey'])

    def downloader(self,source):
        self.indexes(source)
        self.config['deployment']['qbtLibraryRoot']=str(self.root)
        with contextlib.closing(sqlite3.connect(self.db)) as db,db:
            db.execute('CREATE TABLE runtime_submission(info_hash TEXT PRIMARY KEY,qbt_state TEXT,qbt_save_path TEXT)')
            db.execute("INSERT INTO runtime_submission VALUES(?,'uploading',?)",('a'*40,str(source.parent)))
            db.execute("UPDATE runtime_torrent_work SET info_hash=?",('a'*40,))
        import copy
        class Client:
            def __init__(client):
                client.current={'hash':'a'*40,'save_path':str(source.parent),'auto_tmm':False,'state':'uploading','progress':1}
                client.calls=[]
                client.verify_ok=True
                client.clock=0.0
                client.delayed_reads=0
                client.pending_reads=0
                client.recover_on_recheck=0
            def get_json(client,path,fields):
                if path=='torrents/info':
                    if client.pending_reads:
                        client.pending_reads-=1
                        if not client.pending_reads:
                            client.current.update(state='stoppedUP',progress=1)
                    return [copy.deepcopy(client.current)]
                if path=='torrents/files':
                    return [{'index':0,'name':source.name,'size':5}]
                raise AssertionError(path)
            def request(client,path,*,method):
                return 'v5.2.3'
            def post(client,path,fields):
                client.calls.append(path)
                if path=='torrents/stop':
                    client.current['state']='stoppedUP'
                elif path=='torrents/start':
                    client.current['state']='uploading'
                elif path=='torrents/setLocation':
                    self.assertFalse((Path(client.current['save_path'])/source.name).exists())
                    self.assertEqual(b'media',(Path(fields['location'])/source.name).read_bytes())
                    client.current['save_path']=fields['location']
                elif path=='torrents/recheck':
                    verified=client.verify_ok or bool(client.recover_on_recheck and client.calls.count('torrents/recheck')>=client.recover_on_recheck)
                    client.current.update(state='stoppedUP' if verified else 'stoppedDL',progress=1 if verified else 0)
                    if client.delayed_reads:
                        client.current.update(state='stoppedDL',progress=0)
                        client.pending_reads=client.delayed_reads
                else:
                    raise AssertionError(path)
        client=Client()
        def wait(seconds):
            client.clock+=seconds
        patch=mock.patch.object(migration.managed_migration,'_adapter',return_value=relocation.QbtTitle(client,wait=wait,clock=lambda:client.clock))
        patch.start();self.addCleanup(patch.stop)
        return client

    def test_managed_complete_job_is_paused_relinked_and_resumed_with_undo(self):
        source=self.file('Old/Show - 01.mkv')
        client=self.downloader(source)
        plan=self.prepare(source.parent,self.root/'New')
        self.assertEqual(1,len(plan['managed']))
        self.assertNotIn('managed',migration.public_plan(plan))
        self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertEqual(str(self.root/'New'),client.current['save_path'])
        self.assertEqual('uploading',client.current['state'])
        self.assertEqual(['torrents/stop','torrents/setLocation','torrents/recheck','torrents/start'],client.calls)
        self.store.rollback(plan['planId'],plan['digest'],self.db,self.config)
        self.assertEqual(str(source.parent),client.current['save_path'])
        self.assertTrue(source.exists())
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(str(source.parent),db.execute('SELECT qbt_save_path FROM runtime_submission').fetchone()[0])

    def subscription(self, source, downloader):
        import copy
        self.config['components'] = {'downloadClient': {'endpoint': 'http://qbt.test:8080'},
                                     'aniRss': {'endpoint': 'http://ani.test:7789'}}
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            db.execute('CREATE TABLE ani_rss_subscription(remote_id TEXT,anime_id INTEGER,deleted_at TEXT)')
            db.execute("INSERT INTO ani_rss_subscription VALUES('ani1',1,NULL)")
        class Client:
            def __init__(client):
                client.item = {'id': 'ani1', 'bgmUrl': 'https://bgm.tv/subject/899', 'title': 'Synthetic',
                               'url': 'https://example.invalid/rss', 'enable': True, 'currentEpisodeNumber': 1,
                               'customDownloadPath': False, 'customDownloadPathTemplate': ''}
                client.settings = {'downloadToolType': 'qBittorrent', 'downloadToolHost': 'http://qbt.test:8080',
                                   'rename': False, 'delete': False}
                client.others = []
                client.calls = []
                client.interrupt = False
            def subscriptions(client):
                return copy.deepcopy([client.item, *client.others])
            def call(client, path, **options):
                if path == 'config':
                    return copy.deepcopy(client.settings)
                if path == 'downloadPath':
                    body = options['body']
                    return {'downloadPath': body['customDownloadPathTemplate'] if body.get('customDownloadPath') else str(source.parent)}
                if path == 'setAni':
                    self.assertEqual({'move': 'false'}, options['params'])
                    value = options['body']
                    client.calls.append(copy.deepcopy(value))
                    client.item = copy.deepcopy(value)
                    if value.get('customDownloadPath') and client.interrupt:
                        client.interrupt = False
                        raise OSError('reply lost after subscription path update')
                    return None
                raise AssertionError(path)
        client = Client()
        patch = mock.patch.object(migration.managed_migration, '_ani_adapter', return_value=relocation.AniTitle(client))
        patch.start()
        self.addCleanup(patch.stop)
        return client

    def test_ani_and_qbt_verified_ownership_moves_and_undoes_both_per_title_paths(self):
        source = self.file('Old/Show - 01.mkv')
        downloader = self.downloader(source)
        ani = self.subscription(source, downloader)
        plan = self.prepare(source.parent, self.root / 'New')
        self.assertEqual(1, len(plan['managed'][0]['subscriptions']))
        self.store.execute(plan['planId'], plan['digest'], self.db, self.config)
        self.assertEqual(str(self.root / 'New'), ani.item['customDownloadPathTemplate'])
        self.assertTrue(ani.item['enable'])
        self.assertFalse(ani.calls[0]['enable'])
        self.assertEqual('uploading', downloader.current['state'])
        self.store.rollback(plan['planId'], plan['digest'], self.db, self.config)
        self.assertFalse(ani.item['customDownloadPath'])
        self.assertEqual('', ani.item['customDownloadPathTemplate'])
        self.assertTrue(ani.item['enable'])
        self.assertTrue(source.exists())
        self.assertEqual(1, ani.item['currentEpisodeNumber'])

    def test_ani_path_rpc_interruption_recovers_from_immutable_plan_without_resuming_early(self):
        source = self.file('Old/Show - 01.mkv')
        downloader = self.downloader(source)
        ani = self.subscription(source, downloader)
        plan = self.prepare(source.parent, self.root / 'New')
        ani.interrupt = True
        with self.assertRaises(OSError):
            self.store.execute(plan['planId'], plan['digest'], self.db, self.config)
        self.assertFalse(ani.item['enable'])
        self.assertEqual('stoppedUP', downloader.current['state'])
        self.assertEqual(b'media', (self.root / 'New' / source.name).read_bytes())
        reopened = migration.Store(self.store.path, runtime_db=self.operational)
        reopened.execute(plan['planId'], plan['digest'], self.db, self.config)
        self.assertTrue(ani.item['enable'])
        self.assertEqual('uploading', downloader.current['state'])
        reopened.rollback(plan['planId'], plan['digest'], self.db, self.config)
        self.assertTrue(source.exists())

    def test_unverified_ani_ownership_or_automatic_writers_keep_files_in_place(self):
        source = self.file('Old/Show - 01.mkv')
        downloader = self.downloader(source)
        ani = self.subscription(source, downloader)
        for key, value in [('rename', True), ('delete', True), ('downloadToolHost', 'http://different.test:8080')]:
            before = ani.settings[key]
            ani.settings[key] = value
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'migration_downloader_uses_path'):
                self.prepare(source.parent, self.root / 'New')
            ani.settings[key] = before
        ani.others = [{'id': 'shared', 'bgmUrl': 'https://bgm.tv/subject/123', 'enable': True,
                       'customDownloadPath': True, 'customDownloadPathTemplate': str(source.parent)}]
        with self.assertRaisesRegex(ValueError, 'migration_downloader_uses_path'):
            self.prepare(source.parent, self.root / 'New')
        self.assertEqual([], ani.calls)
        self.assertTrue(source.exists())

    def test_ani_previously_paused_and_changed_user_path_are_preserved(self):
        source = self.file('Old/Show - 01.mkv')
        downloader = self.downloader(source)
        ani = self.subscription(source, downloader)
        ani.item['enable'] = False
        plan = self.prepare(source.parent, self.root / 'New')
        self.store.execute(plan['planId'], plan['digest'], self.db, self.config)
        self.assertFalse(ani.item['enable'])
        ani.item.update(customDownloadPath=True, customDownloadPathTemplate=str(self.root / 'User change'))
        with self.assertRaisesRegex(ValueError, 'subscription_changed'):
            self.store.rollback(plan['planId'], plan['digest'], self.db, self.config)
        self.assertEqual(str(self.root / 'User change'), ani.item['customDownloadPathTemplate'])

    def test_managed_partial_failure_keeps_job_stopped_until_explicit_recovery(self):
        source=self.file('Old/Show - 01.mkv')
        client=self.downloader(source)
        plan=self.prepare(source.parent,self.root/'New')
        with mock.patch.object(migration.managed_migration,'switch',side_effect=OSError('connection lost')):
            with self.assertRaises(OSError):
                self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertEqual('stoppedUP',client.current['state'])
        self.assertTrue(self.store.get(plan['planId'])['canRollback'])
        self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertEqual('uploading',client.current['state'])
        self.assertEqual(str(self.root/'New'),client.current['save_path'])

    def test_changed_or_incomplete_job_cannot_authorize_a_move(self):
        source=self.file('Old/Show - 01.mkv')
        client=self.downloader(source)
        client.current['progress']=.5
        with self.assertRaisesRegex(ValueError,'downloader_uses_path'):
            self.prepare(source.parent,self.root/'New')
        client.current['progress']=1
        plan=self.prepare(source.parent,self.root/'New')
        client.current['auto_tmm']=True
        with self.assertRaisesRegex(ValueError,'provider_changed'):
            self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertEqual([],client.calls)
        self.assertTrue(source.exists())

    def test_paused_job_can_be_restored_when_no_file_move_succeeded(self):
        source=self.file('Old/Show - 01.mkv')
        client=self.downloader(source)
        plan=self.prepare(source.parent,self.root/'New')
        with mock.patch.object(migration,'rename_new',side_effect=PermissionError('read only')):
            with self.assertRaises(OSError):
                self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertEqual('stoppedUP',client.current['state'])
        self.store.rollback(plan['planId'],plan['digest'],self.db,self.config)
        self.assertEqual('uploading',client.current['state'])
        self.assertTrue(source.exists())

    def test_failed_downloader_verification_can_undo_files_without_starting_a_download(self):
        source=self.file('Old/Show - 01.mkv')
        client=self.downloader(source)
        client.verify_ok=False
        plan=self.prepare(source.parent,self.root/'New')
        with self.assertRaisesRegex(RuntimeError,'verification_pending'):
            self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertEqual(2,client.calls.count('torrents/recheck'))
        self.assertFalse(source.exists())
        result=self.store.rollback(plan['planId'],plan['digest'],self.db,self.config)
        self.assertTrue(source.exists())
        self.assertEqual(str(source.parent),client.current['save_path'])
        self.assertEqual('stoppedDL',client.current['state'])
        self.assertNotIn('torrents/start',client.calls)
        self.assertTrue(result['managedWarning'])
        self.assertFalse(result['canRollback'])

    def test_native_verification_may_temporarily_report_zero_progress(self):
        source=self.file('Old/Show - 01.mkv')
        client=self.downloader(source)
        client.delayed_reads=8
        plan=self.prepare(source.parent,self.root/'New')
        self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertEqual(1,client.calls.count('torrents/recheck'))
        self.assertEqual('uploading',client.current['state'])

    def test_native_storage_transition_can_use_one_corrective_check(self):
        source=self.file('Old/Show - 01.mkv')
        client=self.downloader(source)
        client.verify_ok=False
        client.recover_on_recheck=2
        plan=self.prepare(source.parent,self.root/'New')
        self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertEqual(2,client.calls.count('torrents/recheck'))
        self.assertEqual('uploading',client.current['state'])

    def test_undo_never_sweeps_up_matching_subtitles_added_after_the_move(self):
        source=self.file('Old/Show - 01.mkv')
        plan=self.prepare(source.parent,self.root/'New')
        self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        added=self.file('New/Show - 01.chs.ass',b'later user subtitle')
        self.store.rollback(plan['planId'],plan['digest'],self.db,self.config)
        self.assertTrue(added.exists())
        self.assertFalse((source.parent/added.name).exists())

    def test_partition_mixed_folder_into_independent_works(self):
        first=self.file('Mixed/TV - Ep1000.mkv',b'TV')
        second=self.file('Mixed/Film.mkv',b'film')
        plan=self.store.prepare(self.db,self.config,[
            {'source':str(first),'target':str(self.root/'TV'/first.name),'bgmId':899},
            {'source':str(second),'target':str(self.root/'Movie'/second.name),'bgmId':123}])
        self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            rows=dict(db.execute('SELECT absolute_path,anime_id FROM external_media_file'))
        self.assertEqual(1,rows[str(self.root/'TV'/first.name)])
        self.assertEqual(2,rows[str(self.root/'Movie'/second.name)])

    def test_folder_claim_excludes_unverified_main_video(self):
        from animemachine.library import external

        episode = self.file('Mixed/TV - 01.mkv')
        unknown = self.file('Mixed/Unidentified movie.mkv')
        stat = episode.stat()
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            db.executescript(external.SCHEMA)
            db.execute("""INSERT INTO external_media_file
                (source_id,absolute_path,size,mtime_ns,anime_id,match_state,title_hint,evidence_json,last_seen_at)
                VALUES ('source',?,?,?,1,'verified','TV','{}','')""", (str(episode), stat.st_size, stat.st_mtime_ns))
        with self.assertRaisesRegex(ValueError, 'migration_unverified_work_files'):
            self.prepare(episode.parent, self.root/'TV')
        plan = self.prepare(episode, self.root/'TV'/episode.name)
        self.store.execute(plan['planId'], plan['digest'], self.db, self.config)
        self.assertTrue(unknown.is_file())

    def test_download_added_after_preview_protects_unregistered_path(self):
        source = self.file('Old/TV - 01.mkv')
        target = self.root/'New'/source.name
        self.config['deployment']['qbtLibraryRoot'] = '/Downloads'
        adapter = mock.Mock()
        adapter.client.get_json.side_effect = [[], [
            {'hash': 'a'*40, 'save_path': '/Downloads/Old', 'content_path': '/Downloads/Old'},
        ]]
        adapter.files.return_value = [{'name': source.name}]
        managed = migration.managed_migration
        with mock.patch.object(managed.qbt_runtime, 'configured', return_value=True), mock.patch.object(managed, '_adapter', return_value=adapter):
            plan = self.prepare(source, target)
            with self.assertRaisesRegex(ValueError, 'migration_downloader_uses_path'):
                self.store.execute(plan['planId'], plan['digest'], self.db, self.config)
        self.assertTrue(source.is_file())
        self.assertFalse(target.exists())

    def test_single_file_move_keeps_its_subtitles_and_leaves_shared_extras(self):
        video=self.file('Mixed/Show - 01.mkv')
        subtitle=self.file('Mixed/Show - 01.chs.ass',b'subtitle')
        unrelated=self.file('Mixed/Show - 02.chs.ass',b'unrelated')
        font=self.file('Mixed/fonts/shared.ttf',b'font')
        plan=self.prepare(video,self.root/'New'/'Renamed - 01.mkv')
        self.assertEqual(2,plan['count'])
        self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertEqual(b'subtitle',(self.root/'New'/'Renamed - 01.chs.ass').read_bytes())
        self.assertFalse(subtitle.exists())
        self.assertTrue(unrelated.exists())
        self.assertTrue(font.exists())

    def test_width_correction_keeps_identity_and_payload(self):
        source=self.file('CUE!/Episode 01.mkv')
        plan=self.prepare(source.parent,self.root/'CUE！')
        self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertFalse(source.exists())
        self.assertEqual(b'media',(self.root/'CUE！'/source.name).read_bytes())

    def test_distinct_width_variant_filenames_are_both_preserved(self):
        first=self.file('Old/Show! - 01.mkv',b'first edition')
        second=self.file('Old/Show！ - 01.mkv',b'second edition')
        plan=self.prepare(first.parent,self.root/'New')
        self.assertEqual(2,plan['count'])
        self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertEqual(b'first edition',(self.root/'New'/first.name).read_bytes())
        self.assertEqual(b'second edition',(self.root/'New'/second.name).read_bytes())

    def test_a_library_accidentally_pointing_at_data_cannot_move_application_children(self):
        source=self.file('Application State/cache/Episode 01.mkv')
        self.store=migration.Store(self.root/'Application State/library-migration.sqlite3')
        with self.assertRaisesRegex(ValueError,'application_data'):
            self.prepare(source.parent,self.root/'New')
        self.assertTrue(source.exists())

    def test_file_limit_is_shared_across_all_selected_folders(self):
        first=self.file('First/Episode 01.mkv')
        second=self.file('Second/Episode 01.mkv')
        with mock.patch.object(migration,'_MAX_FILES',3),self.assertRaisesRegex(ValueError,'scope_too_large'):
            self.store.prepare(self.db,self.config,[
                {'source':str(first.parent),'target':str(self.root/'New First'),'bgmId':899},
                {'source':str(second.parent),'target':str(self.root/'New Second'),'bgmId':899}])
        self.assertTrue(first.exists())
        self.assertTrue(second.exists())
        self.assertFalse((self.root/'New First').exists())

    def test_unknown_identity_cannot_produce_an_unplayable_mapping(self):
        source=self.file('Old/Episode 01.mkv')
        with self.assertRaisesRegex(ValueError,'unknown_work'):
            self.prepare(source.parent,self.root/'New',bgmId=99999)

    def test_browse_is_bounded_and_stays_inside_the_connected_library(self):
        self.file('Old/Episode 01.mkv')
        for index in range(205):
            (self.root/f'Folder {index}').mkdir()
        first=migration.browse(self.config)
        self.assertEqual(200,len(first['items']))
        self.assertTrue(first['hasMore'])
        second=migration.browse(self.config,offset=200)
        self.assertEqual(6,len(second['items']))
        self.assertFalse(second['hasMore'])
        self.assertEqual(str(self.root),migration.browse(self.config,str(self.root/'Old'))['parent'])
        with self.assertRaisesRegex(ValueError,'outside_library'):
            migration.browse(self.config,str(self.base))
        with mock.patch.object(migration.os,'scandir',wraps=os.scandir) as scan:
            with self.assertRaisesRegex(ValueError,'outside_library'):
                migration.browse(self.config,str(self.root/'Old'/'..'/'..'))
        scan.assert_not_called()
        with self.assertRaisesRegex(ValueError,'directory_required'):
            migration.browse(self.config,str(self.root/'Old'/'Episode 01.mkv'))

    def test_background_scan_defers_without_touching_the_migrating_library(self):
        state=self.base/'shared-state'
        shared=migration.Store(state/'library-migration.sqlite3')
        with mock.patch.dict(os.environ,{'ANM_STATE_DIR':str(state)}),shared._lease(self.root), \
             mock.patch.object(migration.external,'status_for_path',side_effect=AssertionError('storage touched during migration')):
            result=migration.external.scan(self.db,[migration.external.local_source(self.config)],config=self.config)
        self.assertEqual(1,result['deferred'])

    def test_async_preview_does_not_move_and_can_be_reopened_after_restart(self):
        source=self.file('Old/Episode 01.mkv')
        manager=migration.Manager(self.store,self.db,lambda:self.config)
        self.assertTrue(manager.start({'action':'prepare','mappings':[
            {'source':str(source.parent),'target':str(self.root/'New'),'bgmId':899}]}))
        deadline=time.monotonic()+5
        while manager.snapshot()['state']=='running' and time.monotonic()<deadline:
            time.sleep(.01)
        snapshot=manager.snapshot()
        self.assertEqual('complete',snapshot['state'])
        self.assertTrue(source.exists())
        reopened=migration.Store(self.store.path).recent()[0]
        self.assertEqual(snapshot['plan']['digest'],reopened['digest'])
        self.assertNotIn('manifest',reopened['scopes'][0])

    def test_different_collision_blocks_every_move_before_any_write(self):
        source=self.file('Old/Show - 01.mkv',b'old')
        target=self.file('New/Show - 01.mkv',b'new')
        plan=self.prepare(self.root/'Old',self.root/'New')
        self.assertEqual(1,plan['conflicts'])
        with self.assertRaisesRegex(ValueError,'not_ready'):
            self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertEqual(b'old',source.read_bytes())
        self.assertEqual(b'new',target.read_bytes())

    def test_identical_collision_is_kept_without_deleting_either_file(self):
        source=self.file('Old/Show - 01.mkv')
        target=self.file('New/Show - 01.mkv')
        plan=self.prepare(self.root/'Old',self.root/'New')
        self.assertEqual(1,plan['kept'])
        self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertEqual(source.read_bytes(),target.read_bytes())

    def test_changed_source_or_forged_confirmation_does_not_move_files(self):
        source=self.file('Old/Show - 01.mkv')
        plan=self.prepare(self.root/'Old',self.root/'New')
        source.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'files_changed'):
            self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertFalse((self.root/'New').exists())
        with self.assertRaisesRegex(ValueError,'not_ready'):
            self.store.execute(plan['planId'],'invalid',self.db,self.config)
        self.assertEqual(b'changed',source.read_bytes())

    def test_recover_after_atomic_move_before_publication(self):
        source=self.file('Old/Show - 01.mkv')
        plan=self.prepare(self.root/'Old',self.root/'New')
        with mock.patch.object(self.store,'_publish_file',side_effect=RuntimeError('interrupted')):
            with self.assertRaises(RuntimeError):
                self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertFalse(source.exists())
        resumed=migration.Store(self.store.path)
        result=resumed.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertEqual('complete',result['state'])
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(1,db.execute('SELECT COUNT(*) FROM library_history_event').fetchone()[0])

    def test_copy_can_resume_an_owned_partial_without_touching_original(self):
        source=self.file('Old/Show - 01.mkv',b'abcdef'*20000)
        plan=self.prepare(self.root/'Old',self.root/'New',operation='copy')
        with mock.patch.object(migration.shutil,'copystat',side_effect=OSError('interrupted')):
            with self.assertRaises(OSError):
                self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertTrue(source.exists())
        self.assertFalse((self.root/'New'/source.name).exists())
        result=self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertEqual('complete',result['state'])
        self.assertEqual(source.read_bytes(),(self.root/'New'/source.name).read_bytes())

    def test_atomic_publish_never_overwrites_a_late_collision(self):
        source=self.file('source.mkv',b'old')
        target=self.file('target.mkv',b'new')
        with self.assertRaises(OSError):
            migration.rename_new(source,target)
        self.assertEqual(b'new',target.read_bytes())
        self.assertEqual(b'old',source.read_bytes())

    def test_added_file_after_preview_invalidates_the_whole_plan(self):
        source=self.file('Old/Show - 01.mkv')
        plan=self.prepare(self.root/'Old',self.root/'New')
        added=self.file('Old/new-subtitle.ass',b'subtitle')
        with self.assertRaisesRegex(ValueError,'files_changed'):
            self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertTrue(source.exists())
        self.assertTrue(added.exists())
        self.assertFalse((self.root/'New').exists())

    def test_insufficient_copy_space_is_reported_before_writing_any_media(self):
        source=self.file('Old/Show - 01.mkv',b'original')
        plan=self.prepare(source.parent,self.root/'New',operation='copy')
        with mock.patch.object(migration.shutil,'disk_usage',return_value=mock.Mock(free=0)):
            with self.assertRaisesRegex(ValueError,'insufficient_space'):
                self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertEqual(b'original',source.read_bytes())
        self.assertFalse((self.root/'New').exists())

    def test_empty_folders_are_preserved_and_old_empty_tree_is_removed(self):
        (self.root/'Old'/'Empty').mkdir(parents=True)
        plan=self.prepare(self.root/'Old',self.root/'New')
        self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertTrue((self.root/'New'/'Empty').is_dir())
        self.assertFalse((self.root/'Old').exists())
        self.store.rollback(plan['planId'],plan['digest'],self.db,self.config)
        self.assertTrue((self.root/'Old'/'Empty').is_dir())
        self.assertFalse((self.root/'New').exists())

    def test_undo_keeps_preexisting_empty_destination_and_cleans_owned_parents(self):
        source=self.file('Old/Episode 01.mkv')
        existing=self.root/'Existing';existing.mkdir()
        plan=self.prepare(source.parent,existing)
        self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.store.rollback(plan['planId'],plan['digest'],self.db,self.config)
        self.assertTrue(existing.is_dir())
        plan=self.prepare(source.parent,self.root/'Created Parent'/'New')
        self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.store.rollback(plan['planId'],plan['digest'],self.db,self.config)
        self.assertFalse((self.root/'Created Parent').exists())

    def test_empty_folder_cannot_replace_a_file_or_hide_its_undo(self):
        source=self.root/'Empty';source.mkdir()
        target=self.file('occupied',b'keep')
        plan=self.prepare(source,target)
        with self.assertRaisesRegex(ValueError,'directory_required'):
            self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertEqual(b'keep',target.read_bytes())
        plan=self.prepare(source,self.root/'New Empty')
        result=self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        self.assertTrue(result['canRollback'])

    def test_download_owner_protects_the_destination_even_for_a_copy(self):
        source=self.file('Old/Episode 01.mkv')
        with mock.patch.object(migration,'_protected_owners',return_value=[self.root/'Active Download']):
            with self.assertRaisesRegex(ValueError,'uses_target'):
                self.prepare(source.parent,self.root/'Active Download',operation='copy')

    def test_rollback_restores_moved_files_and_keeps_later_user_changes(self):
        source=self.file('Old/Show - 01.mkv')
        plan=self.prepare(self.root/'Old',self.root/'New')
        self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        target=self.root/'New'/source.name
        target.write_bytes(b'user edited after migration')
        with self.assertRaisesRegex(ValueError,'files_changed'):
            self.store.rollback(plan['planId'],plan['digest'],self.db,self.config)
        self.assertFalse(source.exists())
        self.assertEqual(b'user edited after migration',target.read_bytes())

    def test_rollback_unchanged_move(self):
        source=self.file('Old/Show - 01.mkv')
        plan=self.prepare(self.root/'Old',self.root/'New')
        self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        result=self.store.rollback(plan['planId'],plan['digest'],self.db,self.config)
        self.assertEqual('reverted',result['state'])
        self.assertEqual(b'media',source.read_bytes())
        self.assertFalse((self.root/'New'/source.name).exists())

    def test_copy_undo_recovers_after_removing_only_the_verified_copy(self):
        source=self.file('Old/Episode 01.mkv')
        plan=self.prepare(source.parent,self.root/'New',operation='copy')
        self.store.execute(plan['planId'],plan['digest'],self.db,self.config)
        target=self.root/'New'/source.name
        record_step=self.store._step
        def interrupted(plan_id,index,state,result):
            if state=='reverted':
                raise RuntimeError('interrupted after unlink')
            return record_step(plan_id,index,state,result)
        with mock.patch.object(self.store,'_step',side_effect=interrupted):
            with self.assertRaises(RuntimeError):
                self.store.rollback(plan['planId'],plan['digest'],self.db,self.config)
        self.assertTrue(source.exists())
        self.assertFalse(target.exists())
        result=migration.Store(self.store.path).rollback(plan['planId'],plan['digest'],self.db,self.config)
        self.assertEqual('reverted',result['state'])
        self.assertEqual(b'media',source.read_bytes())


if __name__=='__main__':
    unittest.main()
