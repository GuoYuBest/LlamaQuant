import logging
import math
import os
import re
import stat
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .catalog import SPLIT_NAME, scan_models
from .directories import existing_directory
from .schemas import TaskStart

DEFAULT_QUANTIZATION = "Q4_K_M"
PRESETS = (
    DEFAULT_QUANTIZATION, "Q4_K_S", "Q5_K_M", "Q5_K_S", "Q6_K", "Q8_0",
    "Q3_K_S", "Q3_K_M", "Q3_K_L", "Q2_K", "Q2_K_S", "Q2_0", "Q1_0",
    "IQ4_XS", "IQ4_NL", "Q4_0", "Q4_1", "Q5_0", "Q5_1",
)
HELP_PRESET = re.compile(r"^\s*\d+\s+or\s+([A-Z0-9_]+)\s*:", re.MULTILINE)
SIZE_SUMMARY = re.compile(r"\bquant size\s*=\s*([0-9]+(?:\.[0-9]+)?)\s+(MiB|GiB)\b", re.IGNORECASE)
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EngineCapabilities:
    presets: tuple[str, ...] = ()
    buffer_limit: bool = False


def engine_capabilities(executable: Path | None) -> EngineCapabilities:
    if executable is None:
        return EngineCapabilities()
    try:
        info = executable.stat()
        return _probe_engine(executable, info.st_size, info.st_mtime_ns)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Could not read quantizer options from %s: %s", executable, exc)
        return EngineCapabilities()


