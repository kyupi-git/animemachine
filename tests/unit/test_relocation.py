from __future__ import annotations

import copy
import unittest

from animemachine.integrations import relocation


class FakeAni:
    def __init__(self):
        self.item={'id':'ani1','bgmUrl':'https://bgm.tv/subject/899','url':'https://mikan.test/feed',
                   'title':'名探偵コナン','season':1,'enable':True,'customDownloadPath':False,
                   'customDownloadPathTemplate':'','currentEpisodeNumber':1000,'unknownFutureField':'keep'}
        self.calls=[]

    def subscriptions(self):
        return [copy.deepcopy(self.item)]

    def call(self,path,**kwargs):
        self.calls.append((path,copy.deepcopy(kwargs)))
        if path=='downloadPath':
            item=kwargs['body']
            return {'downloadPath':item['customDownloadPathTemplate'] if item.get('customDownloadPath') else '/Media/Old'}
        if path=='setAni':
            assert kwargs['params']=={'move':'false'}
            self.item=copy.deepcopy(kwargs['body'])
            return None
        raise AssertionError(path)


class FakeQbt:
    def __init__(self,major=5):
        self.major=major
        self.item={'hash':'a'*40,'save_path':'/Library/Old','auto_tmm':False,'state':'uploading'}
        self.items=[{'index':0,'name':'[Group] Show - 01.mkv','size':100}]
        self.calls=[]

    def get_json(self,path,fields):
        if path=='torrents/info':
            assert fields=={'hashes':'a'*40}
            return [copy.deepcopy(self.item)]
        if path=='torrents/files':
            assert fields=={'hash':'a'*40}
            return copy.deepcopy(self.items)
        raise AssertionError(path)

    def request(self,path,*,method):
        assert path=='app/version' and method=='GET'
        return f'v{self.major}.1.0'

    def post(self,path,fields):
        self.calls.append((path,copy.deepcopy(fields)))
        assert fields.get('hashes')=='a'*40
        if path in {'torrents/stop','torrents/pause'}:
            self.item['state']='stoppedUP'
        elif path in {'torrents/start','torrents/resume'}:
            self.item['state']='uploading'
        elif path=='torrents/setLocation':
            self.item['save_path']=fields['location']
        elif path=='torrents/setAutoManagement':
            self.item['auto_tmm']=fields['enable']=='true'
        else:
            raise AssertionError(path)


