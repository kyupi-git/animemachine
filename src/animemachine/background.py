"""Persistent, provider-neutral due times and leases for background I/O.

Publication evidence and task execution live outside the replaceable Catalog.
No network call or media filesystem operation runs inside a DB transaction.
"""
from __future__ import annotations

import calendar
import contextlib
import dataclasses
import datetime as dt
import json
import math
import os
import sqlite3
import time
import uuid
import functools
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Iterator

UTC = dt.timezone.utc
HOUR = 3600
DAY = 24 * HOUR
WEEK = 7 * DAY
RETRY_DELAYS=(60,300,900,3600)


class SearchDeferred(RuntimeError):
    """A background search yielded to foreground work or its lease expired."""

    def __init__(self):
        super().__init__('resource_search_deferred')


def database_busy(error: BaseException) -> bool:
    return isinstance(error, sqlite3.OperationalError) and (
        getattr(error, 'sqlite_errorcode', 0) & 255 in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
        or str(error).casefold() in {'database is locked', 'database table is locked'})


def retry_delay(failures: int) -> int:
    return RETRY_DELAYS[max(0,min(failures-1,len(RETRY_DELAYS)-1))]


def instant(value: Any) -> float | None:
    try:
        if isinstance(value, str):
            parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
            result = parsed.replace(tzinfo=UTC).timestamp() if parsed.tzinfo is None else parsed.timestamp()
        else:
            result = float(value)
        return result if math.isfinite(result) and result > 0 else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def date_value(value: str) -> dt.date | None:
    try:
        return dt.date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def publication_instant(value: Any) -> float | None:
    """Accept source timestamps with an explicit timezone; never guess one."""
    if isinstance(value, str):
        try:
            try:
                parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
            except ValueError:
                parsed = parsedate_to_datetime(value)
            return instant(parsed.timestamp()) if parsed.tzinfo is not None else None
        except (TypeError, ValueError, OverflowError, OSError):
            return None
    return instant(value) if type(value) in {int, float} else None


def add_months(date: dt.date, months: int) -> dt.date:
    year, month = divmod(date.year * 12 + date.month - 1 + months, 12)
    return dt.date(year, month + 1, min(date.day, calendar.monthrange(year, month + 1)[1]))


@dataclasses.dataclass(frozen=True)
class Work:
    bgm_id: int
    media: str = 'tv'
    premiere: str = ''
    total: int = 0
    subscribed: bool = False
    continuous: bool = False
    interested: bool = False
    selected_episode: int | None = None
    release_at: float | None = None
    ended: bool = False
    complete: bool = False
    pending_extras: bool = False
    utc_offset_minutes: int = 540
    excluded: bool = False


@dataclasses.dataclass(frozen=True)
class Decision:
    mode: str
    reason: str
    due_at: float | None
    deadline: float | None = None

    def due(self, now: float) -> bool:
        return self.due_at is not None and self.due_at <= now and (self.deadline is None or now < self.deadline)


def _slot(start: float, interval: float, last: float | None, now: float, end: float | None = None) -> float:
    first = start if last is None or last < start else start + (math.floor((last - start) / interval) + 1) * interval
    # A resumed process executes at most one current slot, never replays a backlog.
    current_slot = start + max(0, math.floor((now - start) / interval)) * interval
    result = max(first, current_slot)
    return min(result, end) if end is not None else result


def _weekly(anchor: float, last: float | None, now: float, *, ending: bool = False) -> Decision:
    start = anchor + 165 * HOUR
    if ending:
        second = start + WEEK
        if now >= second + 48 * HOUR:
            base = max(second + 48 * HOUR, last or 0)
            return Decision('collection', 'season_over', base + WEEK)
        if start + 48 * HOUR <= now < second:
            return Decision('serial', 'end_guard_gap', second, second + 48 * HOUR)
        if now >= second:
            end = second + 48 * HOUR
            return Decision('serial', 'end_guard_second', _slot(second, 8 * HOUR, last, now, end), end)
    else:
        start += max(0, math.floor((now - start) / WEEK)) * WEEK
    phase = now - start
    if phase < 0:
        return Decision('serial', 'weekly_wait', start, start + (48 * HOUR if ending else WEEK))
    if phase < 6 * HOUR:
        stage, interval, end = start, .5 * HOUR, start + 6 * HOUR
    elif phase < DAY:
        stage, interval, end = start + 6 * HOUR, 4 * HOUR, start + DAY
    else:
        stage, interval = start + DAY, 12 * HOUR
        end = start + (48 * HOUR if ending else WEEK)
    deadline = start + 48 * HOUR if ending else start + WEEK
    return Decision('serial', 'end_guard_first' if ending else 'weekly', _slot(stage, interval, last, now, end), deadline)


