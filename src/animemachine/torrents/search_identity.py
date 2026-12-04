"""Work-scoped identity evidence for search, upload, and download preparation."""
from __future__ import annotations

import contextlib
import json
import re
import sqlite3
from collections import defaultdict
from pathlib import Path

from ..catalog.episodes import parse_episode
from .collector_filter import CatalogMatcher, parse_release_title
from .content_policy import blocked, excluded_text
from .title_identity import EXTRA_MARKER, SEASON_MARKER, bracket_episode, norm, release_names


class SearchIdentity:
    def __init__(self, database: Path, anime_id: int):
        self.requested = anime_id
        self.catalog = CatalogMatcher(database, snapshot=True)
        self.catalog.generation()
        self.works: dict[int, sqlite3.Row] = {}
        self.aliases: dict[int, dict[str, str]] = defaultdict(dict)
        self.parents: dict[int, set[int]] = defaultdict(set)
        self.extras: dict[int, set[int]] = defaultdict(set)
        self.first_seasons: set[int] = set()
        with contextlib.closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            work = db.execute("SELECT * FROM anime_work WHERE id=?", (anime_id,)).fetchone()
            if not work:
                raise ValueError("anime not found")
            self.works[anime_id] = work
            if self._table(db, 'anime_relation'):
                related = db.execute("""SELECT w.* FROM anime_relation r JOIN anime_work w ON w.bgm_id=r.related_bgm_id
                    WHERE r.anime_id=? AND r.relation_code IN ('side_story','main_story')
                    UNION SELECT w.* FROM anime_relation r JOIN anime_work w ON w.id=r.anime_id
                    WHERE r.related_bgm_id=? AND r.relation_code IN ('side_story','main_story')""",
                    (anime_id, work['bgm_id']))
                for other in related:
                    pair = sorted((work, other), key=lambda row: row['media_code'] != 'tv')
                    parent, extra = pair
                    if parent['media_code'] == 'tv' and extra['media_code'] in {'ova', 'oad'} and not blocked(db, other['id']):
                        self.works[other['id']] = other
                        self.parents[extra['id']].add(parent['id'])
                        self.extras[parent['id']].add(extra['id'])
            for identity, row in self.works.items():
                titles = list(db.execute('SELECT title FROM anime_title WHERE anime_id=?', (identity,)))
                self.aliases[identity] = {norm(title[0]): str(title[0]) for title in titles if len(norm(title[0])) >= 2}
                if row['media_code'] == 'tv' and self._first_season(db, row):
                    self.first_seasons.add(identity)
                self._learn_aliases(db, identity)

    @staticmethod
    def _table(db: sqlite3.Connection, table: str) -> bool:
        return bool(db.execute('SELECT 1 FROM sqlite_master WHERE type=? AND name=?', ('table', table)).fetchone())

    def _first_season(self, db: sqlite3.Connection, work: sqlite3.Row) -> bool:
        if not self._table(db, 'anime_relation'):
            return True
        if SEASON_MARKER.search(work['title_ja'] or '') or re.search(r'第[^ ]{1,4}期', work['title_ja'] or ''):
            return False
        return not db.execute("""SELECT 1 FROM anime_relation r JOIN anime_work w ON w.bgm_id=r.related_bgm_id
            WHERE r.anime_id=? AND r.relation_code='prequel' AND w.media_code='tv'
            UNION ALL SELECT 1 FROM anime_relation r JOIN anime_work w ON w.id=r.anime_id
            WHERE r.related_bgm_id=? AND r.relation_code='sequel' AND w.media_code='tv' LIMIT 1""",
            (work['id'], work['bgm_id'])).fetchone()

    def _learn_aliases(self, db: sqlite3.Connection, anime_id: int) -> None:
        if not self._table(db, 'runtime_torrent_work'):
            return
        names: dict[str, set[float]] = defaultdict(set)
        rows = db.execute("""SELECT DISTINCT t.info_name FROM runtime_torrent_work w JOIN runtime_torrent t USING(info_hash)
            WHERE w.anime_id=? AND t.release_unit='episode' AND t.metadata_state='available'
            AND t.scan_state<>'reject' LIMIT 100""", (anime_id,))
        for (name,) in rows:
            if not name or excluded_text(name) or EXTRA_MARKER.search(name):
                continue
            episode = bracket_episode(name) or parse_episode(name)[1]
            if episode is None:
                continue
            for title in release_names(name):
                if not re.fullmatch(r'[A-Za-z][A-Za-z0-9 .!?:’&-]{5,110}', title) or len(title.split()) < 2:
                    continue
                names[title].add(episode)
        for title, episodes in names.items():
            # Previously verified episodes supply corroboration for names missing
            # from the Archive. An exact Archive match for another work wins.
            if len(episodes) < 2:
                continue
            match = self.catalog.match(title, parse_release_title(title))
            if match.status == 'no_match' or match.anime_id == anime_id:
                self.aliases[anime_id].setdefault(norm(title), title)

    def related(self) -> list[dict]:
        return [{'id': identity, 'bgmId': int(row['bgm_id']), 'title': row['title_ja']}
                for identity, row in self.works.items() if identity != self.requested]

    def terms(self) -> list[str]:
        order = [self.requested, *self.parents[self.requested], *self.extras[self.requested]]
        return list(dict.fromkeys(title for identity in order for title in self.aliases[identity].values()))

    def local_hashes(self, db: sqlite3.Connection) -> set[str]:
        terms = {term.lower() for term in self.terms()}
        if not terms:
            return set()
        return {row[0] for row in db.execute("""SELECT t.info_hash FROM torrent t
            WHERE t.metadata_state='available' AND t.asset_kind='torrent' AND t.scan_state<>'reject'
            AND t.info_name IS NOT NULL AND EXISTS(SELECT 1 FROM json_each(?) term
                WHERE instr(lower(t.info_name),term.value)>0)
            LIMIT 300""", (json.dumps(sorted(terms)),))}

    def title_match(self, value: str) -> int | None:
        if not value or excluded_text(value):
            return None
        exact = self.catalog.match(value, parse_release_title(value))
        exact_id = exact.anime_id
        if exact.status == 'ambiguous':
            return None
        if exact_id is not None and exact_id not in self.works:
            return exact_id
        names = {norm(part) for part in release_names(value)}
        matches = {identity for identity, aliases in self.aliases.items() if names.intersection(aliases)}
        extra = bool(EXTRA_MARKER.search(value))
        if exact_id is not None and (not extra or self.works[exact_id]['media_code'] in {'ova', 'oad'}):
            matches.add(exact_id)
        if extra:
            targets = {extra_id for identity in matches for extra_id in (
                {identity} if self.works[identity]['media_code'] in {'ova', 'oad'} else self.extras[identity])}
            return next(iter(targets)) if len(targets) == 1 else None
        marker = SEASON_MARKER.search(value)
        if marker:
            season = int(marker[1])
            matches = {identity for identity in matches if (
                season == 1 and identity in self.first_seasons or identity == exact_id and any(
                    (label := SEASON_MARKER.search(alias)) is not None and int(label[1]) == season
                    for alias in self.aliases[identity].values()))}
        return next(iter(matches)) if len(matches) == 1 else None

    def verify(self, name: str, paths: list[str], *, source_name: str = '', created: str = '',
               release_unit: str = '') -> int | None:
        from .runtime import file_kind

        if any(excluded_text(value) for value in (name, source_name, *paths)):
            return None
        videos = [path for path in paths if file_kind(path) == 'main_video']
        if not videos:
            return None
        targets = {identity for value in (name, source_name, *videos)
                   if (identity := self.title_match(value)) is not None}
        if not targets.issubset(self.works):
            return None
        # A source title that explicitly identifies an OVA can disambiguate
        # episode numbering that continues from the TV series.
        declared_extra = any(EXTRA_MARKER.search(value) for value in (name, source_name))
        if declared_extra and len(videos) == 1:
            extras = {identity for identity in targets if self.works[identity]['media_code'] in {'ova', 'oad'}}
            if len(extras) == 1 and targets - extras <= self.parents[next(iter(extras))]:
                targets = extras
        if len(targets) != 1:
            return None
        target = next(iter(targets))
        row = self.works[target]
        if target in self.first_seasons and any(int(marker[1]) != 1 for value in (name, source_name, *videos)
                                                for marker in SEASON_MARKER.finditer(value)):
            return None
        start, count = row['start_month'] or '', int(row['episode_count'] or 0)
        if created and start and created[:7] < start:
            return None
        if row['media_code'] in {'ova', 'oad'} and declared_extra and len(videos) == 1 and count <= 1:
            return target
        if count <= len(videos) or release_unit in {'episode', 'volume'}:
            return target
        if len(videos) == 1 and bracket_episode(videos[0]) is not None:
            return target
        return None
