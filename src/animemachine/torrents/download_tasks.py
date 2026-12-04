"""Display and start verified AnimeMachine downloads by exact task identity."""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import time
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable

from ..integrations import qbt_runtime
from ..integrations.relocation import same_path
from . import content_policy, runtime


def stored_for_anime(db: sqlite3.Connection, anime_id: int) -> list[dict[str, Any]]:
    owner = runtime.physical_anime_id(db, anime_id)
    # An older read-only catalog can serve details while its runtime overlay is being upgraded.
    columns = {row[1] for row in db.execute("PRAGMA table_info(runtime_submission)")}
    delivery = "s.delivery_state" if "delivery_state" in columns else "'unchecked'"
    return [
        {"infoHash": row[0], "title": row[1] or row[0], "state": public_state({"state": row[2]}, delivery=row[3])}
        for row in db.execute(f"""SELECT DISTINCT s.info_hash,t.info_name,s.qbt_state,{delivery}
            FROM runtime_torrent_work w JOIN runtime_submission s USING(info_hash)
            JOIN runtime_torrent t USING(info_hash)
            WHERE w.anime_id IN (?,?) AND s.qbt_state<>'missing'
            ORDER BY s.verified_at DESC,s.info_hash""", (anime_id, owner))
    ]


def public_state(row: dict[str, Any], *, delivery: str | None = None) -> str:
    state = str(row.get("state") or "").casefold()
    if state in {"error", "missingfiles", "unknown"}:
        return "error"
    if qbt_runtime.lifecycle(row) == "existing":
        if delivery == "unfiled":
            return "unfiled"
        if delivery not in {None, "verified"}:
            return "checking_library"
        return "complete"
    if state.startswith(("stopped", "paused")):
        return "paused" if (row.get("completed") or row.get("downloaded") or row.get("progress")) else "stopped"
    if state in {"queueddl", "checkingdl", "checkingresumedata", "moving", "allocating", "metadl", "forcedmetadl"}:
        return "queued"
    if state == "stalleddl":
        return "waiting"
    if state in {"downloading", "forceddl"}:
        return "downloading"
    return "unknown"


def client_for(config: dict[str, Any]):
    from .submit import Client

    if not qbt_runtime.configured(config):
        raise ValueError("qbittorrent_not_configured")
    return Client(config["components"]["downloadClient"]["endpoint"], qbt_runtime._secret(),
                  os.getenv("ANM_QBT_ALLOW_AUTH_BYPASS", "false").casefold() == "true", timeout=6)


def lookup(client, hashes: list[str]) -> dict[str, dict[str, Any]]:
    result = {}
    for offset in range(0, len(hashes), 48):
        scope = hashes[offset:offset + 48]
        rows = qbt_runtime.iter_tasks(lambda fields: client.get_json("torrents/info", fields),
                                      {"hashes": "|".join(scope)})
        for row in rows:
            key = str(row["hash"]).casefold()
            if key not in scope:
                raise ValueError("qbittorrent_invalid_task_list")
            result[key] = row
    return result


def live_for_anime(db_path: Path, anime_id: int, config: dict[str, Any]) -> list[dict[str, Any]]:
    with contextlib.closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        stored = stored_for_anime(db, anime_id)
    if not stored:
        return []
    live = lookup(client_for(config), [row["infoHash"] for row in stored])
    result = []
    for item in stored:
        row = live.get(item["infoHash"])
        delivery = {"complete": "verified", "unfiled": "unfiled"}.get(item["state"], "unchecked")
        state = public_state(row, delivery=delivery) if row is not None else "missing"
        result.append({**item, "state": state})
    return result


def _load_start_candidates(db_path: Path, hashes: list[str], config: dict[str, Any]) -> dict[str, tuple]:
    """Bind the stopped remote task to its last approved local manifest."""
    wanted = json.dumps(hashes)
    settings, deployment = config["components"]["downloadClient"], config["deployment"]
    result = {}
    with contextlib.closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        previous = {row[0]: row[1:] for row in db.execute("""SELECT info_hash,qbt_save_path,category,tags_json
            FROM runtime_submission WHERE qbt_state<>'missing' AND info_hash IN (SELECT value FROM json_each(?))""", (wanted,))}
        blocked = content_policy.excluded_ids(db)
        disallowed = {row[0] for row in db.execute("""SELECT DISTINCT info_hash,anime_id FROM runtime_torrent_work
            WHERE info_hash IN (SELECT value FROM json_each(?))""", (wanted,)) if row[1] in blocked}
        if not previous:
            return result
        for endpoint, qbt_base, library, candidate in db.execute("""SELECT
            json_extract(p.plan_json,'$.qbtEndpoint'),json_extract(p.plan_json,'$.qbtLibraryRoot'),
            json_extract(p.plan_json,'$.libraryRoot'),j.value FROM download_plan p
            JOIN json_each(CASE WHEN json_valid(p.plan_json) THEN p.plan_json ELSE '{}' END,'$.jobs') j
            WHERE p.state='submitted' AND p.approved=1 AND json_extract(j.value,'$.infoHash') IN (SELECT value FROM json_each(?))
            ORDER BY p.updated_at DESC,p.rowid DESC""", (json.dumps(list(previous)),)):
            job = json.loads(candidate)
            identity = job["infoHash"]
            if identity in result:
                continue
            if identity in disallowed:
                result[identity] = (None, "content_excluded")
                continue
            save_path, category, tags = previous[identity]
            configured_root = deployment["qbtLibraryRoot"]
            path_type = PureWindowsPath if PureWindowsPath(configured_root).is_absolute() else PurePosixPath
            qbt_root, save = path_type(configured_root), path_type(save_path)
            if (str(endpoint or "").rstrip("/") != settings["endpoint"].rstrip("/")
                    or qbt_base != deployment["qbtLibraryRoot"]
                    or (library is not None and library != deployment["libraryUncRoot"])
                    or not save.is_absolute() or ".." in save.parts or not save.is_relative_to(qbt_root) or save == qbt_root
                    or category != settings["category"] or not same_path(job["savePath"], save_path)):
                result[identity] = (None, "download_settings_changed")
                continue
            result[identity] = ({**job, "category": category, "tags": json.loads(tags)}, None)
    return result


