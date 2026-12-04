"""Previewed, atomic episode offsets over indexed media, with guarded undo."""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from . import corrections


def _file(db: sqlite3.Connection, source: str, path: str):
    return db.execute('''SELECT f.*,s.root_path FROM external_media_file f
        JOIN external_library_source s USING(source_id) WHERE f.source_id=? AND f.absolute_path=?''', (source, path)).fetchone()


def _override(db: sqlite3.Connection, source: str, path: str) -> dict[str, Any] | None:
    row = db.execute('SELECT * FROM external_media_override WHERE source_id=? AND absolute_path=?', (source, path)).fetchone()
    return dict(row) if row else None


def _public(identity: str, digest: str, plan: dict[str, Any], state: str, *, full: bool = False) -> dict[str, Any]:
    files = [{'filename': Path(row['path']).name, 'path': row['path'], 'before': row['beforeEpisode'], 'after': row['episode']}
             for row in plan['files']]
    return {'batchId': identity, 'digest': digest, 'state': state, 'directory': plan['directory'],
            'bgmId': plan['bgmId'], 'count': len(files), 'skipped': plan['skipped'],
            'first': plan['first'], 'target': plan['target'], 'title': plan['title'],
            'sourceId': plan['files'][0]['sourceId'],
            'files': files if full else files[:100], 'truncated': not full and len(files) > 100}


