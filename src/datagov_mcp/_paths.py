"""Shared checks for local files written by exports and snapshot finalization."""

import stat
from pathlib import Path


def reject_links(path: Path) -> None:
    """Check every component before resolve() can hide a link or junction."""
    for component in (*reversed(path.parents), path):
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        attrs = getattr(info, "st_file_attributes", 0)
        if stat.S_ISLNK(info.st_mode) or attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Symlink or reparse point is not allowed: {component}")
