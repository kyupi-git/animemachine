"""Publish a path without replacing an existing user file on any platform."""
from __future__ import annotations

import ctypes
import errno
import os
import sys
from pathlib import Path


def rename_new(source: Path, target: Path) -> None:
    """Atomic exclusive rename; unsupported filesystems fail with source intact.

    Ordinary os.rename replaces files on Unix. Linux renameat2(NOREPLACE)
    and Darwin renamex_np(EXCL) provide the required collision semantics.
    https://man7.org/linux/man-pages/man2/rename.2.html
    https://developer.apple.com/documentation/foundation/urlresourcevalues/volumesupportsexclusiverenaming
    """
    if os.name == 'nt':
        os.rename(source,target)
        return
    library = ctypes.CDLL(None, use_errno=True)
    if sys.platform.startswith('linux'):
        function = getattr(library,'renameat2',None)
        if function is not None:
            function.argtypes = [ctypes.c_int,ctypes.c_char_p,ctypes.c_int,ctypes.c_char_p,ctypes.c_uint]
            function.restype = ctypes.c_int
            result = function(-100,os.fsencode(source),-100,os.fsencode(target),1)
        else:
            result = -1
            ctypes.set_errno(errno.ENOSYS)
    elif sys.platform == 'darwin':
        function = getattr(library,'renamex_np',None)
        if function is not None:
            function.argtypes = [ctypes.c_char_p,ctypes.c_char_p,ctypes.c_uint]
            function.restype = ctypes.c_int
            result = function(os.fsencode(source),os.fsencode(target),4)
        else:
            result = -1
            ctypes.set_errno(errno.ENOSYS)
    else:
        result = -1
        ctypes.set_errno(errno.ENOSYS)
    if result == 0:
        return
    code = ctypes.get_errno()
    if code in {errno.ENOSYS,errno.EINVAL,errno.ENOTSUP} and source.is_file():
        # An exclusive hard link has the same no-clobber property. Never fall
        # back to check-then-rename or shutil.move.
        os.link(source,target,follow_symlinks=False)
        try:
            if not source.samefile(target):
                raise OSError(errno.ESTALE,'migration source changed')
            source.unlink()
        except Exception:
            if source.exists() and source.samefile(target):
                target.unlink()
            raise
        return
    raise OSError(code,os.strerror(code),str(target))
