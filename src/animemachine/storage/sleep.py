"""Daily local-library quiet hours, checked before filesystem access."""
from __future__ import annotations

import datetime as dt
import os
import contextlib
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from typing import Any

from ..config.loader import DEFAULT_CONFIG, PACKAGE_ROOT
from ..config.policy import ConfigStore


class StorageUnavailableError(OSError):
    """An inventory operation cannot safely be considered complete."""


class StorageSleepingError(StorageUnavailableError):
    """The configured local library is in its daily quiet period."""


_PLAYBACK_READ: ContextVar[frozenset[str]] = ContextVar('playback_read', default=frozenset())
_DOWNLOAD_LIBRARY: ContextVar[str] = ContextVar('download_library', default='')


def _key(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


@contextlib.contextmanager
def continuing_playback(path: Path, roots: list[Path]):
    """Scope a proven current-file continuation to this request's authorization.

    Only the exact file and root authorization are exempt; this grants neither
    directory traversal nor access to the next episode. Callers must additionally
    verify the reopened file's identity against a prior successful transfer.
    """
    marker = _PLAYBACK_READ.set(frozenset(_key(item) for item in [path, *roots]))
    try:
        yield
    finally:
        _PLAYBACK_READ.reset(marker)


@contextlib.contextmanager
def download_library_access(config: dict[str, Any], *, wake: bool):
    """Authorize the current download operation's root during quiet hours."""
    root = str(config.get("deployment", {}).get("libraryUncRoot") or "").strip()
    if not wake or not root:
        yield
        return
    marker = _DOWNLOAD_LIBRARY.set(_key(root))
    try:
        yield
    finally:
        _DOWNLOAD_LIBRARY.reset(marker)


@lru_cache(maxsize=4)
def _read_config(path: str, mtime: int, size: int) -> dict[str, Any]:
    return ConfigStore(Path(path), PACKAGE_ROOT / "resources/config.example.json").read_persistent()


def current_config() -> dict[str, Any]:
    """Read current quiet hours without copying unrelated resource preferences."""
    path = Path(os.getenv("ANM_CONFIG_PATH", str(DEFAULT_CONFIG)))
    if not path.exists():
        return {}
    info = path.stat()
    from ..config.runtime import apply_runtime_overrides
    source = _read_config(str(path.absolute()), info.st_mtime_ns, info.st_size)
    return apply_runtime_overrides({
        "deployment": {"libraryUncRoot": source.get("deployment", {}).get("libraryUncRoot", "")},
        "library": {"sleep": source.get("library", {}).get("sleep", {})},
    })


def sleeping(config: dict[str, Any] | None = None, *, now: dt.datetime | None = None) -> bool:
    config = current_config() if config is None else config
    schedule = config.get("library", {}).get("sleep", {})
    if not schedule.get("enabled", False):
        return False
    start, end = schedule.get("start", "00:00"), schedule.get("end", "08:00")
    moment = (now or dt.datetime.now().astimezone()).strftime("%H:%M")
    return start <= moment < end if start < end else moment >= start or moment < end


def clock_info() -> str:
    current = dt.datetime.now().astimezone()
    zone = os.getenv('TZ') or current.tzname() or ''
    return f"{current:%Y-%m-%d %H:%M} · {zone} (UTC{current:%z})"


def _within(path: str | Path, root: str | Path) -> bool:
    """Lexical containment must not resolve/stat the sleeping disk."""
    target = os.path.normcase(os.path.abspath(str(path)))
    boundary = os.path.normcase(os.path.abspath(str(root)))
    try:
        return os.path.commonpath((target, boundary)) == boundary
    except ValueError:
        return False


def sleeping_path(path: str | Path, config: dict[str, Any] | None = None, *, now: dt.datetime | None = None) -> bool:
    config = current_config() if config is None else config
    root = str(config.get("deployment", {}).get("libraryUncRoot") or "").strip()
    return bool(root and _DOWNLOAD_LIBRARY.get() != _key(root) and sleeping(config, now=now) and _within(path, root))


def require_awake(path: str | Path, config: dict[str, Any] | None = None) -> None:
    if _key(path) not in _PLAYBACK_READ.get() and (
            sleeping_path(path, config) or (config is not None and sleeping_path(path))):
        raise StorageSleepingError("local_library_sleeping")


def blocked_path(path: str | Path, config: dict[str, Any] | None = None) -> bool:
    return _key(path) not in _PLAYBACK_READ.get() and sleeping_path(path, config)
