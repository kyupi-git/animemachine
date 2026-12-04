"""Metadata-only inventory of media in verified local-library directories."""
from __future__ import annotations

import sqlite3
import os
import json
import stat
import time
from pathlib import Path
from typing import Any, Iterable, Iterator

from .. import background
from ..storage.path_policy import authorize_existing, is_junction, PathAuthorizationError
from ..storage.sleep import require_awake, StorageSleepingError, StorageUnavailableError


SCHEMA = """
CREATE TABLE IF NOT EXISTS runtime_local_file(
  owner_path TEXT NOT NULL,absolute_path TEXT NOT NULL,size INTEGER NOT NULL,
  file_kind TEXT NOT NULL,mtime REAL NOT NULL,
  PRIMARY KEY(owner_path,absolute_path)
);
"""


def migrate(db: sqlite3.Connection) -> None:
    db.executescript(SCHEMA)


def replace_owner(db: sqlite3.Connection, owner: str, observed: Iterable[dict[str, Any]]) -> None:
    """Publish only after a complete, successful read; never claim media ownership."""
    rows = [(owner, str(row["path"]), int(row["bytes"]), str(row["kind"]), float(row["modifiedAt"]))
            for row in observed if row["kind"] in {"main_video", "bonus_video"}]
    db.execute("SAVEPOINT local_inventory")
    try:
        db.execute("DELETE FROM runtime_local_file WHERE owner_path=?", (owner,))
        db.executemany("INSERT INTO runtime_local_file VALUES(?,?,?,?,?)", rows)
        db.execute("RELEASE local_inventory")
    except BaseException:
        db.execute("ROLLBACK TO local_inventory")
        db.execute("RELEASE local_inventory")
        raise


def relative_kind_path(path: str, owner: Path) -> str:
    return Path(path).relative_to(owner).as_posix()


def owner_key(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


_SKIP_DIRECTORIES = {'incomplete', '.anm-history', '.anm-staging', '$recycle.bin',
                     'system volume information', '@eadir', '@recycle', '#recycle', '.snapshot', 'lost+found'}


class ScanDeferred(StorageUnavailableError):
    """A scanner yielded its root without declaring indexed files unavailable."""


def walk_metadata(root: Path, *, db_path: Path | None = None, config: dict[str, Any] | None = None,
                  force: bool = False) -> Iterator[dict[str, Any]]:
    """Check every directory; reuse unchanged entries until the 14-day deep check.

    Directory metadata never substitutes for checking descendants. Cache writes
    live in Data, outside Catalog transactions, and never read video contents.
    """
    require_awake(root, config)
    store = background.for_catalog(db_path) if db_path is not None else None
    boundary = authorize_existing(root, [root], config=config)
    pending = [boundary]
    from .migration import read_checkpoint
    while pending:
        read_checkpoint()
        directory = pending.pop()
        require_awake(directory, config)
        try:
            before = directory.lstat()
            if stat.S_ISLNK(before.st_mode) or is_junction(directory):
                continue
            directory = authorize_existing(directory, [boundary], config=config)
            identity = [str(before.st_dev), str(before.st_ino), before.st_mtime_ns, before.st_ctime_ns]
            key = owner_key(directory)
            now = time.time()
            cached = store.directory(key) if store and not force else None
            if (cached and json.loads(cached['identity_json']) == identity
                    and 0 <= now - cached['verified_at'] < 14 * background.DAY):
                entries = json.loads(cached['entries_json'])
            else:
                entries = []
                with os.scandir(directory) as children:
                    for child in children:
                        read_checkpoint()
                        require_awake(directory, config)
                        if child.is_symlink() or is_junction(child.path):
                            continue
                        if child.is_dir(follow_symlinks=False):
                            if child.name.casefold() not in _SKIP_DIRECTORIES:
                                entries.append({'name': child.name, 'directory': True})
                        elif child.is_file(follow_symlinks=False):
                            info = child.stat(follow_symlinks=False)
                            entries.append({'name': child.name, 'directory': False,
                                            'bytes': info.st_size, 'mtimeNs': info.st_mtime_ns})
                require_awake(directory, config)
                after = directory.lstat()
                current = [str(after.st_dev), str(after.st_ino), after.st_mtime_ns, after.st_ctime_ns]
                if current != identity or directory.is_symlink() or is_junction(directory):
                    raise StorageUnavailableError('media directory changed during scan')
                if store and len(entries) <= 20000:
                    store.save_directory(key, identity, entries, now)
            for entry in entries:
                read_checkpoint()
                require_awake(directory, config)
                path = directory / entry['name']
                if entry['directory']:
                    pending.append(path)
                else:
                    yield {'path': str(root / path.relative_to(boundary)), 'bytes': entry['bytes'], 'mtimeNs': entry['mtimeNs'],
                           'modifiedAt': entry['mtimeNs'] / 1_000_000_000}
        except (StorageSleepingError, ScanDeferred):
            raise
        except PathAuthorizationError as exc:
            raise StorageUnavailableError('media directory is unavailable') from exc
        except OSError as exc:
            raise StorageUnavailableError(exc.errno or 0, 'media directory is unavailable') from exc
