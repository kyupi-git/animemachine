#!/usr/bin/env python3
"""Safe, player-neutral season playlists for locally available anime media."""
from __future__ import annotations

import base64
import contextlib
import dataclasses
import hashlib
import json
import math
import mimetypes
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.parse
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Iterable

from . import ani_rss
from . import viewing
from ..catalog.episodes import playback_episode, parse_episode, normalize_sequence, _episode_start_number
from ..storage import AVAILABLE, status_for_path
from ..storage import path_policy
from ..storage.sleep import require_awake, sleeping_path, continuing_playback
from ..library import media as library_media, editions

VIDEO_SUFFIXES = library_media.VIDEO_SUFFIXES
SUBTITLE_SUFFIXES = {".ass", ".ssa", ".srt", ".vtt", ".sup", ".sub"}
BONUS = library_media.BONUS


@dataclasses.dataclass(frozen=True)
class MediaLocator:
    source_type: str
    local_path: Path | None = None
    remote_filename: str | None = None
    name: str = ""
    extension: str = ""
    size: int = 0
    remote_id: str = ""
    subtitle_anime_id: int | None = None
    display_title: str = ""

    @classmethod
    def local(cls, path: Path, size: int = 0) -> "MediaLocator":
        return cls("local", local_path=path, name=path.name, extension=path.suffix.lstrip(".").casefold(), size=size)

    @classmethod
    def remote(cls, filename: str, name: str, extension: str, size: int, remote_id: str) -> "MediaLocator":
        return cls("ani-rss", remote_filename=filename, name=name, extension=extension.casefold(), size=size, remote_id=remote_id)


@dataclasses.dataclass(frozen=True)
class PlaybackItem:
    locator: MediaLocator
    title: str
    episode: float | None
    bytes: int
    origin: str
    bgm_id: int | None = None

    @property
    def path(self) -> Path:
        if self.locator.source_type != "local" or self.locator.local_path is None:
            raise ValueError("remote playback item has no local path")
        return self.locator.local_path

    @property
    def name(self) -> str:
        return self.locator.name


@dataclasses.dataclass(frozen=True)
class ViewingBinding:
    user_id: int
    bgm_id: int
    episode: float
    epoch: int
    order: int
    media_key: str = ""


class PlaybackDiagnostics:
    """Small in-memory view of active/recent HTTP playback transfers."""

    def __init__(self, maximum: int = 24) -> None:
        self.maximum = max(4, int(maximum))
        self._lock = threading.RLock()
        self._items: dict[str, dict[str, Any]] = {}
        self._order: list[str] = []

    def begin(self, token: str, locator: MediaLocator, requested_range: str) -> None:
        now = time.time()
        with self._lock:
            item = self._items.get(token)
            if item is None:
                item = {
                    "token": token[:8], "name": locator.name, "source": locator.source_type,
                    "range": requested_range or "full", "resumeCount": 0, "upstream": "local" if locator.source_type == "local" else "connecting",
                    "bytes": 0, "rateBps": 0.0, "startedAt": now, "updatedAt": now, "state": "active",
                }
                self._items[token] = item
                self._order.insert(0, token)
            else:
                item.update(range=requested_range or "full", updatedAt=now, state="active", startedAt=now, bytes=0, rateBps=0.0)
            if requested_range:
                item["resumeCount"] = int(item.get("resumeCount", 0)) + 1
            self._trim_locked()

    def resume(self, token: str) -> None:
        with self._lock:
            item = self._items.get(token)
            if item is not None:
                item["resumeCount"] = int(item.get("resumeCount", 0)) + 1
                item["updatedAt"] = time.time()

    def upstream(self, token: str, value: str) -> None:
        with self._lock:
            item = self._items.get(token)
            if item is not None:
                item["upstream"] = str(value)
                item["updatedAt"] = time.time()

    def transfer(self, token: str, byte_count: int) -> None:
        with self._lock:
            item = self._items.get(token)
            if item is None:
                return
            item["bytes"] = int(item.get("bytes", 0)) + max(0, int(byte_count))
            elapsed = max(.001, time.time() - float(item.get("startedAt") or time.time()))
            item["rateBps"] = float(item["bytes"]) / elapsed
            item["updatedAt"] = time.time()

    def finish(self, token: str, state: str = "complete") -> None:
        with self._lock:
            item = self._items.get(token)
            if item is not None:
                item["state"] = state
                item["updatedAt"] = time.time()

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(self._items[token]) for token in self._order if token in self._items]

    def _trim_locked(self) -> None:
        while len(self._order) > self.maximum:
            token = self._order.pop()
            self._items.pop(token, None)


def media_identity(locator: MediaLocator) -> str:
    name = str(locator.local_path) if locator.source_type == "local" else locator.remote_filename
    return hashlib.sha256(f"{locator.source_type}:{name}:{locator.size}".encode()).hexdigest()


