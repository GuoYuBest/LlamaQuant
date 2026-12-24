import os
import stat
from pathlib import Path

from .catalog import SPLIT_NAME
from .schemas import DirectoryEntry, DirectoryListing


def existing_directory(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("Expected an absolute directory path")
    resolved = path.resolve(strict=True)
    if not stat.S_ISDIR(resolved.stat().st_mode):
        raise NotADirectoryError(str(resolved))
    return resolved


def list_directories(path: str | None, *, include_gguf: bool = False) -> DirectoryListing:
    if path is None:
        roots = os.listdrives() if os.name == "nt" else [os.path.abspath(os.sep)]
        return DirectoryListing(
            path=None,
            parent_path=None,
            directories=[DirectoryEntry(name=root, path=root) for root in sorted(roots)],
        )

    current = existing_directory(path)
    directories = []
    files = []
    with os.scandir(current) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                directories.append(DirectoryEntry(name=entry.name, path=entry.path))
            elif include_gguf and entry.name.lower().endswith(".gguf") and entry.is_file(follow_symlinks=False):
                split = SPLIT_NAME.fullmatch(Path(entry.name).stem)
                if split is None or (split["index"] == "00001" and int(split["count"]) >= 1):
                    files.append(DirectoryEntry(name=entry.name, path=entry.path))
    directories.sort(key=lambda item: (item.name.casefold(), item.name))
    files.sort(key=lambda item: (item.name.casefold(), item.name))
    return DirectoryListing(
        path=str(current),
        parent_path=str(current.parent) if current.parent != current else None,
        directories=directories,
        files=files,
    )
