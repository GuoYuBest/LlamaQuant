import os
import re
import stat
from collections import defaultdict
from pathlib import Path

from .schemas import ModelCandidate

SPLIT_NAME = re.compile(r"(?P<name>.+)-(?P<index>[0-9]{5})-of-(?P<count>[0-9]{5})", re.IGNORECASE)


def scan_models(root: Path) -> list[ModelCandidate]:
    try:
        root.stat()
    except FileNotFoundError:
        return []

    candidates: list[ModelCandidate] = []
    groups: dict[tuple[Path, str, int], dict[int, tuple[Path, int, str]]] = defaultdict(dict)

    for directory, subdirectories, filenames in root.walk(on_error=raise_scan_error):
        subdirectories[:] = [
            name for name in subdirectories
            if not (directory / name).is_junction() and not (directory / name).is_symlink()
        ]
        for filename in filenames:
            path = directory / filename
            if path.suffix.lower() != ".gguf":
                continue
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue

            match = SPLIT_NAME.fullmatch(path.stem)
            if match is None:
                candidates.append(candidate(root, path, path.stem, info.st_size, 1, 1))
                continue

            index = int(match["index"])
            count = int(match["count"])
            if 1 <= index <= count:
                key = (directory, os.path.normcase(match["name"]), count)
                groups[key][index] = (path, info.st_size, match["name"])

    for (_, _, count), shards in groups.items():
        entry, _, name = shards[min(shards)]
        model_size = sum(size for _, size, _ in shards.values())
        candidates.append(candidate(root, entry, name, model_size, len(shards), count))

    return sorted(candidates, key=lambda model: (model.relative_path.casefold(), model.relative_path))


def raise_scan_error(error: OSError) -> None:
    if not isinstance(error, FileNotFoundError):
        raise error


def candidate(
    root: Path,
    entry: Path,
    name: str,
    size: int,
    shard_count: int,
    expected_shard_count: int,
) -> ModelCandidate:
    relative_path = entry.relative_to(root).as_posix()
    return ModelCandidate(
        id=relative_path,
        name=name,
        relative_path=relative_path,
        size_bytes=size,
        shard_count=shard_count,
        expected_shard_count=expected_shard_count,
    )