class RelocationTests(unittest.TestCase):
    def test_provider_paths_preserve_drive_roots_and_platform_case_rules(self):
        self.assertEqual('C:\\', relocation.canonical_path('C:/'))
        self.assertTrue(relocation.same_path('C:/Anime/Show/', 'c:\\anime\\show'))
        self.assertTrue(relocation.same_path('\\\\NAS\\Anime\\Show', '\\\\nas\\anime\\show\\'))
        self.assertFalse(relocation.same_path('/Library/Show', '/Library/show'))
        self.assertFalse(relocation.same_path('/Library', 'C:/Library'))
        fake = FakeQbt()
        fake.item['save_path'] = 'C:/Anime/Show'
        adapter = relocation.QbtTitle(fake)
        plan = adapter.preview('a'*40, 'C:/Anime/New')
        fake.item['save_path'] = 'c:\\anime\\show'
        adapter.pause(plan)
        adapter.relocate(plan)
        fake.item['save_path'] = 'c:\\ANIME\\new'
        adapter.resume(plan)
        self.assertEqual('uploading', fake.item['state'])

    def test_ani_path_changes_preserve_other_settings_and_current_episode(self):
        fake=FakeAni(); adapter=relocation.AniTitle(fake)
        plan=adapter.preview('ani1','/Media/新目录',bgm_id=899)
        plan=adapter.pause(plan)
        fake.item['currentEpisodeNumber']=1001
        fake.item['score']=8.1
        plan=adapter.set_path(plan)
        adapter.resume(plan)
        self.assertTrue(fake.item['enable'])
        self.assertEqual(1001,fake.item['currentEpisodeNumber'])
        self.assertEqual(8.1,fake.item['score'])
        self.assertEqual('keep',fake.item['unknownFutureField'])
        self.assertEqual('/Media/新目录',adapter.path(fake.item))
        self.assertFalse(any(options.get('params',{}).get('move')=='true' for _,options in fake.calls))

    def test_ani_failure_can_restore_original_path_and_enabled_state(self):
        fake=FakeAni(); adapter=relocation.AniTitle(fake)
        plan=adapter.pause(adapter.preview('ani1','/Media/New',bgm_id=899))
        plan=adapter.set_path(plan)
        plan=adapter.set_path(plan,restore=True)
        adapter.resume(plan,restore_path=True)
        self.assertEqual('/Media/Old',adapter.path(fake.item))
        self.assertTrue(fake.item['enable'])

    def test_ani_concurrent_directory_change_is_preserved(self):
        fake=FakeAni(); adapter=relocation.AniTitle(fake)
        plan=adapter.pause(adapter.preview('ani1','/Media/New',bgm_id=899))
        fake.item.update(customDownloadPath=True,customDownloadPathTemplate='/Media/User choice')
        with self.assertRaisesRegex(RuntimeError,'subscription_changed'):
            adapter.set_path(plan)
        self.assertEqual('/Media/User choice',adapter.path(fake.item))

    def test_ani_previously_paused_subscription_stays_paused(self):
        fake=FakeAni(); fake.item['enable']=False
        adapter=relocation.AniTitle(fake)
        plan=adapter.pause(adapter.preview('ani1','/Media/New',bgm_id=899))
        plan=adapter.set_path(plan); adapter.resume(plan)
        self.assertFalse(fake.item['enable'])

    def test_qbt_moves_once_and_preserves_native_file_names(self):
        fake=FakeQbt(); adapter=relocation.QbtTitle(fake)
        plan=adapter.preview('a'*40,'/Library/New')
        adapter.pause(plan); adapter.relocate(plan); adapter.relocate(plan); adapter.resume(plan)
        self.assertEqual(1,sum(path=='torrents/setLocation' for path,_ in fake.calls))
        self.assertEqual('/Library/New',fake.item['save_path'])
        self.assertEqual('uploading',fake.item['state'])
        self.assertEqual(plan['files'],adapter.files('a'*40))

    def test_qbt_rollback_restores_path_and_auto_management(self):
        fake=FakeQbt(); fake.item['auto_tmm']=True
        adapter=relocation.QbtTitle(fake)
        plan=adapter.preview('a'*40,'/Library/New')
        adapter.pause(plan); adapter.relocate(plan)
        self.assertFalse(fake.item['auto_tmm'])
        adapter.relocate(plan,restore=True); adapter.resume(plan,restore=True)
        self.assertTrue(fake.item['auto_tmm'])
        self.assertEqual('/Library/Old',fake.item['save_path'])

    def test_qbt_manifest_change_blocks_relocation(self):
        fake=FakeQbt(); adapter=relocation.QbtTitle(fake)
        plan=adapter.preview('a'*40,'/Library/New')
        fake.items[0]['name']='User renamed.mkv'
        with self.assertRaisesRegex(RuntimeError,'torrent_changed'):
            adapter.pause(plan)
        self.assertEqual([],fake.calls)

    def test_qbt_previous_stopped_state_and_older_supported_api(self):
        fake=FakeQbt(4); adapter=relocation.QbtTitle(fake)
        plan=adapter.preview('a'*40,'/Library/New')
        adapter.pause(plan); adapter.relocate(plan); adapter.resume(plan)
        self.assertIn(('torrents/pause',{'hashes':'a'*40}),fake.calls)
        self.assertIn(('torrents/resume',{'hashes':'a'*40}),fake.calls)


if __name__=='__main__':
    unittest.main()
