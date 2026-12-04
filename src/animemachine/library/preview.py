"""Read-only proposals for registered library directory names and attachments."""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from . import external, layout
from ..storage import AVAILABLE, status_for_path
from ..storage.sleep import require_awake
from ..storage.path_policy import authorize_existing, PathAuthorizationError


def _indexed_targets(db: sqlite3.Connection,root: Path) -> list[dict[str,Any]]:
    """Reuse verified media matches, including folders never created by ANM."""
    tables={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    targets=[dict(row) for row in db.execute('SELECT * FROM runtime_work ORDER BY target_unc')] if 'runtime_work' in tables else []
    seen={str(row['target_unc']) for row in targets}
    if 'external_media_file' not in tables:
        return targets
    works={row['id']:dict(row) for row in db.execute('SELECT * FROM anime_work')}
    aliases: dict[int,set[str]]={identity:{layout.compact(str(work.get(key) or '')) for key in ('title_ja','title_zh_hans','title_en','directory_title')}
                               for identity,work in works.items()}
    for identity,title in db.execute('SELECT anime_id,title FROM anime_title'):
        aliases.setdefault(identity,set()).add(layout.compact(title))
    for row in db.execute("SELECT anime_id,absolute_path FROM external_media_file WHERE match_state='verified' ORDER BY absolute_path"):
        identity,path=row['anime_id'],Path(row['absolute_path'])
        if identity not in works or not path.is_relative_to(root):
            continue
        current=path.parent
        while current!=root:
            # Segment, disc and release subfolders remain intact. A physical
            # candidate needs its own exact title evidence, not a filename hint.
            hint,_=external._clean_title(current.name)
            if hint and layout.compact(hint) in aliases[identity] and not layout.SERIES_DIRECTORY_RE.fullmatch(current.name):
                if str(current) not in seen:
                    seen.add(str(current))
                    work=works[identity]
                    targets.append({'anime_id':identity,'target_unc':str(current),'official_title':work['title_ja'],
                                    'evidence_json':json.dumps({'bangumiSubjectId':work['bgm_id']})})
                break
            current=current.parent
    return targets


def inspect(db_path: Path, config: dict[str, Any]) -> dict[str, Any]:
    from ..torrents.mapper import relation_component

    root = Path(config["deployment"]["libraryUncRoot"]).absolute()
    require_awake(root, config)
    if status_for_path(root, timeout=4.0, config=config).state != AVAILABLE:
        raise OSError("local_library_unavailable")
    proposals = []
    examined = 0
    with contextlib.closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        targets = _indexed_targets(db,root)
        by_anime: dict[int, list[dict[str,Any]]] = {}
        components: dict[int, list[sqlite3.Row]] = {}
        for row in targets:
            by_anime.setdefault(int(row["anime_id"]), []).append(row)
        for row in targets:
            require_awake(root, config)
            current = Path(row["target_unc"])
            try:
                authorize_existing(current, [root], config=config)
            except (PathAuthorizationError, OSError):
                continue
            if not current.is_dir():
                continue
            examined += 1
            try:
                evidence = json.loads(row["evidence_json"] or "{}")
            except (ValueError, TypeError):
                evidence = {}
            work = db.execute("SELECT * FROM anime_work WHERE bgm_id=?",
                              (evidence.get("bangumiSubjectId"),)).fetchone() if evidence.get("bangumiSubjectId") else None
            if work is None:
                work = db.execute("SELECT * FROM anime_work WHERE id=?", (row["anime_id"],)).fetchone()
            if work is None:
                continue
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='external_media_file'").fetchone():
                # Use the server's separator for Windows/UNC as well as Linux.
                members={item[0] for item in db.execute("SELECT DISTINCT anime_id FROM external_media_file WHERE match_state='verified' AND instr(absolute_path,?)=1",
                                                       (str(current)+os.sep,))}
                if members-{work['id']}:
                    proposals.append({'bgmId':work['bgm_id'],'title':work['title_ja'],'current':str(current),
                                      'proposed':'','reason':'owner_review','conflict':True})
                    continue
            name = layout.format_work_directory(config["naming"]["workTemplate"],
                date=str(work["directory_date"]), title=str(work["directory_title"] or work["title_ja"]))
            expected = current.parent / name
            reason = "name"
            if work["physical_role"] == "supplement" and work["physical_owner_anime_id"]:
                owners = by_anime.get(int(work["physical_owner_anime_id"]), [])
                # An existing formal target is necessary; never invent a merge destination.
                owners = [owner for owner in owners if owner["target_unc"] != row["target_unc"]
                          and str(owner["official_title"]) != str(work["title_ja"])]
                if len(owners) != 1:
                    proposals.append({"bgmId": work["bgm_id"], "title": work["title_ja"], "current": str(current),
                                      "proposed": "", "reason": "owner_review", "conflict": True})
                    continue
                try:
                    owner_path = authorize_existing(Path(owners[0]["target_unc"]), [root], config=config)
                except (PathAuthorizationError, OSError):
                    proposals.append({"bgmId": work["bgm_id"], "title": work["title_ja"], "current": str(current),
                                      "proposed": "", "reason": "owner_review", "conflict": True})
                    continue
                expected = owner_path / "Series Extras" / name
                reason = "supplement"
            elif current.parent == root and not layout.SERIES_DIRECTORY_RE.fullmatch(current.name):
                component = components.get(work["id"])
                if component is None:
                    component = relation_component(db, work["id"])
                    components.update({member["id"]: component for member in component})
                siblings = [member for member in component if layout.physical_role(dict(member)) == "work"]
                if len(siblings) > 1:
                    known_series = set()
                    for member in siblings:
                        for item in by_anime.get(member["id"], ()):
                            parent = Path(item["target_unc"]).parent
                            if parent.parent == root and layout.SERIES_DIRECTORY_RE.fullmatch(parent.name):
                                try:
                                    known_series.add(authorize_existing(parent, [root], config=config))
                                except (PathAuthorizationError, OSError):
                                    continue
                    if len(known_series) > 1:
                        proposals.append({"bgmId": work["bgm_id"], "title": work["title_ja"], "current": str(current),
                                          "proposed": "", "reason": "owner_review", "conflict": True})
                        continue
                    series = next(iter(known_series)) if known_series else root / layout.series_directory_name(
                        [dict(member) for member in component], config["naming"]["seriesTemplate"])
                    expected = series / name
                    reason = "series_grouping"
            if str(current) == str(expected):
                continue
            # Detect an existing destination, including equivalent-width/case paths.
            # Resolve the nearest existing ancestor before touching a proposed
            # destination: an existing Series Extras link may leave the root.
            ancestor = expected
            try:
                while not ancestor.exists():
                    if ancestor.parent == ancestor:
                        raise PathAuthorizationError("destination has no existing ancestor")
                    ancestor = ancestor.parent
                authorize_existing(ancestor, [root], config=config)
            except (PathAuthorizationError, OSError):
                proposals.append({"bgmId": work["bgm_id"], "title": work["title_ja"], "current": str(current),
                                  "proposed": "", "reason": "owner_review", "conflict": True})
                continue
            conflict = expected.exists() and not current.samefile(expected)
            proposals.append({"bgmId": work["bgm_id"], "title": work["title_ja"], "current": str(current),
                              "proposed": str(expected), "reason": reason, "conflict": conflict})
    return {"examined": examined, "items": proposals, "count": len(proposals)}
