"""Compare indexed local editions without opening media or changing files."""
from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path
from typing import Any

from . import editions,media,layout
from ..catalog.names import search_name
from ..integrations import playback


def _rank(parts: tuple[str,...],policy: dict[str,Any]) -> tuple[int,...]:
    source={'BDRip':'bdrip','DVDRip':'dvdrip','WEB':'webrip'}.get(parts[2],'unknown')
    sources=policy.get('contentClassPriority',['bdrip','webrip','dvdrip'])
    resolutions=policy.get('resolutionPriority',['2160p','1080p','1080i','720p','480p-576p'])
    resolution='480p-576p' if parts[3] in {'480p','576p'} else parts[3]
    groups=policy.get('resourceGroups',[])
    group=next((index for index,row in enumerate(groups)
                if parts[1].casefold() in {str(value).casefold() for value in [row.get('name',''),*row.get('aliases',[])]}),len(groups))
    return (sources.index(source) if source in sources else len(sources),
            resolutions.index(resolution) if resolution in resolutions else len(resolutions),group)


def compare(rows: list[tuple],policy: dict[str,Any]) -> dict[str,Any] | None:
    """A filename/coverage comparison is a proposal, never a deletion proof."""
    unique={str(row[0]):row for row in rows if media.is_main_video(row[0],row[4])}
    versions=editions.classify([row[0] for row in unique.values()])
    groups: dict[str,dict[str,Any]]={}
    for path,size,episode,_,_ in unique.values():
        key,title=versions[path]
        parts=editions.attributes(path)
        group=groups.setdefault(key,{'id':key,'label':title,'episodes':set(),'unnumbered':0,
                                     'count':0,'bytes':0,'directories':set(),'parts':parts,'numbered':0})
        group['count']+=1;group['bytes']+=max(0,size)
        if _rank(parts,policy)<_rank(group['parts'],policy):
            group['parts']=parts
        group['directories'].add(str(path.parent))
        if episode is None:
            group['unnumbered']+=1
        else:
            group['episodes'].add(float(episode))
            group['numbered']+=1
    duplicates=any(row['numbered']>len(row['episodes']) for row in groups.values())
    if len(groups)<2 and not duplicates:
        return None
    observed=set().union(*(row['episodes'] for row in groups.values()))
    ordered=sorted(groups.values(),key=lambda row:(bool(row['unnumbered']),len(observed-row['episodes']),_rank(row['parts'],policy),row['label'],row['id']))
    uncertain=not observed or any(row['unnumbered'] for row in ordered)
    complete=not uncertain and not duplicates and ordered[0]['episodes']==observed
    result=[]
    for row in ordered:
        others=set().union(*(other['episodes'] for other in ordered if other['id']!=row['id']))
        result.append({key:row[key] for key in ('id','label','count','bytes','unnumbered')} |
                      {'episodes':len(row['episodes']),'missingKnown':len(observed-row['episodes']),
                       'uniqueEpisodes':len(row['episodes']-others),'directories':sorted(row['directories']),
                       'duplicateFiles':row['numbered']-len(row['episodes']),
                       'recommended':complete and row is ordered[0]})
    return {'editions':result,'knownEpisodes':len(observed),'recommendation':'review' if uncertain else 'duplicates' if duplicates else 'primary' if complete else 'complementary',
            'preferredEdition':ordered[0]['label'] if complete else ''}