class MediaTokenRegistry:
    """Opaque sliding-idle sessions; one active episode renews the whole queue."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._tokens: dict[str, str] = {}

    def issue_many(self, locators: list[MediaLocator], idle_seconds: int, maximum_seconds: int,
                   bindings: list[ViewingBinding | None] | None = None) -> list[str]:
        self.prune()
        now = time.time()
        session_id = secrets.token_urlsafe(18)
        tokens = [secrets.token_urlsafe(24) for _ in locators]
        with self._lock:
            self._sessions[session_id] = {
                "idle": idle_seconds,
                "expires": now + idle_seconds,
                "hardExpires": now + maximum_seconds,
                "locators": dict(zip(tokens, locators)),
                "viewing": dict(zip(tokens, bindings or [None] * len(tokens))),
                "events": {}, "native": set(), "nativeOrder": {}, "nativeInstances": {},
                "transfers": {}, "reads": {}, "currentLocal": None,
            }
            self._tokens.update((token, session_id) for token in tokens)
        return tokens

    def claim(self, token: str) -> bool:
        if self.resolve(token) is None:
            return False
        with self._lock:
            session = self._sessions.get(self._tokens.get(token, ""))
            if not session or not session["viewing"].get(token):
                return False
            session["native"].add(token)
            return True

    def resume_ms(self, token: str, store: viewing.Store) -> int:
        if self.resolve(token) is None:
            return 0
        with self._lock:
            session = self._sessions.get(self._tokens.get(token, ""))
            binding = session["viewing"].get(token) if session else None
        if binding is None:
            return 0
        anchor = store.get(binding.user_id, binding.bgm_id)
        if anchor["epoch"] != binding.epoch:
            return 0
        position = store.episode_position(binding.user_id, binding.bgm_id, binding.episode)
        if ((position["mediaKey"] and position["mediaKey"] != binding.media_key)
                or position["completed"]):
            return 0
        return max(0, int(position["positionMs"]) - 5000)

    def started(self, token: str, store: viewing.Store, *, native_event: int | None = None,
                position_ms: int | None = None, duration_ms: int = 0, instance: str = "") -> bool:
        if self.resolve(token) is None:
            return False
        with self._lock:
            session = self._sessions.get(self._tokens.get(token, ""))
            if not session:
                return False
            binding = session["viewing"].get(token)
            if binding is None or (native_event is None and token in session["native"]):
                return False
            event = native_event if native_event is not None else 0
            event_key = (token, instance)
            order_key = (binding.bgm_id, instance)
            if event <= session["events"].get(event_key, -1):
                return False
            if native_event is not None and event <= session["nativeOrder"].get(order_key, -1):
                return False
            order = binding.order
            if instance:
                if len(session["nativeInstances"]) >= 64 and instance not in session["nativeInstances"]:
                    return False
                order = max(order, session["nativeInstances"].setdefault(instance, time.time_ns()))
            changed = store.started(binding.user_id, binding.bgm_id, binding.episode, binding.epoch,
                                    order, "potplayer" if native_event is not None else "media",
                                    position_ms=position_ms, duration_ms=duration_ms, media_key=binding.media_key)
            session["events"][event_key] = event
            if native_event is not None:
                session["nativeOrder"][order_key] = event
            return changed

    def resolve(self, token: str) -> MediaLocator | None:
        with self._lock:
            session_id = self._tokens.get(token)
            session = self._sessions.get(session_id or "")
            now = time.time()
            if not session or session["expires"] < now or session["hardExpires"] < now:
                self._remove_locked(session_id)
                return None
            session["expires"] = min(now + session["idle"], session["hardExpires"])
            return session["locators"].get(token)

    @contextlib.contextmanager
    def open_local(self, token: str, config: dict[str, Any], *, head_only: bool = False):
        locator = self.resolve(token)
        if locator is None or locator.local_path is None:
            raise path_policy.PathAuthorizationError('media token expired')
        with self._lock:
            session = self._sessions.get(self._tokens.get(token, ''))
            prior = session['transfers'].get(token) if session else None
            # Only real GET bytes establish continuation. HEAD or merely opening
            # a playlist cannot keep the disk awake or unlock another episode.
            # A player can buffer several minutes and later request another
            # range of this same episode. Use queue identity/session lifetime,
            # not an assumed buffering interval, to recognize continuation.
            continuing = bool(prior and session['currentLocal'] == token)
        scope = (continuing_playback(locator.local_path, configured_media_roots(config))
                 if continuing else contextlib.nullcontext())
        with scope, open_authorized_media(locator.local_path, config,
                                          subtitle_anime_id=locator.subtitle_anime_id) as opened:
            if continuing and (not path_policy._same_file(prior['stat'], opened[2])
                               or prior['stat'].st_size != opened[2].st_size
                               or prior['stat'].st_mtime_ns != opened[2].st_mtime_ns):
                raise path_policy.PathAuthorizationError('media changed during playback')
            with self._lock:
                session = self._sessions.get(self._tokens.get(token, ''))
                if session and not head_only:
                    session['reads'][token] = session['reads'].get(token, 0) + 1
            try:
                yield opened
            finally:
                with self._lock:
                    session = self._sessions.get(self._tokens.get(token, ''))
                    if session and not head_only:
                        session['reads'][token] = max(0, session['reads'].get(token, 0) - 1)

    def transferred(self, token: str, info: os.stat_result) -> None:
        with self._lock:
            session = self._sessions.get(self._tokens.get(token, ''))
            if session:
                session['transfers'][token] = {'stat': info}
                session['currentLocal'] = token
                session['expires'] = min(time.time() + session['idle'], session['hardExpires'])

    def sleep_pending(self, config: dict[str, Any]) -> bool:
        self.prune()
        with self._lock:
            return any(readers > 0
                       and session['locators'][token].local_path is not None
                       and sleeping_path(session['locators'][token].local_path, config)
                       for session in self._sessions.values()
                       for token, readers in session['reads'].items())

    def prune(self) -> None:
        now = time.time()
        with self._lock:
            expired = [key for key, session in self._sessions.items()
                       if session["expires"] < now or session["hardExpires"] < now]
            for key in expired:
                self._remove_locked(key)

    def _remove_locked(self, session_id: str | None) -> None:
        session = self._sessions.pop(session_id or "", None)
        if session:
            for token in session["locators"]:
                self._tokens.pop(token, None)


class PlaylistTokenRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tokens: dict[str, dict[str, Any]] = {}

    def issue(self, body: bytes, anime_id: int, idle_seconds: int, maximum_seconds: int) -> str:
        self.prune()
        now = time.time()
        token = secrets.token_urlsafe(24)
        with self._lock:
            self._tokens[token] = {"body": body, "animeId": anime_id, "idle": idle_seconds,
                                   "expires": now + idle_seconds, "hardExpires": now + maximum_seconds}
        return token

    def resolve(self, token: str) -> tuple[bytes, int] | None:
        with self._lock:
            item = self._tokens.get(token)
            now = time.time()
            if not item or item["expires"] < now or item["hardExpires"] < now:
                self._tokens.pop(token, None)
                return None
            item["expires"] = min(now + item["idle"], item["hardExpires"])
            return item["body"], int(item["animeId"])

    def prune(self) -> None:
        now = time.time()
        with self._lock:
            expired = [token for token, item in self._tokens.items()
                       if item["expires"] < now or item["hardExpires"] < now]
            for token in expired:
                self._tokens.pop(token, None)


def _episode(path: Path, fallback: float | None = None, expected_count: int | None = None) -> float | None:
    if fallback is not None:
        return fallback
    return parse_episode(path.name, expected_count)[1]


def _episode_label(value: float) -> str:
    if float(value).is_integer():
        return f"Ep{int(value):02d}"
    return f"Ep{value:g}"


def _natural(value: str) -> tuple[Any, ...]:
    return tuple(int(part) if part.isdigit() else part.casefold() for part in re.split(r"(\d+)", value))


def _is_main_video(path: Path, file_kind: str | None = None) -> bool:
    return library_media.is_main_video(path, file_kind)


def _default_main_queue(items: list[PlaybackItem]) -> list[PlaybackItem]:
    """Choose one default file per episode without conflating equal-sized media."""
    origin_rank = {"managed": 3, "external": 2, "ani-rss": 2, "preexisting": 1}
    numbered: dict[float, list[PlaybackItem]] = {}
    unnumbered: list[PlaybackItem] = []
    for item in items:
        (numbered.setdefault(item.episode, []) if item.episode is not None else unnumbered).append(item)

    selected = [max(candidates, key=lambda item: (
        origin_rank.get(item.origin, 0), editions.quality(item.path if item.locator.source_type == 'local' else Path(item.locator.name)), item.bytes
    )) for candidates in numbered.values()]
    if not numbered and len(unnumbered) > 1:
        # A movie can have several unnumbered editions. Keep the files belonging
        # to one edition together instead of playing the same film repeatedly.
        edition_map = editions.classify([item.path for item in unnumbered if item.locator.source_type == 'local'])
        groups: dict[str, list[PlaybackItem]] = {}
        for item in unnumbered:
            key = edition_map[item.path][0] if item.locator.source_type == 'local' else item.origin
            groups.setdefault(key, []).append(item)
        unnumbered = max(groups.values(), key=lambda group: (
            max(origin_rank.get(item.origin, 0) for item in group),
            max(editions.quality(item.path) if item.locator.source_type == 'local' else (0, 0) for item in group),
            sum(item.bytes for item in group)))
    selected.extend(unnumbered)
    return selected


def configured_media_roots(config: dict[str, Any]) -> list[Path]:
    roots = [Path(str(config.get("deployment", {}).get("libraryUncRoot", "/Library")))]
    roots.extend(
        Path(str(source["path"])) for source in config.get("externalLibraries", [])
        if source.get("enabled") and source.get("readOnly") is True and source.get("path")
    )
    ani_rss_media = str(config.get("components", {}).get("aniRss", {}).get("mediaPath") or "").strip()
    if ani_rss_media:
        roots.append(Path(ani_rss_media))
    return roots


def _configured_path(path: Path, config: dict[str, Any]) -> bool:
    return any(_cached_within(path, root) for root in configured_media_roots(config))


def _cached_within(path: Path, root: Path) -> bool:
    target = os.path.normcase(os.path.abspath(str(path)))
    boundary = os.path.normcase(os.path.abspath(str(root)))
    try:
        return os.path.commonpath((target, boundary)) == boundary
    except ValueError:
        return False


def ani_rss_media_path_state(config: dict[str, Any]) -> str:
    """Report whether AnimeMachine can directly read the configured Ani-RSS media root."""
    raw = str(config.get("components", {}).get("aniRss", {}).get("mediaPath") or "").strip()
    if not raw:
        return "unconfigured"
    try:
        status = status_for_path(Path(raw), timeout=4.0)
        return "available" if status.state == AVAILABLE else "unavailable"
    except OSError:
        return "unavailable"


def _under(path: Path, root: Path) -> bool:
    return path_policy.is_within(path, root)


def authorize_media_path(path: Path | str, config: dict[str, Any]) -> Path:
    return path_policy.authorize_existing(path, configured_media_roots(config), config=config)


def open_authorized_media(path: Path | str, config: dict[str, Any], *, subtitle_anime_id: int | None = None):
    roots = configured_media_roots(config)
    if subtitle_anime_id and subtitle_anime_id > 0 and Path(path).suffix.casefold() in SUBTITLE_SUFFIXES:
        state_root = Path(os.getenv("ANM_STATE_DIR", "/Data/state"))
        cache_root = state_root / "subtitles" / "external" / str(subtitle_anime_id)
        if path_policy.is_within(cache_root, state_root):
            roots.append(cache_root)
    return path_policy.open_authorized(path, roots, config=config)


def _allowed(path: Path, config: dict[str, Any]) -> bool:
    try:
        authorize_media_path(path, config)
        return True
    except path_policy.PathAuthorizationError:
        return False


def _path_key(path: Path) -> str:
    try:
        return path_policy.identity(path)
    except path_policy.PathAuthorizationError:
        return os.path.normcase(os.path.abspath(str(path)))


def _override_exclusion(db: sqlite3.Connection, expression: str) -> str:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='external_media_override'").fetchone():
        return ''
    return (" AND NOT EXISTS(SELECT 1 FROM external_media_override o JOIN external_media_file ef "
            "ON ef.source_id=o.source_id AND ef.absolute_path=o.absolute_path AND ef.size=o.size AND ef.mtime_ns=o.mtime_ns "
            f"WHERE o.absolute_path={expression})")


def _existing_rows(db: sqlite3.Connection, anime_id: int, expected_count: int | None) -> Iterable[tuple[Path, int, float | None, str, str | None]]:
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runtime_local_file'").fetchone():
        for filename, size, kind in db.execute(
                "SELECT f.absolute_path,f.size,f.file_kind FROM runtime_local_file f "
                "JOIN runtime_work w ON w.target_unc=f.owner_path "
                "WHERE w.anime_id=? AND w.library_state IN ('existing','downloading','queued') "
                + _override_exclusion(db,'f.absolute_path') + " ORDER BY f.absolute_path", (anime_id,)):
            path = Path(filename)
            yield path, int(size), _episode(path, expected_count=expected_count), "preexisting-raw", str(kind)
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runtime_asset'").fetchone():
        for row in db.execute("""SELECT a.final_path,a.bytes,a.source_file_index,a.source_info_hash,
                                  f.file_kind
            FROM runtime_asset a JOIN runtime_work w ON w.target_unc=a.owner_path
            LEFT JOIN runtime_torrent_file f ON f.info_hash=a.source_info_hash AND f.file_index=a.source_file_index
            WHERE w.anime_id=?""" + _override_exclusion(db,'a.final_path') + " ORDER BY a.final_path", (anime_id,)):
            path = Path(str(row[0]))
            yield path, int(row[1] or 0), _episode(path, expected_count=expected_count), "managed-raw", str(row[4] or "") or None
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='external_media_file'").fetchone():
        has_overrides = db.execute("SELECT 1 FROM sqlite_master WHERE name='external_media_override'").fetchone()
        manual = ("EXISTS(SELECT 1 FROM external_media_override o WHERE o.source_id=f.source_id "
                  "AND o.absolute_path=f.absolute_path AND o.size=f.size AND o.mtime_ns=f.mtime_ns)") if has_overrides else '0'
        for row in db.execute(f"""SELECT f.absolute_path,f.size,f.episode_number,s.kind,{manual},f.evidence_json FROM external_media_file f
                                  JOIN external_library_source s USING(source_id)
                                  WHERE anime_id=? AND match_state='verified' ORDER BY absolute_path""", (anime_id,)):
            path = Path(str(row[0]))
            episode = float(row[2]) if row[2] is not None else None
            evidence=json.loads(row[5] or '{}')
            if evidence.get('numbering')=='unresolved' and not row[4]:
                episode=None
            elif not row[4] and evidence.get('numbering') not in {'local','absolute'}:
                episode = playback_episode(db, anime_id, _episode(path, episode, expected_count), expected_count)
            yield path, int(row[1] or 0), episode, 'preexisting' if row[3] == 'local' else "external", "main_video"


def _scan_preexisting(db: sqlite3.Connection, anime_id: int, config: dict[str, Any], known: set[str], expected_count: int | None) -> Iterable[tuple[Path, int, float | None, str, str | None]]:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='runtime_work'").fetchone():
        return
    for target, state in db.execute("SELECT target_unc,library_state FROM runtime_work WHERE anime_id=?", (anime_id,)):
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_local_file' AND type='table'").fetchone() and db.execute(
                'SELECT 1 FROM runtime_local_file WHERE owner_path=? LIMIT 1', (target,)).fetchone():
            continue
        root = Path(str(target))
        if state not in {"existing", "downloading", "queued"} or not _allowed(root, config):
            continue
        storage = status_for_path(root, timeout=4.0)
        if storage.state != AVAILABLE or storage.filesystem in {"cifs", "smb3", "nfs", "nfs4"}:
            continue
        if not root.is_dir():
            continue
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='external_media_override'").fetchone():
            known.update(_path_key(Path(row[0])) for row in db.execute('''SELECT o.absolute_path FROM external_media_override o
                JOIN external_media_file f ON f.source_id=o.source_id AND f.absolute_path=o.absolute_path
                AND f.size=o.size AND f.mtime_ns=o.mtime_ns WHERE instr(o.absolute_path,?)=1''',
                (str(root)+os.sep,)))
        for path in path_policy.walk_files(root, config=config):
            key = _path_key(path)
            if key in known or not path.is_file() or not _is_main_video(path):
                continue
            try:
                size = path.stat().st_size
            except OSError:
                continue
            yield path, size, _episode(path, expected_count=expected_count), "preexisting-raw", "main_video"


def _normalize_native_rows(db: sqlite3.Connection,anime_id: int,rows: list,expected_count: int | None) -> list:
    native=[row for row in rows if row[3].endswith('-raw')]
    if not native:
        return rows
    cursor=db.execute('SELECT * FROM anime_work WHERE id=?',(anime_id,))
    work=dict(zip((field[0] for field in cursor.description),cursor.fetchone()))
    start=_episode_start_number(db,anime_id,expected_count or 0,work.get('episode_start_number')) if expected_count else None
    versions=editions.classify([row[0] for row in native])
    groups: dict[str,list[float]]={}
    for row in native:
        episode=_episode(row[0],expected_count=None if start and start>1 else expected_count)
        if episode is not None:
            groups.setdefault(versions[row[0]][0],[]).append(episode)
    mappings={key:normalize_sequence(values,expected_count or 0,start) for key,values in groups.items()}
    normalized=[]
    for path,size,episode,origin,kind in rows:
        if origin.endswith('-raw'):
            episode=_episode(path,expected_count=None if start and start>1 else expected_count)
            mapping,scheme=mappings.get(versions[path][0],({},'local'))
            episode=None if scheme=='unresolved' or episode is None else mapping.get(episode,episode)
            origin=origin.removesuffix('-raw')
        normalized.append((path,size,episode,origin,kind))
    return normalized


def latest_cached_episodes(db_path: Path, anime_ids: list[int], config: dict[str, Any], *,
                           expected_identities: dict[int, int] | None = None) -> dict[int, float]:
    """Batch-read known episode numbers without network or media filesystem I/O."""
    latest: dict[int, float] = {}
    if not anime_ids:
        return latest
    remote_available = ani_rss.state_available(ani_rss.state(db_path, config))
    with contextlib.closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for offset in range(0, len(anime_ids), 400):
            chunk = anime_ids[offset:offset + 400]
            marks = ','.join('?' for _ in chunk)
            if expected_identities is not None:
                chunk = [int(row[0]) for row in db.execute(f"SELECT id,bgm_id FROM anime_work WHERE id IN ({marks})", chunk)
                         if expected_identities.get(int(row[0])) == int(row[1])]
                if not chunk:
                    continue
                marks = ','.join('?' for _ in chunk)
            rows: list[Any] = []
            known_main_paths: set[str] = set()
            if {'runtime_asset', 'runtime_work'} <= tables:
                rows.extend(db.execute(f"""SELECT w.anime_id,a.final_path,NULL,k.episode_count,'managed-raw','{{}}',0
                    FROM runtime_asset a JOIN runtime_work w ON w.target_unc=a.owner_path
                    JOIN anime_work k ON k.id=w.anime_id WHERE w.anime_id IN ({marks})""" + _override_exclusion(db,'a.final_path'), chunk))
            if 'external_media_file' in tables:
                manual=("EXISTS(SELECT 1 FROM external_media_override o WHERE o.source_id=m.source_id AND o.absolute_path=m.absolute_path AND o.size=m.size AND o.mtime_ns=m.mtime_ns)"
                        if 'external_media_override' in tables else '0')
                rows.extend(db.execute(f"""SELECT m.anime_id,m.absolute_path,m.episode_number,k.episode_count,'external',m.evidence_json,{manual}
                    FROM external_media_file m JOIN anime_work k ON k.id=m.anime_id
                    WHERE m.match_state='verified' AND m.anime_id IN ({marks})""", chunk))
            if {'runtime_local_file', 'runtime_work'} <= tables:
                local_rows = list(db.execute(f"""SELECT w.anime_id,f.absolute_path,NULL,k.episode_count,'preexisting-raw','{{}}',0
                    FROM runtime_local_file f JOIN runtime_work w ON w.target_unc=f.owner_path
                    JOIN anime_work k ON k.id=w.anime_id WHERE f.file_kind='main_video'
                    AND w.anime_id IN ({marks})""" + _override_exclusion(db,'f.absolute_path'), chunk))
                rows.extend(local_rows)
                known_main_paths.update(str(row[1]) for row in local_rows)
            native_rows: dict[int,list]={}
            counts: dict[int,int | None]={}
            for anime_id, filename, hint, expected,origin,evidence_json,manual_override in rows:
                path = Path(filename)
                if not _configured_path(path, config) or sleeping_path(path, config) or not _is_main_video(path, 'main_video' if str(filename) in known_main_paths else None):
                    continue
                if origin.endswith('-raw'):
                    native_rows.setdefault(anime_id,[]).append((path,0,hint,origin,'main_video'))
                    counts[anime_id]=expected
                    continue
                evidence=json.loads(evidence_json or '{}')
                if not manual_override and evidence.get('numbering')=='unresolved':
                    continue
                episode=hint if manual_override or evidence.get('numbering') in {'local','absolute'} else playback_episode(db, anime_id, _episode(path, hint, expected), expected)
                if episode is not None:
                    latest[anime_id] = max(latest.get(anime_id, episode), episode)
            for anime_id,members in native_rows.items():
                for _,_,episode,_,_ in _normalize_native_rows(db,anime_id,members,counts[anime_id]):
                    if episode is not None:
                        latest[anime_id]=max(latest.get(anime_id,episode),episode)
            if remote_available and {'ani_rss_media', 'ani_rss_subscription'} <= tables:
                for anime_id, episode, name in db.execute(f"""SELECT m.anime_id,m.episode,m.name
                    FROM ani_rss_media m JOIN ani_rss_subscription s ON s.remote_id=m.remote_id
                    WHERE s.deleted_at IS NULL AND s.anime_id=m.anime_id AND m.episode IS NOT NULL
                    AND m.anime_id IN ({marks})""", chunk):
                    if _is_main_video(Path(name)):
                        episode = playback_episode(db, anime_id, episode)
                        if episode is not None:
                            latest[anime_id] = max(latest.get(anime_id, episode), episode)
    return latest


def latest_known_episodes(db_path: Path, anime_ids: list[int], config: dict[str, Any], *,
                          expected_identities: dict[int, int] | None = None) -> dict[int, float]:
    """Combine indexed media and last-known resource reports without remote I/O."""
    latest = latest_cached_episodes(db_path, anime_ids, config, expected_identities=expected_identities)
    with contextlib.closing(sqlite3.connect(db_path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for offset in range(0, len(anime_ids), 400):
            chunk = anime_ids[offset:offset + 400]
            marks = ','.join('?' for _ in chunk)
            identities = dict(db.execute(f'SELECT id,bgm_id FROM anime_work WHERE id IN ({marks})', chunk))
            for table, clause in (('ani_rss_subscription', 'deleted_at IS NULL'), ('ani_rss_release_state', '1')):
                if table not in tables:
                    continue
                for identity, episode in db.execute(f'''SELECT anime_id,MAX(current_episode) FROM {table}
                    WHERE {clause} AND anime_id IN ({marks}) GROUP BY anime_id''', chunk):
                    if expected_identities is not None and expected_identities.get(identity) != identities.get(identity):
                        continue
                    number = playback_episode(db, identity, episode)
                    if number is not None and number > 0:
                        latest[identity] = max(latest.get(identity, number), number)
            if 'ani_rss_movie_release_state' in tables:
                for identity, in db.execute(f'''SELECT r.anime_id FROM ani_rss_movie_release_state r
                    JOIN anime_work w ON w.id=r.anime_id WHERE w.media_code='movie'
                    AND r.last_release_at<>'' AND r.anime_id IN ({marks})''', chunk):
                    if expected_identities is None or expected_identities.get(identity) == identities.get(identity):
                        latest[identity] = max(latest.get(identity, 1), 1)
    return latest


def collect_items(db_path: Path, anime_id: int, config: dict[str, Any], *, source: str = "",
                  cached_only: bool = False, all_versions: bool = False) -> list[PlaybackItem]:
    """Return a deterministic main-feature queue without opening media payloads."""
    if source.startswith("ani-rss:"):
        remote_id = source.split(":", 1)[1].strip()
        if not remote_id:
            raise ValueError("Ani-RSS playback source is invalid")
        bgm_id = viewing_identities(db_path, [anime_id])[anime_id]
        remote_items = ani_rss.playback_items(db_path, anime_id, config, remote_id)
        with contextlib.closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            remote_items = [dataclasses.replace(item, episode=playback_episode(db, anime_id, item.episode)) for item in remote_items]
        remote_queue = [PlaybackItem(
            MediaLocator.remote(item.filename, item.name, item.extension, item.size, remote_id),
            (f"{_episode_label(item.episode)} · " if item.episode is not None else "") + item.title,
            item.episode, item.size, "ani-rss", bgm_id,
        ) for item in remote_items]
        remote_queue.sort(key=lambda item: (item.episode is None, item.episode or 0, _natural(item.name)))
        return remote_queue

    edition = source.split(':', 1)[1] if source.startswith('edition:') else ''
    if source.startswith('edition:') and not re.fullmatch(r'[0-9a-f]{24}', edition):
        raise ValueError('playback edition is invalid')
    source_root = None
    if source and not edition:
        source_root = Path(source) if cached_only else authorize_media_path(Path(source), config)
        if cached_only and (not _configured_path(source_root, config) or sleeping_path(source_root, config)):
            return []
    with contextlib.closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        work = db.execute("SELECT bgm_id,title_ja,episode_count FROM anime_work WHERE id=?", (anime_id,)).fetchone()
        if not work:
            raise ValueError("anime not found")
        expected_count = int(work["episode_count"]) if work["episode_count"] is not None else None
        rows = list(_existing_rows(db, anime_id, expected_count))
        rows = [row for row in rows if _configured_path(row[0], config) and not sleeping_path(row[0], config)]
        if not cached_only:
            known = {_path_key(row[0]) for row in rows}
            rows.extend(_scan_preexisting(db, anime_id, config, known, expected_count))
        rows = _normalize_native_rows(db,anime_id,rows,expected_count)
    items: list[PlaybackItem] = []
    seen: set[tuple[str, int]] = set()
    edition_map = editions.classify([row[0] for row in rows if _is_main_video(row[0], row[4])]) if edition else {}
    for path, recorded_size, episode, origin, file_kind in rows:
        if edition and (path not in edition_map or edition_map[path][0] != edition):
            continue
        if source_root and not (_cached_within(path, source_root) if cached_only else _under(path, source_root)):
            continue
        if cached_only:
            # Inventory is only a candidate. Opening the token still authorizes and
            # validates the file against the current roots and sleep schedule.
            identity = (os.path.normcase(os.path.abspath(str(path))), recorded_size)
            if identity not in seen and _is_main_video(path, file_kind):
                seen.add(identity)
                prefix = f"{_episode_label(episode)} · " if episode is not None else ""
                items.append(PlaybackItem(MediaLocator.local(path, recorded_size), prefix + path.stem,
                                          episode, recorded_size, origin, int(work["bgm_id"])))
            continue
        try:
            path = authorize_media_path(path, config)
        except path_policy.PathAuthorizationError:
            continue
        if source_root and not _under(path, source_root):
            continue
        if not path.is_file() or not _is_main_video(path, file_kind):
            continue
        try:
            actual_size = path.stat().st_size
        except OSError:
            continue
        if recorded_size and actual_size != recorded_size:
            continue
        identity = (_path_key(path), actual_size)
        if identity in seen:
            continue
        seen.add(identity)
        prefix = f"{_episode_label(episode)} · " if episode is not None else ""
        items.append(PlaybackItem(MediaLocator.local(path, actual_size), prefix + path.stem, episode, actual_size, origin, int(work["bgm_id"])))
    items = items if all_versions else _default_main_queue(items)
    items.sort(key=lambda item: (item.episode is None, item.episode or 0, _natural(item.name)))
    return items


def inventory_pending(db_path: Path, anime_id: int) -> bool:
    with contextlib.closing(sqlite3.connect(db_path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='runtime_work' AND type='table'").fetchone():
            return False
        row = db.execute("""SELECT c.evidence_json FROM runtime_work w LEFT JOIN runtime_completeness c
            ON c.anime_id=w.anime_id WHERE w.anime_id=? AND w.library_state='existing' LIMIT 1""", (anime_id,)).fetchone()
        if row is None:
            return False
        try:
            evidence = json.loads(row[0] or '{}')
            return not isinstance(evidence, dict) or evidence.get('mediaInventoryVersion') != 1
        except (ValueError, TypeError):
            return True


def available_editions(db_path: Path, anime_id: int, config: dict[str, Any], source: str = '') -> list[dict[str, Any]]:
    if source.startswith('ani-rss:'):
        return []
    candidates = collect_items(db_path, anime_id, config, source='' if source.startswith('edition:') else source,
                               cached_only=True, all_versions=True)
    return _edition_choices(candidates)


def _edition_choices(candidates: list[PlaybackItem]) -> list[dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    edition_map = editions.classify([item.path for item in candidates])
    for item in candidates:
        key, label = edition_map[item.path]
        group = groups.setdefault(key, {'id': 'edition:' + key, 'label': label, 'episodes': set(), 'count': 0})
        group['episodes'].add(item.episode)
        group['count'] += 1
    rendered = [{'id': row['id'], 'label': row['label'], 'count': len(row['episodes']) if None not in row['episodes'] else row['count']}
                for row in sorted(groups.values(), key=lambda row: (-len(row['episodes']), row['label']))]
    repeated = {row['label'] for row in rendered if sum(other['label'] == row['label'] for other in rendered) > 1}
    for row in rendered:
        if row['label'] in repeated:
            candidate = next(item for item in candidates if 'edition:' + edition_map[item.path][0] == row['id'])
            row['label'] += ' · ' + candidate.path.parent.name
    return rendered


def inventory_snapshot(db_path: Path, anime_id: int, config: dict[str, Any], source: str = '',
                       edition: str = '') -> tuple[list[PlaybackItem], list[dict[str, Any]]]:
    """Derive the queue and edition choices from one inventory read."""
    requested = edition or (source if source.startswith('edition:') else '')
    if requested and source.startswith('ani-rss:'):
        return [], []
    candidates = collect_items(db_path, anime_id, config, source='' if source.startswith('edition:') else source,
                               cached_only=True, all_versions=True)
    if source.startswith('ani-rss:'):
        return candidates, []
    versions = _edition_choices(candidates)
    if requested:
        if not any(row['id'] == requested for row in versions):
            return [], versions
        edition_map = editions.classify([item.path for item in candidates])
        candidates = [item for item in candidates if 'edition:' + edition_map[item.path][0] == requested]
    return _default_main_queue(candidates), versions


def episode_page(items: list[PlaybackItem], *, segment: str='', episode: float | None=None,
                 resume: float | None=None) -> dict[str,Any]:
    """Present long-running works in 100-episode ranges using only the index."""
    if episode is not None and (not math.isfinite(episode) or not 0<=episode<=100000):
        raise ValueError('invalid_episode')
    indexed=list(enumerate(items,1))
    long_form=len(items)>=100 or any(item.episode is not None and item.episode>=100 for item in items)
    groups: dict[str,list[tuple[int,PlaybackItem]]]={}
    for index,item in indexed:
        key=str(max(0,int((item.episode-1)//100))*100+1) if long_form and item.episode is not None else 'unknown' if long_form else 'all'
        groups.setdefault(key,[]).append((index,item))
    keys=sorted(groups,key=lambda value:(not value.isdigit(),int(value) if value.isdigit() else 0))
    desired=episode if episode is not None else resume
    selected=next((index for index,item in indexed if desired is not None and item.episode is not None and item.episode>=desired),None)
    if episode is not None or not segment:
        segment=next((key for key in keys if any(index==selected for index,_ in groups[key])),
                     next((key for key in reversed(keys) if key.isdigit()),keys[0] if keys else ''))
    if segment and segment not in groups:
        raise ValueError('invalid_playback_segment')
    rows=groups.get(segment,[])
    if not any(index==selected for index,_ in rows):
        selected=rows[0][0] if rows else None
    return {'longForm':long_form,'selectedSegment':segment,'selectedIndex':selected,
            'segments':[{'key':key,'first':int(key) if key.isdigit() else None,
                         'last':int(key)+99 if key.isdigit() else None,'count':len(groups[key])} for key in keys] if long_form else [],
            'items':[{'index':index,'title':item.title,'episode':item.episode,'bytes':item.bytes,'origin':item.origin} for index,item in rows]}


def _mapped_path(path: Path, mappings: list[dict[str, Any]]) -> str | None:
    for mapping in mappings:
        server = Path(str(mapping.get("serverPathPrefix") or ""))
        client = str(mapping.get("clientPathPrefix") or "").rstrip("/\\")
        if not client or not _under(path, server):
            continue
        relative = os.path.relpath(str(path), str(server))
        if client.startswith("\\\\"):
            return client + "\\" + str(PureWindowsPath(relative))
        return client + "/" + urllib.parse.quote(PurePosixPath(relative.replace("\\", "/")).as_posix(), safe="/:@[]!$&'()*+,;=")
    return None


def _subtitle_for(item: PlaybackItem, anime_id: int,
                  directory_cache: dict[str, list[Path]] | None = None, *,
                  config: dict[str, Any] | None = None) -> Path | None:
    if item.locator.source_type != "local":
        return None
    path = item.path
    require_awake(path, config)
    cache = directory_cache if directory_cache is not None else {}

    def sidecars(directory: Path, *, state: bool = False) -> list[Path]:
        key = os.path.normcase(os.path.abspath(str(directory)))
        if key not in cache:
            try:
                require_awake(directory, config)
                if config is not None:
                    if state:
                        state_root = Path(os.getenv("ANM_STATE_DIR", "/Data/state"))
                        path_policy.authorize_existing(directory, [state_root], config=config)
                    else:
                        authorize_media_path(directory, config)
                with os.scandir(directory) as entries:
                    cache[key] = [Path(entry.path) for entry in entries
                                  if Path(entry.name).suffix.casefold() in SUBTITLE_SUFFIXES
                                  and entry.is_file(follow_symlinks=False)]
            except (OSError, path_policy.PathAuthorizationError):
                cache[key] = []
        prefix = path.stem.casefold() + "."
        matches = [candidate for candidate in cache[key]
                   if candidate.stem.casefold() == path.stem.casefold()
                   or candidate.name.casefold().startswith(prefix)]
        return sorted(matches, key=lambda candidate: (candidate.stem.casefold() != path.stem.casefold(),
                                                      candidate.suffix.casefold(), candidate.name.casefold()))

    nearby = sidecars(path.parent)
    if nearby:
        return nearby[0]
    state_root = Path(os.getenv("ANM_STATE_DIR", "/Data/state")) / "subtitles" / "external" / str(anime_id)
    cached = sidecars(state_root, state=True)
    return cached[0] if cached else None


def token_policy(config: dict[str, Any]) -> tuple[int, int]:
    policy = config.get("playback", {})
    idle = max(900, min(int(policy.get("playlistIdleSeconds", policy.get("playlistTtlSeconds", 43200))), 172800))
    maximum = max(idle, min(int(policy.get("playlistMaximumSeconds", 604800)), 2592000))
    return idle, maximum


def media_url(public_base_url: str, token: str, locator: MediaLocator) -> str:
    filename = urllib.parse.quote(locator.name or "media", safe="")
    return f"{public_base_url.rstrip('/')}/api/playback/media/{token}/{filename}"


def player_protocol_url(player: str, target: str) -> str:
    """Return the player-native handoff URI for one tokenized HTTP target."""
    parsed = urllib.parse.urlparse(target)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("playback target must be an absolute HTTP(S) URL")
    kind = player.casefold()
    if kind in {"vlc", "potplayer"}:
        return f"{kind}://{urllib.parse.quote(target, safe=':/?&=%')}"
    if kind == "iina":
        return f"iina://weblink?url={urllib.parse.quote(target, safe='')}"
    raise ValueError("unsupported player")


def _m3u_text(value: str) -> str:
    return re.sub(r"[\r\n]+", " ", str(value or "")).strip()


def viewing_identities(db_path: Path, anime_ids: list[int]) -> dict[int, int]:
    if not anime_ids:
        return {}
    with contextlib.closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        result = {}
        for anime_id in set(anime_ids):
            row = db.execute("SELECT bgm_id FROM anime_work WHERE id=?", (anime_id,)).fetchone()
            if row is None:
                raise ValueError("anime not found")
            result[anime_id] = int(row[0])
        return result


def playlist_payload(db_path: Path, anime_id: int, config: dict[str, Any], registry: MediaTokenRegistry,
                     public_base_url: str, *, start: int = 1, source: str = "", force_http: bool = False,
                     items: list[PlaybackItem] | None = None, anime_ids: list[int] | None = None,
                     viewing_store: viewing.Store | None = None, user_id: int = 0,
                     enhanced: bool = False) -> tuple[bytes, list[PlaybackItem]]:
    queue = list(items) if items is not None else collect_items(db_path, anime_id, config, source=source,cached_only=True)
    if not queue:
        if items is None and not source.startswith('ani-rss:'):
            require_awake(config.get('deployment', {}).get('libraryUncRoot', ''), config)
        raise ValueError("no playable media")
    if start < 1 or start > len(queue):
        raise ValueError("start is outside the playable media range")
    long_form=items is None and (len(queue)>=100 or any(item.episode is not None and item.episode>=100 for item in queue))
    if long_form:
        queue=queue[start-1:start-1+100]
        if anime_ids is not None:
            anime_ids=anime_ids[start-1:start-1+100]
    elif start > 1:
        queue = queue[start - 1:] + queue[:start - 1]
        if anime_ids is not None:
            anime_ids = anime_ids[start - 1:] + anime_ids[:start - 1]
    owners = anime_ids if anime_ids is not None else [anime_id] * len(queue)
    if len(owners) != len(queue):
        raise ValueError("playlist ownership mismatch")
    idle, maximum = token_policy(config)
    policy = config.get("playback", {})
    mappings = policy.get("directPathMappings", []) if policy.get("preferDirectPaths", True) and not force_http else []
    lines = ["#EXTM3U", "#PLAYLIST:AnimeMachine"]
    subtitle_directories: dict[str, list[Path]] = {}
    subtitles = []
    deferred = len(queue) > 100 and not mappings
    checked_owners: set[int] = set()
    for index, item in enumerate(queue):
        if item.locator.source_type == "local":
            if sleeping_path(item.path, config):
                raise path_policy.PathAuthorizationError("local_library_sleeping")
            if not _configured_path(item.path, config):
                raise path_policy.PathAuthorizationError("path is outside configured media roots")
            # Large mixed queues retain the whole selected range. Actual GETs
            # always re-authorize/open the file; handoff checks each work's entry.
            if not deferred or owners[index] not in checked_owners:
                authorize_media_path(item.path, config)
                checked_owners.add(owners[index])
        subtitles.append(_subtitle_for(item, owners[index], subtitle_directories, config=config))
    mapped = [(_mapped_path(item.path, mappings) if item.locator.source_type == "local" else None) for item in queue]
    mapped_subtitles = [_mapped_path(path, mappings) if path else None for path in subtitles]
    token_locators: list[MediaLocator] = []
    bindings: list[ViewingBinding | None] = []
    order = time.time_ns()
    identities = {owner: item.bgm_id for owner, item in zip(owners, queue) if item.bgm_id is not None}
    if viewing_store:
        identities.update(viewing_identities(db_path, [owner for owner in set(owners) if owner not in identities]))
    anchors = {owner: viewing_store.get(user_id, identities[owner]) for owner in set(owners)} if viewing_store else {}
    media_token_indexes: list[int] = []
    subtitle_token_indexes: list[int] = []
    for index, item in enumerate(queue):
        if not mapped[index]:
            token_locators.append(dataclasses.replace(item.locator, display_title=_m3u_text(item.title))); media_token_indexes.append(index)
            bindings.append(ViewingBinding(user_id, identities[owners[index]], item.episode,
                            anchors[owners[index]]["epoch"], order, media_identity(item.locator))
                            if viewing_store and item.episode is not None else None)
    for index, path in enumerate(subtitles):
        if path and not mapped_subtitles[index]:
            token_locators.append(dataclasses.replace(
                MediaLocator.local(path), subtitle_anime_id=owners[index]))
            bindings.append(None)
            subtitle_token_indexes.append(index)
    issued = iter(registry.issue_many(token_locators, idle, maximum, bindings)) if token_locators else iter(())
    media_tokens = {index: next(issued) for index in media_token_indexes}
    subtitle_tokens = {index: next(issued) for index in subtitle_token_indexes}
    for index, item in enumerate(queue):
        location = mapped[index] or media_url(public_base_url, media_tokens[index], item.locator)
        if enhanced and not mapped[index]:
            # A video suffix can bypass PotPlayer's optional parser. This alias
            # invokes it while still serving real media bytes when it is absent.
            location = media_url(public_base_url, media_tokens[index],
                                 dataclasses.replace(item.locator, name='episode.anm')) + '?anm=1'
        subtitle = subtitles[index]
        subtitle_location = mapped_subtitles[index]
        if subtitle and not subtitle_location:
            subtitle_locator = MediaLocator.local(subtitle)
            subtitle_location = media_url(public_base_url, subtitle_tokens[index], subtitle_locator)
        if subtitle_location:
            lines.append(f"#EXTVLCOPT:input-slave={subtitle_location}")
        lines.extend((f"#EXTINF:-1,{_m3u_text(item.title)}", location))
    return ("\r\n".join(lines) + "\r\n").encode("utf-8"), queue


def episode_media(db_path: Path, anime_id: int, config: dict[str, Any], registry: MediaTokenRegistry,
                  public_base_url: str, *, source: str, episode: float | None = None, index: int | None = None,
                  viewing_store: viewing.Store | None = None, user_id: int = 0) -> tuple[str, PlaybackItem]:
    items = collect_items(db_path, anime_id, config, source=source)
    selected: PlaybackItem | None = None
    if episode is not None:
        selected = next((item for item in items if item.episode is not None and abs(item.episode - episode) < 1e-9), None)
    elif index is not None and 1 <= index <= len(items):
        selected = items[index - 1]
    if selected is None:
        if not items and not source.startswith('ani-rss:'):
            require_awake(config.get('deployment', {}).get('libraryUncRoot', ''), config)
        raise ValueError("requested episode is not playable")
    idle, maximum = token_policy(config)
    bgm_id = selected.bgm_id or (viewing_identities(db_path, [anime_id])[anime_id] if viewing_store else anime_id)
    binding = (ViewingBinding(user_id, bgm_id, selected.episode, viewing_store.get(user_id, bgm_id)["epoch"], time.time_ns(), media_identity(selected.locator))
               if viewing_store and selected.episode is not None else None)
    token = registry.issue_many([selected.locator], idle, maximum, [binding])[0]
    return media_url(public_base_url, token, selected.locator), selected


def media_mime(locator: MediaLocator | Path | str) -> str:
    if isinstance(locator, MediaLocator):
        name = locator.name
    elif isinstance(locator, Path):
        name = locator.name
    else:
        name = str(locator)
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def etag(path: Path, size: int, mtime_ns: int) -> str:
    raw = f"{path}:{size}:{mtime_ns}".encode("utf-8", "surrogatepass")
    return '"' + base64.urlsafe_b64encode(hashlib.sha256(raw).digest()[:12]).decode("ascii").rstrip("=") + '"'