@lru_cache(maxsize=8)
def _probe_engine(executable: Path, _size: int, _mtime: int) -> EngineCapabilities:
    result = subprocess.run(
        [str(executable), "--help"],
        cwd=executable.parent,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=5,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    if "--dry-run" not in result.stdout:
        return EngineCapabilities()
    supported = set(HELP_PRESET.findall(result.stdout))
    return EngineCapabilities(
        presets=tuple(preset for preset in PRESETS if preset in supported),
        buffer_limit="--max-buffer-size" in result.stdout,
    )


class QuantizationError(ValueError):
    def __init__(self, code: str, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _tensor_count(path: Path) -> int:
    with path.open("rb") as artifact:
        header = artifact.read(24)
    if len(header) != 24 or header[:4] != b"GGUF":
        raise ValueError("GGUF 文件头不完整。")
    for order in ("little", "big"):
        version = int.from_bytes(header[4:8], order)
        if version in (2, 3):
            return int.from_bytes(header[8:16], order)
    raise ValueError("GGUF 文件版本无效。")


def validate_artifact(path: Path) -> None:
    if path.stat().st_size <= 24 or _tensor_count(path) == 0:
        raise ValueError("GGUF 产物缺少张量数据。")


FileSignature = tuple[int, int, int, int]


def file_signature(path: Path) -> FileSignature:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("模型必须是普通文件。")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


@dataclass(frozen=True)
class ModelSource:
    name: str
    entry: Path
    files: tuple[tuple[Path, FileSignature], ...]

    @property
    def size_bytes(self) -> int:
        return sum(signature[2] for _, signature in self.files)

    def validate(self) -> None:
        if any(file_signature(path) != expected for path, expected in self.files):
            raise ValueError("预检后模型文件发生变化，请刷新模型库并重新启动。")


def read_model_source(root: Path, entry: Path) -> ModelSource:
    if entry.suffix.lower() != ".gguf":
        raise ValueError("请选择 GGUF 文件。")
    name = entry.stem
    shards = [entry]
    if split := SPLIT_NAME.fullmatch(name):
        name = split["name"]
        count = int(split["count"])
        if not 1 <= int(split["index"]) <= count:
            raise ValueError("GGUF 分片序号无效。")
        shards = [
            entry.with_name(f"{name}-{index:05d}-of-{count:05d}{entry.suffix}")
            for index in range(1, count + 1)
        ]
    root = root.resolve(strict=True)
    source_files = tuple((path, file_signature(path)) for path in shards)
    if any(not path.resolve(strict=True).is_relative_to(root) for path in shards):
        raise ValueError("模型路径超出模型目录。")
    if not sum(_tensor_count(path) for path in shards):
        raise ValueError("GGUF 模型缺少张量。")
    return ModelSource(name=name, entry=shards[0], files=source_files)


def locate_model_source(model_directory: Path, model_id: str) -> ModelSource:
    try:
        model = next((item for item in scan_models(model_directory) if item.id == model_id), None)
    except OSError as exc:
        raise QuantizationError("MODEL_DIRECTORY_UNAVAILABLE", "模型目录无法读取，请检查路径和权限。", 503) from exc
    if model is None:
        raise QuantizationError("MODEL_NOT_FOUND", "找不到所选模型，请刷新模型库。", 404)
    if model.shard_count != model.expected_shard_count:
        raise QuantizationError("INCOMPLETE_MODEL", "GGUF 分片不完整，请下载完整后重试。")

    try:
        return read_model_source(model_directory, model_directory / model.relative_path)
    except (OSError, RuntimeError, ValueError) as exc:
        raise QuantizationError("INCOMPLETE_MODEL", "模型文件不可读、GGUF 文件头异常，或分片不齐全。") from exc


@dataclass(frozen=True)
class QuantizationPlan:
    executable: Path
    source: ModelSource
    output_path: Path
    quantization: str
    engine_version: str | None
    limit_buffer: bool

    def dry_run_command(self) -> list[str]:
        return [str(self.executable), "--dry-run", str(self.source.entry), self.quantization]

    def command(self, draft_path: Path) -> list[str]:
        options = ["--max-buffer-size", "1024"] if self.limit_buffer else []
        return [str(self.executable), *options, str(self.source.entry), str(draft_path), self.quantization]

    def verify_command(self, draft_path: Path) -> list[str]:
        return [str(self.executable), "--dry-run", str(draft_path), "COPY"]


def prepare_quantization(
    request: TaskStart, model_directory: Path, output_directory: Path, executable: Path | None
) -> QuantizationPlan:
    if Path(request.model_directory) != model_directory:
        raise QuantizationError("MODEL_LIBRARY_CHANGED", "模型库已切换，请刷新并重新选择模型。", 409)
    if Path(request.output_directory) != output_directory:
        raise QuantizationError("WORKSPACE_CHANGED", "导出目录已变更，请刷新工作区并核对产物路径。", 409)
    if executable is None:
        raise QuantizationError("ENGINE_NOT_FOUND", "请先选择包含 llama-quantize.exe 的目录。")
    if Path(request.engine_path) != executable:
        raise QuantizationError("WORKSPACE_CHANGED", "量化工具路径已变更，请刷新工作区后重试。", 409)
    capabilities = engine_capabilities(executable)
    if request.quantization not in capabilities.presets:
        raise QuantizationError("UNSUPPORTED_QUANTIZATION", "当前量化工具不支持所选规格，请刷新工作区。")

    source = locate_model_source(model_directory, request.model_id)

    try:
        export = existing_directory(str(output_directory))
    except (OSError, RuntimeError, ValueError) as exc:
        raise QuantizationError("OUTPUT_DIRECTORY_UNAVAILABLE", "请选择存在且可访问的导出目录。") from exc
    artifact = export / f"{source.name}-{request.quantization}.gguf"
    if os.path.lexists(artifact):
        raise QuantizationError("OUTPUT_EXISTS", "导出目录里已存在同名文件。", 409)

    return QuantizationPlan(
        executable=executable, source=source, output_path=artifact,
        quantization=request.quantization, engine_version=None,
        limit_buffer=capabilities.buffer_limit,
    )


def estimate_size(lines: Iterable[str]) -> int | None:
    size = None
    for line in lines:
        if "will require an imatrix" in line.lower():
            raise ValueError("此模型的所选规格需要 imatrix，请选择其他量化规格。")
        summary = SIZE_SUMMARY.search(line)
        if summary:
            value, unit = summary.groups()
            size = math.ceil(float(value) * (1024 ** (3 if unit.lower() == "gib" else 2)))
    return size
