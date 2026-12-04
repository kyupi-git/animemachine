#!/usr/bin/env python3
"""Deferred, batched metadata repair; local catalog readiness never depends on it."""
from __future__ import annotations
import contextlib, datetime as dt, json, sqlite3, time
from pathlib import Path
from typing import Any
from ..network import registry as network_registry, sources as network_sources

SCHEMA = """
CREATE TABLE IF NOT EXISTS metadata_repair_queue(
  anime_id INTEGER PRIMARY KEY REFERENCES anime_work(id) ON DELETE CASCADE,reason TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending',attempts INTEGER NOT NULL DEFAULT 0,last_error TEXT,updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS metadata_evidence(
  anime_id INTEGER NOT NULL REFERENCES anime_work(id) ON DELETE CASCADE,provider TEXT NOT NULL,
  payload_json TEXT NOT NULL,fetched_at TEXT NOT NULL,PRIMARY KEY(anime_id,provider));
"""

def utcnow() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()

def enqueue(db_path: Path) -> int:
    with contextlib.closing(sqlite3.connect(db_path, timeout=30)) as db, db:
        db.executescript(SCHEMA); stamp = utcnow(); before = db.total_changes
        db.execute("""INSERT INTO metadata_repair_queue(anime_id,reason,state,updated_at)
          SELECT id,CASE WHEN start_month IS NULL OR start_month='' THEN 'unknown_date' ELSE 'missing' END,'pending',?
          FROM anime_work WHERE start_month IS NULL OR start_month='' OR summary IS NULL OR summary=''
          ON CONFLICT(anime_id) DO UPDATE SET reason=excluded.reason,state='pending',updated_at=excluded.updated_at
          WHERE metadata_repair_queue.state='complete'""", (stamp,))
        return db.total_changes - before

def run_batch(db_path: Path, config: dict[str, Any], *, operation_lock: Any = None) -> dict[str, int]:
    policy = config.get("metadata", {}).get("onlineRepair", {})
    if not policy.get("enabled", False): return {"processed": 0, "repaired": 0, "failed": 0}
    network = config.get("metadata", {}).get("network", {})
    endpoints = list(dict.fromkeys([
        *(network.get("bangumiApiEndpoints") or []),
        *(item.base_url for item in network_registry.for_service("bangumi_api")),
        "https://api.bgm.tv",
    ]))
    limit = max(1, min(200, int(policy.get("batchSize", 50))))
    result = {"processed": 0, "repaired": 0, "failed": 0}
    with contextlib.closing(sqlite3.connect(db_path, timeout=30)) as db:
        db.row_factory = sqlite3.Row; db.executescript(SCHEMA)
        rows = db.execute("""SELECT q.*,w.bgm_id,w.summary,w.start_month,w.episode_count
          FROM metadata_repair_queue q JOIN anime_work w ON w.id=q.anime_id
          WHERE q.state IN ('pending','retry','empty') AND (q.state='empty' OR q.attempts<8)
          AND (q.state='pending' OR
            (julianday(?)-julianday(q.updated_at))*86400 >= CASE
              WHEN q.state='empty' THEN 604800 WHEN q.attempts<=1 THEN 60
              WHEN q.attempts=2 THEN 300 WHEN q.attempts=3 THEN 900 ELSE 3600 END)
          ORDER BY q.attempts,q.updated_at LIMIT ?""", (utcnow(),limit)).fetchall()
    for row in rows:
        result["processed"] += 1; stamp = utcnow()
        try:
            # Remote work must not hold the Catalog replacement lock. Open a
            # fresh connection only when publishing, and recheck stable identity.
            payload, _ = network_sources.fetch_json(
                [f"{str(base).rstrip('/')}/v0/subjects/{int(row['bgm_id'])}" for base in endpoints],
                timeout=float(network.get("probeTimeoutSeconds", 12)),
                cooldown=int(network.get("failureCooldownSeconds", 900)))
            if not isinstance(payload,dict):
                raise ValueError('metadata response is not an object')
            try:
                date=dt.date.fromisoformat(str(payload.get('date') or '')).strftime('%Y-%m')
            except ValueError:
                date=None
            summary=payload.get('summary')
            summary=summary.strip() if isinstance(summary,str) else None
            episodes=payload.get('eps')
            episodes=episodes if type(episodes) is int and 0<episodes<=100000 else None
            useful=bool((not row['summary'] and summary) or (not row['start_month'] and date)
                        or (row['episode_count'] is None and episodes is not None))
            with operation_lock or contextlib.nullcontext():
                with contextlib.closing(sqlite3.connect(db_path, timeout=30)) as db, db:
                    current = db.execute("SELECT bgm_id,summary,start_month FROM anime_work WHERE id=?", (row["anime_id"],)).fetchone()
                    if not current or current[0] != row["bgm_id"]:
                        continue
                    db.executescript(SCHEMA)
                    db.execute("INSERT OR REPLACE INTO metadata_evidence VALUES(?,?,?,?)",
                               (row["anime_id"], "bangumi", json.dumps(payload, ensure_ascii=False), stamp))
                    db.execute("""UPDATE anime_work SET summary=CASE WHEN summary IS NULL OR summary='' THEN ? ELSE summary END,
                      start_month=CASE WHEN start_month IS NULL OR start_month='' THEN ? ELSE start_month END,
                      episode_count=COALESCE(episode_count,?) WHERE id=?""",
                      (summary,date,episodes,row["anime_id"]))
                    missing_summary=not (current[1] or summary)
                    missing_date=not (current[2] or date)
                    db.execute("UPDATE metadata_repair_queue SET state=?,attempts=attempts+1,last_error=NULL,updated_at=? WHERE anime_id=?",
                               ('empty' if missing_summary or missing_date else 'complete',stamp,row['anime_id']))
            result["repaired"] += int(useful)
        except Exception as exc:
            with operation_lock or contextlib.nullcontext():
                with contextlib.closing(sqlite3.connect(db_path, timeout=30)) as db, db:
                    current = db.execute("SELECT bgm_id FROM anime_work WHERE id=?", (row["anime_id"],)).fetchone()
                    if not current or current[0] != row["bgm_id"]:
                        continue
                    db.executescript(SCHEMA)
                    db.execute("UPDATE metadata_repair_queue SET state='retry',attempts=attempts+1,last_error=?,updated_at=? WHERE anime_id=?",
                               (f"{type(exc).__name__}: {exc}"[:500], stamp, row["anime_id"]))
            result["failed"] += 1
        time.sleep(max(0.2, float(config.get("runtime", {}).get("metadataRequestDelaySeconds", 1.2))))
    return result