def start(db_path: Path, hashes: list[str], config: dict[str, Any],
          authorize_write: Callable[[list[dict[str, Any]]], None]) -> list[dict[str, str]]:
    from . import submit
    from .mapper import require_torrent_series_layout

    preflight_deadline = time.monotonic() + 29
    verified = _load_start_candidates(db_path, hashes, config)
    if not verified:
        return [{"infoHash": key, "error": "torrent_start_unverified"} for key in hashes]
    client = client_for(config)
    live = lookup(client, [key for key, (job, _) in verified.items() if job])
    pending: list[dict[str, Any]] = []
    pending_jobs: list[dict[str, Any]] = []
    outcomes: dict[str, dict[str, str]] = {}
    for key in hashes:
        if time.monotonic() >= preflight_deadline:
            raise ValueError("torrent_start_busy")
        job, reason = verified.get(key, (None, "torrent_start_unverified"))
        current = live.get(key)
        if reason or current is None:
            outcomes[key] = {"error": reason or "torrent_start_missing"}
            continue
        state = public_state(current)
        tags = {value.strip() for value in str(current.get("tags") or "").split(",")}
        if (current.get("category") != job["category"] or not same_path(str(current.get("save_path") or ""), job["savePath"])
                or not set(job["tags"]).issubset(tags) or current.get("auto_tmm") is not False):
            outcomes[key] = {"error": "torrent_start_changed"}
        elif state not in {"stopped", "paused"}:
            state = "checking_library" if state == "complete" else state
            outcomes[key] = {"state": state} if state in {"queued", "waiting", "downloading", "checking_library"} else {"error": "torrent_start_not_ready"}
        else:
            try:
                actual = submit.verify_files(client, job, phase="after")
                selected = {item["index"] for item in job["files"] if item.get("selected")}
                if {item["index"] for item in actual if int(item["priority"]) > 0} != selected or not selected:
                    raise ValueError("priority mismatch")
                remaining = sum(max(0, int(item["size"]) - int(int(item["size"]) * float(item.get("progress") or 0)))
                                for item in actual if item["index"] in selected)
            except submit.SubmissionError:
                raise
            except (RuntimeError, KeyError, TypeError, ValueError):
                outcomes[key] = {"error": "torrent_start_changed"}
                continue
            pending.append({"infoHash": key, "selectedBytes": remaining})
            pending_jobs.append(job)
    if pending:
        route = "torrents/" + submit.control_action(client, "start")
        authorize_write(pending)
        with contextlib.closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            require_torrent_series_layout(db, config, pending_jobs)
        deployment = config["deployment"]
        submit.verify_library_mapping(client, deployment["libraryUncRoot"], deployment["qbtLibraryRoot"])
        if time.monotonic() >= preflight_deadline:
            raise ValueError("torrent_start_busy")
        issued = []
        for i in range(0, len(pending), 48):
            batch = [item["infoHash"] for item in pending[i:i + 48]]
            try:
                client.post(route, {"hashes": "|".join(batch)})
            except submit.SubmissionError as exc:
                for key in batch:
                    outcomes[key] = {"error": str(exc)}
                break
            issued.extend(batch)
        deadline = time.monotonic() + 6
        while issued:
            try:
                current = lookup(client, issued)
            except (submit.SubmissionError, OSError, RuntimeError, ValueError):
                break
            for key, record in current.items():
                state = public_state(record)
                if state in {"queued", "waiting", "downloading", "complete"}:
                    outcomes[key] = {"state": "checking_library" if state == "complete" else state}
                elif state == "error":
                    outcomes[key] = {"error": "torrent_start_not_ready"}
            issued = [key for key in issued if key not in outcomes]
            if not issued or time.monotonic() >= deadline:
                break
            time.sleep(.5)
        for item in pending:
            outcomes.setdefault(item["infoHash"], {"error": "torrent_start_unconfirmed"})
    return [{"infoHash": key, **outcomes[key]} for key in hashes]
