"""Reversible, compare-and-set changes to the existing library indexes.

The file transaction owns the journal. Each database transaction can be replayed
after a restart; unrelated changes are never replaced by an old snapshot.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any


def _tables(db: sqlite3.Connection) -> set[str]:
    return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


class Changes:
    def __init__(self,db: sqlite3.Connection):
        self.db=db
        self.tables=_tables(db)
        self.rows: dict[tuple[str,tuple],dict[str,Any]]={}

    def set(self,table: str,row: sqlite3.Row | dict[str,Any],changes: dict[str,Any] | None,*,paths: list[str] | None=None):
        primary=[item[1] for item in sorted(self.db.execute(f'PRAGMA table_info({table})'),key=lambda item:item[5]) if item[5]]
        if not primary:
            raise ValueError('migration_index_changed')
        key={'absolute_path':row['absolute_path']} if paths else {field:row[field] for field in primary}
        identity=(table,tuple(key.items()))
        item=self.rows.setdefault(identity,{'table':table,'key':key,'before':{},'after':{}})
        if paths:
            item['pathAliases']=paths
        if changes is None:
            if item['after']:
                raise ValueError('migration_index_changed')
            item.update(before=dict(row),after=None)
        else:
            for field,value in changes.items():
                if row[field]!=value:
                    item['before'].setdefault(field,row[field])
                    item['after'][field]=value

    def add(self,table: str,row: dict[str,Any]):
        primary=[item[1] for item in sorted(self.db.execute(f'PRAGMA table_info({table})'),key=lambda item:item[5]) if item[5]]
        key={field:row[field] for field in primary}
        identity=(table,tuple(key.items()))
        if identity in self.rows:
            raise ValueError('migration_index_changed')
        self.rows[identity]={'table':table,'key':key,'before':None,'after':row}

    def result(self):
        result=[row for row in self.rows.values() if row['before']!=row['after']]
        for patch in result:
            for value in (patch['before'],patch['after']):
                if value and 'anime_id' in value:
                    work=self.db.execute('SELECT bgm_id FROM anime_work WHERE id=?',(value['anime_id'],)).fetchone()
                    if work is None:
                        raise ValueError('migration_unknown_work')
                    patch['bgmId']=work[0]
        return result


def scopes(db: sqlite3.Connection,plan: dict[str,Any],*,operational: bool=False) -> list[dict[str,Any]]:
    """Build only affected-row changes, before the first physical move."""
    db.row_factory=sqlite3.Row
    changes=Changes(db)
    work_table='anime_work' if operational else 'runtime_work'
    if work_table not in changes.tables:
        return []
    id_column='work_id' if operational else 'private_work_id'
    link_table='torrent_work' if operational else 'runtime_torrent_work'
    for scope in plan['scopes']:
        source,target=scope['source'],scope['target']
        if scope['operation']!='move' or not scope['manifest'] or scope['manifest'][0]['kind']!='directory':
            continue
        if any(row['state']=='keep' and Path(row['source']).is_relative_to(source) for row in plan['actions']):
            continue
        prior=db.execute(f'SELECT * FROM {work_table} WHERE target_unc=?',(source,)).fetchone()
        if prior is None:
            continue
        other=db.execute(f'SELECT * FROM {work_table} WHERE target_unc=?',(target,)).fetchone()
        if other is not None:
            if not operational and other['anime_id']!=prior['anime_id']:
                raise ValueError('migration_directory_identity_changed')
            if operational:
                old_bgm=json.loads(prior['evidence_json'] or '{}').get('bangumiSubjectId')
                new_bgm=json.loads(other['evidence_json'] or '{}').get('bangumiSubjectId')
                if not old_bgm or old_bgm!=new_bgm or scope.get('bgmId') not in {None,old_bgm}:
                    raise ValueError('migration_directory_identity_changed')
                if 'anime_work_member' in changes.tables and db.execute('SELECT 1 FROM anime_work_member WHERE owner_work_id=? LIMIT 1',(prior[id_column],)).fetchone():
                    raise ValueError('migration_collection_requires_partition')
            if link_table in changes.tables:
                for link in db.execute(f'SELECT * FROM {link_table} WHERE {id_column}=?',(prior[id_column],)):
                    changes.set(link_table,link,None)
                    if not db.execute(f'SELECT 1 FROM {link_table} WHERE info_hash=? AND {id_column}=?',(link['info_hash'],other[id_column])).fetchone():
                        changes.add(link_table,{**dict(link),id_column:other[id_column]})
            if operational and 'torrent_target_path' in changes.tables:
                for row in db.execute('SELECT * FROM torrent_target_path WHERE work_id=?',(prior[id_column],)):
                    changes.set('torrent_target_path',row,{'work_id':other[id_column]})
            changes.set(work_table,prior,None)
        else:
            values={'target_unc':target,'directory_name':Path(target).name}
            if 'series_unc' in prior.keys() and (not prior['series_unc'] or not Path(target).is_relative_to(prior['series_unc'])):
                from .layout import SERIES_DIRECTORY_RE
                parent=Path(target).parent
                values['series_unc']=str(parent) if SERIES_DIRECTORY_RE.fullmatch(parent.name) else None
                if 'relation_state' in prior.keys() and prior['relation_state'] in {'standalone', 'series_member'}:
                    values['relation_state']='series_member' if values['series_unc'] else 'standalone'
            changes.set(work_table,prior,values)
        for table in (('asset_provenance','release_baseline','upgrade_candidate') if operational else ('runtime_asset','runtime_local_file')):
            if table in changes.tables:
                for row in db.execute(f'SELECT * FROM {table} WHERE owner_path=?',(source,)):
                    # A baseline is a target-specific comparison, not transferable
                    # into an existing target's independent baseline.
                    if table=='release_baseline' and other is not None:
                        changes.set(table,row,None)
                    elif table=='release_baseline':
                        changes.set(table,row,None)
                        changes.add(table,{**dict(row),'owner_path':target})
                    elif table=='runtime_local_file':
                        source_file=row['absolute_path']
                        target_file=next((item['target'] for item in plan['actions'] if item['source']==source_file and item['state']=='ready'),source_file)
                        changes.set(table,row,{'owner_path':target},paths=list(dict.fromkeys([source_file,target_file])))
                    else:
                        changes.set(table,row,{'owner_path':target})
        if operational:
            for table in ('torrent_target_path','placeholder','supplement','work_candidate'):
                if table not in changes.tables:
                    continue
                for row in db.execute(f'SELECT * FROM {table} WHERE target_unc=?',(source,)):
                    if table=='torrent_target_path':
                        changes.set(table,row,{'target_unc':target})
                    else:
                        # These rows describe a specific target's pending work.
                        # Keep the target's own record when identical keys meet.
                        primary=[item[1] for item in db.execute(f'PRAGMA table_info({table})') if item[5]]
                        next_row={**dict(row),'target_unc':target}
                        match=' AND '.join(f'{field} IS ?' for field in primary)
                        collision=db.execute(f'SELECT 1 FROM {table} WHERE {match}',[next_row[field] for field in primary]).fetchone()
                        changes.set(table,row,None)
                        if not collision:
                            changes.add(table,next_row)
    submission='submission' if operational else 'runtime_submission'
    if submission in changes.tables:
        for participant in plan.get('managed',[]):
            snapshot=participant['snapshot']
            row=db.execute(f'SELECT * FROM {submission} WHERE info_hash=?',(snapshot['infoHash'],)).fetchone()
            if row is not None:
                changes.set(submission,row,{'qbt_save_path':snapshot['afterPath']})
    return changes.result()


def _selection(db: sqlite3.Connection,patch: dict[str,Any]) -> dict[str,Any] | None:
    if patch.get('pathAliases'):
        marks=','.join('?' for _ in patch['pathAliases'])
        rows=db.execute(f"SELECT * FROM {patch['table']} WHERE absolute_path IN ({marks})",patch['pathAliases']).fetchall()
        if len(rows)>1:
            raise ValueError('migration_index_changed')
        return dict(rows[0]) if rows else None
    where=' AND '.join(f'{key} IS ?' for key in patch['key'])
    row=db.execute(f"SELECT * FROM {patch['table']} WHERE {where}",list(patch['key'].values())).fetchone()
    return dict(row) if row is not None else None


def _matches(row: dict[str,Any] | None,expected: dict[str,Any] | None) -> bool:
    return row is None if expected is None else row is not None and all(row.get(key)==value for key,value in expected.items())


def apply(db: sqlite3.Connection,patches: list[dict[str,Any]],*,reverse: bool=False,validate_only: bool=False,operational: bool=False):
    """Publish or reverse one database atomically, accepting an exact replay."""
    db.row_factory=sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    with db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('PRAGMA defer_foreign_keys=ON')
        pending=[]
        for patch in reversed(patches) if reverse else patches:
            if patch.get('bgmId'):
                work=db.execute('SELECT id FROM anime_work WHERE bgm_id=?',(patch['bgmId'],)).fetchone()
                if work is None:
                    raise ValueError('migration_unknown_work')
                patch={**patch,**{side:({**patch[side],'anime_id':work[0]} if patch[side] and 'anime_id' in patch[side] else patch[side]) for side in ('before','after')}}
            before,after=(patch['after'],patch['before']) if reverse else (patch['before'],patch['after'])
            row=_selection(db,patch)
            if _matches(row,after):
                continue
            if not _matches(row,before):
                raise ValueError('migration_index_changed')
            pending.append((patch,after))
        if validate_only:
            return
        # Deletions first avoid conflicts when keys are merged; deferred FKs
        # enforce referential integrity at this transaction's commit.
        for patch,after in pending:
            if after is None:
                where=' AND '.join(f'{key} IS ?' for key in patch['key'])
                db.execute(f"DELETE FROM {patch['table']} WHERE {where}",list(patch['key'].values()))
        for patch,after in pending:
            if after is None:
                continue
            if _selection(db,patch) is None:
                fields=list(after)
                db.execute(f"INSERT INTO {patch['table']}({','.join(fields)}) VALUES({','.join('?' for _ in fields)})",list(after.values()))
            else:
                current=_selection(db,patch)
                assert current is not None
                where=' AND '.join(f'{key} IS ?' for key in patch['key'])
                key_values=[current[key] for key in patch['key']]
                db.execute(f"UPDATE {patch['table']} SET {','.join(field+'=?' for field in after)} WHERE {where}",[*after.values(),*key_values])
        if pending and operational:
            _touch(db)


def _touch(db: sqlite3.Connection):
    if 'catalog_meta' in _tables(db):
        revision=str(time.time_ns())
        db.execute("INSERT INTO catalog_meta VALUES('library_path_revision',?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",(revision,revision))


def file_paths(db: sqlite3.Connection,source: str,target: str,root: Path,*,operational: bool=False):
    """Idempotent path-only update; ownership is published by the scope journal."""
    tables=_tables(db)
    assets='asset_provenance' if operational else 'runtime_asset'
    mappings='file_map' if operational else 'runtime_file_map'
    changed=0
    if assets in tables:
        changed+=db.execute(f'UPDATE {assets} SET final_path=? WHERE final_path=?',(target,source)).rowcount
    if mappings in tables:
        old=Path(source).relative_to(root);new=Path(target).relative_to(root)
        for old_name,new_name in {(str(old),str(new)),(old.as_posix(),new.as_posix())}:
            changed+=db.execute(f'UPDATE {mappings} SET target_relative_path=? WHERE target_relative_path=?',(new_name,old_name)).rowcount
    if operational and changed:
        _touch(db)