def review(db_path: Path,config: dict[str,Any],*,query: str='',after: int=0) -> dict[str,Any]:
    if not isinstance(query,str) or len(query)>200 or type(after) is not int or after<0:
        raise ValueError('invalid_edition_review')
    value=str(config.get('deployment',{}).get('libraryUncRoot') or '')
    if not value or not Path(value).is_absolute():
        return {'items':[],'hasMore':False,'next':after,'examined':0}
    root=Path(value)
    with contextlib.closing(sqlite3.connect(db_path.absolute().as_uri()+'?mode=ro',uri=True,timeout=15)) as db:
        db.row_factory=sqlite3.Row
        tables={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        candidates=[]
        if 'external_media_file' in tables:
            candidates.append("SELECT anime_id FROM external_media_file WHERE match_state='verified' GROUP BY anime_id HAVING COUNT(*)>1")
        if {'runtime_work','runtime_local_file'}<=tables:
            candidates.append("SELECT w.anime_id FROM runtime_work w JOIN runtime_local_file f ON f.owner_path=w.target_unc GROUP BY w.anime_id HAVING COUNT(*)>1")
        if {'runtime_work','runtime_asset'}<=tables:
            candidates.append("SELECT w.anime_id FROM runtime_work w JOIN runtime_asset a ON a.owner_path=w.target_unc GROUP BY w.anime_id HAVING COUNT(*)>1")
        if not candidates:
            return {'items':[],'hasMore':False,'next':after,'examined':0}
        db.create_function('review_name',1,lambda item:search_name(str(item or '')),deterministic=True)
        text=search_name(query.strip())
        where=" AND (instr(review_name(title_ja),?)>0 OR instr(review_name(title_zh_hans),?)>0 OR instr(review_name(title_en),?)>0)" if text else ''
        works=db.execute('SELECT * FROM anime_work WHERE id IN ('+' UNION '.join(candidates)+') AND bgm_id>?'+where+
                         ' ORDER BY bgm_id LIMIT 101',(after,*([text]*3 if text else []))).fetchall()
        items=[]
        for work in works[:100]:
            count=int(work['episode_count'] or 0)
            rows=[row for row in playback._existing_rows(db,work['id'],count)
                  if row[0].is_relative_to(root)]
            rows=playback._normalize_native_rows(db,work['id'],rows,count)
            comparison=compare(rows,config.get('torrentPolicy',{}))
            if comparison:
                items.append({key:work[key] for key in ('id','bgm_id','title_ja','title_zh_hans','title_en')} |
                             {'media_code':work['media_code'] if 'media_code' in work.keys() else ''} | comparison)
        return {'items':items,'hasMore':len(works)>100,'next':works[min(len(works),100)-1]['bgm_id'] if works else after,'examined':min(len(works),100)}


def propose(db_path: Path, config: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    """Arrange selected indexed editions; leave every other version/attachment in place."""
    identity, selected = request.get('bgmId'), request.get('editions')
    if (type(identity) is not int or not isinstance(selected, list) or not selected
            or len(selected) > 100 or any(not isinstance(value, str) for value in selected)
            or len(set(selected)) != len(selected)):
        raise ValueError('invalid_edition_review')
    root = Path(str(config.get('deployment', {}).get('libraryUncRoot') or ''))
    if not root.is_absolute():
        raise ValueError('local_library_unavailable')
    with contextlib.closing(sqlite3.connect(db_path.absolute().as_uri()+'?mode=ro', uri=True, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        work = db.execute('SELECT * FROM anime_work WHERE bgm_id=?', (identity,)).fetchone()
        if not work:
            raise ValueError('migration_unknown_work')
        count = int(work['episode_count'] or 0)
        rows = [row for row in playback._existing_rows(db, work['id'], count) if row[0].is_relative_to(root)
                and media.is_main_video(row[0], row[4])]
        versions = editions.classify([row[0] for row in rows])
        if set(selected) - {value[0] for value in versions.values()}:
            raise ValueError('media_inventory_changed')
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        owners = [Path(row[0]) for row in db.execute('SELECT target_unc FROM runtime_work WHERE anime_id=?', (work['id'],))] if 'runtime_work' in tables else []
        owners = [path for path in owners if path.is_relative_to(root) and path != root]
        # An existing verified work folder wins. A new normalized work folder
        # is only proposed when none is known, and stays visible in preview.
        target = min(owners, key=lambda path: (len(path.parts), str(path))) if owners else None
        if target is None:
            from .migration import suggested_name
            target = root / suggested_name(db_path, config, identity)
        labels = {key: label for key, label in versions.values()}
        names = {key: layout.portable_directory_component(labels[key]) for key in selected}
        repeated = {value for value in names.values() if list(names.values()).count(value) > 1}
        mappings = []
        for path, *_ in rows:
            key, _label = versions[path]
            if key not in selected:
                continue
            if path.is_relative_to(target):
                continue
            name = names[key] + (' [' + key[:6] + ']' if names[key] in repeated else '')
            anchor = Path(editions.attributes(path)[0])
            destination = target / name / path.relative_to(anchor)
            if path == destination:
                continue
            mappings.append({'source': str(path), 'target': str(destination), 'bgmId': identity})
        if not mappings or len(mappings) > 2000:
            raise ValueError('migration_already_organized' if not mappings else 'migration_scope_too_large')
        return {'bgmId': identity, 'mappings': mappings, 'target': str(target)}