def decide(work: Work, evidence: dict[str, Any], *, now: float, last: float | None = None) -> Decision:
    """Pure scheduling policy; all boundaries use UTC instants/calendar dates."""
    if work.excluded:
        return Decision('excluded', 'content_excluded', None)
    zone = dt.timezone(dt.timedelta(minutes=work.utc_offset_minutes))
    today = dt.datetime.fromtimestamp(now, zone).date()
    premiere = date_value(work.premiere)
    publication = instant(evidence.get('published'))
    latest = int(evidence.get('episode') or 0)
    if work.media == 'movie':
        if work.complete and not work.pending_extras and not work.interested:
            return Decision('movie', 'target_complete', None)
        interval = 72 * HOUR
        if premiere:
            known_release_pending = work.release_at is not None and now < work.release_at + 7 * DAY
            if (today > add_months(premiere, 36) and not work.interested and not work.subscribed
                    and not work.pending_extras and not known_release_pending):
                return Decision('movie', 'observation_complete', None)
            if today < premiere:
                return Decision('movie', 'premiere_wait', dt.datetime.combine(premiere, dt.time(), zone).timestamp())
            if today >= add_months(premiere, 12):
                interval = WEEK
            elif today >= add_months(premiere, 5):
                interval = DAY
        release = work.release_at
        if release is not None and now < release:
            interval = max(interval, 72 * HOUR)
            return Decision('movie', 'release_wait', min((last + interval) if last else now, release))
        if release is not None and now < release + 7 * DAY:
            return Decision('movie', 'release_window', _slot(release, DAY, last, now), release + 7 * DAY)
        return Decision('movie', 'release_age', last + interval if last else now)
    if (work.ended and work.complete and not work.pending_extras and not work.interested
            and premiere and today > add_months(premiere, 24)):
        return Decision('collection', 'confirmed_complete', None)
    plans = []
    if publication and latest and work.selected_episode is not None and work.selected_episode < latest:
        interval = 2 * HOUR if now < publication + 48 * HOUR else 12 * HOUR
        plans.append(Decision('serial', 'selected_group_pending', last + interval if last else now))
    if work.media == 'tv' and publication and not work.ended:
        ending = None if work.continuous else instant(evidence.get('end_anchor'))
        if not ending and not work.continuous and work.total and latest >= work.total:
            ending = publication
        if ending:
            plans.append(_weekly(ending, last, now, ending=True))
        elif work.continuous and now > publication + 35 * DAY:
            # A long-running show's hiatus is not evidence of its final episode.
            # Retain the verified identity without replaying weekly peak windows.
            plans.append(Decision('serial', 'continuous_break', last + WEEK if last else now))
        elif evidence.get('weekly', True):
            anchors = [instant(evidence.get(key)) for key in ('anchor', 'candidate')]
            plans.extend(_weekly(anchor, last, now) for anchor in anchors if anchor)
        else:
            plans.append(Decision('serial', 'irregular', last + DAY if last else now))
    if not plans:
        if work.ended or (premiere and today >= add_months(premiere, 24) and not work.subscribed):
            interval, mode, reason = WEEK, 'collection', 'collection'
        elif work.media == 'tv':
            interval, mode, reason = 12 * HOUR, 'serial', 'first_episode'
            if premiere and today == premiere:
                start = dt.datetime.combine(premiere, dt.time(), zone).timestamp()
                phase = now - start
                step = .5 * HOUR if phase < 6 * HOUR else 4 * HOUR if phase < DAY else 12 * HOUR
                plans.append(Decision(mode, reason, _slot(start, step, last, now), start + DAY))
        else:
            interval, mode, reason = DAY, 'collection', 'irregular'
        if not plans:
            plans.append(Decision(mode, reason, last + interval if last else now))
    return min(plans, key=lambda item: float('inf') if item.due_at is None else item.due_at)