def preview(db_path: Path, request: dict[str, Any]) -> dict[str, Any]:
    source, raw, bgm_id = request.get('sourceId'), request.get('directory'), request.get('bgmId')
    first, target = request.get('first'), request.get('target')
    if (not isinstance(source, str) or not isinstance(raw, str) or not Path(raw).is_absolute()
            or '..' in Path(raw).parts or type(bgm_id) is not int or type(first) is not int or type(target) is not int
            or not 0 <= first <= 100000 or not 0 <= target <= 100000):
        raise ValueError('invalid_media_correction')
    directory = Path(raw)
    with contextlib.closing(sqlite3.connect(db_path, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        corrections.migrate(db)
        work = db.execute('SELECT bgm_id,title_ja,title_zh_hans,title_en FROM anime_work WHERE bgm_id=?', (bgm_id,)).fetchone()
        root = db.execute('SELECT root_path FROM external_library_source WHERE source_id=?', (source,)).fetchone()
        if not work or not root or not directory.is_relative_to(Path(root[0])):
            raise ValueError('invalid_media_correction')
        db.create_function('batch_parent', 1, lambda value: str(Path(value).parent), deterministic=True)
        rows = db.execute('''SELECT * FROM external_media_file WHERE source_id=? AND instr(absolute_path,?)=1
            AND batch_parent(absolute_path)=? ORDER BY absolute_path LIMIT 10001''',
            (source, str(directory) + os.sep, str(directory))).fetchall()
        if len(rows) > 10000:
            raise ValueError('media_batch_too_large')
        known = {row['anime_id'] for row in rows if row['anime_id'] is not None and row['match_state'] == 'verified'}
        if len(known) > 1:
            raise ValueError('media_batch_mixed_works')
        files, skipped = [], 0
        for row in rows:
            episode = row['episode_number']
            if episode is None:
                skipped += 1
                continue
            number = float(episode) + target - first
            if not math.isfinite(number) or not 0 <= number <= 100000:
                raise ValueError('invalid_episode')
            prior = _override(db, source, row['absolute_path'])
            files.append({'sourceId': source, 'path': row['absolute_path'], 'size': str(row['size']),
                          'modified': str(row['mtime_ns']), 'revision': prior['revision'] if prior else 0,
                          'episode': number, 'beforeEpisode': episode, 'beforeOverride': prior})
        if not files:
            raise ValueError('media_batch_no_numbered_files')
        plan = {'directory': str(directory), 'bgmId': bgm_id, 'skipped': skipped, 'files': files,
                'first': first, 'target': target, 'title': dict(work)}
        payload = json.dumps(plan, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        digest, identity = hashlib.sha256(payload.encode()).hexdigest(), uuid.uuid4().hex
        with db:
            db.execute('INSERT INTO external_media_correction_batch VALUES(?,?,?,?,?,NULL)',
                       (identity, digest, payload, 'preview', time.time()))
            db.execute("DELETE FROM external_media_correction_batch WHERE state='preview' AND created_at<?", (time.time() - 86400,))
    return _public(identity, digest, plan, 'preview')


def get(db_path: Path, identity: str, *, full: bool = False) -> dict[str, Any]:
    with contextlib.closing(sqlite3.connect(db_path, timeout=15)) as db:
        row = db.execute('SELECT digest,plan_json,state FROM external_media_correction_batch WHERE batch_id=?', (identity,)).fetchone()
    if not row:
        raise ValueError('media_batch_expired')
    return _public(identity, row[0], json.loads(row[1]), row[2], full=full)


def history(db_path: Path) -> dict[str, Any]:
    with contextlib.closing(sqlite3.connect(db_path, timeout=15)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='external_media_correction_batch'").fetchone():
            return {'items': []}
        rows = db.execute("SELECT batch_id,digest,plan_json,state,created_at FROM external_media_correction_batch WHERE state<>'preview' ORDER BY created_at DESC LIMIT 20").fetchall()
    return {'items': [{**_public(row[0], row[1], json.loads(row[2]), row[3]), 'createdAt': row[4]} for row in rows]}


def apply(db_path: Path, request: dict[str, Any], *, undo: bool = False) -> dict[str, Any]:
    identity, digest = request.get('batchId'), request.get('digest')
    if not isinstance(identity, str) or not isinstance(digest, str):
        raise ValueError('invalid_media_correction')
    with corrections.writer(db_path) as db:
        row = db.execute('SELECT * FROM external_media_correction_batch WHERE batch_id=?', (identity,)).fetchone()
        if not row or row['digest'] != digest:
            raise ValueError('media_batch_expired')
        plan = json.loads(row['plan_json'])
        if hashlib.sha256(row['plan_json'].encode()).hexdigest() != digest:
            raise ValueError('media_correction_conflict')
        if row['state'] == ('undone' if undo else 'applied'):
            return _public(identity, digest, plan, row['state'])
        if undo:
            if row['state'] != 'applied':
                raise ValueError('media_correction_conflict')
            after = json.loads(row['after_json'])
            for item, expected in zip(plan['files'], after, strict=True):
                file = _file(db, item['sourceId'], item['path'])
                current = _override(db, item['sourceId'], item['path'])
                if (not file or not current or current['revision'] != expected['revision']
                        or current['bgm_id'] != plan['bgmId'] or current['episode_number'] != item['episode']
                        or str(file['size']) != item['size'] or str(file['mtime_ns']) != item['modified']):
                    raise ValueError('media_correction_conflict')
                automatic = json.loads(current['original_json'])
                prior = item['beforeOverride']
                if prior:
                    work = db.execute('SELECT id FROM anime_work WHERE bgm_id=?', (prior['bgm_id'],)).fetchone()
                    if not work:
                        raise ValueError('media_inventory_changed')
                    db.execute('''UPDATE external_media_override SET bgm_id=?,episode_number=?,revision=?,updated_at=?
                        WHERE source_id=? AND absolute_path=?''',
                        (prior['bgm_id'], prior['episode_number'], current['revision'] + 1, time.time(), item['sourceId'], item['path']))
                    db.execute("UPDATE external_media_file SET anime_id=?,episode_number=?,match_state='verified' WHERE source_id=? AND absolute_path=?",
                               (work[0], prior['episode_number'], item['sourceId'], item['path']))
                else:
                    db.execute('''UPDATE external_media_file SET anime_id=?,match_state=?,episode_number=?,evidence_json=?
                        WHERE source_id=? AND absolute_path=?''',
                        (*[automatic[key] for key in corrections.AUTO_FIELDS], item['sourceId'], item['path']))
                    db.execute('DELETE FROM external_media_override WHERE source_id=? AND absolute_path=?', (item['sourceId'], item['path']))
            state = 'undone'
        else:
            if row['state'] != 'preview' or time.time() - row['created_at'] > 900:
                raise ValueError('media_batch_expired')
            corrections.update(db_path, {'bgmId': plan['bgmId'], 'files': plan['files']}, connection=db)
            after = [_override(db, item['sourceId'], item['path']) for item in plan['files']]
            db.execute('UPDATE external_media_correction_batch SET after_json=? WHERE batch_id=?', (json.dumps(after), identity))
            state = 'applied'
        db.execute('UPDATE external_media_correction_batch SET state=? WHERE batch_id=?', (state, identity))
    return _public(identity, digest, plan, state)
