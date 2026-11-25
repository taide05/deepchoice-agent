"""DSH sandbox-only pytest shim (B0, scratch).

Why: under the DSH workspace-write sandbox on this Windows host, a directory
created with mode 0o700 (pytest's tmp_path factory does this) cannot be listed
by the creating process (PermissionError WinError 5 on os.scandir). Creating the
same directory with default ACL (0o777) works. This shim drops the restrictive
mode so pytest's tmp_path / numbered-dir factory is usable. It does not touch
any test or product code; it only changes directory-creation permissions inside
the test process, for the sandbox run.
"""
import os
import pathlib

_orig_path_mkdir = pathlib.Path.mkdir


def _mkdir_default_acl(self, mode=0o777, parents=False, exist_ok=False):
    return _orig_path_mkdir(self, 0o777, parents, exist_ok)


pathlib.Path.mkdir = _mkdir_default_acl

_orig_os_mkdir = os.mkdir


def _os_mkdir_default_acl(path, mode=0o777, *, dir_fd=None):
    return _orig_os_mkdir(path, 0o777, dir_fd=dir_fd)


os.mkdir = _os_mkdir_default_acl
