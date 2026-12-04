"""Read-only projection of existing background task state."""
from __future__ import annotations

import re
import contextlib
import sqlite3
import time
from pathlib import Path
from typing import Any


def refresh_status(previous: dict[str, Any], *, failed: bool, refreshed: bool,
                   next_check: float | None) -> dict[str, Any]:
    if failed:
        count = previous.get('failed', 0) if previous.get('state') == 'retrying' else 0
        return {'state': 'retrying', 'failed': count + 1, 'nextCheckAt': next_check}
    if previous.get('state') == 'retrying':
        if refreshed:
            return {'state': 'recovered', 'recoveredAt': time.time()}
        return {**previous, 'nextCheckAt': next_check}
    return previous


def snapshot(maintenance: dict[str, Any], archive: dict[str, Any], preload: dict[str, Any],
             season: dict[str, Any], layout: dict[str, Any],migration: dict[str,Any] | None=None) -> dict[str, Any]:
    rows = []
    def append(key: str, kind: str, value: dict[str, Any]) -> None:
        state = str(value.get('state') or 'idle').lower()
        if state in {'idle', 'stopped', 'disabled'} or (state == 'recovered' and time.time() - value['recoveredAt'] > 3600):
            return
        state = {'checking':'running','building':'running','merging':'running','warming':'running',
                 'starting':'running','warm':'complete','ready':'complete','error':'failed'}.get(state,state)
        raw_error = str(value.get('error') or value.get('error_text') or '')
        error = raw_error.split(':',1)[0] if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*(?::.*)?',raw_error,re.S) else ('background_task_failed' if raw_error else '')
        done = value.get('done',value.get('processed',value.get('overallDone',0))) or 0
        total = value.get('total',value.get('overallTotal',0)) or 0
        failed = int(value.get('failed') or 0)
        partial = state == 'complete' and failed > 0
        rows.append({'id':key,'kind':kind,'state':'partial' if partial else state,'done':done,'total':total,'failed':failed,
                     'error':error,'phase':str(value.get('phase') or value.get('stage') or ''),
                     'retryable':(state in {'failed','interrupted'} or partial) and kind != 'layout',
                     'animeId':value.get('animeId'),
                     **({key: value[key] for key in ('nextCheckAt', 'recoveredAt') if key in value})})
    for key,value in maintenance.items():
        if key in {'torrentSearch','aniRssSearch'}:
            for anime_id,job in value.items():
                append(f'{key}:{anime_id}',key,job)
        else:
            append(key,key,value)
    append('archive','archive',archive)
    append('preload','preload',preload)
    append('season','season',season)
    append('layout','layout',layout)
    if migration:
        append('migration','layout',migration)
    rows.sort(key=lambda row: ({'failed':0,'interrupted':0,'partial':0,'retrying':0,'running':1,'paused':2}.get(row['state'],3),row['id']))
    return {'items':rows,'running':sum(row['state']=='running' for row in rows)}


def planned(db_path: Path, config: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Explain persisted due times without requesting resources or touching media."""
    from .. import background
    now = time.time()
    candidates = []
    scheduler = background.for_catalog(db_path)
    ani_enabled = True
    if config is not None:
        from ..integrations import ani_rss
        ani_enabled = (config.get('components',{}).get('aniRss',{}).get('mode','manual') != 'manual'
                       and bool(ani_rss.state(db_path,config).get('credentialConfigured')))
    for row in scheduler.snapshot():
        match = re.fullmatch(r'(ani-rss|torrent):(\d+)', row['task_key'])
        if not match or row['next_due'] is None or now < row['lease_until'] <= now + 1860:
            continue
        if match[1] == 'ani-rss' and not ani_enabled:
            continue
        retry = row['retry_at'] if now < row['retry_at'] <= now + 3660 else 0
        candidates.append({'bgmId': int(match[2]), 'provider': match[1],
                           'reason': 'retry' if retry else row['reason'],
                           'nextCheckAt': max(row['next_due'], retry), 'lastCheckAt': row['last_attempt']})
    candidates.sort(key=lambda row: (row['nextCheckAt'], row['bgmId'], row['provider']))
    if not candidates:
        return []
    with contextlib.closing(sqlite3.connect(db_path.absolute().as_uri()+'?mode=ro', uri=True, timeout=15)) as db:
        from ..torrents.content_policy import excluded_ids
        excluded = excluded_ids(db)
        db.row_factory = sqlite3.Row
        identities = {row['bgmId'] for row in candidates}
        works = {int(row['bgm_id']): dict(row) for row in db.execute(
            'SELECT id,bgm_id,title_ja,title_zh_hans,title_en FROM anime_work WHERE bgm_id IN (' + ','.join('?' for _ in identities) + ')', tuple(identities))}
    result = []
    for row in candidates:
        title = works.get(row['bgmId'])
        if title is None or int(title['id']) in excluded:
            continue
        try:
            context = background.catalog_work(db_path, int(title['id']))
            if context.bgm_id != row['bgmId']:
                continue
            decision = scheduler.decision(f"{row['provider']}:{row['bgmId']}", context, now=now)
        except ValueError:
            continue  # A concurrent Archive replacement changed the identity.
        if decision.due_at is None:
            continue
        # Waiting windows advance even without another HTTP query. Re-evaluate
        # the pure policy so an expired 48-hour window never says "due now".
        result.append({**row, 'title': title,
                       'reason': 'retry' if row['reason'] == 'retry' else decision.reason,
                       'nextCheckAt': max(decision.due_at, row['nextCheckAt'] if row['reason'] == 'retry' else 0)})
    result.sort(key=lambda row: (row['nextCheckAt'], row['bgmId'], row['provider']))
    return result[:50]
