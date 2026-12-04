"""Verify managed Torrent delivery against approved files in the local library."""
from __future__ import annotations

import json
import sqlite3
import stat
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from ..storage import AVAILABLE, status_for_path
from ..storage.sleep import require_awake

_ADDITIONS = {"add_missing", "add_coexisting"}
_ACTIONS = _ADDITIONS | {"stage_replace"}


@dataclass
class Delivery:
    state: str = "checking"
    present: list[tuple[dict[str, Any], str]] = field(default_factory=list)
    absent: list[dict[str, Any]] = field(default_factory=list)
    owners: set[str] = field(default_factory=set)
    save_path: str | None = None


def _provider_path(path: str) -> PurePosixPath | PureWindowsPath:
    windows = PureWindowsPath(path)
    return windows if windows.is_absolute() else PurePosixPath(path)


def _selected(db: sqlite3.Connection, hashes: list[str]) -> dict[str, list[sqlite3.Row]]:
    plans: dict[str, list[sqlite3.Row]] = {}
    for row in db.execute("""SELECT p.plan_id,
        json_extract(p.plan_json,'$.libraryRoot') AS local_root,
        json_extract(p.plan_json,'$.qbtLibraryRoot') AS qbt_root, j.value AS job,
        json_extract(j.value,'$.infoHash') AS info_hash
        FROM download_plan p JOIN json_each(CASE WHEN json_valid(p.plan_json) THEN p.plan_json ELSE '{}' END,'$.jobs') j
        WHERE p.state='submitted' AND p.approved=1
          AND json_extract(j.value,'$.infoHash') IN (SELECT value FROM json_each(?))
        ORDER BY p.updated_at DESC, p.rowid DESC""", (json.dumps(hashes),)):
        plans.setdefault(row["info_hash"], []).append(row)
    return plans


def inspect(db: sqlite3.Connection, config: dict[str, Any], tasks: dict[str, dict[str, Any]]) -> dict[str, Delivery]:
    if not tasks:
        return {}
    deployment = config["deployment"]
    library = Path(deployment["libraryUncRoot"])
    candidates = _selected(db, list(tasks))
    if not candidates or status_for_path(library, config=config).state != AVAILABLE:
        return {}
    try:
        require_awake(library, config)
        boundary = library.resolve(strict=True)
    except OSError:
        return {}
    results = {}
    for info_hash, plans in candidates.items():
        result = Delivery()
        checked: set[int] = set()
        uncertain = False
        task = tasks[info_hash]
        for plan in plans:
            if plan["local_root"] and Path(plan["local_root"]) != library:
                break  # A plan from another library is not evidence for this one.
            job = json.loads(plan["job"])
            qbt_root = _provider_path(str(plan["qbt_root"] or deployment["qbtLibraryRoot"]))
            save = _provider_path(str(job.get("savePath") or ""))
            relative = save.relative_to(qbt_root) if save.is_relative_to(qbt_root) and ".." not in save.parts else None
            if relative is not None and result.save_path is None and task.get("save_path"):
                expected = _provider_path(deployment["qbtLibraryRoot"]).joinpath(*relative.parts)
                if expected == _provider_path(str(task["save_path"])):
                    result.save_path = str(task["save_path"])
            for item in job.get("files", []):
                action = item.get("action")
                if not item.get("selected") or action not in _ACTIONS or item["index"] in checked:
                    continue
                checked.add(item["index"])
                owner = Path(item["ownerPath"])
                target = Path(item["finalPath"])
                if (not owner.is_relative_to(library) or owner == library or not target.is_relative_to(owner)
                        or ".." in target.parts):
                    uncertain = True
                    continue
                result.owners.add(str(owner))
                if action == "stage_replace":
                    name = PurePosixPath(item["newPath"])
                    if relative is None or name.is_absolute() or ".." in name.parts:
                        uncertain = True
                        continue
                    target = library.joinpath(*relative.parts, *name.parts)
                path = boundary / target.relative_to(library)
                try:
                    require_awake(library, config)
                    if path.parent.resolve(strict=True) == path.parent:
                        entry = path.lstat()
                        present = stat.S_ISREG(entry.st_mode) and entry.st_size == item["length"]
                    else:
                        present = False
                except (FileNotFoundError, NotADirectoryError):
                    present = False
                except (OSError, RuntimeError):
                    uncertain = True
                    continue
                if not present:
                    result.absent.append(item)
                elif action in _ADDITIONS:
                    result.present.append((item, plan["plan_id"]))
        # Do not publish an absence observed during a mount outage or sleep transition.
        try:
            require_awake(library, config)
            if not boundary.is_dir():
                continue
        except OSError:
            continue
        if not uncertain and checked:
            result.state = "unfiled" if result.absent else "verified"
        results[info_hash] = result
    return results


def publish(db: sqlite3.Connection, info_hash: str, result: Delivery, stamp: str) -> set[str]:
    """Amend only managed provenance. Leave other media and all physical files alone."""
    proven_missing = set()
    for item in result.absent:
        if item["action"] in _ADDITIONS and db.execute("""DELETE FROM runtime_asset
            WHERE final_path=? AND owner_path=? AND source_info_hash=? AND source_file_index=?
            AND json_extract(CASE WHEN json_valid(evidence_json) THEN evidence_json ELSE '{}' END,'$.basis')
                ='completed_approved_download'""", (item["finalPath"], item["ownerPath"], info_hash, item["index"])).rowcount:
            proven_missing.add(item["ownerPath"])
    for item, plan_id in result.present:
        evidence = json.dumps({"basis": "verified_completed_download", "planId": plan_id})
        db.execute("""INSERT INTO runtime_asset(
            final_path,owner_path,bytes,source_info_hash,source_file_index,replacement_state,evidence_json,verified_at)
            SELECT ?,?,?,?,?,'current',?,? WHERE EXISTS (SELECT 1 FROM runtime_work WHERE target_unc=?)
            ON CONFLICT(final_path) DO UPDATE SET evidence_json=excluded.evidence_json,verified_at=excluded.verified_at
            WHERE runtime_asset.source_info_hash=excluded.source_info_hash
              AND runtime_asset.source_file_index=excluded.source_file_index
              AND json_extract(CASE WHEN json_valid(runtime_asset.evidence_json) THEN runtime_asset.evidence_json ELSE '{}' END,
                '$.basis')='completed_approved_download'""",
            (item["finalPath"], item["ownerPath"], item["length"], info_hash, item["index"], evidence, stamp, item["ownerPath"]))
    return proven_missing
