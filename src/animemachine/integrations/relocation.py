"""Per-title provider relocation using supported APIs and verifiable snapshots.

Callers own the confirmed file plan/journal. These adapters never edit service
configuration files, alter unrelated jobs, or invoke Ani-RSS's overwriting move.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import time
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, Callable, TYPE_CHECKING

from . import ani_rss
if TYPE_CHECKING:
    from ..torrents import submit


def canonical_path(value: str) -> str:
    if not isinstance(value,str) or not value or '\x00' in value or '\n' in value or '\r' in value:
        raise ValueError('migration_invalid_provider_path')
    path=PureWindowsPath(value) if re.match(r'^[A-Za-z]:|^\\\\',value) else PurePosixPath(value)
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('migration_invalid_provider_path')
    return str(path) if str(path) == path.anchor else str(path).rstrip('/\\')


def same_path(left: str, right: str) -> bool:
    left, right = canonical_path(left), canonical_path(right)
    windows = lambda value: bool(re.match(r'^[A-Za-z]:|^\\\\', value))
    if windows(left) != windows(right):
        return False
    return PureWindowsPath(left) == PureWindowsPath(right) if windows(left) else left == right


def _ani_fingerprint(value: dict[str,Any]) -> str:
    fields=('id','bgmUrl','url','title','season','ova','enable','customDownloadPath','customDownloadPathTemplate')
    stable={key:value.get(key) for key in fields}
    return hashlib.sha256(json.dumps(stable,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()


class AniTitle:
    def __init__(self,client: ani_rss.Client):
        self.client=client

    def current(self,remote_id: str) -> dict[str,Any]:
        rows=[row for row in self.client.subscriptions() if str(row.get('id'))==remote_id]
        if len(rows)!=1:
            raise RuntimeError('migration_subscription_changed')
        return rows[0]

    def path(self,value: dict[str,Any]) -> str:
        result=self.client.call('downloadPath',body=value)
        if not isinstance(result,dict):
            raise RuntimeError('migration_provider_path_unavailable')
        return canonical_path(str(result.get('downloadPath') or ''))

    def preview(self,remote_id: str,target: str,*,bgm_id: int) -> dict[str,Any]:
        current=self.current(remote_id)
        identity=ani_rss._bgm_id(current.get('bgmUrl'))
        if identity is not None and identity!=bgm_id:
            raise ValueError('migration_subscription_changed')
        candidate={**copy.deepcopy(current),'customDownloadPath':True,'customDownloadPathTemplate':canonical_path(target)}
        desired=self.path(candidate)
        if desired!=canonical_path(target):
            raise RuntimeError('migration_provider_path_unavailable')
        return {'provider':'ani-rss','remoteId':remote_id,'bgmId':bgm_id,'before':current,
                'beforePath':self.path(current),'afterPath':desired,'fingerprint':_ani_fingerprint(current)}

    def pause(self,plan: dict[str,Any]) -> dict[str,Any]:
        current=self.current(plan['remoteId'])
        if _ani_fingerprint(current)!=plan['fingerprint']:
            raise RuntimeError('migration_subscription_changed')
        disabled={**current,'enable':False}
        self.client.call('setAni',params={'move':'false'},body=disabled)
        confirmed=self.current(plan['remoteId'])
        if confirmed.get('enable') is not False or self.path(confirmed)!=plan['beforePath']:
            raise RuntimeError('migration_subscription_pause_failed')
        return {**plan,'pausedFingerprint':_ani_fingerprint(confirmed)}

    def set_path(self,plan: dict[str,Any],*,restore: bool=False) -> dict[str,Any]:
        current=self.current(plan['remoteId'])
        expected=plan.get('appliedFingerprint') if restore else plan.get('pausedFingerprint')
        if not expected or _ani_fingerprint(current)!=expected:
            raise RuntimeError('migration_subscription_changed')
        candidate=copy.deepcopy(current)
        if restore:
            for key in ('customDownloadPath','customDownloadPathTemplate'):
                if key in plan['before']:
                    candidate[key]=plan['before'][key]
                else:
                    candidate.pop(key,None)
        else:
            candidate.update(customDownloadPath=True,customDownloadPathTemplate=plan['afterPath'])
        self.client.call('setAni',params={'move':'false'},body=candidate)
        confirmed=self.current(plan['remoteId'])
        expected_path=plan['beforePath'] if restore else plan['afterPath']
        if self.path(confirmed)!=expected_path or confirmed.get('enable') is not False:
            raise RuntimeError('migration_subscription_path_failed')
        return {**plan,'appliedFingerprint':_ani_fingerprint(confirmed)}

    def resume(self,plan: dict[str,Any],*,restore_path: bool=False) -> None:
        current=self.current(plan['remoteId'])
        expected=plan.get('appliedFingerprint') or plan.get('pausedFingerprint')
        path=plan['beforePath'] if restore_path else plan['afterPath']
        if _ani_fingerprint(current)!=expected or self.path(current)!=path:
            raise RuntimeError('migration_subscription_changed')
        self.client.call('setAni',params={'move':'false'},body={**current,'enable':bool(plan['before'].get('enable'))})
        confirmed=self.current(plan['remoteId'])
        if bool(confirmed.get('enable'))!=bool(plan['before'].get('enable')) or self.path(confirmed)!=path:
            raise RuntimeError('migration_subscription_resume_failed')

    def managed_current(self, plan: dict[str, Any], *, paused: bool = False) -> dict[str, Any]:
        """Recognize only our immutable before/after states after an RPC restart."""
        current = self.current(plan['remoteId'])
        before = copy.deepcopy(plan['before'])
        after = copy.deepcopy(before)
        for key in ('customDownloadPath', 'customDownloadPathTemplate'):
            if key in plan['destinationSettings']:
                after[key] = plan['destinationSettings'][key]
            else:
                after.pop(key, None)
        fingerprint = _ani_fingerprint(current)
        for value, path in ((before, plan['beforePath']), (after, plan['afterPath'])):
            for enabled in ({False} if paused else {False, bool(plan['before'].get('enable'))}):
                candidate = {**value, 'enable': enabled}
                if fingerprint == _ani_fingerprint(candidate) and same_path(self.path(current), path):
                    return current
        raise ValueError('migration_subscription_changed')

    def managed_pause(self, plan: dict[str, Any]) -> None:
        current = self.managed_current(plan)
        if current.get('enable') is not False:
            self.client.call('setAni', params={'move': 'false'}, body={**current, 'enable': False})
        self.managed_current(plan, paused=True)

    def managed_switch(self, plan: dict[str, Any]) -> None:
        current = self.managed_current(plan, paused=True)
        candidate = copy.deepcopy(current)
        for key in ('customDownloadPath', 'customDownloadPathTemplate'):
            if key in plan['destinationSettings']:
                candidate[key] = plan['destinationSettings'][key]
            else:
                candidate.pop(key, None)
        # Validate template expansion before publishing a new per-title setting.
        if not same_path(self.path(candidate), plan['afterPath']):
            raise ValueError('migration_provider_changed')
        if _ani_fingerprint(candidate) != _ani_fingerprint(current):
            self.client.call('setAni', params={'move': 'false'}, body=candidate)
        confirmed = self.managed_current(plan, paused=True)
        if not same_path(self.path(confirmed), plan['afterPath']):
            raise RuntimeError('migration_subscription_path_failed')

    def managed_resume(self, plan: dict[str, Any], *, original: bool = False) -> None:
        current = self.managed_current(plan)
        path = plan['beforePath'] if original else plan['afterPath']
        if not same_path(self.path(current), path):
            raise ValueError('migration_subscription_changed')
        enabled = bool(plan['before'].get('enable'))
        if bool(current.get('enable')) != enabled:
            self.client.call('setAni', params={'move': 'false'}, body={**current, 'enable': enabled})
        confirmed = self.managed_current(plan)
        if bool(confirmed.get('enable')) != enabled or not same_path(self.path(confirmed), path):
            raise RuntimeError('migration_subscription_resume_failed')


class QbtTitle:
    def __init__(self,client: submit.Client,*,wait: Callable[[float],Any]=time.sleep,
                 clock: Callable[[],float]=time.monotonic):
        self.client=client; self.wait=wait; self.clock=clock

    def current(self,info_hash: str) -> dict[str,Any]:
        from ..torrents import submit
        if not re.fullmatch(r'[0-9a-fA-F]{40}|[0-9a-fA-F]{64}',info_hash):
            raise ValueError('migration_invalid_torrent')
        value=submit.get_exact_job(self.client,info_hash.lower())
        if value is None:
            raise RuntimeError('migration_torrent_changed')
        return value

    def files(self,info_hash: str) -> list[dict[str,Any]]:
        from ..torrents import submit
        values=self.client.get_json('torrents/files',{'hash':info_hash})
        if not isinstance(values,list):
            raise RuntimeError('migration_torrent_changed')
        submit._indexed_files(values)
        result=[]
        for row in values:
            name=PurePosixPath(str(row.get('name') or '').replace('\\','/'))
            if name.is_absolute() or '..' in name.parts or not name.parts:
                raise ValueError('migration_invalid_torrent_path')
            result.append({'index':row['index'],'name':name.as_posix(),'size':int(row['size'])})
        return sorted(result,key=lambda row:row['index'])

    def preview(self,info_hash: str,target: str) -> dict[str,Any]:
        from ..torrents import submit
        current=self.current(info_hash)
        if str(current.get('state') or '').lower() in {'moving','metadl','checkingdl','checkingup','error','missingfiles'}:
            raise ValueError('migration_torrent_not_ready')
        return {'provider':'qbittorrent','infoHash':info_hash.lower(),'beforePath':canonical_path(current['save_path']),
                'afterPath':canonical_path(target),'wasStopped':submit.is_stopped(str(current.get('state') or '')),
                'autoManagement':bool(current.get('auto_tmm')),'files':self.files(info_hash)}

    def _version_action(self,action: str) -> str:
        from ..torrents import submit
        return submit.control_action(self.client, action)

    def pause(self,plan: dict[str,Any],*,timeout: float=30) -> None:
        from ..torrents import submit
        current=self.current(plan['infoHash'])
        if not same_path(current['save_path'],plan['beforePath']) or self.files(plan['infoHash'])!=plan['files']:
            raise RuntimeError('migration_torrent_changed')
        if not submit.is_stopped(str(current.get('state') or '')):
            self.client.post('torrents/'+self._version_action('stop'),{'hashes':plan['infoHash']})
        deadline=self.clock()+timeout
        while self.clock()<deadline:
            current=self.current(plan['infoHash'])
            if submit.is_stopped(str(current.get('state') or '')):
                return
            self.wait(.5)
        raise RuntimeError('migration_downloader_pause_failed')

    def relocate(self,plan: dict[str,Any],*,restore: bool=False,timeout: float=300,
                 checkpoint: Callable[[str],None]=lambda _phase:None) -> None:
        info_hash=plan['infoHash']
        desired=plan['beforePath'] if restore else plan['afterPath']
        previous=plan['afterPath'] if restore else plan['beforePath']
        current=self.current(info_hash)
        if self.files(info_hash)!=plan['files'] or not any(same_path(current['save_path'],path) for path in (previous,desired)):
            raise RuntimeError('migration_torrent_changed')
        if bool(current.get('auto_tmm')):
            checkpoint('disabling_auto_management')
            self.client.post('torrents/setAutoManagement',{'hashes':info_hash,'enable':'false'})
            if self.current(info_hash).get('auto_tmm'):
                raise RuntimeError('migration_downloader_path_failed')
        if not same_path(current['save_path'],desired):
            checkpoint('moving')
            self.client.post('torrents/setLocation',{'hashes':info_hash,'location':desired})
        deadline=self.clock()+timeout
        while self.clock()<deadline:
            current=self.current(info_hash)
            state=str(current.get('state') or '').lower()
            if state in {'error','missingfiles'}:
                raise RuntimeError('migration_downloader_path_failed')
            if same_path(current['save_path'],desired) and state!='moving':
                if self.files(info_hash)!=plan['files']:
                    raise RuntimeError('migration_torrent_changed')
                checkpoint('moved')
                return
            self.wait(.5)
        raise RuntimeError('migration_downloader_move_pending')

    def resume(self,plan: dict[str,Any],*,restore: bool=False) -> None:
        from ..torrents import submit
        current=self.current(plan['infoHash'])
        expected=plan['beforePath'] if restore else plan['afterPath']
        if not same_path(current['save_path'],expected) or self.files(plan['infoHash'])!=plan['files']:
            raise RuntimeError('migration_torrent_changed')
        if restore and plan['autoManagement']:
            self.client.post('torrents/setAutoManagement',{'hashes':plan['infoHash'],'enable':'true'})
            if not same_path(self.current(plan['infoHash'])['save_path'],expected):
                raise RuntimeError('migration_downloader_path_failed')
        if not plan['wasStopped']:
            self.client.post('torrents/'+self._version_action('start'),{'hashes':plan['infoHash']})
        deadline=self.clock()+10
        while self.clock()<deadline:
            final=self.current(plan['infoHash'])
            if str(final.get('state') or '').casefold() in {'error','missingfiles'}:
                raise RuntimeError('migration_downloader_path_failed')
            if not same_path(final['save_path'],expected):
                raise RuntimeError('migration_downloader_path_failed')
            if submit.is_stopped(str(final.get('state') or ''))==bool(plan['wasStopped']):
                return
            self.wait(.25)
        raise RuntimeError('migration_torrent_resume_failed')
