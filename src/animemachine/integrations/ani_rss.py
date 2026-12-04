#!/usr/bin/env python3
"""Optional Ani-RSS provider adapter.

AnimeMachine never exposes the remote credential to the browser or stores it in
SQLite.  The adapter keeps remote subscriptions, search results and actions as
an orthogonal runtime overlay; it does not overwrite the local library state.
"""
from __future__ import annotations

import base64
import concurrent.futures
import contextlib
import datetime as dt
import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

import httpx
from ..network import tls as tls_support
from ..network import transport as network_transport
from ..network import validators as network_validators, registry as network_registry
from ..torrents import runtime as runtime_catalog
from ..torrents.variants import release_variant
from ..catalog.episodes import _episode_number, _episode_start_number, _local_episode_number, normalize_sequence
from .. import __version__
from .. import background

from ..config.loader import (archive_group_enabled, canonical_resolution, load_resource_group_catalog, manual_policy_override, option_enabled,
                        region_policy_enabled, resource_group_enabled, serial_group_matches, serial_profile_language,
                        archive_group_id, group_variant_enabled,
                        serial_rule_enabled, source_family, torrent_policy_eligible)


MODES = {"prefer": "prefer", "fallback": "fallback", "manual": "manual"}
COLLECTION = re.compile(r"(?i)(?:\b(?:batch|complete|collection)\b|合集|全集|全卷|全话|全話|一括)")
EPISODE = re.compile(r"(?i)(?:\b(?:ep(?:isode)?|e)[ ._-]*(\d{1,4})\b|第\s*(\d{1,4})\s*[话話集])")
RELEASE_EPISODE = re.compile(r"(?i)(?:\bS\d{1,3}E(\d{1,6})(?:v\d+)?\b|\s-\s(\d{1,6})(?:v\d+)?(?=\s*(?:$|[\[(]))|\[(\d{1,6})(?:v\d+)?\])")
RESOLUTION = re.compile(r"(?i)(2160|1080|720|576|540|480)[pi]")
SOURCE_CLASS = re.compile(r"(?i)\b(BD(?:Rip)?|DVD(?:Rip)?|WEB[ ._-]?(?:DL|Rip)|HDTV[ ._-]?Rip|TV[ ._-]?Rip)\b")

_BACKGROUND_RESOURCE_SCAN_LOCK = threading.Lock()
_RESOURCE_QUERY_LOCK = threading.Lock()
_COVER_FAILURE_LOCK = threading.Lock()
_COVER_FAILURES: dict[tuple[str, str], tuple[int | None, float]] = {}
_COVER_FAILURE_COOLDOWN_SECONDS = 30.0
_NEW_MEDIA_DELAYS = (5, 15, 30, 60, 120, 240)
_NEW_MEDIA_WINDOW_SECONDS = 600


@contextlib.contextmanager
def background_resource_scan_lease():
    """Allow only one automatic Ani-RSS resource-discovery pass at a time."""
    acquired = _BACKGROUND_RESOURCE_SCAN_LOCK.acquire(blocking=False)
    try:
        yield acquired
    finally:
        if acquired:
            _BACKGROUND_RESOURCE_SCAN_LOCK.release()


SCHEMA = """
CREATE TABLE IF NOT EXISTS ani_rss_state(
  singleton INTEGER PRIMARY KEY CHECK(singleton=1),endpoint TEXT NOT NULL,version TEXT,
  connection_state TEXT NOT NULL,configured_mode TEXT NOT NULL,effective_mode TEXT NOT NULL,
  last_attempt_at TEXT,last_success_at TEXT,last_error TEXT,successful_generation INTEGER NOT NULL DEFAULT 0,
  credential_fingerprint TEXT,consecutive_failures INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS ani_rss_subscription(
  remote_id TEXT PRIMARY KEY,anime_id INTEGER,title TEXT NOT NULL,bgm_id INTEGER,
  enabled INTEGER NOT NULL,subscription_kind TEXT NOT NULL,current_episode INTEGER,total_episode INTEGER,
  remote_media_path TEXT,remote_state TEXT NOT NULL,first_seen_at TEXT NOT NULL,last_seen_at TEXT NOT NULL,
  missed_successful_syncs INTEGER NOT NULL DEFAULT 0,deleted_at TEXT,evidence_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_ani_rss_subscription_anime ON ani_rss_subscription(anime_id,remote_state);
CREATE TABLE IF NOT EXISTS ani_rss_episode_state(
  remote_id TEXT PRIMARY KEY,last_download_at TEXT,last_episode_update_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_ani_rss_episode_update ON ani_rss_episode_state(last_episode_update_at,remote_id);
CREATE TABLE IF NOT EXISTS ani_rss_release_state(
  anime_id INTEGER PRIMARY KEY,current_episode INTEGER NOT NULL,last_episode_update_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_ani_rss_release_update ON ani_rss_release_state(last_episode_update_at);
CREATE TABLE IF NOT EXISTS ani_rss_movie_release_state(
  anime_id INTEGER PRIMARY KEY,first_release_at TEXT NOT NULL,last_release_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ani_rss_media(
  remote_id TEXT NOT NULL,anime_id INTEGER NOT NULL,filename TEXT NOT NULL,episode REAL,title TEXT NOT NULL,
  name TEXT NOT NULL,size INTEGER NOT NULL,extension TEXT NOT NULL,last_seen_at TEXT NOT NULL,
  PRIMARY KEY(remote_id,filename)
);
CREATE INDEX IF NOT EXISTS ix_ani_rss_media_anime ON ani_rss_media(anime_id,remote_id,episode);
CREATE TABLE IF NOT EXISTS ani_rss_resource(
  resource_id TEXT PRIMARY KEY,anime_id INTEGER NOT NULL,provider TEXT NOT NULL,resource_kind TEXT NOT NULL,
  title TEXT NOT NULL,resource_group TEXT,source_class TEXT,resolution INTEGER,subtitle TEXT,
  sequence_first INTEGER,sequence_last INTEGER,item_count INTEGER NOT NULL,total_bytes INTEGER,
  eligible INTEGER NOT NULL,rank_key TEXT NOT NULL,payload_json TEXT NOT NULL,
  discovered_at TEXT NOT NULL,expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_ani_rss_resource_anime ON ani_rss_resource(anime_id,eligible,rank_key);
CREATE TABLE IF NOT EXISTS ani_rss_search_state(
  anime_id INTEGER PRIMARY KEY,last_attempt_at TEXT NOT NULL,last_success_at TEXT,result_count INTEGER NOT NULL DEFAULT 0,error_text TEXT
);
CREATE TABLE IF NOT EXISTS ani_rss_action(
  action_id TEXT PRIMARY KEY,idempotency_key TEXT NOT NULL UNIQUE,anime_id INTEGER NOT NULL,
  resource_id TEXT NOT NULL,remote_id TEXT,action_kind TEXT NOT NULL,state TEXT NOT NULL,
  requested_at TEXT NOT NULL,updated_at TEXT NOT NULL,error_text TEXT,evidence_json TEXT NOT NULL
);
"""


def utcnow() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def migrate(db: sqlite3.Connection) -> None:
    db.executescript(SCHEMA)
    db.execute('CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL)')
    columns = {str(row[1]) for row in db.execute("PRAGMA table_info(ani_rss_state)")}
    if "credential_fingerprint" not in columns:
        db.execute("ALTER TABLE ani_rss_state ADD COLUMN credential_fingerprint TEXT")
    if "consecutive_failures" not in columns:
        db.execute("ALTER TABLE ani_rss_state ADD COLUMN consecutive_failures INTEGER NOT NULL DEFAULT 0")