def observe(evidence: dict[str, Any], episode: int, published: float | None, work: Work, *, now: float) -> dict[str, Any]:
    """Only a verified newly published main episode can move a weekly clock."""
    result = dict(evidence)
    prior = int(result.get('episode') or 0)
    if episode <= 0 or episode < prior or (episode == prior and result.get('published')):
        return result
    if published is None or published > now + 60:
        result['episode'] = max(prior, episode)
        return result
    if episode == prior and result.get('published'):
        return result
    old = instant(result.get('published'))
    if old and published < old:
        result['episode'] = max(prior, episode)
        return result
    anchor = instant(result.get('anchor'))
    candidate = instant(result.get('candidate'))

    def hit(base: float | None) -> bool:
        if base is None:
            return False
        weeks = max(1, round((published - base) / WEEK))
        return base + weeks * WEEK - 3 * HOUR <= published <= base + weeks * WEEK + 3 * HOUR

    if candidate and hit(candidate):
        result.update(anchor=published, candidate=None, weekly=True,weekly_hits=2)
    elif hit(anchor):
        result.update(anchor=published, candidate=None, weekly=True,weekly_hits=min(2,int(result.get('weekly_hits',1))+1))
    elif anchor:
        result['candidate'] = published
    else:
        result['anchor'] = published
        result['weekly_hits']=1
    # A batch is one observation, not two successful weekly confirmations.
    if old and published > old and published - old < 120 * HOUR:
        result['weekly'] = False
        result['weekly_hits']=0
    result.update(episode=max(prior, episode), published=published)
    if work.total >= 100 and result.get('weekly_hits', 0) >= 2 and published >= now - 35 * DAY:
        result['continuous_verified'] = True
    if episode > prior:
        result.pop('end_anchor', None)
    if work.total and episode >= work.total and not work.continuous:
        result.setdefault('end_anchor', published)
    return result


