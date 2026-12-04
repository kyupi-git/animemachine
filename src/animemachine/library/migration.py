"""Previewed, journaled directory moves, merges and file-level partitions.

The server stores immutable plans. The browser confirms their digest and never
submits executable file actions. User content is never overwritten or deleted
as a duplicate; uncertain mappings remain review items.
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import threading
import time
import unicodedata
import uuid
from pathlib import Path
from typing import Any, Callable

from ..storage import path_policy
from ..storage.atomic import rename_new
from ..storage.sleep import StorageSleepingError, require_awake
from . import history
from . import corrections, editions, external, layout, media, migration_index, managed_migration
from ..catalog.episodes import _episode_start_number, normalize_sequence, parse_episode

_LOCK = threading.RLock()
_MAX_FILES = 200000
_SUBTITLES={'.ass','.ssa','.srt','.vtt','.sup','.idx','.sub'}
_READ_LEASES = threading.local()


def active(root: Path | None,db_path: Path) -> bool:
    """Read the shared lease before a scanner touches or publishes this root."""
    state=Path(os.getenv('ANM_STATE_DIR',str(db_path.parent))) / 'library-migration.sqlite3'
    if not state.is_file():
        return False
    try:
        with contextlib.closing(sqlite3.connect(state.absolute().as_uri()+'?mode=ro',uri=True,timeout=.5)) as db:
            db.row_factory = sqlite3.Row
            if root is None:
                rows = db.execute('SELECT * FROM library_migration_lease WHERE expires>? AND expires<=?',
                                  (time.time(), time.time() + 120)).fetchall()
                return any('purpose' not in row.keys() or row['purpose'] == 'migration' for row in rows)
            key = _key(root)
            row = db.execute('SELECT * FROM library_migration_lease WHERE root_key=? AND expires>? AND expires<=?',
                             (key,time.time(),time.time() + 120)).fetchone()
            owned = getattr(_READ_LEASES, 'owned', {}).get(key)
            if owned:
                return not (row and row['token'] == owned[0] and 'purpose' in row.keys() and row['purpose'] == 'scan')
            return bool(row and ('purpose' not in row.keys() or row['purpose'] in {'migration', 'scan_stopping'}))
    except sqlite3.Error:
        # An unreadable journal cannot safely authorize a competing inventory
        # publication. Cached media and unrelated roots remain available.
        return True


def read_checkpoint() -> None:
    for _token, store in getattr(_READ_LEASES, 'owned', {}).values():
        store._check_lease()


@contextlib.contextmanager
def scan_reservation(root: Path, db_path: Path):
    """One filesystem scan per root; a confirmed move can request a handoff."""
    key = _key(root)
    if key in getattr(_READ_LEASES, 'owned', {}):
        read_checkpoint()
        yield True
        return
    path = Path(os.getenv('ANM_STATE_DIR', str(db_path.parent))) / 'library-migration.sqlite3'
    store = Store(path)
    acquired = False
    try:
        with store._lease(root, purpose='scan'):
            acquired = True
            yield True
    except ValueError as exc:
        if acquired or str(exc) != 'migration_busy':
            raise
        yield False


def public_plan(plan: dict[str,Any],*,complete: bool=False) -> dict[str,Any]:
    """Bound response size; confirmation always refers to the stored full plan."""
    fields=('planId','digest','state','error','count','bytes','conflicts','kept','done','undoPlanId','canRollback','managedCount','managedWarning')
    return {**{key:plan.get(key) for key in fields},'managedCount':len(plan.get('managed',[])),
            'scopes':[{key:row.get(key) for key in ('source','target','operation','bgmId')} for row in plan['scopes']],
            'files':[{key:row.get(key) for key in ('source','target','operation','state')} for row in (plan['actions'] if complete else plan['actions'][:200])],
            'truncated':not complete and len(plan['actions'])>200}


def browse(config: dict[str,Any],path: str='',*,offset: int=0) -> dict[str,Any]:
    root=_check_root(config)
    if type(offset) is not int or offset<0 or not isinstance(path,str):
        raise ValueError('migration_invalid_mapping')
    folder=root
    if path:
        try:
            parts=Path(path).relative_to(root).parts
        except ValueError as exc:
            raise ValueError('migration_path_outside_library') from exc
        if '..' in parts:
            raise ValueError('migration_path_outside_library')
        # Use the requested components as selectors among entries of the
        # authorized parent. Only paths returned by the filesystem are opened.
        for part in parts:
            require_awake(root,config)
            with os.scandir(folder) as entries:
                component=os.path.normcase(part)
                child=next((entry for entry in entries if os.path.normcase(entry.name)==component),None)
                if child is None or child.name.startswith('.anm-migration-'):
                    raise ValueError('migration_directory_required')
                folder=_guard(Path(child.path),root,config,existing=True)
                if not child.is_dir(follow_symlinks=False):
                    raise ValueError('migration_directory_required')
    items: list[dict[str,Any]]=[]
    # scandir only reads one directory. Large libraries are browsed in bounded
    # pages, not recursively scanned when the dialog opens.
    with os.scandir(folder) as entries:
        visible=0
        for entry in entries:
            require_awake(root,config)
            if entry.is_symlink() or path_policy.is_junction(Path(entry.path)) or entry.name.startswith('.anm-migration-'):
                continue
            if visible<offset:
                visible+=1
                continue
            if len(items)==200:
                return {'path':str(folder),'parent':str(folder.parent) if folder!=root else '',
                        'items':items,'hasMore':True,'offset':offset,'separator':os.sep}
            visible+=1
            items.append({'name':entry.name,'path':entry.path,'directory':entry.is_dir(follow_symlinks=False)})
    return {'path':str(folder),'parent':str(folder.parent) if folder!=root else '',
            'items':items,'hasMore':False,'offset':offset,'separator':os.sep}


def suggested_name(db_path: Path,config: dict[str,Any],bgm_id: int) -> str:
    with contextlib.closing(sqlite3.connect(db_path.absolute().as_uri()+'?mode=ro',uri=True)) as db:
        db.row_factory=sqlite3.Row
        row=db.execute('SELECT * FROM anime_work WHERE bgm_id=?',(bgm_id,)).fetchone()
    if row is None:
        raise ValueError('migration_unknown_work')
    work=dict(row)
    return layout.format_work_directory(config['naming']['workTemplate'],
        date=str(work.get('directory_date') or str(work.get('start_month') or '0000_00').replace('-','_')),
        title=str(work.get('directory_title') or work['title_ja']))


def _key(path: Path) -> str:
    return unicodedata.normalize('NFKC',str(path.absolute())).replace('\\','/').casefold()


def _physical_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(path))


def _inside(path: Path, root: Path) -> bool:
    try:
        path.absolute().relative_to(root.absolute())
        return True
    except ValueError:
        return False


def _guard(path: Path, root: Path, config: dict[str,Any], *, existing: bool = False) -> Path:
    require_awake(root,config)
    if '..' in path.parts or not path.is_absolute() or not _inside(path,root) or path.absolute() == root.absolute():
        raise ValueError('migration_path_outside_library')
    relative = path.absolute().relative_to(root.absolute())
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink() or path_policy.is_junction(current):
            raise ValueError('migration_linked_path')
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        if current != path and not stat.S_ISDIR(info.st_mode):
            raise ValueError('migration_parent_is_file')
    if existing:
        path_policy.authorize_existing(path,[root],config=config)
    protected = [str(row.get('path') or '') for row in config.get('externalLibraries',[]) if row.get('enabled') and row.get('readOnly')]
    media = str(config.get('components',{}).get('aniRss',{}).get('mediaPath') or '')
    if media:
        protected.append(media)
    if any(value and (_inside(path,Path(value)) or _inside(Path(value),path)) for value in protected):
        raise ValueError('migration_read_only_source')
    return path


def _fingerprint(path: Path) -> dict[str,int]:
    item = path.lstat()
    if not (stat.S_ISREG(item.st_mode) or stat.S_ISDIR(item.st_mode)):
        raise ValueError('migration_unsupported_file')
    return {'size':item.st_size,'modified':item.st_mtime_ns,'device':item.st_dev,'inode':item.st_ino}


def _manifest(path: Path, root: Path, config: dict[str,Any]) -> list[dict[str,Any]]:
    result = []
    pending = [path]
    while pending:
        current = _guard(pending.pop(),root,config,existing=True)
        data = _fingerprint(current)
        kind = 'directory' if current.is_dir() else 'file'
        result.append({'relative':str(current.relative_to(path)),'kind':kind,**data})
        if len(result)>_MAX_FILES:
            raise ValueError('migration_scope_too_large')
        if kind == 'directory':
            with os.scandir(current) as entries:
                pending.extend(Path(row.path) for row in entries)
    return sorted(result,key=lambda row:row['relative'])


def _digest(path: Path, root: Path, config: dict[str,Any]) -> str:
    digest = hashlib.sha256()
    with path_policy.open_authorized(path,[root],config=config) as (stream,_,_):
        while data := stream.read(4*1024*1024):
            require_awake(root,config)
            digest.update(data)
    return digest.hexdigest()


def _check_root(config: dict[str,Any]) -> Path:
    value = str(config.get('deployment',{}).get('libraryUncRoot') or '')
    if not value or not Path(value).is_absolute():
        raise ValueError('local_library_unavailable')
    root = Path(value).absolute()
    require_awake(root,config)
    if not root.is_dir():
        raise OSError('local_library_unavailable')
    return root


def _protected_owners(db_path: Path) -> list[Path]:
    with contextlib.closing(sqlite3.connect(db_path.absolute().as_uri()+'?mode=ro',uri=True)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'runtime_work' not in tables:
            return []
        owners: set[Path] = set()
        if {'runtime_torrent_work','runtime_submission'} <= tables:
            owners.update(Path(row[0]) for row in db.execute('''SELECT DISTINCT w.target_unc FROM runtime_work w
                JOIN runtime_torrent_work tw ON tw.private_work_id=w.private_work_id
                JOIN runtime_submission s ON s.info_hash=tw.info_hash WHERE s.qbt_state<>'missing' '''))
        if 'ani_rss_subscription' in tables:
            owners.update(Path(row[0]) for row in db.execute('''SELECT DISTINCT w.target_unc FROM runtime_work w
                JOIN ani_rss_subscription s ON s.anime_id=w.anime_id WHERE s.deleted_at IS NULL'''))
        return sorted(owners, key=str)


def _verify_identities(db_path: Path,mappings: list[dict[str,Any]]) -> None:
    with contextlib.closing(sqlite3.connect(db_path.absolute().as_uri()+'?mode=ro',uri=True)) as db:
        tables={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for mapping in mappings:
            bgm_id=mapping.get('bgmId')
            if bgm_id is None:
                continue
            if not db.execute('SELECT 1 FROM anime_work WHERE bgm_id=?',(bgm_id,)).fetchone():
                raise ValueError('migration_unknown_work')
            source,target=mapping['source'],mapping['target']
            if 'external_media_file' in tables:
                indexed=list(db.execute('''SELECT f.absolute_path,w.bgm_id,f.size,f.mtime_ns FROM external_media_file f
                    LEFT JOIN anime_work w ON w.id=f.anime_id AND f.match_state='verified'
                    WHERE f.absolute_path=? OR instr(f.absolute_path,?)=1''',(source,source+os.sep)))
                verified={_physical_key(Path(path)): (identity, size, modified)
                          for path, identity, size, modified in indexed if identity is not None}
                identities={identity for _,identity,_,_ in indexed if identity is not None}
                if identities-{bgm_id}:
                    raise ValueError('migration_mixed_works')
                if indexed and any(
                    entry['kind']=='file' and media.is_main_video(Path(entry['relative']))
                    and verified.get(_physical_key(Path(source)/entry['relative']))!=(bgm_id,entry['size'],entry['modified'])
                    for entry in mapping.get('manifest',[]) if entry['relative']!='.'
                ):
                    raise ValueError('migration_unverified_work_files')
            if 'runtime_work' in tables:
                other=db.execute('SELECT w.bgm_id FROM runtime_work r JOIN anime_work w ON w.id=r.anime_id WHERE r.target_unc=?',(target,)).fetchone()
                if other and other[0]!=bgm_id:
                    raise ValueError('migration_directory_identity_changed')


def _with_companions(mappings: list[dict[str,Any]],root: Path,config: dict[str,Any]) -> list[dict[str,Any]]:
    """Keep per-video sidecar subtitles together; shared extras stay in place."""
    selected={_physical_key(Path(str(row.get('source') or ''))) for row in mappings if isinstance(row,dict)}
    result=list(mappings)
    cache: dict[Path,list[Path]]={}
    for row in mappings:
        if not isinstance(row,dict):
            continue
        source=_guard(Path(str(row.get('source') or '')),root,config,existing=True)
        target=_guard(Path(str(row.get('target') or '')),root,config)
        if not source.is_file() or not media.is_main_video(source):
            continue
        if source.parent not in cache:
            candidates=[]
            with os.scandir(source.parent) as entries:
                for entry in entries:
                    require_awake(root,config)
                    if Path(entry.name).suffix.lower() in _SUBTITLES and entry.is_file(follow_symlinks=False):
                        candidates.append(Path(entry.path))
                        if len(candidates)>_MAX_FILES:
                            raise ValueError('migration_scope_too_large')
            cache[source.parent]=candidates
        prefix=source.stem.casefold()
        for path in cache[source.parent]:
            if _physical_key(path) in selected or not (path.stem.casefold()==prefix or path.stem.casefold().startswith(prefix+'.')):
                continue
            selected.add(_physical_key(path))
            destination=target.with_name(target.stem+path.name[len(source.stem):])
            result.append({**row,'source':str(path),'target':str(destination)})
    return result


def _check_space(actions: list[dict[str,Any]],root: Path,config: dict[str,Any]) -> None:
    required: dict[int,int]={}
    available: dict[int,int]={}
    ancestors: dict[Path,tuple[int,int]]={}
    for action in actions:
        if action['state']!='ready':
            continue
        target=Path(action['target']).parent
        if target not in ancestors:
            existing=target
            while existing!=root:
                _guard(existing,root,config)
                if existing.is_dir():
                    break
                existing=existing.parent
            require_awake(existing,config)
            device=existing.stat().st_dev
            ancestors[target]=(device,shutil.disk_usage(existing).free)
        device,free=ancestors[target]
        available[device]=min(available.get(device,free),free)
        if action['operation']=='copy' or action['baseline']['device']!=device:
            required[device]=required.get(device,0)+action['baseline']['size']
    if any(size+8*1024*1024>available[device] for device,size in required.items()):
        raise ValueError('migration_insufficient_space')


class Manager:
    """One asynchronous library operation; closing a page never loses its plan."""
    def __init__(self,store: Store,db_path: Path,configuration: Callable[[],dict[str,Any]]):
        self.store=store; self.db_path=db_path; self.configuration=configuration
        self._lock=threading.Lock()
        self._job: dict[str,Any]={'state':'idle'}

    def snapshot(self) -> dict[str,Any]:
        with self._lock:
            result=json.loads(json.dumps(self._job))
        if result.get('state')=='running' and result.get('planId'):
            try:
                with contextlib.closing(self.store.connect()) as db:
                    phases={row[0] for row in db.execute('SELECT phase FROM library_migration_provider WHERE plan_id=?',(result['planId'],))}
                result['phase']='provider_check' if phases & {'checking','check_requested'} else 'provider_sync' if phases & {'pausing','switching','resuming'} else ''
            except sqlite3.Error:
                result['phase']=''
        return result

    def start(self,request: dict[str,Any]) -> bool:
        action=request.get('action')
        if action not in {'prepare','execute','rollback'}:
            raise ValueError('migration_invalid_mapping')
        request=json.loads(json.dumps(request))
        config=self.configuration()
        require_awake(str(config.get('deployment',{}).get('libraryUncRoot') or ''),config)
        with self._lock:
            if self._job['state']=='running':
                return False
            self._job={'state':'running','action':action,'done':0,'planId':request.get('planId')}
        def progress(value: dict[str,Any]):
            with self._lock:
                self._job.update(value)
        def run():
            try:
                if action=='prepare':
                    result=self.store.prepare(self.db_path,config,request.get('mappings'))
                else:
                    operation=self.store.execute if action=='execute' else self.store.rollback
                    kwargs={'progress':progress} if action=='execute' else {}
                    result=operation(request.get('planId'),request.get('digest'),self.db_path,config,**kwargs)
                with self._lock:
                    self._job={'state':'complete','action':action,'done':result.get('done',0),'total':result['count'],
                               'plan':public_plan(result)}
            except Exception as exc:
                # Journal retains filesystem evidence; API errors contain no
                # paths or provider credentials from third-party exceptions.
                message=str(exc)
                error=message if re.fullmatch(r'(?:migration|local_library)_[a-z_]+',message) or isinstance(exc,StorageSleepingError) else 'migration_io_failed'
                with self._lock:
                    self._job={'state':'failed','action':action,'error':error}
        threading.Thread(target=run,daemon=True,name='anm-library-migration').start()
        return True


class Store:
    def __init__(self,path: Path,*,publication_lock: Any=None,runtime_db: Path | None=None,viewing_store: Any=None):
        self.path=path
        self.runtime_db=runtime_db
        self.viewing_store=viewing_store
        self.publication_lock=publication_lock or threading.RLock()
        path.parent.mkdir(parents=True,exist_ok=True)
        with contextlib.closing(self.connect()) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''CREATE TABLE IF NOT EXISTS library_migration(
                plan_id TEXT PRIMARY KEY,digest TEXT NOT NULL,plan_json TEXT NOT NULL,state TEXT NOT NULL,
                created_at REAL NOT NULL,updated_at REAL NOT NULL,error TEXT);
                CREATE TABLE IF NOT EXISTS library_migration_step(
                plan_id TEXT NOT NULL,ordinal INTEGER NOT NULL,state TEXT NOT NULL,
                result_json TEXT NOT NULL DEFAULT '{}',PRIMARY KEY(plan_id,ordinal));
                CREATE TABLE IF NOT EXISTS library_migration_lease(
                root_key TEXT PRIMARY KEY,token TEXT NOT NULL,expires REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS library_migration_directory(
                plan_id TEXT NOT NULL,path TEXT NOT NULL,device TEXT NOT NULL,inode TEXT NOT NULL,
                PRIMARY KEY(plan_id,path));
                CREATE TABLE IF NOT EXISTS library_migration_index(
                plan_id TEXT NOT NULL,role TEXT NOT NULL,path TEXT NOT NULL,patches_json TEXT NOT NULL,
                PRIMARY KEY(plan_id,role));
                CREATE TABLE IF NOT EXISTS library_migration_provider(
                plan_id TEXT NOT NULL,ordinal INTEGER NOT NULL,phase TEXT NOT NULL,
                PRIMARY KEY(plan_id,ordinal));''')
            if 'undo_plan_id' not in {row[1] for row in db.execute('PRAGMA table_info(library_migration)')}:
                db.execute('ALTER TABLE library_migration ADD COLUMN undo_plan_id TEXT')
            if 'purpose' not in {row[1] for row in db.execute('PRAGMA table_info(library_migration_lease)')}:
                db.execute("ALTER TABLE library_migration_lease ADD COLUMN purpose TEXT NOT NULL DEFAULT 'migration'")
        self._lease_lost=threading.Event()
        self._local=threading.local()
        self._provider_check: Callable[[],None] | None=None
        self._provider_check_at=0.0

    def connect(self):
        db=sqlite3.connect(self.path,timeout=15)
        db.row_factory=sqlite3.Row
        return db

    def prepare(self,db_path: Path,config: dict[str,Any],mappings: list[dict[str,Any]],*,
                _managed: list[dict[str,Any]] | None=None,_companions: bool=True) -> dict[str,Any]:
        root=_check_root(config)
        if not isinstance(mappings,list) or not mappings or len(mappings)>2000:
            raise ValueError('migration_selection_required')
        if _companions:
            mappings=_with_companions(mappings,root,config)
        protected=_protected_owners(db_path)
        internal_owners={Path(value) for row in (_managed or []) for value in (row['sourceRoot'],row['targetRoot'])}
        actions: list[dict[str,Any]]=[]
        scopes: list[dict[str,Any]]=[]
        source_keys=set()
        target_keys=set()
        manifest_count=0
        with contextlib.closing(sqlite3.connect(db_path.absolute().as_uri()+'?mode=ro',uri=True)) as db:
            db.row_factory=sqlite3.Row
            identities={row['bgm_id']:dict(row) for row in db.execute('SELECT * FROM anime_work')}
        for mapping in mappings:
            if not isinstance(mapping,dict):
                raise ValueError('migration_invalid_mapping')
            source=_guard(Path(str(mapping.get('source') or '')),root,config,existing=True)
            target=_guard(Path(str(mapping.get('target') or '')),root,config)
            bgm_id=mapping.get('bgmId')
            if bgm_id is not None and (type(bgm_id) is not int or bgm_id not in identities):
                raise ValueError('migration_unknown_work')
            data_paths=(self.path.parent,db_path.absolute(),*((self.runtime_db.absolute(),) if self.runtime_db else ()))
            actual_source,actual_target=source.resolve(),target.resolve()
            actual_data=[path.resolve() for path in data_paths]
            if any(_inside(path,actual_source) or _inside(actual_source,path)
                   or _inside(actual_target,path) or _inside(path,actual_target) for path in actual_data):
                raise ValueError('migration_application_data')
            operation=str(mapping.get('operation') or 'move')
            if operation not in {'move','copy'}:
                raise ValueError('migration_invalid_mapping')
            if source==target or _inside(target,source) or _inside(source,target):
                raise ValueError('migration_overlapping_paths')
            if any(_inside(source,Path(row['source'])) or _inside(Path(row['source']),source) for row in scopes):
                raise ValueError('migration_overlapping_sources')
            if any((_inside(target,path) or _inside(path,target)) and path not in internal_owners for path in protected):
                raise ValueError('migration_downloader_uses_target')
            if operation=='move' and any((_inside(source,path) or _inside(path,source)) and path not in internal_owners and path!=source for path in protected):
                raise ValueError('migration_downloader_uses_path')
            manifest=_manifest(source,root,config)
            manifest_count+=len(manifest)
            if manifest_count>_MAX_FILES:
                raise ValueError('migration_scope_too_large')
            scopes.append({'source':str(source),'target':str(target),'operation':operation,'manifest':manifest,
                           'bgmId':mapping.get('bgmId')})
            for entry in manifest:
                if entry['kind']!='file':
                    continue
                src=source/entry['relative'] if source.is_dir() else source
                dst=target/entry['relative'] if source.is_dir() else target
                _guard(dst,root,config)
                # Width/punctuation variants can be distinct real filenames.
                # Coordination aliases must never collapse file operations.
                source_key,target_key=_physical_key(src),_physical_key(dst)
                if source_key in source_keys or target_key in target_keys:
                    raise ValueError('migration_duplicate_target')
                source_keys.add(source_key); target_keys.add(target_key)
                state='ready'
                proof=_digest(src,root,config) if not entry['inode'] else None
                if dst.exists():
                    if not dst.is_file():
                        state='conflict'
                    elif src.samefile(dst):
                        state='keep'
                    elif src.stat().st_size==dst.stat().st_size:
                        proof=_digest(src,root,config)
                        state='keep' if proof==_digest(dst,root,config) else 'conflict'
                    else:
                        state='conflict'
                actions.append({'source':str(src),'target':str(dst),'operation':operation,'state':state,
                                'baseline':{key:entry[key] for key in ('size','modified','device','inode')},
                                'sha256':proof,'bgmId':mapping.get('bgmId')})
        _verify_identities(db_path,scopes)
        if source_keys & target_keys:
            raise ValueError('migration_overlapping_paths')
        groups: dict[tuple[int,str],list[dict[str,Any]]]={}
        versions=editions.classify([Path(row['source']) for row in actions if row.get('bgmId') and media.is_main_video(Path(row['source']))])
        for action in actions:
            path=Path(action['source'])
            if path in versions:
                groups.setdefault((action['bgmId'],versions[path][0]),[]).append(action)
        for (bgm_id,_),members in groups.items():
            work=identities[bgm_id]; count=int(work.get('episode_count') or 0)
            with contextlib.closing(sqlite3.connect(db_path.absolute().as_uri()+'?mode=ro',uri=True)) as db:
                start=_episode_start_number(db,int(work['id']),count,work.get('episode_start_number')) if count else None
            for action in members:
                action['episode']=parse_episode(Path(action['source']).name,None if start and start>1 else count)[1]
            numbers,scheme=normalize_sequence((row['episode'] for row in members if row['episode'] is not None),count,start)
            for action in members:
                action.update(episode=None if scheme=='unresolved' else numbers.get(action['episode']),numbering=scheme)
        managed=_managed if _managed is not None else managed_migration.preview(db_path,config,scopes,actions,protected)
        managed_migration.require_unmanaged_paths(config,scopes,managed)
        plan={'root':str(root),'scopes':scopes,'actions':actions,'managed':managed,'count':len(actions),
              'bytes':sum(row['baseline']['size'] for row in actions if row['state']=='ready'),
              'conflicts':sum(row['state']=='conflict' for row in actions),'kept':sum(row['state']=='keep' for row in actions)}
        encoded=json.dumps(plan,ensure_ascii=False,sort_keys=True,separators=(',',':'))
        plan_id=uuid.uuid4().hex
        digest=hashlib.sha256(encoded.encode()).hexdigest()
        with contextlib.closing(self.connect()) as db,db:
            db.execute('INSERT INTO library_migration(plan_id,digest,plan_json,state,created_at,updated_at) VALUES(?,?,?,?,?,?)',
                       (plan_id,digest,encoded,'preview',time.time(),time.time()))
        return {'planId':plan_id,'digest':digest,'state':'preview',**plan}

    def recent(self,limit: int=20) -> list[dict[str,Any]]:
        with contextlib.closing(self.connect()) as db:
            rows=db.execute('''SELECT p.plan_id FROM library_migration p WHERE NOT EXISTS(
                SELECT 1 FROM library_migration parent WHERE parent.undo_plan_id=p.plan_id)
                ORDER BY p.created_at DESC LIMIT ?''',(max(1,min(limit,50)),)).fetchall()
        return [public_plan(self.get(row[0])) for row in rows]

    def get(self,plan_id: str) -> dict[str,Any]:
        if not isinstance(plan_id,str) or not re.fullmatch('[0-9a-f]{32}',plan_id):
            raise ValueError('migration_invalid_plan')
        with contextlib.closing(self.connect()) as db:
            row=db.execute('SELECT * FROM library_migration WHERE plan_id=?',(plan_id,)).fetchone()
            steps=[dict(item) for item in db.execute('SELECT ordinal,state,result_json FROM library_migration_step WHERE plan_id=? ORDER BY ordinal',(plan_id,))]
        if row is None:
            raise ValueError('migration_missing_plan')
        plan=json.loads(row['plan_json'])
        if hashlib.sha256(row['plan_json'].encode()).hexdigest()!=row['digest']:
            raise ValueError('migration_plan_changed')
        with contextlib.closing(self.connect()) as db:
            lease=db.execute("SELECT expires FROM library_migration_lease WHERE root_key=? AND purpose='migration' AND expires<=?",
                             (_key(Path(plan['root'])),time.time() + 120)).fetchone()
            provider_rows=db.execute('SELECT ordinal,phase FROM library_migration_provider WHERE plan_id=?',(plan_id,)).fetchall()
            provider_states=[entry['phase'] for entry in provider_rows]
            warning=bool(db.execute("SELECT 1 FROM library_migration_provider WHERE plan_id IN (?,?) AND phase='paused_incomplete' LIMIT 1",(plan_id,row['undo_plan_id'])).fetchone())
        state='interrupted' if row['state']=='running' and (not lease or lease[0]<=time.time()) else row['state']
        return {**plan,'planId':plan_id,'digest':row['digest'],'state':state,'error':row['error'],
                'done':sum(item['state']=='applied' for item in steps),'steps':steps,'undoPlanId':row['undo_plan_id'],
                'managedCount':len(plan.get('managed',[])),'managedSettled':bool(provider_states) and all(phase=='resumed' for phase in provider_states),
                'providerPhases':{entry['ordinal']:entry['phase'] for entry in provider_rows},
                'managedWarning':warning,
                'canRollback':state!='reverted' and (state in {'complete','rolling_back'} or bool(provider_states) or any(item['state'] in {'applied','reverting'} for item in steps))}

    def _mkdir(self,plan_id: str,path: Path,root: Path,config: dict[str,Any]):
        current=root
        for part in path.relative_to(root).parts:
            self._check_lease()
            current=_guard(current/part,root,config)
            try:
                current.mkdir()
            except FileExistsError:
                if not current.is_dir():
                    raise ValueError('migration_parent_is_file') from None
            else:
                info=_fingerprint(current)
                with contextlib.closing(self.connect()) as db,db:
                    db.execute('INSERT OR IGNORE INTO library_migration_directory VALUES(?,?,?,?)',
                               (plan_id,str(current),hex(info['device']),hex(info['inode'])))

    def _cleanup_directories(self,plan_id: str,root: Path,config: dict[str,Any]):
        with contextlib.closing(self.connect()) as db:
            rows=db.execute('SELECT path,device,inode FROM library_migration_directory WHERE plan_id=?',(plan_id,)).fetchall()
        for name,device,inode in sorted(rows,key=lambda row:len(Path(row[0]).parts),reverse=True):
            path=_guard(Path(name),root,config)
            try:
                current=_fingerprint(path)
                if int(str(inode),16) and (current['device'],current['inode'])==(int(str(device),16),int(str(inode),16)):
                    path.rmdir()
            except FileNotFoundError:
                pass
            except OSError as exc:
                if exc.errno not in {errno.ENOTEMPTY,errno.EEXIST}:
                    raise

    @contextlib.contextmanager
    def _lease(self,root: Path, *, purpose: str = 'migration'):
        key=_key(root); token=uuid.uuid4().hex
        if purpose == 'migration' and key in getattr(_READ_LEASES, 'owned', {}):
            raise ValueError('migration_busy')
        if getattr(self._local,'lease_key',None)==key:
            self._check_lease()
            yield
            return
        deadline = time.monotonic() + 15
        while True:
            busy = False
            with contextlib.closing(self.connect()) as db,db:
                db.execute('BEGIN IMMEDIATE')
                row=db.execute('SELECT expires,purpose FROM library_migration_lease WHERE root_key=?',(key,)).fetchone()
                if row and time.time()<row[0]<=time.time()+120:
                    if purpose != 'migration' or row['purpose'] not in {'scan', 'scan_stopping'}:
                        raise ValueError('migration_busy')
                    db.execute("UPDATE library_migration_lease SET purpose='scan_stopping' WHERE root_key=?", (key,))
                    busy = True
                else:
                    db.execute('INSERT OR REPLACE INTO library_migration_lease(root_key,token,expires,purpose) VALUES(?,?,?,?)',
                               (key,token,time.time()+60,purpose))
            if not busy:
                break
            if time.monotonic() >= deadline:
                raise ValueError('migration_busy')
            time.sleep(.1)
        stop=threading.Event(); self._lease_lost.clear()
        def beat():
            while not stop.wait(10):
                try:
                    with contextlib.closing(self.connect()) as db,db:
                        changed=db.execute('UPDATE library_migration_lease SET expires=? WHERE root_key=? AND token=? AND purpose=?',
                                           (time.time()+60,key,token,purpose)).rowcount
                    if not changed:
                        self._lease_lost.set(); return
                except sqlite3.Error:
                    self._lease_lost.set(); return
        thread=threading.Thread(target=beat,daemon=True,name='anm-migration-lease')
        thread.start()
        self._local.lease_key=key
        self._local.lease_token=token
        self._local.lease_purpose=purpose
        self._local.lease_check_at=0.0
        if purpose == 'scan':
            _READ_LEASES.owned = {**getattr(_READ_LEASES, 'owned', {}), key: (token, self)}
        try:
            yield
        finally:
            self._local.lease_key=None
            if purpose == 'scan':
                _READ_LEASES.owned = {k: value for k, value in getattr(_READ_LEASES, 'owned', {}).items() if k != key}
            stop.set(); thread.join(timeout=16)
            with contextlib.closing(self.connect()) as db,db:
                db.execute('DELETE FROM library_migration_lease WHERE root_key=? AND token=?',(key,token))

    def _check_lease(self):
        key = getattr(self._local, 'lease_key', None)
        if key and time.monotonic() >= self._local.lease_check_at:
            self._local.lease_check_at = time.monotonic() + .25
            with contextlib.closing(self.connect()) as db:
                row = db.execute('SELECT token,expires,purpose FROM library_migration_lease WHERE root_key=?', (key,)).fetchone()
            if (not row or row['token'] != self._local.lease_token or not time.time() < row['expires'] <= time.time()+120
                    or row['purpose'] != self._local.lease_purpose):
                self._lease_lost.set()
        if self._lease_lost.is_set():
            if getattr(self._local, 'lease_purpose', None) == 'scan':
                from .inventory import ScanDeferred
                raise ScanDeferred('media scan yielded to library organization')
            raise RuntimeError('migration_lease_lost')
        if self._provider_check and time.monotonic()>=self._provider_check_at:
            self._provider_check_at=time.monotonic()+5
            self._provider_check()

    def _provider_phase(self,plan_id: str,index: int,phase: str):
        with contextlib.closing(self.connect()) as db,db:
            db.execute('INSERT INTO library_migration_provider VALUES(?,?,?) ON CONFLICT(plan_id,ordinal) DO UPDATE SET phase=excluded.phase',
                       (plan_id,index,phase))

    def _managed_targets(self,plan_id: str,root: Path,config: dict[str,Any]):
        plan=self.get(plan_id)
        proofs={plan['actions'][row['ordinal']]['target']:json.loads(row['result_json'])['fingerprint']
                for row in plan['steps'] if row['state']=='applied'}
        for participant in plan.get('managed',[]):
            for relative,baseline in participant['proofs'].items():
                target=_guard(Path(participant['targetRoot']).joinpath(*Path(relative).parts),root,config,existing=True)
                if _fingerprint(target)!=proofs.get(str(target),baseline):
                    raise ValueError('migration_files_changed')

    def _state(self,plan_id: str,state: str,error: str | None = None):
        with contextlib.closing(self.connect()) as db,db:
            db.execute('UPDATE library_migration SET state=?,error=?,updated_at=? WHERE plan_id=?',
                       (state,error,time.time(),plan_id))

    def _step(self,plan_id: str,index: int,state: str,result: dict[str,Any]):
        with contextlib.closing(self.connect()) as db,db:
            db.execute('''INSERT INTO library_migration_step VALUES(?,?,?,?) ON CONFLICT(plan_id,ordinal)
                DO UPDATE SET state=excluded.state,result_json=excluded.result_json''',
                       (plan_id,index,state,json.dumps(result)))

    def _publish_file(self,plan_id: str,index: int,action: dict[str,Any],result: dict[str,Any],db_path: Path,config: dict[str,Any]):
        """Publish actual paths/identity and recoverable history in a short transaction."""
        source,target=action['source'],action['target']
        if action['operation']=='move' and self.runtime_db and self.runtime_db.is_file():
            with self.publication_lock,contextlib.closing(sqlite3.connect(self.runtime_db,timeout=30)) as operational,operational:
                migration_index.file_paths(operational,source,target,Path(config['deployment']['libraryUncRoot']),operational=True)
        with self.publication_lock,contextlib.closing(sqlite3.connect(db_path,timeout=30)) as db:
            db.row_factory=sqlite3.Row
            external.migrate(db); history.migrate(db); corrections.migrate(db)
            tables={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            work=db.execute('SELECT id FROM anime_work WHERE bgm_id=?',(action.get('bgmId'),)).fetchone() if action.get('bgmId') else None
            with db:
                existing=db.execute('SELECT * FROM external_media_file WHERE absolute_path=?',(source,)).fetchall()
                for row in existing:
                    values=dict(row)
                    values.update(absolute_path=target,size=result['fingerprint']['size'],mtime_ns=result['fingerprint']['modified'])
                    if work:
                        values.update(anime_id=work[0],match_state='verified')
                    if action['operation']=='move':
                        db.execute('DELETE FROM external_media_file WHERE source_id=? AND absolute_path=?',(row['source_id'],source))
                        if 'external_media_override' in tables:
                            db.execute('UPDATE external_media_override SET absolute_path=?,mtime_ns=? WHERE source_id=? AND absolute_path=?',
                                       (target,values['mtime_ns'],row['source_id'],source))
                    fields=list(values)
                    db.execute(f'INSERT INTO external_media_file({",".join(fields)}) VALUES({",".join("?" for _ in fields)}) ON CONFLICT(source_id,absolute_path) DO NOTHING',
                               [values[key] for key in fields])
                if not existing and work and media.is_main_video(Path(target)):
                    local=external.local_source(config)
                    stamp=history.utcnow()
                    db.execute('INSERT OR IGNORE INTO external_library_source VALUES(?,?,?,1,?,?,?)',
                               (local['id'],'local',local['path'],'ready',stamp,'{}'))
                    episode=action.get('episode')
                    db.execute('INSERT OR IGNORE INTO external_media_file VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                               (local['id'],target,result['fingerprint']['size'],result['fingerprint']['modified'],
                                work[0],'verified',Path(target).stem,None,None,None,episode,
                                json.dumps({'method':'confirmed_migration','planId':plan_id,'numbering':action.get('numbering','local')}),stamp))
                if work:
                    # The confirmed title association survives future directory
                    # rescans, including generic filenames and mixed collections.
                    for row in db.execute('SELECT * FROM external_media_file WHERE absolute_path=?',(target,)).fetchall():
                        original=json.dumps({key:row[key] for key in corrections.AUTO_FIELDS})
                        db.execute('''INSERT INTO external_media_override VALUES(?,?,?,?,1,?,?,?,?)
                            ON CONFLICT(source_id,absolute_path) DO UPDATE SET bgm_id=excluded.bgm_id,
                            episode_number=excluded.episode_number,revision=external_media_override.revision+1,
                            size=excluded.size,mtime_ns=excluded.mtime_ns,updated_at=excluded.updated_at''',
                            (row['source_id'],target,action['bgmId'],row['episode_number'],original,row['size'],row['mtime_ns'],time.time()))
                if action['operation']=='move':
                    if 'runtime_local_file' in tables:
                        db.execute('UPDATE runtime_local_file SET absolute_path=?,size=?,mtime=? WHERE absolute_path=?',
                                   (target,result['fingerprint']['size'],result['fingerprint']['modified']/1e9,source))
                    migration_index.file_paths(db,source,target,Path(config['deployment']['libraryUncRoot']))
                if not db.execute('SELECT 1 FROM library_history_event WHERE transaction_id=? AND source_path=? AND target_path=?',
                                  (plan_id,source,target)).fetchone():
                    db.execute('''INSERT INTO library_history_event(transaction_id,operation,source_path,target_path,object_kind,
                        bytes,state,details_json,created_at) VALUES(?,?,?,?,?,?,?,?,?)''',
                               (plan_id,action['operation'],source,target,'file',result['fingerprint']['size'],'applied',
                                json.dumps({'migrationPlan':plan_id,'ordinal':index}),history.utcnow()))
        if action['operation']=='move' and self.viewing_store and action.get('bgmId'):
            size=result['fingerprint']['size']
            old_key=hashlib.sha256(f'local:{source}:{size}'.encode()).hexdigest()
            new_key=hashlib.sha256(f'local:{target}:{size}'.encode()).hexdigest()
            self.viewing_store.rebind_media(action['bgmId'],old_key,new_key)

    def _prepare_indexes(self,plan: dict[str,Any],db_path: Path):
        databases=[('catalog',db_path)]
        if self.runtime_db and self.runtime_db.is_file():
            databases.insert(0,('operational',self.runtime_db))
        with self.publication_lock:
            for role,path in databases:
                with contextlib.closing(self.connect()) as journal:
                    stored=journal.execute('SELECT path FROM library_migration_index WHERE plan_id=? AND role=?',(plan['planId'],role)).fetchone()
                if stored:
                    if stored['path']!=str(path.absolute()):
                        raise ValueError('migration_library_changed')
                    continue
                with contextlib.closing(sqlite3.connect(path,timeout=30)) as db:
                    patches=migration_index.scopes(db,plan,operational=role=='operational')
                with contextlib.closing(self.connect()) as journal,journal:
                    journal.execute('INSERT INTO library_migration_index VALUES(?,?,?,?)',
                                    (plan['planId'],role,str(path.absolute()),json.dumps(patches)))

    def _publish_scopes(self,plan: dict[str,Any],db_path: Path,*,reverse: bool=False,validate_only: bool=False):
        """Replay a durable, affected-row journal; undo restores merged ownership."""
        with contextlib.closing(self.connect()) as journal:
            rows=journal.execute('SELECT * FROM library_migration_index WHERE plan_id=? ORDER BY role DESC',(plan['planId'],)).fetchall()
        for row in rows:
            expected=self.runtime_db if row['role']=='operational' else db_path
            if expected is None or row['path']!=str(expected.absolute()) or not expected.is_file():
                raise ValueError('migration_library_changed')
            with self.publication_lock,contextlib.closing(sqlite3.connect(expected,timeout=30)) as db:
                migration_index.apply(db,json.loads(row['patches_json']),reverse=reverse,validate_only=validate_only,operational=row['role']=='operational')

    def _recover(self,plan: dict[str,Any],root: Path,config: dict[str,Any],db_path: Path):
        for step in plan['steps']:
            if step['state']=='applied':
                continue
            index=step['ordinal']; action=plan['actions'][index]
            source=Path(action['source']); target=Path(action['target'])
            _guard(target,root,config)
            if not target.exists():
                continue
            proof=json.loads(step['result_json'])
            if action.get('sha256') and not proof.get('sha256'):
                proof['sha256']=action['sha256']
            expected=proof.get('fingerprint') or action['baseline']
            if _fingerprint(target)!=expected:
                raise ValueError('migration_files_changed')
            if source.exists():
                _guard(source,root,config,existing=True)
                if _fingerprint(source)!=action['baseline']:
                    raise ValueError('migration_files_changed')
                if not proof.get('sha256') and not source.samefile(target):
                    raise ValueError('migration_files_changed')
                if proof.get('sha256') and _digest(target,root,config)!=proof['sha256']:
                    raise ValueError('migration_files_changed')
                if action['operation']=='move':
                    self._check_lease()
                    source.unlink()
            result={'source':str(source),'target':str(target),'fingerprint':_fingerprint(target),
                    'sha256':proof.get('sha256'),'operation':action['operation']}
            self._publish_file(plan['planId'],index,action,result,db_path,config)
            self._step(plan['planId'],index,'applied',result)

    def _copy(self,plan_id: str,index: int,action: dict[str,Any],root: Path,config: dict[str,Any]) -> str:
        source,target=Path(action['source']),Path(action['target'])
        temporary=target.with_name(f'.anm-migration-{plan_id}-{index}.partial')
        _guard(temporary,root,config)
        with contextlib.closing(self.connect()) as db:
            step=db.execute('SELECT state,result_json FROM library_migration_step WHERE plan_id=? AND ordinal=?',(plan_id,index)).fetchone()
        prior=json.loads(step['result_json']) if step else {}
        if temporary.exists():
            fp=_fingerprint(temporary)
            owned=prior.get('stagingIdentity')
            if not owned or [fp['device'],fp['inode']]!=owned or fp['size']>action['baseline']['size']:
                raise ValueError('migration_partial_changed')
            output=temporary.open('r+b')
        else:
            output=temporary.open('xb+')
            fp=_fingerprint(temporary)
            prior={'stagingIdentity':[fp['device'],fp['inode']]}
            self._step(plan_id,index,'copying',prior)
        proof=hashlib.sha256()
        with output, path_policy.open_authorized(source,[root],config=config) as (stream,_,_):
            remaining=fp['size']
            while remaining:
                self._check_lease()
                require_awake(root,config)
                original=stream.read(min(4*1024*1024,remaining))
                if not original or output.read(len(original))!=original:
                    raise ValueError('migration_partial_changed')
                proof.update(original); remaining-=len(original)
            while data:=stream.read(4*1024*1024):
                self._check_lease()
                require_awake(root,config)
                proof.update(data); output.write(data)
            output.flush(); os.fsync(output.fileno())
        if (_fingerprint(source)!=action['baseline'] or _digest(temporary,root,config)!=proof.hexdigest()
                or action.get('sha256') and proof.hexdigest()!=action['sha256']):
            raise ValueError('migration_files_changed')
        self._check_lease()
        shutil.copystat(source,temporary,follow_symlinks=False)
        self._step(plan_id,index,'copy_ready',{'stagingIdentity':prior['stagingIdentity'],
                                              'fingerprint':_fingerprint(temporary),'sha256':proof.hexdigest()})
        self._check_lease()
        rename_new(temporary,target)
        if action['operation']=='move':
            _guard(source,root,config,existing=True)
            if _fingerprint(source)!=action['baseline']:
                raise ValueError('migration_files_changed')
            source.unlink()
        return proof.hexdigest()

    def execute(self,plan_id: str,digest: str,db_path: Path,config: dict[str,Any],*,
                progress: Callable[[dict[str,Any]],None] | None = None) -> dict[str,Any]:
        if not _LOCK.acquire(blocking=False):
            raise ValueError('migration_busy')
        try:
            with self._lease(_check_root(config)):
                return self._execute(plan_id,digest,db_path,config,progress=progress)
        finally:
            self._provider_check=None
            _LOCK.release()

    def _execute(self,plan_id: str,digest: str,db_path: Path,config: dict[str,Any],*,
                 progress: Callable[[dict[str,Any]],None] | None = None) -> dict[str,Any]:
        try:
            plan=self.get(plan_id)
            if plan['digest']!=digest or plan['conflicts'] or plan['state'] not in {'preview','interrupted','failed','running'}:
                raise ValueError('migration_plan_not_ready')
            root=_check_root(config)
            if str(root)!=plan['root']:
                raise ValueError('migration_library_changed')
            _verify_identities(db_path,plan['scopes'])
            participants=plan.get('managed',[])
            for ordinal,participant in enumerate(participants):
                participant['phase']=plan.get('providerPhases',{}).get(ordinal)
            managed_migration.validate(db_path,config,participants,recovering=bool(plan['steps']))
            managed_migration.require_unmanaged_paths(config,plan['scopes'],participants)
            checkpoint=lambda index,phase:self._provider_phase(plan_id,index,phase)
            if participants:
                managed_migration.pause(config,participants,checkpoint)
                self._provider_check=lambda:managed_migration.require_paused(config,participants)
                self._provider_check_at=0
            if not plan['steps']:
                for scope in plan['scopes']:
                    if _manifest(Path(scope['source']),root,config)!=scope['manifest']:
                        raise ValueError('migration_files_changed')
            self._recover(plan,root,config,db_path)
            plan=self.get(plan_id)
            applied={step['ordinal']:json.loads(step['result_json']) for step in plan['steps'] if step['state']=='applied'}
            allowed=managed_migration.allowed_owners(plan)
            protected=[path for path in _protected_owners(db_path) if path not in allowed]
            for scope in plan['scopes']:
                target_scope=Path(scope['target']);source_scope=Path(scope['source'])
                if any(_inside(target_scope,path) or _inside(path,target_scope) for path in protected):
                    raise ValueError('migration_downloader_uses_target')
                if scope['operation']=='move' and any(_inside(source_scope,path) or _inside(path,source_scope) for path in protected):
                    raise ValueError('migration_downloader_uses_path')
                for entry in scope['manifest']:
                    if entry['kind']=='directory':
                        target=_guard(Path(scope['target'])/entry['relative'],root,config)
                        if target.exists() and not target.is_dir():
                            raise ValueError('migration_directory_required')
            # Validate every action before the first write; later recheck each
            # individual source and destination immediately before committing it.
            for index,action in enumerate(plan['actions']):
                self._check_lease()
                if index in applied or action['state']=='keep':
                    continue
                source=_guard(Path(action['source']),root,config,existing=True)
                target=_guard(Path(action['target']),root,config)
                if _fingerprint(source)!=action['baseline'] or target.exists():
                    raise ValueError('migration_files_changed')
                if action['operation']=='move' and any(_inside(source,path) for path in protected):
                    raise ValueError('migration_downloader_uses_path')
                if any(_inside(target,path) or _inside(path,target) for path in protected):
                    raise ValueError('migration_downloader_uses_target')
            _check_space([action for index,action in enumerate(plan['actions']) if index not in applied],root,config)
            self._prepare_indexes(plan,db_path)
            self._publish_scopes(plan,db_path,validate_only=True)
            self._state(plan_id,'running')
            for index,action in enumerate(plan['actions']):
                self._check_lease()
                if index in applied or action['state']=='keep':
                    continue
                source=_guard(Path(action['source']),root,config,existing=True)
                target=_guard(Path(action['target']),root,config)
                if _fingerprint(source)!=action['baseline']:
                    raise ValueError('migration_files_changed')
                self._mkdir(plan_id,target.parent,root,config)
                _guard(target,root,config)
                prior=next((step for step in plan['steps'] if step['ordinal']==index),None)
                if prior is None:
                    self._step(plan_id,index,'running',{})
                try:
                    if action['operation']=='copy' or prior and prior['state'] in {'copying','copy_ready'}:
                        raise OSError(errno.EXDEV,'copy requested')
                    rename_new(source,target)
                    proof=action.get('sha256')
                except OSError as exc:
                    if exc.errno!=errno.EXDEV:
                        raise
                    proof=self._copy(plan_id,index,action,root,config)
                result={'source':str(source),'target':str(target),'fingerprint':_fingerprint(target),'sha256':proof,
                        'operation':action['operation']}
                self._publish_file(plan_id,index,action,result,db_path,config)
                self._step(plan_id,index,'applied',result)
                applied[index]=result
                if progress:
                    progress({'state':'running','done':len(applied),'total':len(plan['actions'])-plan['kept']})
            self._managed_targets(plan_id,root,config)
            managed_migration.switch(config,participants,checkpoint,lambda path:_guard(path,root,config,existing=True))
            self._check_lease()
            self._publish_scopes(plan,db_path)
            for scope in plan['scopes']:
                if not scope['manifest'] or scope['manifest'][0]['kind']!='directory':
                    continue
                source,target=Path(scope['source']),Path(scope['target'])
                directories=[row['relative'] for row in scope['manifest'] if row['kind']=='directory']
                for relative in sorted(directories,key=lambda value:len(Path(value).parts)):
                    folder=_guard(target/relative,root,config)
                    self._mkdir(plan_id,folder,root,config)
                if scope['operation']=='move':
                    for relative in sorted(directories,key=lambda value:len(Path(value).parts),reverse=True):
                        folder=source/relative
                        _guard(folder,root,config)
                        try:
                            folder.rmdir()
                        except FileNotFoundError:
                            pass
                        except OSError as exc:
                            if exc.errno not in {errno.ENOTEMPTY,errno.EEXIST}:
                                raise
            self._provider_check=None
            managed_migration.resume(config,participants,checkpoint)
            self._check_lease()
            self._state(plan_id,'complete')
            return self.get(plan_id)
        except Exception as exc:
            if isinstance(plan_id,str) and re.fullmatch('[0-9a-f]{32}',plan_id):
                code=str(exc)
                self._state(plan_id,'failed',code if re.fullmatch('migration_[a-z_]+',code) else 'migration_io_failed')
            raise
    def rollback(self,plan_id: str,digest: str,db_path: Path,config: dict[str,Any]) -> dict[str,Any]:
        if not _LOCK.acquire(blocking=False):
            raise ValueError('migration_busy')
        try:
            with self._lease(_check_root(config)):
                return self._rollback(plan_id,digest,db_path,config)
        finally:
            self._provider_check=None
            _LOCK.release()

    def _rollback(self,plan_id: str,digest: str,db_path: Path,config: dict[str,Any]) -> dict[str,Any]:
        plan=self.get(plan_id)
        if plan['digest']!=digest or plan['state'] not in {'complete','failed','interrupted','rolling_back'}:
            raise ValueError('migration_plan_not_ready')
        root=_check_root(config)
        if str(root)!=plan['root']:
            raise ValueError('migration_library_changed')
        copied=[{'target':plan['actions'][step['ordinal']]['target'],'operation':'copy'}
                for step in plan['steps'] if step['state'] in {'applied','reverting'}
                and plan['actions'][step['ordinal']]['operation']=='copy']
        managed_migration.require_unmanaged_paths(config,copied,[])
        self._publish_scopes(plan,db_path,reverse=True,validate_only=True)
        managed_migration.validate(db_path,config,plan.get('managed',[]),recovering=plan['state']!='complete')
        undo: dict[str,Any] | None
        if plan['undoPlanId']:
            undo=self.get(plan['undoPlanId'])
        else:
            inverses=[]
            managed=managed_migration.inverse(config,plan)
            allowed=managed_migration.allowed_owners({'managed':managed})
            protected=[path for path in _protected_owners(db_path) if path not in allowed]
            # Check the complete rollback before undoing even one file.
            for step in reversed(plan['steps']):
                if step['state']!='applied':
                    continue
                action=plan['actions'][step['ordinal']]
                result=json.loads(step['result_json'])
                target=_guard(Path(action['target']),root,config,existing=True)
                if any(_inside(target,path) or _inside(path,target) for path in protected):
                    raise ValueError('migration_downloader_uses_path')
                if _fingerprint(target)!=result['fingerprint']:
                    raise ValueError('migration_files_changed')
                if action['operation']=='copy':
                    source=_guard(Path(action['source']),root,config,existing=True)
                    if _fingerprint(source)!=action['baseline'] or _digest(source,root,config)!=_digest(target,root,config):
                        raise ValueError('migration_files_changed')
                    # Only this operation's unchanged copy is eligible for undo;
                    # its original must still contain the exact same payload.
                    continue
                inverses.append({'source':action['target'],'target':action['source'],'bgmId':action.get('bgmId')})
            undo=self.prepare(db_path,config,inverses,_managed=managed,_companions=False) if inverses else None
            if undo:
                with contextlib.closing(self.connect()) as db,db:
                    db.execute("UPDATE library_migration SET undo_plan_id=?,state='rolling_back' WHERE plan_id=?",
                               (undo['planId'],plan_id))
        self._state(plan_id,'rolling_back')
        if undo and undo['state']!='complete':
            self.execute(undo['planId'],undo['digest'],db_path,config)
        for step in reversed(plan['steps']):
            if step['state'] not in {'applied','reverting'}:
                continue
            action=plan['actions'][step['ordinal']]
            result=json.loads(step['result_json'])
            if action['operation']=='copy':
                target=_guard(Path(action['target']),root,config)
                source=_guard(Path(action['source']),root,config,existing=True)
                if _fingerprint(source)!=action['baseline'] or _digest(source,root,config)!=result.get('sha256'):
                    raise ValueError('migration_files_changed')
                if target.exists():
                    if _fingerprint(target)!=result['fingerprint'] or _digest(target,root,config)!=result['sha256']:
                        raise ValueError('migration_files_changed')
                    self._step(plan_id,step['ordinal'],'reverting',result)
                    target.unlink()
                elif step['state']!='reverting':
                    raise ValueError('migration_files_changed')
                with self.publication_lock,contextlib.closing(sqlite3.connect(db_path,timeout=15)) as db,db:
                    db.execute('DELETE FROM external_media_file WHERE absolute_path=?',(str(target),))
            self._step(plan_id,step['ordinal'],'reverted',result)
        for scope in plan['scopes']:
            if not scope['manifest'] or scope['manifest'][0]['kind']!='directory':
                continue
            source,target=Path(scope['source']),Path(scope['target'])
            directories=[row['relative'] for row in scope['manifest'] if row['kind']=='directory']
            if scope['operation']=='move':
                for relative in sorted(directories,key=lambda value:len(Path(value).parts)):
                    _guard(source/relative,root,config).mkdir(parents=True,exist_ok=True)
        self._publish_scopes(plan,db_path,reverse=True)
        if not undo and plan.get('managed'):
            checkpoint=lambda index,phase:self._provider_phase(plan_id,index,phase)
            managed_migration.restore_pause(config,plan['managed'],checkpoint)
        self._cleanup_directories(plan_id,root,config)
        self._state(plan_id,'reverted')
        return self.get(plan_id)
