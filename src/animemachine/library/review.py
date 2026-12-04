"""Bounded, index-only entry points for collection items needing attention."""
from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path
from typing import Any

from . import edition_review


def items(db_path: Path, config: dict[str, Any], *, kind: str = 'matching', query: str = '', after: int = 0) -> dict[str, Any]:
    if (kind not in {'matching', 'numbering', 'completeness', 'editions'} or not isinstance(query, str)
            or len(query) > 200 or type(after) is not int or not 0 <= after <= 1000000):
        raise ValueError('invalid_library_review')
    if kind == 'editions':
        return {**edition_review.review(db_path, config, query=query, after=after), 'kind': kind}
    with contextlib.closing(sqlite3.connect(db_path.absolute().as_uri()+'?mode=ro', uri=True, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if kind == 'completeness':
            if 'runtime_completeness' not in tables:
                return {'kind': kind, 'items': [], 'hasMore': False, 'total': 0}
            rows = db.execute('''SELECT w.id,w.bgm_id,w.title_ja,w.title_zh_hans,w.title_en,c.state,
                c.observed_files,c.expected_files FROM runtime_completeness c JOIN anime_work w ON w.id=c.anime_id
                WHERE c.state NOT IN ('complete','unassessed') AND
                (instr(lower(COALESCE(w.title_ja,'')),lower(?))>0 OR instr(lower(COALESCE(w.title_zh_hans,'')),lower(?))>0
                 OR instr(lower(COALESCE(w.title_en,'')),lower(?))>0) ORDER BY w.bgm_id LIMIT 101 OFFSET ?''', (*((query,)*3),after)).fetchall()
            return {'kind': kind, 'items': [dict(row) for row in rows[:100]], 'hasMore': len(rows)>100, 'next': after+min(len(rows),100)}
        if 'external_media_file' not in tables:
            return {'kind': kind, 'items': [], 'hasMore': False, 'total': 0}
        db.create_function('review_directory', 1, lambda value: str(Path(value).parent), deterministic=True)
        where = "f.match_state<>'verified'" if kind == 'matching' else """f.match_state='verified' AND
            (f.episode_number IS NULL OR CASE WHEN json_valid(f.evidence_json)
             THEN json_extract(f.evidence_json,'$.numbering') END='unresolved')
            AND w.media_code IN ('tv','ova','web')"""
        rows = db.execute('''SELECT f.source_id,review_directory(f.absolute_path) AS directory,COUNT(*) AS count,
            CASE WHEN COUNT(DISTINCT w.bgm_id)=1 THEN MIN(w.bgm_id) END AS bgm_id,
            MIN(w.title_ja) AS title_ja,MIN(w.title_zh_hans) AS title_zh_hans,MIN(w.title_en) AS title_en
            FROM external_media_file f LEFT JOIN anime_work w ON w.id=f.anime_id WHERE '''+where+'''
            AND (instr(lower(f.absolute_path),lower(?))>0 OR instr(lower(COALESCE(w.title_ja,'')),lower(?))>0
                 OR instr(lower(COALESCE(w.title_zh_hans,'')),lower(?))>0 OR instr(lower(COALESCE(w.title_en,'')),lower(?))>0)
            GROUP BY f.source_id,review_directory(f.absolute_path) ORDER BY f.source_id,directory LIMIT 101 OFFSET ?''', (*((query,)*4),after)).fetchall()
        return {'kind': kind, 'items': [dict(row) for row in rows[:100]], 'hasMore': len(rows)>100, 'next': after+min(len(rows),100)}