def _remote_timestamp(value: Any) -> str | None:
    """Normalize Ani-RSS millisecond timestamps without trusting wall-clock outliers."""
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if numeric <= 0:
        return None
    seconds = numeric / 1000.0 if numeric >= 100_000_000_000 else numeric
    try:
        moment = dt.datetime.fromtimestamp(seconds, dt.timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    now = dt.datetime.now(dt.timezone.utc)
    if moment > now + dt.timedelta(days=1):
        return None
    return moment.replace(microsecond=0).isoformat()



def _credential_fingerprint(key: str, endpoint: str) -> str:
    """Return a non-secret generation marker for the active Ani-RSS credential."""
    return hashlib.sha256(f"{endpoint}\0{key}".encode("utf-8")).hexdigest()


def state_available(value: dict[str, Any]) -> bool:
    """Use one health gate for every user-visible Ani-RSS overlay."""
    return value.get("connection_state") == "ready" and bool(value.get("credentialConfigured"))


def _settings(config: dict[str, Any]) -> dict[str, Any]:
    raw = dict(config.get("components", {}).get("aniRss", {}) or {})
    mode = str(raw.get("mode") or "prefer").casefold()
    raw["mode"] = mode if mode in MODES else "prefer"
    raw["endpoint"] = str(raw.get("endpoint") or "http://127.0.0.1:7789").rstrip("/")
    raw["mediaPath"] = str(raw.get("mediaPath") or "").strip()
    raw["syncMinutes"] = max(5, int(raw.get("syncMinutes", 30)))
    raw["deleteGraceSyncs"] = max(1, int(raw.get("deleteGraceSyncs", 2)))
    return raw


def _route_revision(settings: dict[str, Any]) -> int | None:
    """Return the live proxy-route revision when it can affect this Ani-RSS endpoint."""
    try:
        route = network_transport.proxy_route(str(settings.get("endpoint") or ""))
        if str(route.get("reason") or "") == "local":
            return None
        return int(route.get("revision") or 0)
    except (OSError, ValueError, TypeError):
        return None


def _record_route_revision(db: sqlite3.Connection, revision: int | None) -> None:
    """Persist the route generation that was actually used for the sync attempt."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='metadata'").fetchone():
        return
    if revision is None:
        db.execute("DELETE FROM metadata WHERE key='ani_rss_route_revision'")
    else:
        db.execute(
            "INSERT OR REPLACE INTO metadata(key,value) VALUES('ani_rss_route_revision',?)",
            (str(revision),),
        )


def _month_index(value: str) -> int | None:
    match = re.fullmatch(r"(\d{4})-(\d{2})", str(value or ""))
    if not match:
        return None
    year, month = int(match.group(1)), int(match.group(2))
    return year * 12 + month - 1 if 1 <= month <= 12 else None


def automatic_search_eligible(start_month: str, *, today: dt.date | None = None,
                              media_code: str = 'tv', active: bool = False) -> bool:
    """Age bounds discovery candidates, never excludes an active older work."""
    if active:
        return True
    index = _month_index(start_month)
    current = today or dt.date.today()
    current_index = current.year * 12 + current.month - 1
    months = 36 if media_code == 'movie' else 23
    return index is not None and current_index - months <= index <= current_index


def _work_region_enabled(db: sqlite3.Connection, anime_id: int, config: dict[str, Any]) -> bool:
    table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='anime_country'").fetchone()
    codes = [row[0] for row in db.execute("SELECT country_code FROM anime_country WHERE anime_id=?", (anime_id,))] if table else []
    return region_policy_enabled(config.get("torrentPolicy", {}), codes)


def background_search_due(db_path: Path, anime_id: int, config: dict[str, Any], *, now: dt.datetime | None = None) -> bool:
    """Use the shared persistent policy for every automatic discovery entry."""
    current = now or dt.datetime.now(dt.timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=dt.timezone.utc)
    with contextlib.closing(sqlite3.connect(db_path.absolute().as_uri() + '?mode=ro', uri=True, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        if not _work_region_enabled(db, anime_id, config):
            return False
        table = db.execute("SELECT 1 FROM sqlite_master WHERE name='ani_rss_search_state'").fetchone()
        row = db.execute("SELECT last_attempt_at,error_text FROM ani_rss_search_state WHERE anime_id=?", (anime_id,)).fetchone() if table else None
    work = background.catalog_work(db_path, anime_id)
    if work.excluded:
        return False
    with contextlib.closing(sqlite3.connect(db_path.absolute().as_uri() + '?mode=ro', uri=True)) as db:
        month = db.execute('SELECT start_month FROM anime_work WHERE id=?',(anime_id,)).fetchone()
    known_release_pending = work.release_at is not None and current.timestamp() < work.release_at + 7 * background.DAY
    if not automatic_search_eligible(str(month[0] or ''),today=current.date(),media_code=work.media,
                                    active=work.subscribed or work.interested or work.pending_extras or known_release_pending):
        return False
    scheduler = background.for_catalog(db_path)
    key = f'ani-rss:{work.bgm_id}'
    if row:
        prior = background.instant(row[0])
        if prior and prior <= current.timestamp() + 60:
            scheduler.seed_attempt(key, work, prior)
    else:
        return True  # One baseline for a new/reconfigured provider; no cycle reset.
    return scheduler.decision(key, work, now=current.timestamp()).due(current.timestamp())


def automatic_search_ids(db_path: Path, *, today: dt.date | None = None) -> list[int]:
    """Current/recent titles, followed works, three-year films and known releases."""
    from ..torrents.content_policy import excluded_ids
    current = today or dt.date.today()
    current_index = current.year * 12 + current.month - 1
    cutoff_index = current_index - 23
    current_month = f"{current_index // 12:04d}-{current_index % 12 + 1:02d}"
    recent_start_index = current_index - 5
    recent_start = f"{recent_start_index // 12:04d}-{recent_start_index % 12 + 1:02d}"
    season_start = f"{current.year:04d}-{((current.month - 1) // 3) * 3 + 1:02d}"
    cutoff = f"{cutoff_index // 12:04d}-{cutoff_index % 12 + 1:02d}"
    with contextlib.closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(anime_work)")}
        tv = "media_code='tv'" if "media_code" in columns else "1"
        recent = [int(row[0]) for row in db.execute(
            "SELECT id FROM anime_work WHERE start_month>=? AND start_month<=? "
            f"ORDER BY CASE WHEN start_month>=? AND {tv} THEN 0 WHEN start_month>=? THEN 1 ELSE 2 END,"
            "start_month DESC,id",
            (recent_start, current_month, season_start, season_start),
        )]
        older = [int(row[0]) for row in db.execute(
            "SELECT id FROM anime_work WHERE start_month>=? AND start_month<? ORDER BY start_month DESC,id",
            (cutoff, recent_start),
        )]
        additional: list[int] = []
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'media_code' in columns:
            movie_start = background.add_months(current.replace(day=1),-36).strftime('%Y-%m')
            additional.extend(int(row[0]) for row in db.execute(
                "SELECT id FROM anime_work WHERE media_code='movie' AND start_month>=? AND start_month<=? ORDER BY start_month DESC,id",
                (movie_start,current_month)))
            if 'anime_release_event' in tables:
                additional.extend(int(row[0]) for row in db.execute('''SELECT DISTINCT w.id
                    FROM anime_work w JOIN anime_release_event e ON e.anime_id=w.id
                    WHERE w.media_code='movie' AND w.start_month<=? AND e.event_type='bd' AND e.release_date>=?''',
                    (current_month, (current - dt.timedelta(days=7)).isoformat())))
        if 'ani_rss_subscription' in tables:
            additional.extend(int(row[0]) for row in db.execute(
                'SELECT anime_id FROM ani_rss_subscription WHERE anime_id IS NOT NULL AND enabled=1 AND deleted_at IS NULL'))
        if 'runtime_watch' in tables:
            additional.extend(int(row[0]) for row in db.execute("SELECT anime_id FROM runtime_watch WHERE state='active'"))
        excluded = excluded_ids(db)
    return [identity for identity in dict.fromkeys([*recent,*additional,*older]) if identity not in excluded]


def refresh_background_resources(db_path: Path, config: dict[str, Any], *,
                                 stop_event: threading.Event | None = None,
                                 abort_event: threading.Event | None = None,
                                 before_work: Callable[[], Any] | None = None) -> dict[str, Any]:
    """Refresh due rolling Ani-RSS resources once, without overlapping another pass.

    This pass is intentionally independent from image warm-up so a first-run
    connection that becomes ready a few seconds after startup is not missed.
    Per-work due timestamps remain authoritative; an overlapping pass is skipped.
    """
    current_state = state(db_path, config)
    if (not state_available(current_state)
            or str(current_state.get("effective_mode") or "manual") not in {"prefer", "fallback"}):
        return {"started": False, "reason": "unavailable", "checked": 0, "refreshed": 0, "failed": 0}
    with background_resource_scan_lease() as acquired:
        if not acquired:
            return {"started": False, "reason": "busy", "checked": 0, "refreshed": 0, "failed": 0}
        checked = refreshed = failed = 0
        last_error = None
        for anime_id in automatic_search_ids(db_path):
            if ((stop_event is not None and stop_event.is_set())
                    or (abort_event is not None and abort_event.is_set())):
                break
            if before_work is not None:
                before_work()
            checked += 1
            # Re-check health between works. A dead optional endpoint stops this
            # pass immediately instead of cascading one timeout across the queue.
            live_state = state(db_path, config)
            if (not state_available(live_state)
                    or str(live_state.get("effective_mode") or "manual") not in {"prefer", "fallback"}):
                break
            if not background_search_due(db_path, anime_id, config):
                continue
            try:
                search_result = search(db_path, anime_id, config, manual=False, abort_event=abort_event)
                if search_result.get("stale"):
                    break
                refreshed += not search_result.get("cached")
            except background.SearchDeferred:
                break
            except (OSError, RuntimeError, urllib.error.URLError, httpx.RequestError) as exc:
                failed += 1
                last_error = type(exc).__name__
                break
            except sqlite3.Error as exc:
                if background.database_busy(exc):
                    break
                failed += 1
                last_error = type(exc).__name__
            except ValueError as exc:
                if str(exc) == 'content_excluded':
                    continue
                failed += 1
                last_error = type(exc).__name__
        return {"started": True, "reason": "complete", "checked": checked,
                "refreshed": refreshed, "failed": failed, **({"errorType": last_error} if last_error else {})}


def _secret() -> str:
    value = os.getenv("ANM_ANI_RSS_API_KEY", "").strip()
    secret_file = os.getenv("ANM_ANI_RSS_API_KEY_FILE", "").strip()
    if not value and secret_file and Path(secret_file).is_file():
        value = Path(secret_file).read_text(encoding="utf-8").strip()
    return value


def _strict_mapping_list(value: Any, label: str) -> list[dict[str, Any]]:
    """Accept an optional JSON array of objects, but never coerce malformed data to empty."""
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise RuntimeError(f"Ani-RSS {label} returned an unsupported payload")
    return value


class Client:
    """Small compatibility adapter for the authenticated Ani-RSS HTTP API."""

    def __init__(self, endpoint: str, key: str, timeout: int = 30) -> None:
        self.endpoint = network_validators.service_endpoint(endpoint)
        self.key = key
        self.timeout = timeout

    def call(self, path: str, *, params: dict[str, Any] | None = None,
             body: Any | None = None, timeout: int | None = None) -> Any:
        query = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None})
        url = f"{self.endpoint}/api/{path.lstrip('/')}" + (f"?{query}" if query else "")
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(url, data=data or b"", method="POST", headers={
            "User-Agent": f"AnimeMachine/{__version__} (Ani-RSS adapter)",
            "api-key": self.key,
            "Accept": "application/json",
            **({"Content-Type": "application/json; charset=utf-8"} if body is not None else {}),
        })
        try:
            with tls_support.urlopen(request, timeout=timeout or self.timeout, max_bytes=4 * 1024 * 1024,
                                     follow_redirects=False) as response:
                if 300 <= int(response.status) < 400:
                    raise RuntimeError("service_redirect")
                payload = json.loads(response.read().decode("utf-8"))
        except httpx.HTTPStatusError as exc:
            if 300 <= exc.response.status_code < 400:
                raise RuntimeError("service_redirect") from None
            raise RuntimeError(f"Ani-RSS request failed with HTTP {exc.response.status_code}") from None
        except httpx.RequestError:
            raise RuntimeError("Ani-RSS request failed") from None
        if not isinstance(payload, dict):
            return payload
        if "code" in payload and int(payload.get("code", 500)) != 200:
            message = str(payload.get('message') or '')
            if path.lstrip('/') in {'mikan', 'mikanGroup'} and re.search(
                    r'timeout|timed out|connectexception|unknownhost|handshake|connection reset', message, re.I):
                from . import managed_network
                try:
                    managed_network.request_failed(self.endpoint, self.key)
                except (OSError, ValueError, sqlite3.Error):
                    pass  # Health feedback must preserve the original provider error.
            raise RuntimeError(str(payload.get("message") or "Ani-RSS request failed"))
        return payload.get("data") if "data" in payload else payload

    def probe(self) -> dict[str, Any]:
        about = self.call("about")
        about = {} if about is None else about
        if not isinstance(about, dict):
            raise RuntimeError("Ani-RSS probe returned an unsupported payload")
        subscriptions, advertised_total = self.subscription_snapshot()
        return {"version": str(about.get("version") or ""),
                "subscriptions": advertised_total if advertised_total is not None else len(subscriptions),
                "capabilities": {"list": True, "search": True, "subscribe": True,
                                 "collection": True, "delete": True}}

    def subscription_snapshot(self) -> tuple[list[dict[str, Any]], int | None]:
        """Return the de-duplicated listAni rows and its advertised total, when present."""
        data = self.call("listAni")
        if not isinstance(data, dict):
            raise RuntimeError("Ani-RSS listAni returned an unsupported payload")
        if "weekList" not in data or data.get("weekList") is None:
            raise RuntimeError("Ani-RSS listAni.weekList returned an unsupported payload")
        result: list[dict[str, Any]] = []
        for week in _strict_mapping_list(data.get("weekList"), "listAni.weekList"):
            if "items" not in week or week.get("items") is None:
                raise RuntimeError("Ani-RSS listAni.weekList[].items returned an unsupported payload")
            result.extend(_strict_mapping_list(week.get("items"), "listAni.weekList[].items"))
        unique: dict[str, dict[str, Any]] = {}
        for item in result:
            remote_id = str(item.get("id") or "").strip()
            if remote_id:
                previous = unique.get(remote_id)
                if previous:
                    previous_bgm = _bgm_id(previous.get("bgmUrl"))
                    current_bgm = _bgm_id(item.get("bgmUrl"))
                    if previous_bgm and current_bgm and previous_bgm != current_bgm:
                        raise RuntimeError("Ani-RSS listAni contains conflicting subscription identities")
                unique[remote_id] = item
        advertised_total: int | None = None
        if data.get("total") is not None:
            raw_total = data.get("total")
            try:
                if isinstance(raw_total, bool) or (isinstance(raw_total, float) and not raw_total.is_integer()):
                    raise ValueError
                advertised_total = int(raw_total)
                if advertised_total < 0:
                    raise ValueError
            except (TypeError, ValueError) as exc:
                raise RuntimeError("Ani-RSS listAni.total returned an unsupported payload") from exc
        return list(unique.values()), advertised_total

    def subscriptions(self) -> list[dict[str, Any]]:
        return self.subscription_snapshot()[0]


    def play_list(self, subscription_url: str, *, timeout: int = 20) -> list[dict[str, Any]]:
        value = str(subscription_url or "").strip()
        if not value:
            raise ValueError("Ani-RSS subscription URL is unavailable")
        data = self.call("playList", body={"url": value}, timeout=max(2, int(timeout)))
        if isinstance(data, list):
            return _strict_mapping_list(data, "playList")
        if isinstance(data, dict):
            for key in ("items", "list", "files", "data"):
                items = data.get(key)
                if items is not None:
                    return _strict_mapping_list(items, f"playList.{key}")
        raise RuntimeError("Ani-RSS playList returned an unsupported payload")

    def file_bytes(self, filename: str, *, limit: int = 12 * 1024 * 1024,
                   retries: int = 3) -> tuple[bytes, str]:
        """Read one Ani-RSS local file through its authenticated file API."""
        with self.stream_file(filename, retries=retries) as response:
            content_type = str(response.headers.get("Content-Type") or "application/octet-stream").split(";", 1)[0]
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_bytes():
                total += len(chunk)
                if total > limit:
                    raise ValueError("Ani-RSS file exceeds configured limit")
                chunks.append(chunk)
            return b"".join(chunks), content_type

    @contextlib.contextmanager
    def stream_file(self, filename: str, range_header: str = "", *, retries: int = 3):
        candidates = _file_parameter_candidates(filename)
        retries = max(1, min(3, int(retries)))
        last_status = 502
        failed_statuses: list[int] = []
        retryable_statuses = {408, 425, 429, 500, 502, 503, 504}
        for index, candidate in enumerate(candidates):
            query = urllib.parse.urlencode({"filename": candidate})
            url = f"{self.endpoint}/api/file?{query}"
            headers = {
                "User-Agent": f"AnimeMachine/{__version__} (Ani-RSS adapter)",
                "api-key": self.key,
                "Accept": "*/*",
                "Accept-Encoding": "identity",
            }
            if range_header:
                headers["Range"] = range_header
            for attempt in range(retries):
                manager = network_transport.stream(
                    "GET", url, headers=headers, timeout=self.timeout, allow_credentials=True, follow_redirects=False)
                try:
                    response = manager.__enter__()
                except (httpx.RequestError, OSError, TimeoutError) as exc:
                    if attempt + 1 < retries:
                        time.sleep((0.08, 0.2)[min(attempt, 1)])
                        continue
                    raise RemoteFileError(502) from exc
                last_status = int(response.status_code)
                if last_status in {200, 206}:
                    try:
                        yield response
                    except BaseException as exc:
                        manager.__exit__(type(exc), exc, exc.__traceback__)
                        raise
                    else:
                        manager.__exit__(None, None, None)
                    return
                failed_statuses.append(last_status)
                manager.__exit__(None, None, None)
                if last_status in retryable_statuses and attempt + 1 < retries:
                    time.sleep((0.08, 0.2)[min(attempt, 1)])
                    continue
                break
            if last_status in {400, 404, 422} and index + 1 < len(candidates):
                continue
            raise RemoteFileError(404 if 404 in failed_statuses else last_status)
        raise RemoteFileError(404 if 404 in failed_statuses else last_status)


@dataclass(frozen=True)
class RemotePlaybackItem:
    episode: float | None
    title: str
    name: str
    size: int
    filename: str
    extension: str


class RemoteFileError(RuntimeError):
    def __init__(self, status: int) -> None:
        super().__init__(f"Ani-RSS media request failed with HTTP {int(status)}")
        self.status = int(status)


def _path_name(value: str) -> str:
    return str(value or "").replace("\\", "/").rsplit("/", 1)[-1]


def _extension(value: str) -> str:
    name = _path_name(value)
    return name.rsplit(".", 1)[-1].casefold() if "." in name else ""


def _parse_remote_size(value: Any) -> int:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return max(0, int(value))
    text = str(value or "").strip().replace(",", "")
    match = re.fullmatch(r"(?i)(\d+(?:\.\d+)?)\s*(B|KB|KIB|MB|MIB|GB|GIB|TB|TIB)?", text)
    if not match:
        return 0
    unit = (match.group(2) or "B").upper()
    scale = {"B": 1, "KB": 1000, "KIB": 1024, "MB": 1000**2, "MIB": 1024**2,
             "GB": 1000**3, "GIB": 1024**3, "TB": 1000**4, "TIB": 1024**4}[unit]
    return max(0, int(float(match.group(1)) * scale))


def _remote_episode(item: dict[str, Any], name: str) -> float | None:
    value = item.get("episode")
    reported: float | None = None
    if value is not None:
        try:
            reported = float(value)
        except (TypeError, ValueError):
            pass
    match = re.search(
        r"(?i)(?:\bS\d{1,2}[ ._-]*E(\d{1,4}(?:\.5)?)\b|"
        r"\b(?:ep(?:isode)?|e)[ ._-]*(\d{1,4}(?:\.5)?)\b|"
        r"第\s*(\d{1,4}(?:\.5)?)\s*[话話集])",
        name,
    )
    if match:
        return float(next(group for group in match.groups() if group))
    return reported


def _normalize_play_list(items: list[dict[str, Any]]) -> list[RemotePlaybackItem]:
    result: list[RemotePlaybackItem] = []
    seen: set[str] = set()
    for item in items:
        filename = str(item.get("filename") or item.get("file") or item.get("path") or "").strip()
        if not filename or filename in seen:
            continue
        name = _path_name(str(item.get("name") or _path_name(filename)).strip()) or _path_name(filename)
        extension = str(item.get("extension") or item.get("extName") or item.get("ext") or _extension(name)).strip().lstrip(".").casefold()
        if f".{extension}" not in {".mkv", ".mp4", ".m2ts", ".ts", ".avi", ".mov", ".webm", ".flv", ".wmv", ".ogm"}:
            continue
        size = 0
        for key in ("size", "bytes", "fileSize", "length", "formatSize"):
            size = _parse_remote_size(item.get(key))
            if size:
                break
        episode = _remote_episode(item, name)
        title = str(item.get("title") or name).strip() or name
        if "/" in title or "\\" in title:
            title = _path_name(title) or name
        result.append(RemotePlaybackItem(episode, title, name, size, filename, extension))
        seen.add(filename)
    result.sort(key=lambda entry: (entry.episode is None, entry.episode or 0, _normalize(entry.name)))
    return result


def _looks_base64_path(value: str) -> bool:
    compact = value.strip().replace(" ", "+")
    try:
        decoded = base64.b64decode(compact, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return False
    return bool(_extension(decoded)) and ("/" in decoded or "\\" in decoded)


def _file_parameter_candidates(filename: str) -> list[str]:
    value = str(filename or "").strip()
    if not value:
        raise ValueError("Ani-RSS media filename is unavailable")
    encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
    candidates = [value, encoded] if _looks_base64_path(value) else [encoded, value]
    return list(dict.fromkeys(candidates))


def playback_items(db_path: Path, anime_id: int, config: dict[str, Any], remote_id: str) -> list[RemotePlaybackItem]:
    current_state = state(db_path, config)
    if not state_available(current_state):
        raise ValueError("Ani-RSS playback source is unavailable")
    with contextlib.closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ani_rss_subscription'").fetchone():
            raise ValueError("Ani-RSS playback source is unavailable")
        row = db.execute("""SELECT remote_id,title,evidence_json FROM ani_rss_subscription
            WHERE remote_id=? AND anime_id=? AND deleted_at IS NULL""", (remote_id, anime_id)).fetchone()
        has_media = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ani_rss_media'").fetchone()
        cached = db.execute("""SELECT episode,title,name,size,filename,extension FROM ani_rss_media
            WHERE remote_id=? AND anime_id=? ORDER BY episode IS NULL,episode,name""", (remote_id, anime_id)).fetchall() if has_media else []
    if not row:
        raise ValueError("Ani-RSS playback source is unavailable")
    if cached:
        return [RemotePlaybackItem(item["episode"], item["title"], item["name"], int(item["size"] or 0),
                                   item["filename"], item["extension"]) for item in cached]
    evidence = json.loads(str(row["evidence_json"] or "{}"))
    subscription_url = str(evidence.get("url") or "").strip()
    client = _client(config)
    if not subscription_url:
        remote = next((item for item in client.subscriptions() if str(item.get("id") or "") == remote_id), None)
        subscription_url = str((remote or {}).get("url") or "").strip()
    try:
        return _normalize_play_list(client.play_list(subscription_url))
    except RuntimeError:
        raise RuntimeError("Ani-RSS playList request failed") from None


def stream_media(config: dict[str, Any], filename: str, range_header: str = ""):
    return _client(config).stream_file(filename, range_header)


def _client(config: dict[str, Any], api_key: str | None = None) -> Client:
    key = str(api_key or "").strip() or _secret()
    if not key:
        raise ValueError("Ani-RSS API key is not configured")
    return Client(_settings(config)["endpoint"], key)


def sync_due(db_path: Path, config: dict[str, Any], *, now: dt.datetime | None = None) -> bool:
    """Return whether the unified Ani-RSS snapshot is due for refresh.

    A complete snapshot follows ``syncMinutes``. Connection failures and partial
    media refreshes retry on a short bounded cadence so one transient failure
    cannot leave playable episodes stale for another full interval.
    """
    key = _secret()
    if not key:
        return False
    current = now or dt.datetime.now(dt.timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=dt.timezone.utc)
    settings = _settings(config)
    current_route_revision = _route_revision(settings)
    try:
        with contextlib.closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ani_rss_state'").fetchone()
            row = db.execute("SELECT * FROM ani_rss_state WHERE singleton=1").fetchone() if table else None
            columns = [str(item[1]) for item in db.execute("PRAGMA table_info(ani_rss_state)")] if table else []
            metadata_table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='metadata'").fetchone()
            route_row = db.execute(
                "SELECT value FROM metadata WHERE key='ani_rss_route_revision'"
            ).fetchone() if metadata_table else None
            active = bool(db.execute('SELECT 1 FROM ani_rss_subscription WHERE enabled=1 AND deleted_at IS NULL LIMIT 1').fetchone()) if db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='ani_rss_subscription'").fetchone() else False
    except sqlite3.Error:
        return True
    if not row:
        return True
    if current_route_revision is not None:
        try:
            recorded_route_revision = int(route_row[0]) if route_row else None
        except (TypeError, ValueError):
            recorded_route_revision = None
        if recorded_route_revision != current_route_revision:
            return True
    values = dict(zip(columns, row))
    expected_fingerprint = _credential_fingerprint(key, settings["endpoint"])
    if (str(values.get("endpoint")) != settings["endpoint"]
            or str(values.get("configured_mode")) != settings["mode"]
            or str(values.get("credential_fingerprint") or "") != expected_fingerprint
            or not values.get("last_attempt_at")):
        return True

    def parsed(value: Any) -> dt.datetime | None:
        try:
            result = dt.datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
            if result.tzinfo is None:
                result = result.replace(tzinfo=dt.timezone.utc)
            return result
        except ValueError:
            return None

    last_attempt = parsed(values.get("last_attempt_at"))
    last_success = parsed(values.get("last_success_at"))
    if last_attempt is None:
        return True
    # Wall-clock corrections must not suppress Ani-RSS indefinitely. A stored
    # timestamp materially in the future is treated as stale and refreshed now.
    future_tolerance = dt.timedelta(minutes=1)
    if last_attempt > current + future_tolerance or (last_success and last_success > current + future_tolerance):
        return True
    if str(values.get("connection_state")) != "ready" or values.get("last_error") or last_success is None:
        return current - last_attempt >= dt.timedelta(seconds=background.retry_delay(int(values.get('consecutive_failures') or 1)))
    return current - last_success >= dt.timedelta(minutes=5 if active else settings["syncMinutes"])


def _cover_endpoint_available(endpoint: str, credential_fingerprint: str) -> bool:
    # Only route changes that can actually affect this Ani-RSS endpoint may
    # invalidate its cooldown. Local/LAN endpoints stay direct, so unrelated
    # environment-proxy toggles must not make every queued image retry them.
    revision = _route_revision({"endpoint": endpoint})
    now = time.monotonic()
    key = (endpoint, credential_fingerprint)
    with _COVER_FAILURE_LOCK:
        failure = _COVER_FAILURES.get(key)
        if failure is None:
            return True
        failed_revision, retry_at = failure
        if failed_revision != revision or retry_at <= now:
            _COVER_FAILURES.pop(key, None)
            return True
        return False


def _cover_endpoint_result(endpoint: str, credential_fingerprint: str, *, healthy: bool) -> None:
    revision = _route_revision({"endpoint": endpoint})
    key = (endpoint, credential_fingerprint)
    with _COVER_FAILURE_LOCK:
        if healthy:
            # A successful authenticated read proves the endpoint healthy. Clear
            # stale failures from older credentials for the same endpoint too.
            for cached_key in [value for value in _COVER_FAILURES if value[0] == endpoint]:
                _COVER_FAILURES.pop(cached_key, None)
        else:
            _COVER_FAILURES[key] = (revision, time.monotonic() + _COVER_FAILURE_COOLDOWN_SECONDS)


def _cover_connection(db_path: Path, config: dict[str, Any] | None,
                      api_key: str | None) -> tuple[str, str, str] | None:
    key = str(api_key or "").strip() or _secret()
    if not key:
        return None
    # Validate the captured worker credential directly below. Reading the full
    # status uses the process environment's credential and release aggregates,
    # which can be stale after a Web-side credential change.
    try:
        with contextlib.closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ani_rss_state'").fetchone():
                return None
            state_row = db.execute("SELECT * FROM ani_rss_state WHERE singleton=1").fetchone()
            if not state_row or state_row["connection_state"] != "ready":
                return None
            if ("credential_fingerprint" not in state_row.keys()
                    or str(state_row["credential_fingerprint"] or "")
                    != _credential_fingerprint(key, str(state_row["endpoint"]))):
                return None
            if config is not None:
                current_settings = _settings(config)
                if (str(state_row["endpoint"]) != current_settings["endpoint"]
                        or str(state_row["configured_mode"]) != current_settings["mode"]):
                    return None
                revision = _route_revision(current_settings)
                if revision is not None:
                    table = db.execute("SELECT 1 FROM sqlite_master WHERE name='metadata'").fetchone()
                    stored = db.execute("SELECT value FROM metadata WHERE key='ani_rss_route_revision'").fetchone() if table else None
                    if stored is None or int(stored[0]) != revision:
                        return None
        endpoint = _settings(config or {})["endpoint"] if config is not None else str(state_row["endpoint"])
        return endpoint, key, _credential_fingerprint(key, endpoint)
    except (sqlite3.Error, OSError, ValueError):
        return None


def cached_cover(db_path: Path, anime_id: int, config: dict[str, Any] | None = None, *,
                 api_key: str | None = None) -> tuple[bytes, str, str] | None:
    """Reuse a mapped cover while keeping credentials confined to its configured service."""
    connection = _cover_connection(db_path, config, api_key)
    if connection is None:
        return None
    endpoint, key, credential_fingerprint = connection
    try:
        with contextlib.closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("""SELECT remote_id,evidence_json FROM ani_rss_subscription
                WHERE anime_id=? AND deleted_at IS NULL ORDER BY enabled DESC,last_seen_at DESC""", (anime_id,)).fetchall()
        # The file endpoint is an optional fast path. After a transport/server
        # failure, briefly bypass it for the remaining image queue. A route
        # change that can actually affect this endpoint invalidates the cooldown.
        if not _cover_endpoint_available(endpoint, credential_fingerprint):
            return None
        client = Client(endpoint, key, timeout=4)
        for row in rows:
            evidence = json.loads(str(row["evidence_json"] or "{}"))
            cover = str(evidence.get("cover") or "").strip()
            if not cover:
                continue
            try:
                # Cover reuse is only an optimization. One failed attempt is
                # enough to fall back immediately to AnimeMachine image sources.
                data, mime = client.file_bytes(cover, retries=1)
                data, mime = network_validators.cached_image_bytes(data, mime)
                _cover_endpoint_result(endpoint, credential_fingerprint, healthy=True)
                return data, mime, f"ani-rss://{row['remote_id']}/cover"
            except RemoteFileError as exc:
                # 404/400/422 are file-specific evidence and must not disable
                # other covers. Transport/retryable/server failures are endpoint
                # evidence and should make subsequent images fall back at once.
                if exc.status not in {400, 404, 422}:
                    _cover_endpoint_result(endpoint, credential_fingerprint, healthy=False)
                    return None
                continue
            except (OSError, RuntimeError, httpx.RequestError):
                _cover_endpoint_result(endpoint, credential_fingerprint, healthy=False)
                return None
            except ValueError:
                continue
    except (sqlite3.Error, OSError, ValueError, json.JSONDecodeError):
        return None
    return None


def proxy_cover(db_path: Path, image_url: str, config: dict[str, Any] | None = None, *,
                api_key: str | None = None) -> tuple[bytes, str, str] | None:
    """Use Ani-RSS's supported image cache for unsubscribed covers as well."""
    image = urllib.parse.urlsplit(image_url)
    allowed = {urllib.parse.urlsplit(item.base_url).hostname for item in network_registry.for_service("bangumi_image")}
    if (image.scheme != "https" or image.hostname not in allowed or image.username or image.password
            or image.port not in {None, 443}):
        return None
    connection = _cover_connection(db_path, config, api_key)
    if connection is None:
        return None
    endpoint, key, fingerprint = connection
    capability = endpoint + "/api/proxyImage"
    if not _cover_endpoint_available(capability, fingerprint):
        return None
    encoded = base64.b64encode(image_url.encode()).decode("ascii")
    url = capability + "?" + urllib.parse.urlencode({"imgUrl": encoded})
    try:
        response = network_transport.request("GET", url, headers={"api-key": key}, timeout=4,
                                             max_bytes=12 * 1024 * 1024, allow_credentials=True,
                                             follow_redirects=False)
        response.raise_for_status()
        data, mime = network_validators.image_bytes(response.content, response.headers.get("content-type", ""))
        _cover_endpoint_result(capability, fingerprint, healthy=True)
        return data, mime, "ani-rss://proxy-image/" + hashlib.sha256(image_url.encode()).hexdigest()[:24]
    except (OSError, ValueError, RuntimeError, httpx.HTTPError):
        _cover_endpoint_result(capability, fingerprint, healthy=False)
        return None


def _bgm_id(value: Any) -> int | None:
    match = re.search(r"(?:subject/|bgmId=)(\d+)", str(value or ""))
    return int(match.group(1)) if match else None


def _normalize(value: str | None) -> str:
    import unicodedata
    return "".join(ch for ch in unicodedata.normalize("NFKC", value or "").casefold() if ch.isalnum())


def _resolve_anime(db: sqlite3.Connection, item: dict[str, Any]) -> tuple[int | None, dict[str, Any]]:
    bgm_id = _bgm_id(item.get("bgmUrl") or item.get("url"))
    if bgm_id:
        row = db.execute("SELECT id FROM anime_work WHERE bgm_id=?", (bgm_id,)).fetchone()
        if row:
            return int(row[0]), {"mode": "bgm_id", "bgmId": bgm_id}
    candidates: set[int] = set()
    title_columns = {str(row[1]) for row in db.execute("PRAGMA table_info(anime_title)")}
    for title in (item.get("jpTitle"), item.get("title"), item.get("mikanTitle")):
        key = _normalize(str(title or ""))
        if not key:
            continue
        if "normalized_title" in title_columns:
            rows = db.execute("SELECT anime_id FROM anime_title WHERE normalized_title=?", (key,))
        else:
            # The tiny first-paint catalog intentionally predates feature
            # migrations. Keep Ani-RSS sync operational while the full Archive
            # database is being built in the background.
            rows = ((anime_id,) for anime_id, stored in db.execute("SELECT anime_id,title FROM anime_title")
                    if _normalize(str(stored)) == key)
        candidates.update(int(row[0]) for row in rows)
    if len(candidates) == 1:
        return next(iter(candidates)), {"mode": "unique_title"}
    return None, {"mode": "unmatched" if not candidates else "ambiguous", "candidateIds": sorted(candidates)}


def probe(config: dict[str, Any], api_key: str | None = None, *, use_saved_key: bool = True) -> dict[str, Any]:
    settings = _settings(config)
    key = str(api_key or "").strip() or (_secret() if use_saved_key else "")
    if not key:
        return {"kind": "ani-rss", "reachable": False, "authenticated": False,
                "configuredMode": settings["mode"], "effectiveMode": "manual",
                "message": "credentials_required"}
    try:
        result = Client(settings["endpoint"], key).probe()
        return {"kind": "ani-rss", "reachable": True, "authenticated": True,
                "configuredMode": settings["mode"], "effectiveMode": settings["mode"],
                "message": "ok", **result}
    except (OSError, ValueError, RuntimeError, urllib.error.URLError) as exc:
        return {"kind": "ani-rss", "reachable": False, "authenticated": False,
                "configuredMode": settings["mode"], "effectiveMode": "manual",
                "message": "service_redirect" if str(exc) == "service_redirect" else "connection_failed",
                "errorType": type(exc).__name__}


def sync(db_path: Path, config: dict[str, Any], *, abort_event: threading.Event | None = None,
         media_remote_ids: set[str] | None = None, targeted_media: bool = False) -> dict[str, Any]:
    settings = _settings(config); stamp = utcnow()
    key = _secret()
    fingerprint = _credential_fingerprint(key, settings["endpoint"]) if key else None
    route_revision = _route_revision(settings)
    resource_refresh_required = False
    try:
        if not key:
            raise ValueError("Ani-RSS API key is not configured")
        client = Client(settings["endpoint"], key, timeout=8)
        about = client.call("about")
        about = {} if about is None else about
        if not isinstance(about, dict):
            raise RuntimeError("Ani-RSS about returned an unsupported payload")
        subscriptions, advertised_total = client.subscription_snapshot()
        listing_complete = advertised_total is None or advertised_total == len(subscriptions)
        deletion_snapshot_complete = advertised_total is not None and advertised_total == len(subscriptions)
        capability = {"version": str(about.get("version") or "")}
    except (OSError, ValueError, RuntimeError, urllib.error.URLError) as exc:
        with contextlib.closing(sqlite3.connect(db_path, timeout=60)) as db, db:
            migrate(db)
            previous_state = db.execute(
                "SELECT endpoint,credential_fingerprint FROM ani_rss_state WHERE singleton=1"
            ).fetchone()
            resource_refresh_required = bool(previous_state and (
                str(previous_state[0]) != settings["endpoint"]
                or str(previous_state[1] or "") != str(fingerprint or "")
            ))
            if resource_refresh_required:
                db.execute("DELETE FROM ani_rss_resource")
                db.execute("DELETE FROM ani_rss_release_state")
                db.execute("DELETE FROM ani_rss_movie_release_state")
                db.execute("DELETE FROM ani_rss_search_state")
            _record_route_revision(db, route_revision)
            db.execute("""INSERT INTO ani_rss_state
                (singleton,endpoint,version,connection_state,configured_mode,effective_mode,last_attempt_at,
                 last_success_at,last_error,successful_generation,credential_fingerprint,consecutive_failures)
                VALUES(1,?,?,?,?,'manual',?,?,?,0,?,1)
                ON CONFLICT(singleton) DO UPDATE SET endpoint=excluded.endpoint,connection_state='error',
                configured_mode=excluded.configured_mode,effective_mode='manual',last_attempt_at=excluded.last_attempt_at,
                last_error=excluded.last_error,credential_fingerprint=excluded.credential_fingerprint,
                consecutive_failures=CASE WHEN ani_rss_state.endpoint=excluded.endpoint
                    AND ani_rss_state.credential_fingerprint IS excluded.credential_fingerprint
                    THEN ani_rss_state.consecutive_failures+1 ELSE 1 END""",
                (settings["endpoint"], None, "error", settings["mode"], stamp, None,
                 f"{type(exc).__name__}: {exc}", fingerprint))
        return {"state": "error", "effectiveMode": "manual", "errorType": type(exc).__name__,
                "resourceRefreshRequired": resource_refresh_required}

    mapped_subscriptions: list[tuple[str, int, str]] = []
    with contextlib.closing(sqlite3.connect(db_path, timeout=60)) as db, db:
        db.row_factory = sqlite3.Row; db.execute("PRAGMA journal_mode=WAL"); db.execute("PRAGMA busy_timeout=60000")
        migrate(db)
        previous_state = db.execute(
            "SELECT successful_generation,endpoint,credential_fingerprint FROM ani_rss_state WHERE singleton=1"
        ).fetchone()
        generation = int(previous_state[0] if previous_state else 0) + 1
        resource_refresh_required = bool(previous_state and (
            str(previous_state[1]) != settings["endpoint"]
            or str(previous_state[2] or "") != str(fingerprint or "")
        ))
        if resource_refresh_required:
            db.execute("DELETE FROM ani_rss_resource")
            db.execute("DELETE FROM ani_rss_release_state")
            db.execute("DELETE FROM ani_rss_movie_release_state")
            db.execute("DELETE FROM ani_rss_search_state")
        _record_route_revision(db, route_revision)
        seen: set[str] = set(); mapped = 0
        cover_candidates: set[int] = set()
        for item in subscriptions:
            remote_id = str(item.get("id") or "").strip()
            if not remote_id:
                continue
            seen.add(remote_id)
            previous = db.execute("""SELECT anime_id,bgm_id,title,enabled,current_episode,total_episode,
                remote_media_path,evidence_json FROM ani_rss_subscription
                WHERE remote_id=? AND deleted_at IS NULL""", (remote_id,)).fetchone()
            previous_episode_state = (db.execute(
                "SELECT last_download_at,last_episode_update_at FROM ani_rss_episode_state WHERE remote_id=?",
                (remote_id,),
            ).fetchone() if previous else None)
            previous_evidence: dict[str, Any] = {}
            if previous:
                with contextlib.suppress(ValueError, TypeError, json.JSONDecodeError):
                    parsed = json.loads(str(previous["evidence_json"] or "{}"))
                    if isinstance(parsed, dict):
                        previous_evidence = parsed

            anime_id, identity = _resolve_anime(db, item)
            # listAni can transiently omit optional identity fields. A stable
            # remote id from the previous successful generation is stronger
            # evidence than dropping a known mapping for one partial payload.
            if anime_id is None and previous and previous["anime_id"] is not None:
                anime_id = int(previous["anime_id"])
                identity = {"mode": "stable_remote_id", "previous": previous_evidence.get("identity")}
            # A stable remote id normally identifies one subscription, but an
            # upstream metadata correction can remap that subscription to a
            # different work without a delete/recreate cycle.  Do not carry
            # episode/download evidence or optional fields across that identity
            # boundary; the corrected mapping starts a fresh evidence baseline.
            if (previous and previous["anime_id"] is not None and anime_id is not None
                    and int(previous["anime_id"]) != int(anime_id)):
                previous = None
                previous_episode_state = None
                previous_evidence = {}
                db.execute("DELETE FROM ani_rss_media WHERE remote_id=?", (remote_id,))
            if anime_id is not None:
                mapped += 1

            def evidence_value(name: str, *aliases: str) -> Any:
                candidates = (name, *aliases)
                for candidate in candidates:
                    value = item.get(candidate)
                    if value is not None and not (isinstance(value, str) and not value.strip()):
                        return value
                for candidate in candidates:
                    value = previous_evidence.get(candidate)
                    if value is not None and not (isinstance(value, str) and not value.strip()):
                        return value
                return None

            subscription_url = str(evidence_value("url") or "").strip()
            bgm_id = _bgm_id(evidence_value("bgmUrl") or subscription_url)
            if bgm_id is None and previous and previous["bgm_id"] is not None:
                bgm_id = int(previous["bgm_id"])

            def integer_value(name: str, previous_value: Any) -> int:
                value = item.get(name)
                if value is None or (isinstance(value, str) and not value.strip()):
                    return int(previous_value or 0)
                try:
                    return int(value)
                except (TypeError, ValueError):
                    return int(previous_value or 0)

            enabled = bool(item.get("enable")) if "enable" in item else bool(previous["enabled"] if previous else False)
            current_episode = integer_value("currentEpisodeNumber", previous["current_episode"] if previous else 0)
            total_episode = integer_value("totalEpisodeNumber", previous["total_episode"] if previous else 0)
            remote_download_at = _remote_timestamp(item.get("lastDownloadTime"))
            if remote_download_at is None and previous_episode_state:
                remote_download_at = str(previous_episode_state["last_download_at"] or "") or None
            previous_update_at = str(previous_episode_state["last_episode_update_at"] or "") if previous_episode_state else ""
            episode_update_at = previous_update_at or None
            previous_current = int(previous["current_episode"] or 0) if previous else 0
            episode_high_water = max(previous_current, int(previous_evidence.get("episodeHighWater") or 0))
            if previous:
                previous_download_at = str(previous_episode_state["last_download_at"] or "") if previous_episode_state else ""
                if (current_episode > episode_high_water and remote_download_at
                        and (not previous_download_at or remote_download_at > previous_download_at)):
                    episode_update_at = remote_download_at
                remote_download_at = max(remote_download_at or "", previous_download_at) or None
            remote_media_path = str(evidence_value("customDownloadPathTemplate", "downloadPath") or (previous["remote_media_path"] if previous else "") or "").strip() or None
            evidence = {"identity": identity, "generation": generation,
                        "url": subscription_url or None, "bgmUrl": evidence_value("bgmUrl"),
                        "subgroup": evidence_value("subgroup"), "season": evidence_value("season"),
                        "cover": evidence_value("cover"), "image": evidence_value("image"),
                        "mikanTitle": evidence_value("mikanTitle"), "jpTitle": evidence_value("jpTitle"),
                        "type": evidence_value("type"), "customDownloadPathTemplate": remote_media_path, "downloadPath": remote_media_path,
                        "score": evidence_value("score"), "completed": evidence_value("completed"),
                        "lastDownloadTime": evidence_value("lastDownloadTime"),
                        "episodeHighWater": max(episode_high_water, current_episode)}
            if anime_id is not None and str(evidence.get("cover") or "").strip():
                cover_candidates.add(anime_id)
            title = str(item.get("title") or item.get("jpTitle") or (previous["title"] if previous else "") or remote_id)
            db.execute("""INSERT INTO ani_rss_subscription
                (remote_id,anime_id,title,bgm_id,enabled,subscription_kind,current_episode,total_episode,
                 remote_media_path,remote_state,first_seen_at,last_seen_at,missed_successful_syncs,deleted_at,evidence_json)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(remote_id) DO UPDATE SET anime_id=excluded.anime_id,title=excluded.title,
                bgm_id=excluded.bgm_id,enabled=excluded.enabled,subscription_kind=excluded.subscription_kind,
                current_episode=excluded.current_episode,total_episode=excluded.total_episode,
                remote_media_path=excluded.remote_media_path,remote_state=excluded.remote_state,last_seen_at=excluded.last_seen_at,
                missed_successful_syncs=0,deleted_at=NULL,evidence_json=excluded.evidence_json""",
                (remote_id, anime_id, title, bgm_id, enabled, "follow", current_episode,
                 total_episode, remote_media_path, "enabled" if enabled else "disabled", stamp, stamp, 0, None,
                 json.dumps(evidence, ensure_ascii=False, separators=(",", ":"))))
            db.execute("""INSERT INTO ani_rss_episode_state(remote_id,last_download_at,last_episode_update_at)
                VALUES(?,?,?) ON CONFLICT(remote_id) DO UPDATE SET
                last_download_at=excluded.last_download_at,last_episode_update_at=excluded.last_episode_update_at""",
                (remote_id, remote_download_at, episode_update_at))
            # playList reflects downloaded media, not subscription scheduling.
            # Keep disabled subscriptions refreshable because their existing files
            # remain valid external read-only media and may still change remotely.
            # A prior URL is retained when listAni temporarily omits it, so one
            # incomplete payload cannot freeze an otherwise healthy media snapshot.
            if anime_id is not None and subscription_url:
                checked = db.execute('SELECT value FROM metadata WHERE key=?',('ani_rss_media_checked:'+remote_id,)).fetchone() if targeted_media else None
                checked_at = background.instant(checked[0]) if checked else None
                changed = (previous is None or current_episode != previous_current
                           or (remote_download_at or '') != (str(previous_episode_state['last_download_at'] or '') if previous_episode_state else ''))
                if not targeted_media or changed or checked_at is None or time.time()-checked_at >= 3600:
                    mapped_subscriptions.append((remote_id, anime_id, subscription_url))
        # A prior Bangumi ``no_cover`` is only negative evidence for the
        # sources available at that time. Once a healthy Ani-RSS snapshot maps
        # an explicit cover to the work, release that negative cache so the next
        # normal image request can use Ani-RSS immediately instead of waiting for
        # the 24/72-hour cover-maintenance cadence (or forever outside its window).
        if cover_candidates and db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='anime_image'").fetchone():
            db.executemany(
                "UPDATE anime_image SET fetched_at=NULL,error=NULL "
                "WHERE anime_id=? AND image_blob IS NULL AND error='no_cover'",
                [(anime_id,) for anime_id in sorted(cover_candidates)],
            )
        missing = list(db.execute("SELECT remote_id,missed_successful_syncs FROM ani_rss_subscription WHERE deleted_at IS NULL"))
        deleted = 0
        # A truncated/paginated listAni response must never age unseen rows toward
        # deletion. Older Ani-RSS versions without ``total`` may still sync new or
        # updated rows, but absence alone is not strong enough evidence to delete a
        # previously verified subscription.
        if deletion_snapshot_complete:
            for row in missing:
                if str(row[0]) in seen:
                    continue
                misses = int(row[1]) + 1
                if misses >= settings["deleteGraceSyncs"]:
                    db.execute("UPDATE ani_rss_subscription SET remote_state='deleted',missed_successful_syncs=?,deleted_at=? WHERE remote_id=?",
                               (misses, stamp, row[0]))
                    db.execute("DELETE FROM ani_rss_episode_state WHERE remote_id=?", (row[0],))
                    deleted += 1
                else:
                    db.execute("UPDATE ani_rss_subscription SET remote_state='missing_unconfirmed',missed_successful_syncs=? WHERE remote_id=?",
                               (misses, row[0]))
        # Subscription mapping is committed first, but ``last_success_at`` is
        # advanced only after the media phase also completes. This keeps the
        # configured cadence tied to one coherent subscription/media snapshot.
        db.execute("""INSERT INTO ani_rss_state
            (singleton,endpoint,version,connection_state,configured_mode,effective_mode,last_attempt_at,
             last_success_at,last_error,successful_generation,credential_fingerprint)
            VALUES(1,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(singleton) DO UPDATE SET endpoint=excluded.endpoint,version=excluded.version,
            connection_state='ready',configured_mode=excluded.configured_mode,effective_mode=excluded.effective_mode,
            last_attempt_at=excluded.last_attempt_at,last_error=NULL,successful_generation=excluded.successful_generation,
            credential_fingerprint=excluded.credential_fingerprint,
            consecutive_failures=CASE WHEN ani_rss_state.endpoint=excluded.endpoint
                AND ani_rss_state.credential_fingerprint IS excluded.credential_fingerprint
                THEN ani_rss_state.consecutive_failures ELSE 0 END""",
            (settings["endpoint"], capability.get("version"), "ready", settings["mode"], settings["mode"],
             stamp, None, None, generation, fingerprint))

    # Media availability is part of the same snapshot, but one bad subscription
    # must not invalidate listAni or erase the previous known-good playlist.
    media_results: dict[str, list[RemotePlaybackItem]] = {}
    media_failures = 0
    media_deferred = 0
    media_subscriptions = [entry for entry in mapped_subscriptions
                           if media_remote_ids is None or entry[0] in media_remote_ids]
    if media_subscriptions:
        # A bounded media phase must also be fair. If a few remote playlists hang,
        # rotate the starting point on each successful subscription generation so
        # later subscriptions cannot starve forever behind the same slow entries.
        workers = min(6, len(media_subscriptions))
        shift = ((generation - 1) * workers) % len(media_subscriptions)
        media_queue = media_subscriptions[shift:] + media_subscriptions[:shift]

        def fetch_media(entry: tuple[str, int, str]) -> tuple[str, list[RemotePlaybackItem] | None]:
            remote_id, _anime_id, url = entry
            try:
                return remote_id, _normalize_play_list(client.play_list(url, timeout=8))
            except (OSError, ValueError, RuntimeError, urllib.error.URLError, httpx.RequestError):
                return remote_id, None

        if abort_event is not None and abort_event.is_set():
            media_deferred = len(media_queue)
        else:
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="anm-ani-media")
            futures = {pool.submit(fetch_media, entry): entry[0] for entry in media_queue}
            pending: set[concurrent.futures.Future[tuple[str, list[RemotePlaybackItem] | None]]] = set(futures)
            # Healthy local/LAN Ani-RSS instances commonly have many subscriptions.
            # Give the background phase enough time to cover all of them within
            # one configured interval, while still bounding a degraded endpoint.
            deadline = time.monotonic() + max(20.0, min(120.0, 10.0 + len(media_queue) * 2.0))
            aborted = False
            while pending:
                if abort_event is not None and abort_event.is_set():
                    aborted = True
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                done_now, pending = concurrent.futures.wait(
                    pending, timeout=min(.2, remaining), return_when=concurrent.futures.FIRST_COMPLETED)
                for future in done_now:
                    try:
                        remote_id, items = future.result()
                    except Exception:
                        media_failures += 1
                        continue
                    if items is None:
                        media_failures += 1
                    else:
                        media_results[remote_id] = items
            if pending:
                if aborted:
                    media_deferred += len(pending)
                else:
                    media_failures += len(pending)
                for future in pending:
                    future.cancel()
            # Running requests keep their own short timeout, but queued work is
            # cancelled immediately. This lets a newly queued user operation take
            # the foreground lock without waiting for the full background budget.
            pool.shutdown(wait=False, cancel_futures=True)

    if media_results:
        anime_by_remote = {remote_id: anime_id for remote_id, anime_id, _url in mapped_subscriptions}
        with contextlib.closing(sqlite3.connect(db_path, timeout=60)) as db, db:
            migrate(db)
            for remote_id, items in media_results.items():
                anime_id = anime_by_remote[remote_id]
                _publish_media(db, remote_id, anime_id, items, stamp)
                db.execute("INSERT INTO metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                           ('ani_rss_media_checked:'+remote_id,stamp))
    # Remote deletion cleanup must not depend on any remaining subscription
    # returning a non-empty media result in this particular generation.
    with contextlib.closing(sqlite3.connect(db_path, timeout=60)) as db, db:
        migrate(db)
        db.execute("""DELETE FROM ani_rss_media WHERE remote_id IN (
            SELECT remote_id FROM ani_rss_subscription WHERE deleted_at IS NOT NULL)""")

    media_complete = media_failures == 0 and media_deferred == 0
    snapshot_complete = media_complete and listing_complete and media_remote_ids is None
    with contextlib.closing(sqlite3.connect(db_path, timeout=60)) as db, db:
        migrate(db)
        if snapshot_complete:
            db.execute("UPDATE ani_rss_state SET last_success_at=?,last_error=NULL,consecutive_failures=0 WHERE singleton=1", (stamp,))
        elif media_remote_ids is None or not media_complete or not listing_complete:
            reason = (
                f"SubscriptionSnapshotIncomplete: advertised={advertised_total},received={len(subscriptions)}"
                if not listing_complete else
                f"MediaSnapshotIncomplete: failures={media_failures},deferred={media_deferred}"
            )
            db.execute("UPDATE ani_rss_state SET last_error=?,consecutive_failures=CASE WHEN ? THEN consecutive_failures+1 ELSE 0 END WHERE singleton=1",
                       (reason, bool(media_failures or not listing_complete)))
    return {"state": "ready", "version": capability.get("version"), "effectiveMode": settings["mode"],
            "subscriptions": len(seen), "mapped": mapped, "deleted": deleted, "generation": generation,
            "mediaSubscriptions": len(media_results), "mediaFailures": media_failures,
            "mediaDeferred": media_deferred, "listingComplete": listing_complete,
            "snapshotComplete": snapshot_complete,
            "mediaItems": sum(len(items) for items in media_results.values()),
            "resourceRefreshRequired": resource_refresh_required}


def _publish_media(db: sqlite3.Connection, remote_id: str, anime_id: int,
                   items: list[RemotePlaybackItem], stamp: str) -> None:
    db.execute("DELETE FROM ani_rss_media WHERE remote_id=?", (remote_id,))
    db.executemany("""INSERT INTO ani_rss_media
        (remote_id,anime_id,filename,episode,title,name,size,extension,last_seen_at)
        VALUES(?,?,?,?,?,?,?,?,?)""", [
        (remote_id, anime_id, item.filename, item.episode, item.title, item.name,
         item.size, item.extension, stamp) for item in items
    ])
    playable = [float(item.episode) for item in items if item.episode is not None]
    if playable:
        db.execute("""UPDATE ani_rss_subscription
            SET current_episode=MAX(COALESCE(current_episode,0),?) WHERE remote_id=?""",
                   (int(max(playable)), remote_id))


def refresh_new_subscription_media(db_path: Path, config: dict[str, Any],
                                   *, now: dt.datetime | None = None) -> dict[str, Any]:
    """Probe only a newly added follow, with durable deadlines and bounded retries."""
    current = now or dt.datetime.now(dt.timezone.utc)
    stamp = current.replace(microsecond=0).isoformat()
    key = _secret()
    settings = _settings(config)
    fingerprint = _credential_fingerprint(key, settings["endpoint"]) if key else None
    next_delay: float | None = None
    chosen: tuple[dict[str, Any], dict[str, Any], dict[str, Any], str] | None = None
    with contextlib.closing(sqlite3.connect(db_path, timeout=10)) as db, db:
        db.row_factory = sqlite3.Row
        migrate(db)
        rows = db.execute("""SELECT * FROM ani_rss_action WHERE state='submitted' AND action_kind='follow'
            AND remote_id IS NOT NULL AND julianday(requested_at)>=julianday(?)-10.0/1440
            ORDER BY requested_at,action_id""", (stamp,)).fetchall()
        for row in rows:
            evidence = json.loads(row["evidence_json"])
            probe = evidence.get("mediaProbe")
            if not isinstance(probe, dict) or probe.get("state") != "pending":
                continue
            expires = dt.datetime.fromisoformat(probe["expiresAt"])
            due = dt.datetime.fromisoformat(probe["nextAt"])
            attempts = int(probe.get("attempts", 0))
            completed = bool(db.execute("SELECT 1 FROM ani_rss_media WHERE remote_id=? LIMIT 1", (row["remote_id"],)).fetchone())
            stale = not key or probe.get("fingerprint") != fingerprint or probe.get("endpoint") != settings["endpoint"]
            if completed or stale or current >= expires or attempts >= len(_NEW_MEDIA_DELAYS):
                probe["state"] = "complete" if completed else "stale" if stale else "expired"
                db.execute("UPDATE ani_rss_action SET evidence_json=? WHERE action_id=?",
                           (json.dumps(evidence, separators=(",", ":")), row["action_id"]))
                continue
            delay = max(0.0, (due - current).total_seconds())
            if next_delay is None or delay < next_delay:
                next_delay = delay
            subscription = db.execute("SELECT * FROM ani_rss_subscription WHERE remote_id=? AND anime_id=? AND deleted_at IS NULL",
                                      (row["remote_id"], row["anime_id"])).fetchone()
            if delay <= 0 and chosen is None and subscription:
                url = str(json.loads(subscription["evidence_json"]).get("url") or "")
                if url:
                    chosen = (dict(row), evidence, probe, url)
    if chosen is None:
        return {"refreshed": 0, "nextDelay": next_delay}
    row, evidence, probe, url = chosen
    items: list[RemotePlaybackItem] | None = None
    try:
        items = _normalize_play_list(_client(config, key).play_list(url, timeout=8))
    except (OSError, ValueError, RuntimeError, urllib.error.URLError, httpx.HTTPError) as exc:
        probe["errorType"] = type(exc).__name__
    probe["attempts"] = int(probe.get("attempts", 0)) + 1
    probe["state"] = "complete" if items else "expired" if probe["attempts"] >= len(_NEW_MEDIA_DELAYS) else "pending"
    delay = _NEW_MEDIA_DELAYS[min(probe["attempts"], len(_NEW_MEDIA_DELAYS) - 1)]
    probe["nextAt"] = (current + dt.timedelta(seconds=delay)).replace(microsecond=0).isoformat()
    with contextlib.closing(sqlite3.connect(db_path, timeout=10)) as db, db:
        migrate(db)
        origin = db.execute("SELECT endpoint,credential_fingerprint FROM ani_rss_state WHERE singleton=1").fetchone()
        mapped = db.execute("SELECT 1 FROM ani_rss_subscription WHERE remote_id=? AND anime_id=? AND deleted_at IS NULL",
                            (row["remote_id"], row["anime_id"])).fetchone()
        if (not origin or tuple(origin) != (settings["endpoint"], fingerprint) or not mapped
                or _credential_fingerprint(_secret(), settings["endpoint"]) != fingerprint):
            return {"refreshed": 0, "nextDelay": None}
        if items:
            _publish_media(db, row["remote_id"], row["anime_id"], items, stamp)
            # Updating the overlay generation keeps the UI fresh without moving
            # last_success_at, which schedules the regular complete snapshot.
            db.execute("UPDATE ani_rss_state SET successful_generation=successful_generation+1 WHERE singleton=1")
        db.execute("UPDATE ani_rss_action SET evidence_json=? WHERE action_id=?",
                   (json.dumps(evidence, separators=(",", ":")), row["action_id"]))
    return {"refreshed": int(bool(items)), "nextDelay": delay if probe["state"] == "pending" else next_delay}


def state(db_path: Path, config: dict[str, Any]) -> dict[str, Any]:
    settings = _settings(config)
    key = _secret()
    credential_configured = bool(key)
    expected_fingerprint = _credential_fingerprint(key, settings["endpoint"]) if key else None
    with contextlib.closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ani_rss_state'").fetchone()
        row = db.execute("SELECT * FROM ani_rss_state WHERE singleton=1").fetchone() if table else None
        metadata_table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='metadata'").fetchone()
        route_row = db.execute(
            "SELECT value FROM metadata WHERE key='ani_rss_route_revision'"
        ).fetchone() if metadata_table else None
        release_table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ani_rss_release_state'").fetchone()
        release = db.execute("SELECT MAX(last_episode_update_at),COUNT(*),COALESCE(SUM(current_episode),0) "
                             "FROM ani_rss_release_state").fetchone() if release_table else (None, 0, 0)
    if not row:
        return {"endpoint": settings["endpoint"],
                "connection_state": "unconfigured" if not credential_configured else "unknown",
                "configured_mode": settings["mode"], "effective_mode": "manual",
                "credentialConfigured": credential_configured, "error": None}
    result = {k: row[k] for k in row.keys() if k not in {"last_error", "credential_fingerprint"}}
    result["credentialConfigured"] = credential_configured
    result["last_release_update_at"] = release[0]
    result["release_progress_generation"] = f"{release[1]}:{release[2]}"
    result["error"] = row["last_error"] and row["last_error"].split(":", 1)[0]
    # A previously healthy endpoint must not keep Ani-RSS logically enabled
    # after its credential is removed or the configured endpoint/mode changes.
    if not credential_configured:
        result.update(connection_state="unconfigured", configured_mode=settings["mode"],
                      effective_mode="manual", endpoint=settings["endpoint"])
    elif (str(row["endpoint"]) != settings["endpoint"]
          or str(row["configured_mode"]) != settings["mode"]
          or "credential_fingerprint" not in row.keys()
          or str(row["credential_fingerprint"] or "") != expected_fingerprint):
        result.update(connection_state="unknown", configured_mode=settings["mode"],
                      effective_mode="manual", endpoint=settings["endpoint"], error=None)
    else:
        current_route_revision = _route_revision(settings)
        if current_route_revision is not None:
            try:
                recorded_route_revision = int(route_row[0]) if route_row else None
            except (TypeError, ValueError):
                recorded_route_revision = None
            if recorded_route_revision != current_route_revision:
                result.update(connection_state="unknown", configured_mode=settings["mode"],
                              effective_mode="manual", endpoint=settings["endpoint"], error=None)
    return result


def _season(start_month: str) -> dict[str, Any]:
    year = int(start_month[:4]) if re.fullmatch(r"\d{4}-\d{2}", start_month or "") else dt.date.today().year
    month = int(start_month[5:7]) if re.fullmatch(r"\d{4}-\d{2}", start_month or "") else dt.date.today().month
    label = "冬" if month <= 3 else "春" if month <= 6 else "夏" if month <= 9 else "秋"
    return {"year": year, "season": label, "seasonLabel": f"{year}年{label}", "select": True}


def _group_rank(group: str, config: dict[str, Any]) -> int:
    text = _normalize(group)
    for index, item in enumerate(config.get("torrentPolicy", {}).get("resourceGroups", [])):
        for value in [item.get("name"), item.get("id"), *(item.get("aliases") or [])]:
            token = _normalize(str(value or ""))
            if token and (token in text or text in token):
                return index
    return 9999


def _policy_eligibility_and_rank(title: str, group: str, source_class: str,
                                 resolution: int | None, config: dict[str, Any]) -> tuple[bool, int]:
    policy = config.get("torrentPolicy", {})
    resolution_label = f"{resolution}p" if resolution else "unknown"
    eligible = torrent_policy_eligible(policy, source_class, group, resolution_label, "unknown",
                                       text=title, ui_language=serial_profile_language(config))
    matches = serial_group_matches(title, group, serial_profile_language(config))
    rank = min((int(item["order"]) for item in matches), default=_group_rank(group, config))
    return eligible, rank


def _policy_eligibility_reason(title: str, group: str, source_class: str,
                               resolution: int | None, config: dict[str, Any]) -> tuple[str, str]:
    """Return the same policy decision dimensions used by torrent_policy_eligible."""
    policy = config.get("torrentPolicy", {})
    allow = policy.get("allowUnlisted", {})
    resolution_label = f"{resolution}p" if resolution else "unknown"
    if not option_enabled(policy.get("contentClasses"), source_class, allow.get("sourceClass", True)):
        return "source_class_disabled", source_family(policy, source_class)
    if not option_enabled(policy.get("resolutions"), canonical_resolution(resolution_label),
                          allow.get("resolution", True)):
        return "resolution_disabled", source_family(policy, source_class)
    family = source_family(policy, source_class)
    if family == "archive":
        enabled = (archive_group_enabled(policy, group)
                   and group_variant_enabled(policy, family, archive_group_id(policy, group), title))
        return ("eligible" if enabled else "resource_group_disabled"), family
    if family == "serial":
        language = serial_profile_language(config)
        from ..config.loader import serial_release_decision
        return serial_release_decision(policy,language,title,group)[0],family
    if not resource_group_enabled(policy.get("resourceGroups"), group, allow.get("resourceGroup", False)):
        return "resource_group_disabled", family
    if not option_enabled(policy.get("subtitles"), "unknown", allow.get("subtitle", True)):
        return "subtitle_disabled", family
    return "eligible", family


def _resource_variants(row: Any) -> list[dict[str, Any]]:
    """Project cached feeds into independently selectable streams without writes."""
    base = dict(row)
    payload = json.loads(base["payload_json"])
    if base["resource_kind"] != "follow":
        return [base]
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in _strict_mapping_list(payload.get("items"), "cached resource items"):
        if str(item.get("title") or "").strip():
            groups.setdefault(release_variant(str(item["title"])).key, []).append(item)
    if not groups:
        return [base]
    result = []
    for key, items in groups.items():
        variant = release_variant(str(items[0]["title"]))
        title = " ".join(str(item["title"]) for item in items)
        source, resolution, _ = _resource_fields(title)
        episodes = [number for item in items if (number := _resource_episode(item)) is not None]
        part = {**payload, "items": items, "policyTitle": title,
                "variantKey": key, "variantPatterns": variant.patterns(), "releaseVariant": variant.as_dict()}
        result.append({**base, "resource_id": base["resource_id"] + "~" + key,
                       "source_class": source, "resolution": variant.resolution or resolution, "subtitle": variant.subtitle,
                       "sequence_first": min(episodes) if episodes else None,
                       "sequence_last": max(episodes) if episodes else None,
                       "item_count": len(items), "total_bytes": sum(_resource_size(item) for item in items),
                       "payload_json": json.dumps(part, ensure_ascii=False, separators=(",", ":"))})
    return result


def _resource_policy_title(row: Any) -> str:
    """Use the original release evidence rather than the shortened display title."""
    try:
        payload = json.loads(row["payload_json"])
        if row["resource_kind"] == "collection":
            return str(payload.get("torrentTitle") or row["title"] or "")
        return str(payload.get("policyTitle") or " ".join(
            str(item.get("title") or "") for item in _strict_mapping_list(payload.get("items"), "cached resource items"))
            or row["title"] or "")
    except (ValueError, RuntimeError, AttributeError):
        return str(row["title"] or "")


def refresh_resource_policy(db_path: Path, config: dict[str, Any]) -> None:
    """Re-evaluate cached releases once per policy/rule revision, without remote I/O."""
    revision = hashlib.sha256(json.dumps({
        "version": 4, "policy": config.get("torrentPolicy", {}),
        "language": serial_profile_language(config), "rules": load_resource_group_catalog(),
    }, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    key = "ani_rss_resource_policy_revision"
    with contextlib.closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='ani_rss_resource'").fetchone():
            return
        if not db.execute("SELECT 1 FROM ani_rss_resource LIMIT 1").fetchone():
            return
        has_metadata = db.execute("SELECT 1 FROM sqlite_master WHERE name='metadata'").fetchone()
        prior = db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone() if has_metadata else None
        if prior and prior[0] == revision:
            return
        source_rows = db.execute('SELECT * FROM ani_rss_resource ORDER BY resource_id').fetchall()
    ranked: dict[int, list[tuple[Any, ...]]] = {}
    for row in source_rows:
        decisions = [_policy_eligibility_and_rank(
            _resource_policy_title(part), str(part["resource_group"] or ""),
            str(part["source_class"] or "unknown"), part["resolution"], config)
            for part in _resource_variants(row)]
        eligible = any(decision[0] for decision in decisions)
        rank = min((decision[1] for decision in decisions if decision[0]),
                   default=min(decision[1] for decision in decisions))
        ranked.setdefault(int(row["anime_id"]), []).append((
            0 if row["resource_kind"] == "collection" else 1, rank,
            -(row["resolution"] or 0), -row["item_count"], row["title"], row["resource_id"], eligible))
    with contextlib.closing(sqlite3.connect(db_path, timeout=15)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
        current = db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        if (current and current[0] == revision) or current != prior:
            return
        if db.execute('SELECT * FROM ani_rss_resource ORDER BY resource_id').fetchall() != source_rows:
            return
        for rows in ranked.values():
            for index, item in enumerate(sorted(rows)):
                db.execute("UPDATE ani_rss_resource SET eligible=?,rank_key=? WHERE resource_id=? AND (eligible<>? OR rank_key<>?)",
                           (int(item[-1]), f"{index:08d}", item[-2], int(item[-1]), f"{index:08d}"))
        db.execute("INSERT INTO metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, revision))


def _resource_fields(title: str) -> tuple[str, int | None, int | None]:
    source = SOURCE_CLASS.search(title)
    raw = (source.group(1) if source else "webrip").casefold().replace("-", "").replace("_", "").replace(" ", "")
    source_class = {"bd": "bdrip", "bdrip": "bdrip", "dvd": "dvdrip", "dvdrip": "dvdrip",
                    "webdl": "webrip", "webrip": "webrip", "hdtvrip": "tvrip", "tvrip": "tvrip"}.get(raw, "webrip")
    resolution = RESOLUTION.search(title)
    episode = EPISODE.search(title) or RELEASE_EPISODE.search(title)
    number = int(next(value for value in episode.groups() if value)) if episode else None
    if number is not None and 1900<=number<=2099 and not EPISODE.search(title) and not re.search(r'(?i)\bS\d+E'+str(number)+r'\b',title):
        number=None
    return source_class, int(resolution.group(1)) if resolution else None, number


def _resource_episode(item: dict[str, Any]) -> int | None:
    """Prefer Ani-RSS's parsed episode number over guessing from the title."""
    value = item.get("episode")
    if value is not None and not isinstance(value, bool):
        try:
            number = float(value)
            if number > 0:
                return int(number) if number.is_integer() and number <= 100000 else None
        except (TypeError, ValueError, OverflowError):
            pass
    return _resource_fields(str(item.get("title") or ""))[2]


def _resource_published_at(item: dict[str, Any]) -> str | None:
    for field in ("pubDate", "createdAt"):
        value = item.get(field)
        numeric = _remote_timestamp(value)
        if numeric:
            return numeric
        try:
            moment = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            continue
        if moment.tzinfo is None:
            if field != "createdAt":
                continue
            # mikanGroup copies Mikan's China-local publication wall clock.
            moment = moment.replace(tzinfo=dt.timezone(dt.timedelta(hours=8)))
        if moment > dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1):
            continue
        return moment.astimezone(dt.timezone.utc).replace(microsecond=0).isoformat()
    return None


def _resource_size(item: dict[str, Any]) -> int:
    for field in ("length", "size", "formatSize"):
        value = item.get(field)
        if value is None or isinstance(value, bool):
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            match = re.fullmatch(r"\s*(\d+(?:,\d{3})*(?:\.\d+)?)\s*([KMGT]?I?B)\s*", str(value), re.IGNORECASE)
            if not match:
                continue
            number = float(match.group(1).replace(",", ""))
            unit = match.group(2).upper().replace("I", "")
            number *= 1024 ** {"B": 0, "KB": 1, "MB": 2, "GB": 3, "TB": 4}[unit]
        if math.isfinite(number) and 0 < number <= 2 ** 63 - 1:
            return int(number)
    return 0


def _record_movie_releases(db: sqlite3.Connection, anime_id: int, items: list[dict[str, Any]]) -> None:
    """Persist resource availability separately from confirmed Archive BD dates.

    Mikan publication dates use UTC+8. Keeping the earliest observed timestamp
    prevents a later scan or disappearing old feed item from moving the season.
    """
    cursor = db.execute("SELECT * FROM anime_work WHERE id=?", (anime_id,))
    row = cursor.fetchone()
    work = dict(zip((column[0] for column in cursor.description), row)) if row else {}
    if work.get("media_code") != "movie":
        return
    try:
        premiere = dt.date.fromisoformat(str(work.get("raw_date")))
    except ValueError:
        try:
            premiere = dt.date.fromisoformat(str(work.get("start_month")) + "-01")
        except ValueError:
            return
    now = dt.datetime.now(dt.timezone.utc)
    dates = []
    for item in items:
        stamp = _resource_published_at(item)
        if not stamp:
            continue
        moment = dt.datetime.fromisoformat(stamp)
        if moment <= now and moment.astimezone(dt.timezone(dt.timedelta(hours=8))).date() >= premiere:
            dates.append(stamp)
    if dates:
        db.execute("""INSERT INTO ani_rss_movie_release_state VALUES(?,?,?)
            ON CONFLICT(anime_id) DO UPDATE SET
            first_release_at=MIN(first_release_at,excluded.first_release_at),
            last_release_at=MAX(last_release_at,excluded.last_release_at)""", (anime_id, min(dates), max(dates)))


def _catalog_episode_hints(db: sqlite3.Connection, anime_id: int) -> tuple[int, int | None]:
    row = db.execute("SELECT * FROM anime_work WHERE id=?", (anime_id,)).fetchone()
    if row is None:
        return 0, None
    work = dict(row)
    count = _episode_number(work.get("episode_count"))
    return count, _episode_start_number(db, anime_id, count, work.get("episode_start_number")) if count else None


def _resource_observations(items: list[dict[str, Any]], count: int, start: int | None) -> list[tuple[int, str | None]]:
    pairs=[(episode,_resource_published_at(item)) for item in items for episode in [_resource_episode(item)] if episode is not None]
    mapping,scheme=normalize_sequence((number for number,_ in pairs),count,start)
    if scheme=='unresolved':
        # Independent groups can use local and cumulative numbering in the
        # same response. Only disjoint ranges admit a unique per-item mapping.
        if start and start>count and all(0<number<=count or start<=number<start+count for number,_ in pairs):
            mapping={number:_local_episode_number(number,count,start) for number,_ in pairs}
        else:
            return []
    return [(int(mapping[number]),stamp) for number,stamp in pairs]


def _reconcile_release_progress(db: sqlite3.Connection, anime_id: int, count: int, start: int | None,
                                observed: list[tuple[int, str | None]], stamp: str) -> None:
    prior = db.execute("SELECT current_episode FROM ani_rss_release_state WHERE anime_id=?", (anime_id,)).fetchone()
    if prior:
        normalized = _local_episode_number(prior[0], count, start)
        if normalized != prior[0]:
            db.execute("UPDATE ani_rss_release_state SET current_episode=? WHERE anime_id=?", (normalized, anime_id))
    frontier = max((episode for episode, _ in observed), default=0)
    published = min((date for episode, date in observed if episode == frontier and date), default=None)
    record_release_progress(db, anime_id, frontier, stamp, published_at=published)


def reconcile_cached_resources(db_path: Path, *, can_continue: Callable[[], bool] = lambda: True) -> dict[str, int | bool]:
    """Upgrade resource evidence from cached responses without another remote scan."""
    if not can_continue():
        return {'examined': 0, 'updated': 0, 'complete': False}
    with contextlib.closing(sqlite3.connect(db_path, timeout=30)) as db, db:
        db.row_factory = sqlite3.Row
        migrate(db)
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='anime_work'").fetchone():
            return {"examined": 0, "updated": 0}
        rows = db.execute("SELECT * FROM ani_rss_resource ORDER BY anime_id,resource_id").fetchall()
        hints: dict[int, tuple[int, int | None]] = {}
        observations: dict[int, list[tuple[int, str | None]]] = {}
        updated = 0
        for row in rows:
            if not can_continue():
                return {'examined': len(rows), 'updated': updated, 'complete': False}
            anime_id = int(row["anime_id"])
            try:
                payload = json.loads(row["payload_json"])
                items = _strict_mapping_list(payload.get("items"), "cached resource items")
            except (ValueError, RuntimeError, AttributeError):
                continue
            if anime_id not in hints:
                hints[anime_id] = _catalog_episode_hints(db, anime_id)
            _record_movie_releases(db, anime_id, items)
            count, start = hints[anime_id]
            pairs = _resource_observations(items, count, start)
            first = _local_episode_number(row["sequence_first"], count, start) or None
            last = _local_episode_number(row["sequence_last"], count, start) or None
            size = row["total_bytes"]
            if row["resource_kind"] == "follow":
                observations.setdefault(anime_id, []).extend(pairs)
                if len(items) == row["item_count"]:
                    first = min((episode for episode, _ in pairs), default=0) or None
                    last = max((episode for episode, _ in pairs), default=0) or None
                    size = sum(_resource_size(item) for item in items)
            elif row["resource_kind"] == "collection":
                matching = next((item for item in items if str(item.get("torrent")) == payload.get("torrentUrl")), None)
                if matching:
                    size = _resource_size(matching)
            if (first, last, size) != (row["sequence_first"], row["sequence_last"], row["total_bytes"]):
                db.execute("UPDATE ani_rss_resource SET sequence_first=?,sequence_last=?,total_bytes=? WHERE resource_id=?",
                           (first, last, size, row["resource_id"]))
                updated += 1
        stamp = utcnow()
        for anime_id, pairs in observations.items():
            count, start = hints[anime_id]
            _reconcile_release_progress(db, anime_id, count, start, pairs, stamp)
        clocks=[(anime_id,db.execute('SELECT bgm_id FROM anime_work WHERE id=?',(anime_id,)).fetchone(),pairs)
                for anime_id,pairs in observations.items()]
        result={"examined":len(rows),"updated":updated,'complete':True}
    # Reuse actual cached publication dates on upgrade; never treat the cache's
    # discovery/expiry timestamp as a new weekly release. No Catalog writer is
    # held while publishing the independent scheduler's state.
    scheduler=background.for_catalog(db_path)
    for anime_id,identity,pairs in clocks:
        if not can_continue():
            return {**result, 'complete': False}
        if not identity:
            continue
        known=scheduler.publication(int(identity[0]))
        prior=int(known.get('episode') or 0)
        pending=[pair for pair in dict.fromkeys(pairs)
                 if pair[0]>prior or (pair[0]==prior and not known.get('published'))]
        if not pending:
            continue
        work=background.catalog_work(db_path,anime_id)
        if work.bgm_id!=identity[0]:
            continue
        for episode,published in sorted(pending,key=lambda item:background.instant(item[1]) or 0):
            if not can_continue():
                return {**result, 'complete': False}
            if instant:=background.instant(published):
                scheduler.observe(f'ani-rss:{work.bgm_id}',work,episode,instant)
    return result


def record_release_progress(db: sqlite3.Connection, anime_id: int, episode: int, stamp: str,
                            *, published_at: str | None = None) -> None:
    """Keep a monotonic observed frontier; the first scan establishes a baseline."""
    if episode <= 0:
        return
    db.execute("""INSERT INTO ani_rss_release_state VALUES(?,?,?)
        ON CONFLICT(anime_id) DO UPDATE SET
        current_episode=MAX(current_episode,excluded.current_episode),
        last_episode_update_at=CASE WHEN excluded.current_episode>current_episode
            THEN ? WHEN excluded.current_episode=current_episode AND last_episode_update_at IS NULL
            THEN excluded.last_episode_update_at ELSE last_episode_update_at END""",
               (anime_id, episode, published_at, published_at or stamp))


def _mikan_page(value: str) -> str | None:
    """Recover the exact work page from a verified subscription's RSS URL."""
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    if re.fullmatch(r"/Home/Bangumi/\d+/?", parsed.path):
        return urllib.parse.urlunparse(parsed._replace(query="", fragment=""))
    ids = urllib.parse.parse_qs(parsed.query).get("bangumiId", [])
    if parsed.path == "/RSS/Bangumi" and len(ids) == 1 and ids[0].isdigit():
        return urllib.parse.urlunparse(parsed._replace(path=f"/Home/Bangumi/{ids[0]}", query="", fragment=""))
    return None


def _search_keywords(names: list[str]) -> list[str]:
    """Use catalog aliases and bounded shorter queries; identity is checked separately."""
    keywords = list(names[:6])
    for name in names[:3]:
        base = re.split(r"[。！!?？、：:]|\s+(?:第|Season\b)|\s+\d+(?:st|nd|rd|th)\b", name,
                        maxsplit=1, flags=re.IGNORECASE)[0].strip()
        if len(base) >= 2:
            keywords.append(base)
        if re.match(r"^[\u3400-\u9fff]{4}", name):
            keywords.append(name[:4])
    return list(dict.fromkeys(keywords))[:10]


def search(db_path: Path, anime_id: int, config: dict[str, Any], *, manual: bool = True,
           interested: bool = False, abort_event: threading.Event | None = None) -> dict[str, Any]:
    scheduler = background.for_catalog(db_path)
    work = background.catalog_work(db_path, anime_id, interested=interested)
    key = f'ani-rss:{work.bgm_id}'
    with contextlib.closing(sqlite3.connect(db_path.absolute().as_uri() + '?mode=ro', uri=True)) as db:
        initialized = db.execute("SELECT 1 FROM sqlite_master WHERE name='ani_rss_search_state'").fetchone()
        initialized = initialized and db.execute('SELECT 1 FROM ani_rss_search_state WHERE anime_id=?',(anime_id,)).fetchone()
    token = scheduler.claim(key, work, manual=manual or not initialized)
    if token is None:
        cached = resources(db_path, anime_id, config)
        return {'animeId': anime_id, 'found': len(cached), 'eligible': sum(bool(row.get('eligible')) for row in cached),
                'cached': True, 'nextCheckAt': scheduler.decision(key,work).due_at}

    def allowed() -> bool:
        return scheduler.valid(key, token) and (manual or abort_event is None or not abort_event.is_set())

    try:
        while not _RESOURCE_QUERY_LOCK.acquire(timeout=.1):
            if not allowed():
                raise background.SearchDeferred()
        try:
            result = _search(db_path, anime_id, config, can_continue=allowed, automatic=not manual)
        finally:
            _RESOURCE_QUERY_LOCK.release()
        scheduler.finish(key, token)
        return result
    except background.SearchDeferred:
        scheduler.finish(key, token, error='resource_search_deferred')
        raise
    except Exception:
        scheduler.finish(key, token, error='resource_search_failed')
        raise


def _search(db_path: Path, anime_id: int, config: dict[str, Any], *,
            can_continue: Callable[[], bool] = lambda: True, automatic: bool = False) -> dict[str, Any]:
    from ..torrents.content_policy import require_allowed
    require_allowed(db_path, anime_id)
    settings = _settings(config)
    key = _secret()
    if not key:
        raise ValueError("Ani-RSS API key is not configured")
    provider_endpoint = settings["endpoint"]
    provider_fingerprint = _credential_fingerprint(key, provider_endpoint)
    provider_route_revision = _route_revision(settings)
    client = _client(config, key); stamp = utcnow()
    expires = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=24)).replace(microsecond=0).isoformat()
    with contextlib.closing(sqlite3.connect(db_path, timeout=60)) as db, db:
        db.row_factory = sqlite3.Row; migrate(db)
        work = db.execute("SELECT * FROM anime_work WHERE id=?", (anime_id,)).fetchone()
        if not work:
            raise ValueError("anime work not found")
        db.execute("""INSERT INTO ani_rss_search_state(anime_id,last_attempt_at,last_success_at,result_count,error_text) VALUES(?,?,NULL,0,NULL)
            ON CONFLICT(anime_id) DO UPDATE SET last_attempt_at=excluded.last_attempt_at,error_text=NULL""", (anime_id, stamp))
        names = [str(work[key] or "").strip() for key in ("title_zh_hans", "title_ja", "title_en")]
        names = list(dict.fromkeys(name for name in names if name))
        if "title" in {row[1] for row in db.execute("PRAGMA table_info(anime_title)")}:
            names.extend(str(row[0]) for row in db.execute(
                "SELECT title FROM anime_title WHERE anime_id=? ORDER BY title_type,title", (anime_id,))
                         if row[0] and str(row[0]) not in names)
        known_pages = {}
        for row in db.execute("SELECT title,evidence_json FROM ani_rss_subscription WHERE anime_id=? AND deleted_at IS NULL", (anime_id,)):
            evidence = json.loads(row[1] or "{}")
            page = _mikan_page(str(evidence.get("url") or ""))
            if page:
                known_pages[page] = {"title": row[0], "bgmId": int(work["bgm_id"])}
        if not known_pages:
            for cached in db.execute('SELECT payload_json FROM ani_rss_resource WHERE anime_id=? ORDER BY rank_key', (anime_id,)):
                try:
                    payload = json.loads(cached[0])
                    page = _mikan_page(str(payload.get('rss') or ''))
                    if page:
                        known_pages[page] = {'title': payload.get('workTitle') or names[0], 'bgmId':int(work['bgm_id'])}
                except (ValueError, TypeError):
                    continue
        episode_count, episode_start = _catalog_episode_hints(db, anime_id)
    def record_failure(exc: BaseException) -> None:
        with contextlib.closing(sqlite3.connect(db_path, timeout=60)) as failure_db, failure_db:
            migrate(failure_db)
            failure_db.execute(
                "UPDATE ani_rss_search_state SET error_text=? WHERE anime_id=?",
                (f"{type(exc).__name__}: {exc}", anime_id),
            )

    def remote_call(path: str, *, expected_type: type[Any] | None = None, **kwargs: Any) -> Any:
        if not can_continue():
            raise background.SearchDeferred()
        try:
            provider_key = 'ani-rss:' + hashlib.sha256(provider_endpoint.rstrip('/').encode()).hexdigest()
            with background.for_catalog(db_path).provider(provider_key, automatic=automatic, can_continue=can_continue):
                result = client.call(path, **kwargs)
            if expected_type is not None and result is not None and not isinstance(result, expected_type):
                raise RuntimeError(f"Ani-RSS {path} returned an unsupported payload")
            return result
        except background.SearchDeferred:
            raise
        except (OSError, ValueError, RuntimeError, urllib.error.URLError, httpx.RequestError) as exc:
            record_failure(exc)
            raise

    def mapping_list(value: Any, label: str) -> list[dict[str, Any]]:
        try:
            return _strict_mapping_list(value, label)
        except RuntimeError as exc:
            record_failure(exc)
            raise

    found: dict[str, dict[str, Any]] = dict(known_pages)
    name_keys = {_normalize(name) for name in names}
    def matches(item: dict[str, Any]) -> bool:
        identifier = _bgm_id(item.get("bgmUrl"))
        raw_id = str(item.get("bgmId") or "")
        if raw_id.isdigit():
            identifier = int(raw_id)
        if identifier:
            return identifier == int(work["bgm_id"])
        return _normalize(str(item.get("title") or "")) in name_keys

    for name in ([] if found else _search_keywords(names)):
        data = remote_call("mikan", expected_type=dict, params={"text": name},
                           body=_season(str(work["start_month"] or "")), timeout=60) or {}
        for week in mapping_list(data.get("weeks"), "mikan.weeks"):
            for item in mapping_list(week.get("items"), "mikan.weeks[].items"):
                url = str(item.get("url") or "")
                if url and matches(item):
                    found[url] = item
        if found:
            break
    resources: list[dict[str, Any]] = []
    observed: list[tuple[int, str | None]] = []
    movie_items: list[dict[str, Any]] = []
    for item_url, item in found.items():
        groups = mapping_list(
            remote_call("mikanGroup", expected_type=list, params={"url": item_url}, timeout=60) or [],
            "mikanGroup",
        )
        group_ids = {_bgm_id(group.get("bgmUrl")) for group in groups} - {None}
        if group_ids and int(work["bgm_id"]) not in group_ids:
            continue
        for group in groups:
            group_id = _bgm_id(group.get("bgmUrl"))
            if group_id and group_id != int(work["bgm_id"]):
                continue
            label = str(group.get("label") or "").strip() or "Other"
            rss = str(group.get("rss") or "").strip()
            items = mapping_list(group.get("items"), "mikanGroup[].items")
            items = list({json.dumps(entry, sort_keys=True, ensure_ascii=False): entry for entry in items}.values())
            if not rss or not items:
                continue
            movie_items.extend(items)
            observations = _resource_observations(items, episode_count, episode_start)
            episodes = [episode for episode, _ in observations]
            observed.extend(observations)
            combined_title = " ".join(str(entry.get("title") or "") for entry in items)
            source_class, resolution, _ = _resource_fields(combined_title)
            eligible, policy_rank = _policy_eligibility_and_rank(combined_title, label, source_class, resolution, config)
            # Evaluate each version separately: a Chinese 720p release must not
            # lend its subtitle evidence to an English-only 1080p release.
            version_decisions = [_policy_eligibility_and_rank(str(entry.get("title") or ""), label,
                *_resource_fields(str(entry.get("title") or ""))[:2], config) for entry in items]
            eligible = any(decision[0] for decision in version_decisions)
            policy_rank = min((decision[1] for decision in version_decisions if decision[0]), default=policy_rank)
            payload = {"rss": rss, "type": "mikan", "bgmUrl": group.get("bgmUrl") or item.get("bgmUrl"),
                       "subgroup": label, "workTitle": item.get("title"), "items": items[:200], "policyTitle": combined_title}
            rid = "ar-" + hashlib.sha256(f"bangumi:{work['bgm_id']}\0follow\0{rss}".encode("utf-8")).hexdigest()[:24]
            resources.append({"resource_id": rid, "kind": "follow", "title": f"{label} · {item.get('title') or names[0]}",
                              "group": label, "source": source_class, "resolution": resolution,
                              "first": min(episodes) if episodes else None, "last": max(episodes) if episodes else None,
                              "count": len(items), "bytes": sum(_resource_size(entry) for entry in items),
                              "eligible": eligible, "policyRank": policy_rank, "payload": payload})
            for entry in items:
                entry_title = str(entry.get("title") or "")
                if not COLLECTION.search(entry_title) or not entry.get("torrent"):
                    continue
                source_class, resolution, _ = _resource_fields(entry_title)
                torrent_url = str(entry["torrent"])
                collection_payload = {**payload, "torrentUrl": torrent_url, "torrentTitle": entry_title}
                collection_id = "ar-" + hashlib.sha256(f"bangumi:{work['bgm_id']}\0collection\0{torrent_url}".encode("utf-8")).hexdigest()[:24]
                collection_eligible, collection_rank = _policy_eligibility_and_rank(
                    entry_title, label, source_class, resolution, config)
                resources.append({"resource_id": collection_id, "kind": "collection", "title": entry_title,
                                  "group": label, "source": source_class, "resolution": resolution,
                                  "first": None, "last": None, "count": 1, "bytes": _resource_size(entry),
                                  "eligible": collection_eligible, "policyRank": collection_rank,
                                  "payload": collection_payload})
    def rank(item: dict[str, Any]) -> tuple[Any, ...]:
        return (0 if item["kind"] == "collection" else 1, int(item.get("policyRank", 9999)),
                -(item["resolution"] or 0), -item["count"], item["title"])
    resources.sort(key=rank)
    # One feed/batch may be repeated across groups or aliases. Retain its best
    # ranked candidate once, without overwriting resources belonging to a work.
    resources = list({item["resource_id"]: item for item in reversed(resources)}.values())
    resources.sort(key=rank)
    with contextlib.closing(sqlite3.connect(db_path, timeout=60)) as db, db:
        migrate(db)
        current_state = db.execute(
            "SELECT endpoint,credential_fingerprint,connection_state FROM ani_rss_state WHERE singleton=1"
        ).fetchone()
        current_route_revision = _route_revision(settings)
        if (current_state and (str(current_state[0]) != provider_endpoint
                or str(current_state[1] or "") != provider_fingerprint)
                or current_route_revision != provider_route_revision):
            return {"animeId": anime_id, "found": 0, "eligible": 0, "stale": True}
        db.execute("DELETE FROM ani_rss_resource WHERE anime_id=?", (anime_id,))
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='metadata'").fetchone():
            db.execute("DELETE FROM metadata WHERE key='ani_rss_resource_policy_revision'")
        _reconcile_release_progress(db, anime_id, episode_count, episode_start, observed, stamp)
        _record_movie_releases(db, anime_id, movie_items)
        for index, item in enumerate(resources):
            db.execute("""INSERT INTO ani_rss_resource VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(resource_id) DO UPDATE SET title=excluded.title,resource_group=excluded.resource_group,
                       source_class=excluded.source_class,resolution=excluded.resolution,sequence_first=excluded.sequence_first,
                       sequence_last=excluded.sequence_last,item_count=excluded.item_count,total_bytes=excluded.total_bytes,
                       eligible=excluded.eligible,rank_key=excluded.rank_key,payload_json=excluded.payload_json,
                       discovered_at=excluded.discovered_at,expires_at=excluded.expires_at
                       WHERE ani_rss_resource.anime_id=excluded.anime_id AND ani_rss_resource.resource_kind=excluded.resource_kind""",
                       (item["resource_id"], anime_id, "ani-rss", item["kind"], item["title"], item["group"],
                        item["source"], item["resolution"], None, item["first"], item["last"], item["count"],
                        item["bytes"], 1 if item["eligible"] else 0, f"{index:08d}",
                        json.dumps(item["payload"], ensure_ascii=False, separators=(",", ":")), stamp, expires))
        db.execute("UPDATE ani_rss_search_state SET last_success_at=?,result_count=?,error_text=NULL WHERE anime_id=?",
                   (stamp, len(resources), anime_id))
    context = background.catalog_work(db_path, anime_id)
    scheduler = background.for_catalog(db_path)
    frontier = max((episode for episode, _ in observed), default=0)
    published = min((value for episode, value in observed if episode == frontier and value), default=None)
    scheduler.observe(f'ani-rss:{context.bgm_id}', context, frontier, background.instant(published))
    return {"animeId": anime_id, "found": len(resources), "eligible": sum(1 for item in resources if item["eligible"])}


def resources(db_path: Path, anime_id: int, config: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    from ..torrents.content_policy import blocked, excluded_text
    if config is not None and not state_available(state(db_path, config)):
        return []
    with contextlib.closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ani_rss_resource'").fetchone():
            return []
        if blocked(db, anime_id):
            return []
        rows = db.execute("SELECT * FROM ani_rss_resource WHERE anime_id=? ORDER BY rank_key,resource_id", (anime_id,)).fetchall()
        rows = [part for row in rows for part in _resource_variants(row) if not excluded_text(_resource_policy_title(part))]
        decisions = {}
        if config is not None:
            # GET/detail rendering stays read-only, including during Archive
            # publication. Persisted aggregates refresh on the background path.
            decisions = {row["resource_id"]: _policy_eligibility_and_rank(
                _resource_policy_title(row), str(row["resource_group"] or ""),
                str(row["source_class"] or "unknown"), row["resolution"], config) for row in rows}
            rows.sort(key=lambda row: (0 if row["resource_kind"] == "collection" else 1,
                decisions[row["resource_id"]][1], -(row["resolution"] or 0),
                -row["item_count"], row["title"], row["resource_id"]))
        region_enabled = _work_region_enabled(db, anime_id, config) if config is not None else True
        result = []
        for index, row in enumerate(rows, 1):
            eligible = (decisions[row["resource_id"]][0] if config is not None else bool(row["eligible"])) and region_enabled
            reason, family = ("eligible", "other")
            if config is not None:
                reason, family = _policy_eligibility_reason(
                    _resource_policy_title(row), str(row["resource_group"] or ""),
                    str(row["source_class"] or "unknown"), row["resolution"], config)
            if not region_enabled:
                reason = "region_disabled"
            elif eligible:
                reason = "eligible"
            elif reason == "eligible":
                reason = "policy_excluded"
            try:
                payload = json.loads(row["payload_json"])
                sample = next((item for item in payload.get("items", []) if isinstance(item, dict) and item.get("title")), {})
                variant_title = payload.get("torrentTitle") or sample.get("title") or row["title"]
            except (ValueError, TypeError, AttributeError):
                payload = {}
                variant_title = row["title"]
            result.append({"resourceId": row["resource_id"], "provider": "ani-rss", "kind": row["resource_kind"],
                           "title": row["title"], "variantTitle": variant_title, "resourceGroup": row["resource_group"],
                           "releaseVariant": payload.get("releaseVariant") or release_variant(str(variant_title)).as_dict(),
                           "sourceClass": row["source_class"], "sourceFamily": family,
                           "resolution": row["resolution"], "subtitle": row["subtitle"], "sequenceFirst": row["sequence_first"],
                           "sequenceLast": row["sequence_last"], "itemCount": row["item_count"],
                           "totalBytes": row["total_bytes"], "eligible": eligible,
                           "canOverride": not eligible and region_enabled and reason in {
                               "source_class_disabled", "resource_group_disabled", "resolution_disabled",
                               "subtitle_disabled", "serial_language_mismatch"},
                           "eligibilityReason": reason, "effectiveRank": index})
        return result


def subscriptions_for_anime(db_path: Path, anime_id: int) -> list[dict[str, Any]]:
    with contextlib.closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ani_rss_subscription'").fetchone():
            return []
        has_episode_state = bool(db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ani_rss_episode_state'").fetchone())
        if has_episode_state:
            rows = db.execute("""SELECT s.remote_id,s.title,s.enabled,s.subscription_kind,s.current_episode,s.total_episode,
                s.remote_state,s.last_seen_at,e.last_download_at,e.last_episode_update_at
                FROM ani_rss_subscription s LEFT JOIN ani_rss_episode_state e ON e.remote_id=s.remote_id
                WHERE s.anime_id=? AND s.deleted_at IS NULL ORDER BY s.enabled DESC,s.title""", (anime_id,)).fetchall()
        else:
            rows = db.execute("""SELECT remote_id,title,enabled,subscription_kind,current_episode,total_episode,
                remote_state,last_seen_at,NULL last_download_at,NULL last_episode_update_at
                FROM ani_rss_subscription WHERE anime_id=? AND deleted_at IS NULL
                ORDER BY enabled DESC,title""", (anime_id,)).fetchall()
        media_counts: dict[str, int] = {}
        media_episodes: dict[str, list[float]] = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ani_rss_media'").fetchone():
            media_counts = {str(remote_id): int(count) for remote_id, count in db.execute(
                "SELECT remote_id,COUNT(*) FROM ani_rss_media WHERE anime_id=? GROUP BY remote_id", (anime_id,))}
            for remote_id, episode in db.execute(
                    "SELECT remote_id,episode FROM ani_rss_media WHERE anime_id=? AND episode IS NOT NULL ORDER BY remote_id,episode,filename",
                    (anime_id,)):
                media_episodes.setdefault(str(remote_id), []).append(float(episode))
        return [{"remoteId": row["remote_id"], "title": row["title"], "enabled": bool(row["enabled"]),
                 "kind": row["subscription_kind"], "currentEpisode": row["current_episode"],
                 "totalEpisode": row["total_episode"], "state": row["remote_state"],
                 "playableCount": media_counts.get(str(row["remote_id"]), 0),
                 "playableEpisodes": media_episodes.get(str(row["remote_id"]), []),
                 "lastSeenAt": row["last_seen_at"], "lastDownloadAt": row["last_download_at"],
                 "lastEpisodeUpdateAt": row["last_episode_update_at"]} for row in rows]


def _load_resource(db_path: Path, resource_id: str, config: dict[str, Any] | None = None, *,
                   policy_override: bool = False, refreshed: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
    parent_id, _, variant_key = resource_id.partition("~")
    if variant_key and not re.fullmatch(r"[0-9a-f]{16}", variant_key):
        raise ValueError("Ani-RSS resource is missing, expired, or ineligible")
    db = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=15); db.row_factory = sqlite3.Row
    try:
        base = db.execute("SELECT * FROM ani_rss_resource WHERE resource_id=?", (parent_id,)).fetchone()
        if base is None:
            raise ValueError("Ani-RSS resource is unavailable: missing or expired")
        if (background.instant(base['expires_at']) or 0) < time.time():
            if config is None or refreshed:
                raise ValueError('Ani-RSS resource is unavailable: missing or expired')
            owner = int(base['anime_id'])
            db.close()
            result = search(db_path,owner,config)
            if result.get('cached') or result.get('stale'):
                raise background.SearchDeferred()
            return _load_resource(db_path,resource_id,config,policy_override=policy_override,refreshed=True)
        variants = _resource_variants(base) if base else []
        row = next((item for item in variants if item["resource_id"] == resource_id), None)
        # Old preview plans remain usable when the feed still has one version.
        if row is None and not variant_key and len(variants) == 1:
            row = variants[0]
        if row is None:
            raise ValueError("Ani-RSS resource_variant_changed: select a current resource")
        if config is not None:
            row["eligible"] = _policy_eligibility_and_rank(_resource_policy_title(row),
                str(row["resource_group"] or ""), str(row["source_class"] or "unknown"), row["resolution"], config)[0]
        if not row["eligible"] and not policy_override:
            raise ValueError("Ani-RSS resource is unavailable: missing, expired, or ineligible")
        if config is not None and not _work_region_enabled(db, int(row["anime_id"]), config):
            raise ValueError("Ani-RSS work region is disabled")
        return row, json.loads(row["payload_json"])
    finally:
        db.close()


def _subscription_matches_resource(item: dict[str, Any], payload: dict[str, Any]) -> bool:
    def feed_identity(value: Any) -> tuple:
        url = urllib.parse.urlsplit(str(value or ""))
        # Ani-RSS can normalize a Mikan mirror to the configured hostname.
        host = (url.hostname or "").lower()
        if host in {urllib.parse.urlsplit(endpoint.base_url).hostname for endpoint in network_registry.for_service('mikan')}:
            host = "mikan"
        return host, url.path.rstrip("/"), tuple(sorted(urllib.parse.parse_qsl(url.query)))
    patterns = payload.get("variantPatterns")
    return (item.get("enable") is True and feed_identity(item.get("url")) == feed_identity(payload.get("rss"))
            and (not patterns or (item.get("match") == patterns and not item.get("standbyRssList"))))


def subscribe(db_path: Path, resource_id: str, config: dict[str, Any], *,
              policy_override: bool = False, expected_bgm_id: int | None = None,
              create_only: bool = False) -> dict[str, Any]:
    if not isinstance(policy_override, bool):
        raise ValueError("policyOverride must be boolean")
    row, payload = _load_resource(db_path, resource_id, config, policy_override=policy_override)
    anime_id = int(row["anime_id"]); kind = str(row["resource_kind"])
    from ..torrents.content_policy import require_allowed, excluded_text
    require_allowed(db_path, anime_id)
    if excluded_text(_resource_policy_title(row)):
        raise ValueError('content_excluded')
    # Keep action identity stable across the upgrade to work-scoped cache IDs.
    # In particular, already submitted collections must not be submitted twice.
    source_url = payload.get("torrentUrl") if kind == "collection" else payload.get("rss")
    legacy_id = "ar-" + hashlib.sha256(f"{kind}\0{source_url}".encode()).hexdigest()[:24]
    identity = f"{anime_id}\0{kind}\0{legacy_id}"
    if payload.get("variantKey"):
        identity += "\0" + payload["variantKey"]
    idempotency = hashlib.sha256(identity.encode()).hexdigest()
    with contextlib.closing(sqlite3.connect(db_path, timeout=60)) as db:
        db.row_factory = sqlite3.Row; migrate(db)
        prior = db.execute("SELECT * FROM ani_rss_action WHERE idempotency_key=?", (idempotency,)).fetchone()
        expected_work = db.execute("SELECT bgm_id FROM anime_work WHERE id=?", (anime_id,)).fetchone()
        actual_bgm_id = int(expected_work[0]) if expected_work else None
        if expected_bgm_id is not None and actual_bgm_id != expected_bgm_id:
            raise ValueError("catalog_identity_changed")
        expected_bgm_id = actual_bgm_id
        if prior and prior["state"] == "submitted":
            remote_id = str(prior["remote_id"] or "")
            if kind == "collection":
                return {"actionId": prior["action_id"], "state": "submitted", "remoteId": remote_id, "idempotent": True}
            existing = next((item for item in _client(config).subscriptions() if str(item.get("id") or "") == remote_id), None)
            if existing and _subscription_matches_resource(existing, payload):
                return {"actionId": prior["action_id"], "state": "submitted", "remoteId": remote_id, "idempotent": True}
            db.execute("UPDATE ani_rss_action SET state='remote_missing',updated_at=? WHERE idempotency_key=?",
                       (utcnow(), idempotency)); db.commit()
    client = _client(config); action_id = uuid.uuid4().hex; stamp = utcnow()
    try:
        ani = client.call("rssToAni", body={"url": payload["rss"], "type": payload.get("type", "mikan"),
                                             "bgmUrl": payload.get("bgmUrl"), "subgroup": payload.get("subgroup"),
                                             "enable": True}, timeout=90)
        if not isinstance(ani, dict):
            raise RuntimeError("Ani-RSS did not return a subscription object")
        converted_bgm_id = _bgm_id(ani.get("bgmUrl"))
        if converted_bgm_id and expected_bgm_id and converted_bgm_id != expected_bgm_id:
            raise ValueError("Ani-RSS subscription identifies a different work")
        remote_id = str(ani.get("id") or "")
        existing = {str(item.get("id")): item for item in client.subscriptions()}
        same = next((item for item in existing.values() if str(item.get("url") or "") == str(ani.get("url") or "")), None)
        if same is None and kind == "follow":
            # Ani-RSS permits one title/season subscription. Different subtitle
            # groups can have different RSS URLs for the same identified work.
            bgm_id = _bgm_id(ani.get("bgmUrl"))
            if bgm_id:
                same = next((item for item in existing.values()
                             if _bgm_id(item.get("bgmUrl")) == bgm_id
                             and item.get("season") == ani.get("season")), None)
        if same and kind == "follow":
            existing_bgm_id = _bgm_id(same.get('bgmUrl'))
            if existing_bgm_id and expected_bgm_id and existing_bgm_id != expected_bgm_id:
                raise ValueError('Ani-RSS subscription identifies a different work')
            if create_only:
                return {"state": "existing", "remoteId": str(same.get("id") or ""), "idempotent": True}
            remote_id = str(same.get("id"))
            desired = {**same, "url": ani.get("url") or payload["rss"],
                       "subgroup": payload.get("subgroup"), "enable": True}
            if payload.get("variantPatterns"):
                desired["match"] = payload["variantPatterns"]
                # Backup feeds can belong to another publisher. An explicit
                # version choice uses this feed only; global rules stay intact.
                desired["standbyRssList"] = []
            if not _subscription_matches_resource(same, payload):
                client.call("setAni", params={"move": "false"}, body=desired, timeout=90)
                confirmed = next((item for item in client.subscriptions() if str(item.get("id")) == remote_id), None)
                if not confirmed or not _subscription_matches_resource(confirmed, payload):
                    raise RuntimeError("Ani-RSS did not confirm the selected resource version")
            state_value = "submitted"
        elif kind == "follow":
            ani["enable"] = True
            if payload.get("variantPatterns"):
                ani["match"] = payload["variantPatterns"]
                ani["standbyRssList"] = []
            client.call("addAni", body=ani, timeout=90)
            confirmed = next((item for item in client.subscriptions() if str(item.get("id")) == remote_id), None)
            if not confirmed or not _subscription_matches_resource(confirmed, payload):
                raise RuntimeError("Ani-RSS did not confirm the selected resource version")
            state_value = "submitted"
        else:
            destination = client.call("downloadPath", body=ani)
            if not isinstance(destination, dict) or not str(destination.get("downloadPath") or "").strip():
                raise RuntimeError("Ani-RSS did not return a collection download path")
            ani["customDownloadPath"] = True
            ani["customDownloadPathTemplate"] = str(destination["downloadPath"])
            torrent_url = str(payload.get("torrentUrl") or "")
            parsed = urllib.parse.urlparse(torrent_url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError("invalid Ani-RSS collection torrent URL")
            request = urllib.request.Request(torrent_url, headers={"User-Agent": f"AnimeMachine/{__version__}"})
            with tls_support.urlopen(request, timeout=90, max_bytes=16 * 1024 * 1024) as response:
                torrent = response.read(16 * 1024 * 1024 + 1)
            if len(torrent) > 16 * 1024 * 1024:
                raise ValueError("Ani-RSS collection torrent exceeds the safety limit")
            client.call("startCollection", body={"torrent": base64.b64encode(torrent).decode("ascii"), "ani": ani}, timeout=180)
            state_value = "submitted"
        evidence = {"provider": "ani-rss", "resourceKind": kind, "credentialStored": False}
        if kind == "follow" and same is None:
            current = dt.datetime.now(dt.timezone.utc)
            evidence["mediaProbe"] = {
                "state": "pending", "attempts": 0,
                "nextAt": (current + dt.timedelta(seconds=_NEW_MEDIA_DELAYS[0])).isoformat(),
                "expiresAt": (current + dt.timedelta(seconds=_NEW_MEDIA_WINDOW_SECONDS)).isoformat(),
                "endpoint": _settings(config)["endpoint"],
                "fingerprint": _credential_fingerprint(_secret(), _settings(config)["endpoint"]),
            }
        with contextlib.closing(sqlite3.connect(db_path, timeout=60)) as db, db:
            migrate(db); db.execute("INSERT OR REPLACE INTO ani_rss_action VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (action_id, idempotency, anime_id, resource_id, remote_id or None, kind, state_value,
                 stamp, utcnow(), None, json.dumps(evidence, separators=(",", ":"))))
        if kind == "follow":
            try:
                sync(db_path, config, media_remote_ids={remote_id})
            except (OSError, ValueError, RuntimeError, urllib.error.URLError, httpx.HTTPError):
                # The remote add has succeeded; an optional status refresh must
                # not turn it into a failed action or cause a duplicate add.
                pass
        return {"actionId": action_id, "state": state_value, "remoteId": remote_id or None, "idempotent": False}
    except Exception as exc:
        with contextlib.closing(sqlite3.connect(db_path, timeout=60)) as db, db:
            migrate(db); db.execute("INSERT OR REPLACE INTO ani_rss_action VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (action_id, idempotency, anime_id, resource_id, None, kind, "failed", stamp, utcnow(),
                 f"{type(exc).__name__}: {exc}", json.dumps({"provider": "ani-rss"})))
        raise


def set_subscription_enabled(db_path: Path, remote_id: str, config: dict[str, Any], *, enabled: bool) -> dict[str, Any]:
    """Change only the exact subscription through Ani-RSS's supported API."""
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be a boolean")
    with contextlib.closing(sqlite3.connect(db_path)) as db:
        migrate(db)
        if not db.execute("SELECT 1 FROM ani_rss_subscription WHERE remote_id=? AND deleted_at IS NULL", (remote_id,)).fetchone():
            raise ValueError("managed Ani-RSS subscription not found")
    client = _client(config)
    client.call("batchEnable", params={"value": str(enabled).lower()}, body=[remote_id])
    remote = next((item for item in client.subscriptions() if str(item.get("id")) == remote_id), None)
    if remote is None or remote.get("enable") is not enabled:
        raise RuntimeError("Ani-RSS did not confirm subscription state")
    result = sync(db_path, config)
    with contextlib.closing(sqlite3.connect(db_path, timeout=60)) as db, db:
        db.execute("UPDATE ani_rss_subscription SET enabled=?,remote_state=? WHERE remote_id=? AND deleted_at IS NULL",
                   (int(enabled), "enabled" if enabled else "paused", remote_id))
    return {**result, "remoteId": remote_id, "enabled": enabled, "confirmed": True}


def delete_subscription(db_path: Path, remote_id: str, config: dict[str, Any], *, delete_files: bool = False) -> dict[str, Any]:
    """Delete one exact remote subscription; never broad-match or delete another item."""
    with contextlib.closing(sqlite3.connect(db_path)) as db:
        migrate(db); row = db.execute("SELECT remote_id,title FROM ani_rss_subscription WHERE remote_id=? AND deleted_at IS NULL", (remote_id,)).fetchone()
        if not row:
            raise ValueError("managed Ani-RSS subscription not found")
    client = _client(config)
    client.call("deleteAni", params={"deleteFiles": str(bool(delete_files)).lower()}, body=[remote_id], timeout=90)
    remaining = {str(item.get("id") or "") for item in client.subscriptions()}
    if remote_id in remaining:
        raise RuntimeError("Ani-RSS did not confirm subscription deletion")
    result = sync(db_path, config)
    stamp = utcnow()
    with contextlib.closing(sqlite3.connect(db_path, timeout=60)) as db, db:
        migrate(db)
        db.execute("UPDATE ani_rss_subscription SET remote_state='deleted',deleted_at=?,missed_successful_syncs=0 WHERE remote_id=?",
                   (stamp, remote_id))
        db.execute("DELETE FROM ani_rss_episode_state WHERE remote_id=?", (remote_id,))
    return {**result, "deleted": True, "remoteId": remote_id, "deleteFiles": bool(delete_files)}


def media_source(config: dict[str, Any]) -> dict[str, Any]:
    settings = _settings(config)
    path = settings["mediaPath"]
    return {"id": "ani-rss-media", "kind": "ani-rss", "enabled": bool(path),
            "path": path, "readOnly": True, "scanMinutes": settings["syncMinutes"]}


def partition_plan(db_path: Path, request: dict[str, Any], config: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Route each selected work to qBittorrent or Ani-RSS without duplicates."""
    requested = sorted({int(value) for value in request.get("animeIds", [])})
    explicit_local = {int(key): str(value).casefold() for key, value in (request.get("torrentSelections") or {}).items()}
    explicit_resource = {int(key): str(value) for key, value in (request.get("resourceSelections") or {}).items()}
    routing_mode = str(request.get("routingMode") or "default").strip().casefold()
    if routing_mode not in {"default", "ani-rss", "torrent"}:
        raise ValueError("routingMode must be default, ani-rss, or torrent")
    current_state = state(db_path, config)
    remote_available = state_available(current_state)
    mode = str(current_state.get("effective_mode") or current_state.get("effectiveMode") or "manual")
    local_ids: list[int] = []; remote_jobs: list[dict[str, Any]] = []; skipped_works: list[dict[str, Any]] = []
    for requested_id in requested:
        with contextlib.closing(sqlite3.connect(db_path, timeout=60)) as db:
            db.row_factory = sqlite3.Row; migrate(db)
            owner = runtime_catalog.physical_anime_id(db, requested_id)
            region_enabled = _work_region_enabled(db, owner, config)
            remote_token = explicit_resource.get(requested_id) or explicit_resource.get(owner)
            local_token = explicit_local.get(requested_id) or explicit_local.get(owner)
            if remote_token and routing_mode != "torrent" and region_enabled and remote_available:
                override = manual_policy_override(request, (requested_id, owner), f"ani-rss:{remote_token}")
                remote, _ = _load_resource(db_path, remote_token, config, policy_override=override)
                if int(remote["anime_id"]) not in {requested_id, owner}:
                    raise ValueError("Ani-RSS selection belongs to a different work")
                if not remote and routing_mode == "default":
                    raise ValueError(f"Ani-RSS selection for anime {requested_id} is unavailable")
                if remote:
                    remote_jobs.append({**_remote_plan_job(remote), "requestedAnimeId": requested_id,
                                        "policyOverride": not bool(remote["eligible"])}); continue
            local: list[dict[str, Any]] = []
            if routing_mode != "ani-rss":
                local = [item for item in runtime_catalog.torrents_for_anime(db, owner, config, include_pending=bool(local_token))
                         if (not item.get("targetPending") or item["infoHash"] == local_token) and (item["eligible"] or (
                             item.get("canOverride") and item["infoHash"] == local_token and
                             manual_policy_override(request, (requested_id, owner), f"torrent:{local_token}")))]
            if routing_mode == "torrent":
                if local:
                    local_ids.append(requested_id)
                else:
                    row = db.execute("SELECT id,title_ja,title_zh_hans,title_en FROM anime_work WHERE id=?", (requested_id,)).fetchone()
                    skipped_works.append(dict(row) if row else {"id": requested_id})
                continue
            if local_token and routing_mode == "default":
                local_ids.append(requested_id); continue
            has_local_collection = any(item.get("collection") for item in local)
            choose_remote = remote_available and region_enabled and (routing_mode == "ani-rss" or ((mode == "prefer" and not has_local_collection)
                                                           or (mode == "fallback" and not local)))
            remote: dict[str, Any] | None = None
            if choose_remote:
                remote = _best_resource(db_path, requested_id, owner, config)
        if choose_remote and not remote:
            # Automatic queries are allowed only after a healthy connection
            # has made the configured mode effective. If Ani-RSS disappears
            # between the last healthy snapshot and this user action, keep the
            # request on AnimeMachine's own resource path instead of surfacing
            # an optional-integration transport failure.
            try:
                search(db_path, owner, config)
            except (OSError, RuntimeError, urllib.error.URLError, httpx.RequestError):
                remote_available = False
                choose_remote = False
            if choose_remote:
                remote = _best_resource(db_path, requested_id, owner, config)
        if remote:
            remote_jobs.append({**_remote_plan_job(remote), "requestedAnimeId": requested_id})
        elif routing_mode == "ani-rss":
            with contextlib.closing(sqlite3.connect(db_path, timeout=60)) as db:
                db.row_factory = sqlite3.Row
                local = [item for item in runtime_catalog.torrents_for_anime(db, owner, config) if item["eligible"]]
                if local:
                    local_ids.append(requested_id)
                else:
                    row = db.execute("SELECT id,title_ja,title_zh_hans,title_en FROM anime_work WHERE id=?", (requested_id,)).fetchone()
                    skipped_works.append(dict(row) if row else {"id": requested_id})
        elif local:
            local_ids.append(requested_id)
        else:
            raise ValueError(f"anime {requested_id} has no eligible local or Ani-RSS resource")
    local_request = {**request, "animeIds": local_ids}
    local_request["_skippedWorks"] = skipped_works
    return local_request, remote_jobs


def _best_resource(db_path: Path, requested_id: int, owner: int, config: dict[str, Any]) -> dict[str, Any] | None:
    for anime_id in dict.fromkeys((requested_id, owner)):
        for item in resources(db_path, anime_id, config):
            if item["eligible"]:
                return _load_resource(db_path, item["resourceId"], config)[0]
    return None


def _remote_plan_job(row: Any) -> dict[str, Any]:
    payload = json.loads(row['payload_json'])
    version = payload.get('releaseVariant') or {}
    parts = [version.get('platform'), version.get('subtitle') if version.get('subtitle') != 'Unknown' else '',
             f"{row['resolution']}p" if row['resolution'] else '', version.get('codec'), version.get('container')]
    title = ' · '.join([row['title'], *(str(value) for value in parts if value)])
    return {"provider": "ani-rss", "resourceId": row["resource_id"], "animeId": int(row["anime_id"]),
            "resourceKind": row["resource_kind"], "resourceGroup": row["resource_group"],
            "title": title, "selectedBytes": int(row["total_bytes"] or 0),
            "state": "preview"}


def attach_plan(db_path: Path, plan: dict[str, Any] | None, request: dict[str, Any],
                remote_jobs: list[dict[str, Any]], plan_dir: Path | None = None) -> dict[str, Any]:
    """Persist Ani-RSS jobs in the existing immutable preview-plan contract."""
    if not remote_jobs:
        if plan is None:
            return {"planId": "", "state": "preview", "approved": False, "jobs": [],
                    "aniRssJobs": [], "assessments": [], "totalBytes": 0, "taskCount": 0,
                    "workCount": len({int(value) for value in request.get("animeIds", [])})}
        plan.setdefault("aniRssJobs", [])
        return plan
    stamp = utcnow(); remote_bytes = sum(int(job.get("selectedBytes") or 0) for job in remote_jobs)
    with contextlib.closing(sqlite3.connect(db_path, timeout=60)) as db, db:
        db.row_factory = sqlite3.Row; migrate(db)
        if plan is None:
            plan_id = uuid.uuid4().hex
            payload = {"schemaVersion": "1.2", "approved": False, "planId": plan_id,
                       "jobs": [], "aniRssJobs": remote_jobs, "assessments": []}
            db.execute("INSERT INTO download_plan VALUES(?,?,?,?,?,?,?,?,?,?,NULL)",
                       (plan_id, "preview", 0, json.dumps(request, ensure_ascii=False),
                        json.dumps(payload, ensure_ascii=False), remote_bytes, len(remote_jobs),
                        len({int(value) for value in request.get("animeIds", [])}), stamp, stamp))
            plan = {"planId": plan_id, "state": "preview", "approved": False, "jobs": [],
                    "assessments": [], "totalBytes": remote_bytes, "taskCount": len(remote_jobs),
                    "workCount": len({int(value) for value in request.get("animeIds", [])})}
        else:
            row = db.execute("SELECT plan_json,total_bytes,task_count FROM download_plan WHERE plan_id=? AND state='preview'",
                             (plan["planId"],)).fetchone()
            if not row:
                raise ValueError("local preview plan disappeared before Ani-RSS merge")
            payload = json.loads(row["plan_json"]); payload["schemaVersion"] = "1.2"; payload["aniRssJobs"] = remote_jobs
            db.execute("UPDATE download_plan SET plan_json=?,total_bytes=?,task_count=?,updated_at=? WHERE plan_id=?",
                       (json.dumps(payload, ensure_ascii=False), int(row["total_bytes"]) + remote_bytes,
                        int(row["task_count"]) + len(remote_jobs), stamp, plan["planId"]))
            plan["totalBytes"] = int(plan.get("totalBytes") or 0) + remote_bytes
            plan["taskCount"] = int(plan.get("taskCount") or 0) + len(remote_jobs)
        plan["aniRssJobs"] = remote_jobs
        if plan_dir:
            plan_dir.mkdir(parents=True, exist_ok=True)
            current = db.execute("SELECT plan_json FROM download_plan WHERE plan_id=?", (plan["planId"],)).fetchone()
            (plan_dir / f"{plan['planId']}.json").write_text(json.dumps(json.loads(current[0]), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return plan
