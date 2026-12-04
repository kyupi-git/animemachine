#!/usr/bin/env python3
"""Read qBittorrent managed-task state into the product runtime overlay."""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Callable, Iterator
from typing import Any
from ..network import tls as tls_support
from ..torrents import completion
from ..torrents import runtime as runtime_catalog


def _secret() -> str:
    value = os.getenv("ANM_QBT_API_KEY", "").strip()
    path = Path(os.getenv("ANM_QBT_API_KEY_FILE", ""))
    if not value and str(path) not in {"", "."} and path.is_file():
        value = path.read_text(encoding="utf-8").strip()
    return value


def configured(config: dict[str, Any]) -> bool:
    """A template address alone does not enable an optional downloader."""
    settings = config.get("components", {}).get("downloadClient", {})
    return bool(str(settings.get("endpoint") or "").strip() and (
        _secret() or os.getenv("ANM_QBT_ALLOW_AUTH_BYPASS", "false").casefold() == "true"))


def lifecycle(task: dict[str, Any]) -> str:
    state = str(task.get("state") or "").casefold()
    progress = float(task.get("progress") or 0)
    if progress >= 1 or state in {"uploading", "stalledup", "forcedup", "queuedup", "stoppedup", "pausedup"}:
        return "existing"
    if state in {"downloading", "metadl", "forceddl", "queueddl", "stalleddl", "checkingdl"} or int(task.get("downloaded") or 0) > 0:
        return "downloading"
    return "queued"


class TaskPageTooLarge(RuntimeError):
    """qBittorrent returned more bytes than one page can safely hold."""