class Store:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(self.connect()) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''CREATE TABLE IF NOT EXISTS io_publication(
                bgm_id INTEGER PRIMARY KEY,evidence_json TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS io_schedule(
                task_key TEXT PRIMARY KEY,work_json TEXT NOT NULL DEFAULT '{}',
                last_attempt REAL,last_success REAL,failures INTEGER NOT NULL DEFAULT 0,retry_at REAL NOT NULL DEFAULT 0,
                lease TEXT,lease_until REAL NOT NULL DEFAULT 0,mode TEXT,reason TEXT,next_due REAL,deadline REAL,error TEXT);
                CREATE INDEX IF NOT EXISTS ix_io_schedule_due ON io_schedule(next_due,lease_until);
                CREATE TABLE IF NOT EXISTS io_directory(
                path_key TEXT PRIMARY KEY,identity_json TEXT NOT NULL,entries_json TEXT NOT NULL,verified_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS io_pending(
                event_key TEXT PRIMARY KEY,payload_json TEXT NOT NULL,revision TEXT NOT NULL,
                requested_at REAL NOT NULL,retry_at REAL NOT NULL DEFAULT 0,failures INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS io_provider(
                provider_key TEXT PRIMARY KEY,lease TEXT,lease_until REAL NOT NULL DEFAULT 0,next_at REAL NOT NULL DEFAULT 0);''')

    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _evidence(db: sqlite3.Connection, key: str, work: Work | None = None) -> dict[str, Any]:
        if work is None:
            task = db.execute('SELECT work_json FROM io_schedule WHERE task_key=?', (key,)).fetchone()
            if task is None:
                return {}
            bgm_id = json.loads(task[0]).get('bgm_id')
        else:
            bgm_id = work.bgm_id
        row = db.execute('SELECT evidence_json FROM io_publication WHERE bgm_id=?', (bgm_id,)).fetchone()
        return json.loads(row[0]) if row else {}

    def evidence(self, key: str) -> dict[str, Any]:
        with contextlib.closing(self.connect()) as db:
            return self._evidence(db, key)

    def publication(self,bgm_id: int) -> dict[str,Any]:
        with contextlib.closing(self.connect()) as db:
            row=db.execute('SELECT evidence_json FROM io_publication WHERE bgm_id=?',(bgm_id,)).fetchone()
        return json.loads(row[0]) if row else {}

    def directory(self, key: str) -> dict[str, Any] | None:
        with contextlib.closing(self.connect()) as db:
            row = db.execute('SELECT * FROM io_directory WHERE path_key=?', (key,)).fetchone()
        return dict(row) if row else None

    def save_directory(self, key: str, identity: list[Any], entries: list[dict[str, Any]], now: float) -> None:
        with contextlib.closing(self.connect()) as db, db:
            db.execute('INSERT OR REPLACE INTO io_directory VALUES(?,?,?,?)',
                       (key, json.dumps(identity), json.dumps(entries, ensure_ascii=False), now))

    def enqueue(self, key: str, payload: dict[str, Any]) -> None:
        with contextlib.closing(self.connect()) as db, db:
            db.execute('INSERT OR REPLACE INTO io_pending VALUES(?,?,?,?,0,0)',
                       (key, json.dumps(payload), uuid.uuid4().hex, time.time()))

    def pending(self, prefix: str, *, now: float | None = None, limit: int = 5) -> list[dict[str, Any]]:
        now = time.time() if now is None else now
        with contextlib.closing(self.connect()) as db:
            rows = db.execute('''SELECT * FROM io_pending WHERE substr(event_key,1,?)=?
                AND (retry_at<=? OR retry_at>?) ORDER BY requested_at,event_key LIMIT ?''',
                (len(prefix), prefix, now, now + RETRY_DELAYS[-1] + 60, limit)).fetchall()
        return [{**dict(row), 'payload': json.loads(row['payload_json'])} for row in rows]

    def settle(self, key: str, revision: str, *, retry: bool = False, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with contextlib.closing(self.connect()) as db, db:
            if retry:
                row = db.execute('SELECT failures FROM io_pending WHERE event_key=? AND revision=?', (key, revision)).fetchone()
                if row:
                    db.execute('UPDATE io_pending SET failures=failures+1,retry_at=? WHERE event_key=? AND revision=?',
                               (now + retry_delay(row[0] + 1), key, revision))
            else:
                db.execute('DELETE FROM io_pending WHERE event_key=? AND revision=?', (key, revision))

    def claim_provider(self, key: str, *, automatic: bool = True, now: float | None = None) -> tuple[str | None, float]:
        now = time.time() if now is None else now
        with contextlib.closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM io_provider WHERE provider_key=?', (key,)).fetchone()
            if row:
                delay = row['lease_until'] - now if now < row['lease_until'] <= now + 180 else 0
                if automatic and now < row['next_at'] <= now + 4:
                    delay = max(delay, row['next_at'] - now)
                if delay:
                    return None, delay
            token = uuid.uuid4().hex
            db.execute('INSERT OR REPLACE INTO io_provider VALUES(?,?,?,0)', (key, token, now + 180))
        return token, 0

    def release_provider(self, key: str, token: str, *, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with contextlib.closing(self.connect()) as db, db:
            db.execute('UPDATE io_provider SET lease=NULL,lease_until=0,next_at=? WHERE provider_key=? AND lease=?',
                       (now + 3, key, token))

    @contextlib.contextmanager
    def provider(self, key: str, *, automatic: bool = True,
                 can_continue: Callable[[], bool] = lambda: True) -> Iterator[None]:
        while True:
            if not can_continue():
                raise SearchDeferred()
            token, delay = self.claim_provider(key, automatic=automatic)
            if token:
                break
            time.sleep(min(.25, delay))
        try:
            if not can_continue():
                raise SearchDeferred()
            yield
        finally:
            self.release_provider(key, token)

    @staticmethod
    def _plan(work: Work, evidence: dict[str, Any], row: Any, now: float) -> Decision:
        last = row['last_attempt'] if row else None
        if last is not None and last > now + 60:
            last = None
        plan = decide(work, evidence, now=now, last=last)
        if row and plan.due_at is not None:
            due=plan.due_at
            if row['failures'] and plan.reason not in {'weekly_wait','end_guard_gap','season_over','release_wait','premiere_wait'}:
                due=min(due,row['retry_at'])
            # A backwards wall-clock correction must not leave an apparently
            # years-long lease. The prior worker rejects that lease as well.
            retry=row['retry_at'] if row['retry_at']<=now+RETRY_DELAYS[-1]+60 else 0
            lease=row['lease_until'] if row['lease_until']<=now+1860 else 0
            delay = max(retry,lease)
            plan = dataclasses.replace(plan, due_at=max(due,delay))
        return plan

    def decision(self, key: str, work: Work, *, now: float | None = None) -> Decision:
        now = time.time() if now is None else now
        with contextlib.closing(self.connect()) as db:
            row = db.execute('SELECT * FROM io_schedule WHERE task_key=?', (key,)).fetchone()
            evidence = self._evidence(db, key, work)
        return self._plan(work, evidence, row, now)

    def observe(self, key: str, work: Work, episode: int, published: float | None, *, now: float | None = None):
        if work.excluded:
            return
        now = time.time() if now is None else now
        with contextlib.closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            old = self._evidence(db, key, work)
            evidence = observe(old, episode, published, work, now=now)
            db.execute('INSERT OR IGNORE INTO io_schedule(task_key,work_json) VALUES(?,?)',
                       (key, json.dumps(dataclasses.asdict(work))))
            if evidence != old:
                db.execute('''INSERT INTO io_publication VALUES(?,?) ON CONFLICT(bgm_id)
                    DO UPDATE SET evidence_json=excluded.evidence_json''', (work.bgm_id, json.dumps(evidence)))

    def claim(self, key: str, work: Work, *, manual: bool = False, now: float | None = None) -> str | None:
        if work.excluded:
            return None
        now = time.time() if now is None else now
        with contextlib.closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM io_schedule WHERE task_key=?', (key,)).fetchone()
            if row and now < row['lease_until'] <= now+1860:
                return None
            plan = self._plan(work, self._evidence(db, key, work), row, now)
            if not manual and (not plan.due(now) or (row and now<row['retry_at']<=now+RETRY_DELAYS[-1]+60)):
                return None
            token = uuid.uuid4().hex
            db.execute('''INSERT INTO io_schedule(task_key,work_json,last_attempt,lease,lease_until,mode,reason,next_due,deadline)
                VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(task_key) DO UPDATE SET
                work_json=excluded.work_json,last_attempt=excluded.last_attempt,lease=excluded.lease,
                lease_until=excluded.lease_until,mode=excluded.mode,reason=excluded.reason,
                next_due=excluded.next_due,deadline=excluded.deadline''',
                       (key, json.dumps(dataclasses.asdict(work)), now, token, now + 1800,
                        plan.mode, 'manual' if manual else plan.reason, plan.due_at, None if manual else plan.deadline))
        return token

    def valid(self, key: str, token: str, *, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with contextlib.closing(self.connect()) as db:
            row = db.execute('SELECT lease,lease_until,deadline FROM io_schedule WHERE task_key=?', (key,)).fetchone()
        return bool(row and row['lease'] == token and now < row['lease_until'] <= now+1860
                    and (row['deadline'] is None or now < row['deadline']))

    def finish(self, key: str, token: str, *, error: str | None = None, now: float | None = None):
        now = time.time() if now is None else now
        with contextlib.closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM io_schedule WHERE task_key=? AND lease=?', (key, token)).fetchone()
            if row is None:
                return
            failures = row['failures'] + 1 if error else 0
            retry = now + retry_delay(failures) if error else 0
            work = Work(**json.loads(row['work_json']))
            plan = decide(work, self._evidence(db, key, work), now=now, last=row['last_attempt'])
            due = plan.due_at
            if error and due is not None and plan.reason not in {
                    'weekly_wait','end_guard_gap','season_over','release_wait','premiere_wait'}:
                due=min(due,retry)
            db.execute('''UPDATE io_schedule SET lease=NULL,lease_until=0,last_success=?,failures=?,retry_at=?,
                mode=?,reason=?,next_due=?,deadline=?,error=? WHERE task_key=? AND lease=?''',
                       (row['last_success'] if error else now, failures, retry, plan.mode, plan.reason, due,
                        plan.deadline, error, key, token))

    def snapshot(self) -> list[dict[str, Any]]:
        with contextlib.closing(self.connect()) as db:
            return [dict(row) for row in db.execute('''SELECT task_key,mode,reason,last_attempt,last_success,
                next_due,deadline,failures,retry_at,lease_until,error FROM io_schedule
                ORDER BY next_due IS NULL,next_due LIMIT 500''')]

    def exclude(self, identities: set[int]) -> None:
        """Cancel old discovery slots/leases without deleting publication/history."""
        keys = [(f'{provider}:{identity}',) for identity in identities for provider in ('ani-rss','torrent')]
        if not keys:
            return
        with contextlib.closing(self.connect()) as db, db:
            db.executemany("""UPDATE io_schedule SET mode='excluded',reason='content_excluded',
                next_due=NULL,deadline=NULL,lease=NULL,lease_until=0,retry_at=0,error=NULL
                WHERE task_key=? AND (mode<>'excluded' OR next_due IS NOT NULL OR lease IS NOT NULL)""", keys)

    def seed_attempt(self, key: str, work: Work, last: float | None) -> None:
        """Import a prior attempt once without inventing publication/cycle evidence."""
        if last is None or work.excluded:
            return
        with contextlib.closing(self.connect()) as db, db:
            db.execute('INSERT OR IGNORE INTO io_schedule(task_key,work_json,last_attempt) VALUES(?,?,?)',
                       (key,json.dumps(dataclasses.asdict(work)),last))


@functools.lru_cache(maxsize=64)
def _store(path: str) -> Store:
    return Store(Path(path))


def for_catalog(db_path: Path) -> Store:
    return _store(str(Path(os.getenv('ANM_STATE_DIR', str(db_path.parent))).absolute() / 'background.sqlite3'))


def refresh_catalog_policy(db_path: Path) -> None:
    from .torrents.content_policy import excluded_ids
    with contextlib.closing(sqlite3.connect(db_path.absolute().as_uri()+'?mode=ro',uri=True,timeout=15)) as db:
        excluded = excluded_ids(db)
        identities = {int(row[1]) for row in db.execute('SELECT id,bgm_id FROM anime_work') if int(row[0]) in excluded}
    for_catalog(db_path).exclude(identities)


def catalog_work(db_path: Path, anime_id: int, *, interested: bool = False) -> Work:
    """Build a scheduling context from indexes without opening any media path."""
    from .torrents.content_policy import blocked
    now = time.time()
    with contextlib.closing(sqlite3.connect(db_path.absolute().as_uri() + '?mode=ro', uri=True, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        row = db.execute('SELECT * FROM anime_work WHERE id=?', (anime_id,)).fetchone()
        if row is None:
            raise ValueError('anime work not found')
        value = dict(row)
        excluded = blocked(db, anime_id)
        tables = {entry[0] for entry in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        subscriptions = list(db.execute('''SELECT current_episode FROM ani_rss_subscription
            WHERE anime_id=? AND enabled=1 AND deleted_at IS NULL''', (anime_id,))) if 'ani_rss_subscription' in tables else []
        tracked = bool(db.execute("SELECT 1 FROM runtime_watch WHERE anime_id=? AND state='active' LIMIT 1", (anime_id,)).fetchone()) if 'runtime_watch' in tables else False
        complete=bool(db.execute("SELECT 1 FROM runtime_completeness WHERE anime_id=? AND state='complete'",(anime_id,)).fetchone()) if 'runtime_completeness' in tables else False
        release = None
        if 'anime_release_event' in tables:
            dates = [date_value(str(entry[0])) for entry in db.execute(
                "SELECT release_date FROM anime_release_event WHERE anime_id=? AND event_type='bd'", (anime_id,))]
            valid_dates = [date for date in dates if date is not None]
            if valid_dates:
                releases = sorted({dt.datetime.combine(date, dt.time(), dt.timezone(dt.timedelta(hours=9))).timestamp()
                                   for date in valid_dates})
                # Keep a current release window, then the next announced volume;
                # an old first volume must not hide a later BD/box-set release.
                current = [value for value in releases if value <= now < value + 7 * DAY]
                future = [value for value in releases if value > now]
                release = current[0] if current else future[0] if future else releases[-1]
    premiere = str(value.get('raw_date') or '')
    if date_value(premiere) is None:
        premiere = str(value.get('start_month') or '') + '-01'
    total = int(value.get('episode_count') or 0)
    evidence=for_catalog(db_path).publication(int(value['bgm_id']))
    published=instant(evidence.get('published'))
    continuous=bool(total>=100 and (evidence.get('continuous_verified') or
                    ((subscriptions or tracked) and int(evidence.get('weekly_hits',0))>=2
                     and published and now-35*DAY<=published<=now+60)))
    end=instant(evidence.get('end_anchor'))
    ended=bool(not continuous and end and now>=end+381*HOUR and int(evidence.get('episode') or 0)>=total>0)
    return Work(int(value['bgm_id']), media=str(value.get('media_code') or 'tv'), premiere=premiere,
                total=total, subscribed=bool(subscriptions) or tracked, excluded=excluded,
                continuous=continuous, interested=interested,ended=ended,complete=complete,
                pending_extras=bool(release and now<release+7*DAY),
                selected_episode=min((int(entry[0] or 0) for entry in subscriptions), default=None), release_at=release)
