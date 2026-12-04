"""Bounded per-title discovery using the built-in Collector's source adapters.

This worker caches validated Torrent metadata in application state. It neither
starts downloads nor writes to a read-only Torrent pool or media library.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import json
from pathlib import Path
import sqlite3
import time
from typing import Any, Callable

import httpx

from .. import background
from ..library.layout import portable_directory_component
from ..config.collector import settings as collector_settings
from .collector_filter import parse_release_title
from .metainfo import inspect_bytes
from .search_identity import SearchIdentity
from ..catalog.episodes import parse_episode, _local_episode_number, _episode_start_number


def keywords(db_path: Path, anime_id: int) -> tuple[int, list[str]]:
    from .content_policy import require_allowed
    require_allowed(db_path, anime_id)
    with contextlib.closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        work = db.execute("SELECT bgm_id,title_ja,title_zh_hans,title_en FROM anime_work WHERE id=?", (anime_id,)).fetchone()
        if work is None:
            raise ValueError("anime not found")
        values = [work[1], work[2], work[3]]
        values.extend(row[0] for row in db.execute("SELECT title FROM anime_title WHERE anime_id=? AND language IN ('ja','en')", (anime_id,)))
    terms = list(dict.fromkeys(str(value).strip() for value in values if value and len(str(value).strip()) >= 2))
    return int(work[0]), terms[:3]


def discover(db_path: Path, anime_id: int, directory: Path, *,
             sources: dict[str, Callable[..., Any]] | None = None,
             download: Callable[..., tuple[bytes, str]] | None = None,
             progress: Callable[[dict[str, Any]], None] | None = None,
             config: dict[str, Any] | None = None,manual: bool=True) -> dict[str, Any]:
    identity,_=keywords(db_path,anime_id)
    work=background.catalog_work(db_path,anime_id,interested=True)
    scheduler=background.for_catalog(db_path)
    key=f'torrent:{identity}'
    token=scheduler.claim(key,work,manual=manual)
    if token is None:
        result: dict[str,Any]={'sourcesDone':0,'sourcesTotal':0,'sourcesFailed':0,'found':0,'saved':0,'failed':0,
                'bgmId':identity,'errors':[],'cached':True,'nextCheckAt':scheduler.decision(key,work).due_at}
        if progress:
            progress(result)
        return result
    try:
        result=_discover(db_path,anime_id,directory,sources=sources,download=download,progress=progress,config=config,automatic=not manual,
                         can_continue=lambda:scheduler.valid(key,token))
        failed=result['sourcesTotal']>0 and result['sourcesFailed']==result['sourcesTotal']
        scheduler.finish(key,token,error='resource_search_failed' if failed else None)
        return result
    except Exception:
        scheduler.finish(key,token,error='resource_search_failed')
        raise


def _discover(db_path: Path, anime_id: int, directory: Path, *,
              sources: dict[str, Callable[..., Any]] | None = None,
              download: Callable[..., tuple[bytes, str]] | None = None,
              progress: Callable[[dict[str, Any]], None] | None = None,
              config: dict[str, Any] | None = None,automatic: bool=False,
              can_continue: Callable[[],bool]=lambda:True) -> dict[str, Any]:
    # Import in this dedicated process so per-request budgets do not mutate
    # the long-running Collector's configuration or global state.
    from . import collector
    bgm_id, base_terms = keywords(db_path, anime_id)
    scope = SearchIdentity(db_path, anime_id)
    terms = list(dict.fromkeys([*base_terms, *scope.terms()]))
    options = collector_settings(config or {})['search']
    source_names = {'nyaa': 'nyaa-desc', 'mikan': 'mikan', 'acgrip': 'acgrip'}
    fetchers = sources if sources is not None else {source_names[name]: collector.HISTORY_FETCHERS[source_names[name]] for name in options['sources']}
    download = download or collector.download_native
    stats: dict[str, Any] = {"sourcesDone": 0, "sourcesTotal": len(fetchers), "found": 0,
                             "sourcesFailed": 0, "saved": 0, "failed": 0, "bgmId": bgm_id, "errors": []}
    directory.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + options['timeoutSeconds']
    scheduler = background.for_catalog(db_path)
    source_deadline = min(deadline, time.monotonic() + min(20, options['timeoutSeconds'] / 3))
    allowed = lambda: time.monotonic() < deadline and can_continue()
    source_allowed = lambda: time.monotonic() < source_deadline and can_continue()
    def publish() -> None:
        if progress:
            progress(dict(stats))
    publish()
    def fetch(source: str, adapter: Callable[..., Any]) -> tuple[str, list[dict[str, Any]], list[str], bool]:
        rows: list[dict[str,Any]]=[]
        errors: list[str]=[]
        completed = False
        ordered = sorted(terms, key=lambda term: term.isascii() == (source.split('-', 1)[0] != 'nyaa'))
        for term in ordered[:3]:
            if not source_allowed():
                break
            try:
                with scheduler.provider('torrent-source:' + source.split('-', 1)[0], automatic=automatic, can_continue=source_allowed):
                    items, more = adapter(term, 1)
                completed = True
                rows.extend(items[:options['maxResults']])
                if more and not automatic and source_allowed() and len(rows) < 12:
                    with scheduler.provider('torrent-source:' + source.split('-', 1)[0], automatic=automatic, can_continue=source_allowed):
                        next_items, _ = adapter(term, 2)
                    rows.extend(next_items[:options['maxResults'] - min(len(items), options['maxResults'])])
            except (OSError, ValueError, RuntimeError, httpx.HTTPError) as exc:
                errors.append(type(exc).__name__)
        return source, rows, errors, completed
    rows: list[tuple[str,dict[str,Any]]]=[]
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(3, len(fetchers))), thread_name_prefix="anm-title-source")
    futures = {pool.submit(fetch, source, adapter): source for source, adapter in fetchers.items()}
    handled = set()
    try:
        for future in concurrent.futures.as_completed(futures, timeout=min(20, options['timeoutSeconds'] / 3)):
            handled.add(future)
            source, items, errors, completed = future.result()
            rows.extend((source, item) for item in items)
            stats["sourcesDone"] += 1
            if errors:
                stats["errors"].append({"source": source, "error": errors[-1]})
            if not completed:
                stats["sourcesFailed"] += 1
            publish()
    except concurrent.futures.TimeoutError:
        for future, source in futures.items():
            if future not in handled:
                stats['sourcesFailed'] += 1
                stats['errors'].append({'source': source, 'error': 'timeout'})
        stats["sourcesDone"] = len(futures)
        publish()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    # Round-robin sources so a large feed cannot consume the entire budget.
    by_source: dict[str, list[dict[str, Any]]] = {}
    for source, item in rows:
        by_source.setdefault(source, []).append(item)
    rows = [(source, items[index]) for index in range(max(map(len, by_source.values()), default=0))
            for source, items in by_source.items() if index < len(items)]
    seen: set[str] = set()
    hashes: set[str] = set()
    observations: dict[int, float] = {}
    attempted: dict[str, int] = {}
    for source, item in rows:
        title = str(item.get("title") or "")
        from .content_policy import excluded_text, marked
        if marked(item.get('nsfw')) or excluded_text(title):
            continue
        key = str(item.get("download_url") or item.get("details_url") or "")
        if not key or key in seen or attempted.get(source, 0) >= options['maxResults']:
            continue
        seen.add(key)
        identity = scope.title_match(title)
        if identity not in scope.works or (automatic and identity != anime_id):
            continue
        stats["found"] += 1
        if len(hashes) >= options['maxResults'] or not allowed():
            break
        attempted[source] = attempted.get(source, 0) + 1
        try:
            with scheduler.provider('torrent-source:' + source.split('-', 1)[0], automatic=automatic, can_continue=allowed):
                raw, _ = download(item, source.split("-", 1)[0])
            metadata = inspect_bytes(raw, filename=title, include_files=True)
            info_hash = str(metadata["infoHash"]).lower()
            if info_hash in hashes:
                continue
            hashes.add(info_hash)
            filename = portable_directory_component(title[:140]) + f" [{info_hash}].torrent"
            target = directory / filename
            if not target.is_file() or target.read_bytes() != raw:
                temporary = target.with_suffix(".pending")
                temporary.write_bytes(raw)
                temporary.replace(target)
            stats["saved"] += 1
            published = background.publication_instant(item.get('published_at'))
            main = [row for row in metadata['files'] if row.get('kind') == 'main_video']
            release = parse_release_title(title)
            _, number = parse_episode(title)
            if (identity == anime_id and published is not None and len(main) == 1 and number is not None
                    and number.is_integer() and not release.multi_component
                    and not release.movie and not release.extras
                    and release.source_class != 'archive'
                    and not any(part.end != part.start for part in release.episode_ranges)):
                episode = int(number)
                observations[episode] = min(observations.get(episode, published), published)
        except (OSError, ValueError, RuntimeError, httpx.HTTPError) as exc:
            stats["failed"] += 1
            stats["errors"].append({"source": source, "error": type(exc).__name__})
        publish()
    # Recheck stable identity before the caller indexes cached data.
    if keywords(db_path, anime_id)[0] != bgm_id:
        raise RuntimeError("Catalog identity changed; search again")
    if observations:
        work = background.catalog_work(db_path, anime_id)
        with contextlib.closing(sqlite3.connect(db_path)) as db:
            cursor = db.execute('SELECT * FROM anime_work WHERE id=?', (anime_id,))
            value = dict(zip((item[0] for item in cursor.description), cursor.fetchone()))
            start = _episode_start_number(db, anime_id, work.total, value.get('episode_start_number'))
        for number, published in sorted(observations.items()):
            scheduler.observe(f'torrent:{bgm_id}', work, _local_episode_number(number, work.total, start), published)
    return stats


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--anime-id", required=True, type=int)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--status", required=True, type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument('--automatic',action='store_true')
    args = parser.parse_args()
    def progress(value: dict[str, Any]) -> None:
        args.status.parent.mkdir(parents=True, exist_ok=True)
        temporary = args.status.with_suffix(".pending")
        temporary.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        temporary.replace(args.status)
    from ..config.policy import ConfigStore
    from ..config.loader import PACKAGE_ROOT
    config = ConfigStore(args.config, PACKAGE_ROOT / 'resources/config.example.json').read() if args.config else None
    result = discover(args.db, args.anime_id, args.out, progress=progress, config=config,manual=not args.automatic)
    progress(result)


if __name__ == "__main__":
    main()