def iter_tasks(get_page: Callable[[dict[str, str]], Any], filters: dict[str, str] | None = None,
               *, page_size: int = 512) -> Iterator[dict[str, Any]]:
    """Bound each response and detect incomplete or unstable task listings."""
    def read(offset: int, limit: int) -> list[dict[str, Any]]:
        rows = get_page({**(filters or {}), "sort": "hash", "limit": str(limit), "offset": str(offset)})
        if not isinstance(rows, list) or len(rows) > limit or any(not isinstance(row, dict) for row in rows):
            raise RuntimeError("qbittorrent_invalid_task_list")
        return rows

    seen: set[str] = set()
    offset = 0
    last = ""
    while offset < 1_000_000:
        try:
            overlap = bool(offset and page_size > 1)
            if offset and page_size == 1:
                boundary = read(offset - 1, 1)
                if not boundary or str(boundary[0].get("hash") or "").casefold() != last:
                    raise RuntimeError("qbittorrent_invalid_task_list")
            rows = read(offset - int(overlap), page_size)
        except TaskPageTooLarge as exc:
            if page_size <= 1:
                raise RuntimeError("qbittorrent_response_unreadable") from exc
            page_size = max(1, page_size // 2)
            continue
        if overlap and (not rows or str(rows[0].get("hash") or "").casefold() != last):
            raise RuntimeError("qbittorrent_invalid_task_list")
        for row in rows[int(overlap):]:
            identity = str(row.get("hash") or "").casefold()
            if not identity or identity in seen:
                raise RuntimeError("qbittorrent_invalid_task_list")
            seen.add(identity)
            last = identity
            yield row
        if len(rows) < page_size:
            return
        offset += len(rows) - int(overlap)
    raise RuntimeError("qbittorrent_invalid_task_list")


def fetch(endpoint: str, category: str | None) -> Iterator[dict[str, Any]]:
    url = endpoint.rstrip("/") + "/api/v2/torrents/info"
    headers = {"Referer": endpoint.rstrip("/")}
    key = _secret()
    if key:
        headers["Authorization"] = f"Bearer {key}"
        headers["X-API-Key"] = key
    def get_page(fields: dict[str, str]) -> Any:
        request = urllib.request.Request(url + "?" + urllib.parse.urlencode(fields), headers=headers)
        try:
            with tls_support.urlopen(request, timeout=30, max_bytes=16 * 1024 * 1024) as response:
                return json.loads(response.read())
        except ValueError as exc:
            if str(exc) == "response exceeds configured limit":
                raise TaskPageTooLarge from exc
            raise
    return iter_tasks(get_page, {"category": category} if category is not None else None)


def refresh(db_path: Path, endpoint: str, category: str, config: dict[str, Any]) -> dict[str, Any]:
    snapshot_started = datetime.now(timezone.utc)
    def snapshot(selected_category: str | None) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for row in fetch(endpoint, selected_category):
            info_hash = str(row.get("hash") or "").casefold()
            if not info_hash or info_hash in result:
                raise RuntimeError("qBittorrent returned missing or duplicate torrent identities")
            result[info_hash] = row
        return result

    tasks = snapshot(category)
    # A changed category must not look like a cancelled task. Validate a full
    # snapshot before releasing any previously submitted download state.
    with contextlib.closing(sqlite3.connect(db_path, timeout=30)) as db:
        submitted = {str(row[0]).casefold() for row in db.execute("SELECT info_hash FROM runtime_submission")}
    if submitted.difference(tasks):
        tasks = snapshot(None)
    stamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    counts = {"queued": 0, "downloading": 0, "existing": 0, "missing": 0, "unfiled": 0}
    completed_anime_ids: set[int] = set()
    with contextlib.closing(sqlite3.connect(db_path, timeout=30)) as db:
        db.row_factory = sqlite3.Row
        submissions = list(db.execute("SELECT info_hash,verified_at,plan_revision,delivery_state FROM runtime_submission"))
        candidates = {
            row["info_hash"]: tasks[row["info_hash"]] for row in submissions
            if row["info_hash"] in tasks and row["delivery_state"] != "verified"
            and str(tasks[row["info_hash"]].get("state") or "").casefold() != "moving"
            and lifecycle(tasks[row["info_hash"]]) == "existing"
        }
        if candidates:
            from ..library.migration import active
            if active(Path(config["deployment"]["libraryUncRoot"]), db_path):
                candidates = {}
        deliveries = completion.inspect(db, config, candidates)
        with db:
            for submission in submissions:
                info_hash = str(submission["info_hash"]).casefold()
                task = tasks.get(info_hash)
                # A new approved revision or a later refresh may have been written while we inspected files.
                guard = (info_hash, submission["plan_revision"], submission["verified_at"], submission["delivery_state"])
                if not task:
                    verified_at = str(submission["verified_at"] or "")
                    try:
                        verified = datetime.fromisoformat(verified_at.replace("Z", "+00:00"))
                        if verified.tzinfo is None:
                            verified = verified.replace(tzinfo=timezone.utc)
                    except ValueError:
                        verified = snapshot_started
                    if info_hash not in submitted or verified >= snapshot_started:
                        continue
                    changed = db.execute("""UPDATE runtime_submission SET qbt_state='missing',verified_at=?
                        WHERE info_hash=? AND plan_revision=? AND verified_at=? AND delivery_state=? AND qbt_state<>'missing'""",
                        (stamp, *guard)).rowcount
                    if not changed:
                        continue
                    counts["missing"] += 1
                    for work in db.execute("SELECT private_work_id,target_unc FROM runtime_work WHERE private_work_id IN (SELECT private_work_id FROM runtime_torrent_work WHERE info_hash=?) AND library_state IN ('queued','downloading')",
                                           (info_hash,)).fetchall():
                        linked = {str(row[0]).casefold() for row in db.execute(
                            "SELECT s.info_hash FROM runtime_submission s JOIN runtime_torrent_work tw USING(info_hash) WHERE tw.private_work_id=?",
                            (work[0],))}
                        if linked.intersection(tasks):
                            continue
                        # Retain known media; subsequent planning still verifies
                        # actual files and uses the existing differential rules.
                        has_media = db.execute("SELECT 1 FROM runtime_asset WHERE owner_path=? LIMIT 1", (work[1],)).fetchone()
                        db.execute("UPDATE runtime_work SET library_state=?,updated_at=? WHERE private_work_id=?",
                                   ("existing" if has_media else "placeholder", stamp, work[0]))
                    continue
                transfer = lifecycle(task)
                delivery = deliveries.get(info_hash)
                current = submission["delivery_state"]
                if delivery is not None and delivery.state in {"verified", "unfiled"}:
                    current = delivery.state
                elif transfer == "existing" and current == "unchecked":
                    current = "checking"
                save_path = delivery.save_path if delivery is not None and current == "verified" else None
                changed = db.execute("""UPDATE runtime_submission
                    SET qbt_state=?,verified_at=?,delivery_state=?,qbt_save_path=COALESCE(?,qbt_save_path)
                    WHERE info_hash=? AND plan_revision=? AND verified_at=? AND delivery_state=?""",
                    (str(task.get("state") or "unknown"), stamp, current, save_path, *guard)).rowcount
                if not changed:
                    continue
                if transfer != "existing":
                    counts[transfer] += 1
                    db.execute("""UPDATE runtime_work SET library_state=?,origin='managed_submission',updated_at=?
                        WHERE library_state IN ('queued','downloading') AND private_work_id IN
                        (SELECT private_work_id FROM runtime_torrent_work WHERE info_hash=?)""", (transfer, stamp, info_hash))
                    continue
                counts[current if current == "unfiled" else "existing" if current == "verified" else "queued"] += 1
                if delivery is None:
                    continue
                missing_owners = completion.publish(db, info_hash, delivery, stamp)
                for owner in missing_owners:
                    db.execute("""UPDATE runtime_work SET library_state='queued',updated_at=?
                        WHERE target_unc=? AND library_state='existing' AND origin='managed_submission'
                          AND NOT EXISTS(SELECT 1 FROM runtime_asset WHERE owner_path=? AND replacement_state='current')
                          AND NOT EXISTS(SELECT 1 FROM runtime_local_file WHERE owner_path=? AND file_kind='main_video')""",
                        (stamp, owner, owner, owner))
                for owner in {item["ownerPath"] for item, _ in delivery.present}:
                    db.execute("""UPDATE runtime_work SET library_state='existing',origin='managed_submission',updated_at=?
                        WHERE target_unc=? AND library_state<>'existing'""", (stamp, owner))
                if current == "verified":
                    completed_anime_ids.update(int(row[0]) for row in db.execute("""SELECT DISTINCT tw.anime_id
                        FROM runtime_torrent_work tw JOIN runtime_work w USING(private_work_id)
                        WHERE tw.info_hash=? AND w.target_unc IN (SELECT value FROM json_each(?))""",
                        (info_hash, json.dumps(sorted(delivery.owners)))))
                    runtime_catalog.ensure_completion_watch(db, info_hash)
            runtime_catalog.refresh_watch_matches(db)
            if completed_anime_ids:
                from ..library import audit as library_audit
                library_audit.enqueue(db_path, completed_anime_ids, db=db)
    return {**counts, "completedAnimeIds": sorted(completed_anime_ids)}
