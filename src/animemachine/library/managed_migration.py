"""Coordinate verified local moves with the owning downloader's per-job API.

AnimeMachine remains the sole file mover. The stopped, complete job is relinked
only after every manifest file has reached the confirmed destination.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import time
import httpx
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable

from ..integrations import qbt_runtime
from ..integrations.relocation import same_path, _ani_fingerprint
from ..integrations import ani_rss
from ..network.validators import service_endpoint


def _binding(config: dict[str,Any]) -> str:
    client=config.get('components',{}).get('downloadClient',{})
    # Credential rotation can restore connectivity to this same verified job.
    # Endpoint, roots, manifest and the job's creation identity remain bound.
    value=[client.get('endpoint'),
           config.get('deployment',{}).get('libraryUncRoot'),config.get('deployment',{}).get('qbtLibraryRoot')]
    return hashlib.sha256(json.dumps(value,ensure_ascii=False).encode()).hexdigest()


def _adapter(config: dict[str,Any]):
    from ..integrations.relocation import QbtTitle
    from ..torrents.submit import Client
    if not qbt_runtime.configured(config):
        raise ValueError('migration_downloader_unavailable')
    client=Client(config['components']['downloadClient']['endpoint'],qbt_runtime._secret(),
                  os.getenv('ANM_QBT_ALLOW_AUTH_BYPASS','false').casefold()=='true')
    return QbtTitle(client)


def _ani_adapter(config: dict[str, Any]):
    from ..integrations.relocation import AniTitle
    return AniTitle(ani_rss._client(config))


def _ani_binding(config: dict[str, Any]) -> str:
    return service_endpoint(str(config.get('components', {}).get('aniRss', {}).get('endpoint') or ''))


def _same_downloader(adapter: Any, config: dict[str, Any]) -> dict[str, Any]:
    remote = adapter.client.call('config')
    if (not isinstance(remote, dict) or str(remote.get('downloadToolType') or '').casefold() != 'qbittorrent'
            or remote.get('rename') is not False or remote.get('delete') is not False
            or service_endpoint(str(remote.get('downloadToolHost') or ''))
            != service_endpoint(str(config.get('components', {}).get('downloadClient', {}).get('endpoint') or ''))):
        raise ValueError('migration_downloader_uses_path')
    return remote


def _other_subscriptions(adapter: Any, plans: list[dict[str, Any]], rows: list[dict[str, Any]],
                         remote: dict[str, Any], cache: dict[str, Any] | None = None) -> dict[str, Any]:
    own = {row['remoteId'] for row in plans}
    signatures = {str(row.get('id')): _ani_fingerprint(row) for row in rows if str(row.get('id')) not in own}
    templates = [remote.get('downloadPathTemplate'), remote.get('ovaDownloadPathTemplate')]
    signature = {'owners': signatures, 'templates': templates}
    if signature == cache:
        return signature
    boundaries = [_pure(path) for path in (plans[0]['beforePath'], plans[0]['afterPath'])]
    for row in rows:
        if str(row.get('id')) in own:
            continue
        path = _pure(adapter.path(row))
        if any(path.is_relative_to(boundary) or boundary.is_relative_to(path) for boundary in boundaries):
            raise ValueError('migration_downloader_uses_path')
    return signature


def _ani_preview(db: sqlite3.Connection, config: dict[str, Any], anime_id: int,
                 bgm_id: int, before: str, after: str) -> list[dict[str, Any]]:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='ani_rss_subscription'").fetchone():
        return []
    ids = {str(row[0]) for row in db.execute('''SELECT remote_id FROM ani_rss_subscription
        WHERE anime_id=? AND deleted_at IS NULL''', (anime_id,))}
    if not ids:
        return []
    adapter = _ani_adapter(config)
    remote = _same_downloader(adapter, config)
    rows = adapter.client.subscriptions()
    actual = {str(row.get('id')) for row in rows
              if ani_rss._bgm_id(row.get('bgmUrl')) == bgm_id}
    if actual != ids:
        raise ValueError('migration_subscription_changed')
    result = []
    for remote_id in sorted(ids):
        plan = adapter.preview(remote_id, after, bgm_id=bgm_id)
        if (ani_rss._bgm_id(plan['before'].get('bgmUrl')) != bgm_id
                or type(plan['before'].get('enable')) is not bool or not same_path(plan['beforePath'], before)):
            raise ValueError('migration_downloader_uses_path')
        plan.update(binding=_ani_binding(config),
                    destinationSettings={'customDownloadPath': True, 'customDownloadPathTemplate': after})
        result.append(plan)
    _other_subscriptions(adapter, result, rows, remote)
    return result


def _ani_check(config: dict[str, Any], item: dict[str, Any], *, paused: bool = False):
    plans = item.get('subscriptions', [])
    if not plans:
        return None
    adapter = _ani_adapter(config)
    remote = _same_downloader(adapter, config)
    identities = {row['remoteId'] for row in plans}
    rows = adapter.client.subscriptions()
    actual = {str(row.get('id')) for row in rows
              if ani_rss._bgm_id(row.get('bgmUrl')) == plans[0]['bgmId']}
    if actual != identities or any(row['binding'] != _ani_binding(config) for row in plans):
        raise ValueError('migration_subscription_changed')
    for plan in plans:
        adapter.managed_current(plan, paused=paused)
    item['_ani_owners'] = _other_subscriptions(adapter, plans, rows, remote, item.get('_ani_owners'))
    return adapter


def _remote(config: dict[str,Any],path: str) -> str:
    relative=Path(path).relative_to(config['deployment']['libraryUncRoot'])
    root=str(config['deployment']['qbtLibraryRoot'])
    pure=PureWindowsPath(root) if '\\' in root or len(root)>1 and root[1]==':' else PurePosixPath(root)
    return str(pure.joinpath(*relative.parts)).rstrip('/\\')


def _pure(value: str):
    return PureWindowsPath(value) if '\\' in value or len(value)>1 and value[1]==':' else PurePosixPath(value)


def _require_paths_free(adapter: Any, boundaries: set[PurePosixPath | PureWindowsPath], allowed: set[str]) -> None:
    others=qbt_runtime.iter_tasks(lambda fields: adapter.client.get_json('torrents/info',fields))
    for row in others:
        if not isinstance(row,dict) or not row.get('hash') or not row.get('save_path'):
            raise ValueError('migration_provider_changed')
        if str(row['hash']).casefold() in allowed:
            continue
        saved=_pure(str(row.get('save_path') or ''))
        content=_pure(str(row.get('content_path') or row.get('save_path') or ''))
        if not any(source.is_relative_to(content) or content.is_relative_to(source) for source in boundaries):
            continue
        for entry in adapter.files(str(row.get('hash') or '')):
            if any(saved.joinpath(*PurePosixPath(entry['name']).parts).is_relative_to(source) for source in boundaries):
                raise ValueError('migration_downloader_uses_path')


def _other_jobs(adapter: Any, snapshot: dict[str, Any]) -> None:
    _require_paths_free(adapter, {_pure(snapshot['beforePath']), _pure(snapshot['afterPath'])}, {snapshot['infoHash']})


def require_unmanaged_paths(config: dict[str, Any], scopes: list[dict[str, Any]],
                            participants: list[dict[str, Any]]) -> None:
    """Check manual jobs too. Only confirmed relocation participants may move."""
    if not scopes or not qbt_runtime.configured(config):
        return
    allowed = {item['snapshot']['infoHash'] for item in participants}
    boundaries = {_pure(_remote(config, row['target'])) for row in scopes}
    boundaries.update(_pure(_remote(config, row['source'])) for row in scopes if row['operation'] == 'move')
    try:
        _require_paths_free(_adapter(config), boundaries, allowed)
    except (OSError, RuntimeError, httpx.HTTPError) as exc:
        raise ValueError('migration_downloader_unavailable') from exc


def _links(db: sqlite3.Connection,root: str) -> list[str]:
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'runtime_torrent_work', 'runtime_submission'} <= tables:
        return []
    return [row[0] for row in db.execute('''SELECT DISTINCT tw.info_hash FROM runtime_work w
        JOIN runtime_torrent_work tw ON tw.private_work_id=w.private_work_id
        JOIN runtime_submission s ON s.info_hash=tw.info_hash
        WHERE w.target_unc=? AND s.qbt_state<>'missing' ORDER BY tw.info_hash''',(root,))]


def preview(db_path: Path,config: dict[str,Any],scopes: list[dict[str,Any]],actions: list[dict[str,Any]],protected: list[Path]) -> list[dict[str,Any]]:
    participants=[]
    adapter=None
    with contextlib.closing(sqlite3.connect(db_path.absolute().as_uri()+'?mode=ro',uri=True)) as db:
        for scope in scopes:
            if scope['operation']!='move' or Path(scope['source']) not in protected:
                continue
            if (not scope.get('bgmId') or not scope['manifest'] or scope['manifest'][0]['kind']!='directory'
                    or Path(scope['target']).exists() and not Path(scope['target']).is_dir()):
                raise ValueError('migration_downloader_uses_path')
            work=db.execute('SELECT anime_id FROM runtime_work WHERE target_unc=?',(scope['source'],)).fetchone()
            if not work:
                raise ValueError('migration_downloader_uses_path')
            hashes=_links(db,scope['source'])
            if len(hashes)!=1 or db.execute('SELECT COUNT(DISTINCT private_work_id) FROM runtime_torrent_work WHERE info_hash=?',(hashes[0],)).fetchone()[0]!=1:
                raise ValueError('migration_downloader_uses_path')
            adapter=adapter or _adapter(config)
            snapshot=adapter.preview(hashes[0],_remote(config,scope['target']))
            _other_jobs(adapter,snapshot)
            current=adapter.current(hashes[0])
            if not same_path(snapshot['beforePath'],_remote(config,scope['source'])) or snapshot['autoManagement'] or float(current.get('progress') or 0)<1:
                raise ValueError('migration_downloader_uses_path')
            subscriptions = _ani_preview(db, config, int(work[0]), int(scope['bgmId']),
                                         snapshot['beforePath'], snapshot['afterPath'])
            selected=[]
            for item in snapshot['files']:
                source=Path(scope['source']).joinpath(*PurePosixPath(item['name']).parts)
                match=next((index for index,action in enumerate(actions) if action['source']==str(source)),None)
                if match is None or actions[match]['state']!='ready' or actions[match]['baseline']['size']!=item['size']:
                    raise ValueError('migration_downloader_uses_path')
                selected.append(match)
            participants.append({'provider':'qbittorrent','sourceRoot':scope['source'],'targetRoot':scope['target'],
                                 'binding':_binding(config),'snapshot':snapshot,'actions':selected,'jobAddedAt':current.get('added_on'),
                                 'subscriptions': subscriptions,
                                 'proofs':{item['name']:actions[index]['baseline'] for item,index in zip(snapshot['files'],selected)}})
    return participants


def allowed_owners(plan: dict[str,Any]) -> set[Path]:
    return {Path(value) for row in plan.get('managed',[]) for value in (row['sourceRoot'],row['targetRoot'])}


def validate(db_path: Path,config: dict[str,Any],participants: list[dict[str,Any]],*,recovering: bool=False):
    if not participants:
        return
    adapter=_adapter(config)
    from ..torrents.submit import is_stopped
    with contextlib.closing(sqlite3.connect(db_path.absolute().as_uri()+'?mode=ro',uri=True)) as db:
        for item in participants:
            if item['binding']!=_binding(config):
                raise ValueError('migration_provider_changed')
            _ani_check(config, item)
            snapshot=item['snapshot']
            linked=set(_links(db,item['sourceRoot']))|set(_links(db,item['targetRoot']))
            if linked!={snapshot['infoHash']}:
                raise ValueError('migration_provider_changed')
            current=adapter.current(snapshot['infoHash'])
            _other_jobs(adapter,snapshot)
            if (not any(same_path(current['save_path'],path) for path in (snapshot['beforePath'],snapshot['afterPath']))
                    or current.get('auto_tmm') or float(current.get('progress') or 0)<1 and not ((recovering or snapshot.get('keepStopped')) and ('check' in str(current.get('state') or '').casefold() or is_stopped(str(current.get('state') or ''))))
                    or current.get('added_on')!=item.get('jobAddedAt') or adapter.files(snapshot['infoHash'])!=snapshot['files']):
                raise ValueError('migration_provider_changed')


def pause(config: dict[str,Any],participants: list[dict[str,Any]],checkpoint: Callable[[int,str],None]):
    if not participants:
        return
    adapter=_adapter(config)
    for index,item in enumerate(participants):
        checkpoint(index, 'pausing')
        ani = _ani_check(config, item)
        if ani:
            for subscription in item['subscriptions']:
                ani.managed_pause(subscription)
        current=adapter.current(item['snapshot']['infoHash'])
        if not any(same_path(current['save_path'],path) for path in (item['snapshot']['beforePath'],item['snapshot']['afterPath'])):
            raise ValueError('migration_provider_changed')
        checking='check' in str(current.get('state') or '').casefold()
        if checking:
            checkpoint(index,'check_requested')
            deadline=time.monotonic()+300
            while 'check' in str(current.get('state') or '').casefold():
                if time.monotonic()>=deadline:
                    raise RuntimeError('migration_downloader_verification_pending')
                adapter.wait(.5)
                current=adapter.current(item['snapshot']['infoHash'])
        item['_checked']=(checking or item.get('phase') in {'check_requested','check_retry_requested','switched','resuming','resumed'}) and (
            same_path(current['save_path'],item['snapshot']['afterPath']) and float(current.get('progress') or 0)>=1)
        checkpoint(index,'pausing')
        # Replays can find the API already relinked after a process interruption.
        snapshot={**item['snapshot'],'beforePath':current['save_path'].rstrip('/\\')}
        adapter.pause(snapshot)
        checkpoint(index,'paused')


def require_paused(config: dict[str,Any],participants: list[dict[str,Any]]):
    if not participants:
        return
    adapter=_adapter(config)
    from ..torrents.submit import is_stopped
    for item in participants:
        _ani_check(config, item, paused=True)
        snapshot=item['snapshot'];current=adapter.current(snapshot['infoHash'])
        if (not is_stopped(str(current.get('state') or '')) or current.get('auto_tmm')
                or not any(same_path(current['save_path'],path) for path in (snapshot['beforePath'],snapshot['afterPath']))):
            raise ValueError('migration_provider_changed')


def switch(config: dict[str,Any],participants: list[dict[str,Any]],checkpoint: Callable[[int,str],None],guard: Callable[[Path],Path]):
    if not participants:
        return
    adapter=_adapter(config)
    for index,item in enumerate(participants):
        snapshot=item['snapshot']
        for entry in snapshot['files']:
            target=guard(Path(item['targetRoot']).joinpath(*PurePosixPath(entry['name']).parts))
            if not target.is_file() or target.stat().st_size!=entry['size']:
                raise ValueError('migration_files_changed')
        checkpoint(index,'switching')
        adapter.relocate(snapshot)
        if snapshot.get('keepStopped'):
            _switch_subscriptions(config, item)
            checkpoint(index,'switched')
            continue
        if item.get('_checked'):
            _switch_subscriptions(config, item)
            checkpoint(index,'switched')
            continue
        # setLocation can briefly report stale piece availability when the
        # original files were moved while stopped. Recheck before allowing the
        # downloader to resume, including after a recovered interruption.
        checkpoint(index,'checking')
        adapter.client.post('torrents/recheck',{'hashes':snapshot['infoHash']})
        checkpoint(index,'check_requested')
        started=adapter.clock()
        deadline=started+300
        retried=False
        stable=incomplete=0
        while adapter.clock()<deadline:
            current=adapter.current(snapshot['infoHash'])
            state=str(current.get('state') or '').casefold()
            from ..torrents.submit import is_stopped
            if current.get('auto_tmm') or not same_path(current['save_path'],snapshot['afterPath']):
                raise ValueError('migration_provider_changed')
            if state in {'error','missingfiles'}:
                raise RuntimeError('migration_downloader_path_failed')
            if 'check' not in state and is_stopped(state):
                if float(current.get('progress') or 0)<1:
                    stable=0;incomplete+=1
                    # Native checking clears cached piece availability before
                    # the asynchronous result arrives. Do not label this brief
                    # zero-progress state as changed media. One bounded recheck
                    # handles a delayed native storage transition; never resume
                    # a job unless verified complete afterwards.
                    if incomplete>=3 and adapter.clock()>=started+10:
                        if retried:
                            raise RuntimeError('migration_downloader_verification_pending')
                        for entry in snapshot['files']:
                            target=guard(Path(item['targetRoot']).joinpath(*PurePosixPath(entry['name']).parts))
                            if not target.is_file() or target.stat().st_size!=entry['size']:
                                raise ValueError('migration_files_changed')
                        checkpoint(index,'check_retry_requested')
                        adapter.client.post('torrents/recheck',{'hashes':snapshot['infoHash']})
                        started=adapter.clock();retried=True;stable=incomplete=0
                else:
                    stable+=1;incomplete=0
                if stable>=3:
                    break
            else:
                stable=incomplete=0
            adapter.wait(.5)
        else:
            raise RuntimeError('migration_downloader_verification_pending')
        _switch_subscriptions(config, item)
        checkpoint(index,'switched')


def _switch_subscriptions(config: dict[str, Any], item: dict[str, Any]) -> None:
    adapter = _ani_check(config, item, paused=True)
    if adapter:
        for plan in item['subscriptions']:
            adapter.managed_switch(plan)


def resume(config: dict[str,Any],participants: list[dict[str,Any]],checkpoint: Callable[[int,str],None]):
    if not participants:
        return
    adapter=_adapter(config)
    for index,item in enumerate(participants):
        checkpoint(index,'resuming')
        adapter.resume(item['snapshot'])
        if not item['snapshot'].get('keepStopped'):
            ani = _ani_check(config, item)
            if ani:
                for subscription in item['subscriptions']:
                    ani.managed_resume(subscription)
        checkpoint(index,'paused_incomplete' if item['snapshot'].get('keepStopped') else 'resumed')


def restore_pause(config: dict[str,Any],participants: list[dict[str,Any]],checkpoint: Callable[[int,str],None]):
    """Undo only our pause when no file operation or path change succeeded."""
    if not participants:
        return
    adapter=_adapter(config)
    for index,item in enumerate(participants):
        snapshot=item['snapshot']
        adapter.resume({**snapshot,'afterPath':snapshot['beforePath']})
        ani = _ani_check(config, item)
        if ani:
            for subscription in item['subscriptions']:
                ani.managed_resume(subscription, original=True)
        checkpoint(index,'resumed')


def inverse(config: dict[str,Any],plan: dict[str,Any]) -> list[dict[str,Any]]:
    if not plan.get('managed'):
        return []
    adapter=_adapter(config)
    result=[]
    for item in plan['managed']:
        snapshot=adapter.preview(item['snapshot']['infoHash'],item['snapshot']['beforePath'])
        if snapshot['files']!=item['snapshot']['files'] or snapshot['autoManagement']:
            raise ValueError('migration_provider_changed')
        if plan['state']!='complete' and not plan.get('managedSettled'):
            snapshot['wasStopped']=item['snapshot']['wasStopped']
        if float(adapter.current(snapshot['infoHash']).get('progress') or 0)<1:
            snapshot.update(wasStopped=True,keepStopped=True)
        subscriptions = []
        ani = _ani_check(config, item)
        if ani:
            for original in item['subscriptions']:
                reverse = ani.preview(original['remoteId'], original['beforePath'], bgm_id=original['bgmId'])
                reverse.update(binding=original['binding'], destinationSettings={
                    key: original['before'][key] for key in ('customDownloadPath', 'customDownloadPathTemplate')
                    if key in original['before']})
                if plan['state'] != 'complete' and not plan.get('managedSettled'):
                    reverse['before']['enable'] = original['before'].get('enable', False)
                subscriptions.append(reverse)
        result.append({**item,'snapshot':snapshot,'subscriptions': subscriptions,
                       'sourceRoot':item['targetRoot'],'targetRoot':item['sourceRoot'],'actions':[]})
    return result
