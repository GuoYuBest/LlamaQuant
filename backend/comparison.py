import json
import logging
import math
import os
import re
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .quantize import FileSignature, ModelSource, file_signature, locate_model_source, read_model_source, validate_artifact

CONTEXT_SIZE = 512
MAX_CHUNKS = 8
CHUNK_SUMMARY = re.compile(r"calculating perplexity over\s+(\d+)\s+chunks,\s*n_ctx\s*=\s*(\d+)")
PPL_SUMMARY = re.compile(r"Final estimate:\s*PPL\s*=\s*(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*(?:\+/-|±|$)")
SHORT_SAMPLE = re.compile(r"you need at least\s+(\d+)\s+tokens to evaluate perplexity", re.IGNORECASE)
logger = logging.getLogger(__name__)


class ComparisonError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def source_receipt(source: ModelSource) -> str:
    return json.dumps([(str(path), signature) for path, signature in source.files])


def _contained_output(path: Path, root: Path) -> FileSignature:
    if path.resolve(strict=True).parent != root.resolve(strict=True):
        raise ValueError("Comparison artifact is outside its saved output directory")
    return file_signature(path)


@lru_cache(maxsize=8)
def _probe_perplexity(executable: Path, _signature: FileSignature) -> str:
    def probe(flag: str) -> str:
        result = subprocess.run(
            [str(executable), flag], cwd=executable.parent, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=5, check=True,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        return result.stdout + result.stderr

    try:
        help_text = probe("--help")
        version_text = probe("--version")
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Could not probe llama-perplexity: %s", exc)
        raise ComparisonError("PERPLEXITY_TOOL_UNAVAILABLE", "无法运行当前配置的 llama-perplexity.exe。", 503) from exc
    flags = ("--model", "--file", "--ctx-size", "--batch-size", "--chunks")
    version = re.search(r"^version:\s*([^\r\n]+)", version_text, re.MULTILINE)
    if version is None or any(flag not in help_text for flag in flags):
        raise ComparisonError("PERPLEXITY_TOOL_UNSUPPORTED", "当前 llama-perplexity.exe 缺少评测所需的参数或版本信息。")
    return version.group(1).strip()


@dataclass(frozen=True)
class ComparisonPlan:
    executable: Path
    engine_signature: FileSignature
    engine_version: str
    source: ModelSource
    source_root: Path
    output: ModelSource
    output_root: Path
    source_verified: bool

    def validate(self) -> None:
        try:
            for model, root in ((self.source, self.source_root), (self.output, self.output_root)):
                model.validate()
                if any(not path.resolve(strict=True).is_relative_to(root) for path, _ in model.files):
                    raise ValueError("Comparison model is outside its saved directory")
        except (OSError, RuntimeError, ValueError) as exc:
            raise ComparisonError("COMPARISON_MODEL_CHANGED", "评测期间源模型或量化产物发生变化。", 409) from exc
        try:
            if file_signature(self.executable) != self.engine_signature:
                raise ValueError("Perplexity executable changed")
        except (OSError, ValueError) as exc:
            raise ComparisonError("PERPLEXITY_TOOL_CHANGED", "评测期间 llama-perplexity.exe 发生变化。", 409) from exc

    def command(self, model: Path, corpus: Path) -> list[str]:
        return [
            str(self.executable), "-m", str(model), "-f", str(corpus),
            "-c", str(CONTEXT_SIZE), "-b", str(CONTEXT_SIZE), "--chunks", str(MAX_CHUNKS),
        ]


def _comparison_plan(
    executable: Path | None, source: ModelSource, source_root: Path,
    output: ModelSource, output_root: Path, *, source_verified: bool,
) -> ComparisonPlan:
    if executable is None:
        raise ComparisonError("PERPLEXITY_TOOL_NOT_FOUND", "请在工作区设置中选择含 llama-perplexity.exe 的 llama.cpp 目录。")
    try:
        executable = executable.resolve(strict=True)
        engine_signature = file_signature(executable)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ComparisonError("PERPLEXITY_TOOL_NOT_FOUND", "当前 llama.cpp 目录缺少可用的 llama-perplexity.exe。") from exc

    return ComparisonPlan(
        executable=executable, engine_signature=engine_signature,
        engine_version=_probe_perplexity(executable, engine_signature), source=source,
        source_root=source_root, output=output, output_root=output_root, source_verified=source_verified,
    )


def prepare_comparison(
    executable: Path | None, task_request_json: str, output: Path,
    expected_source: str | None, expected_output: str | None,
) -> ComparisonPlan:
    request = json.loads(task_request_json)
    source_root = Path(request["model_directory"])
    output_root = Path(request["output_directory"])
    source = locate_model_source(source_root, request["model_id"])
    if expected_source is not None:
        recorded_files = tuple((Path(path), tuple(signature)) for path, signature in json.loads(expected_source))
        if source.files != recorded_files:
            raise ComparisonError("COMPARISON_SOURCE_CHANGED", "源模型和量化时记录的文件不一致，请重新量化后评测。", 409)
    try:
        output_signature = _contained_output(output, output_root)
        validate_artifact(output)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ComparisonError("COMPARISON_OUTPUT_UNAVAILABLE", "无法读取量化任务的 GGUF 产物。") from exc
    if expected_output is not None and json.dumps(output_signature) != expected_output:
        raise ComparisonError("COMPARISON_OUTPUT_CHANGED", "量化产物与后台发布的文件不一致，请重新量化后评测。", 409)

    return _comparison_plan(
        executable, source, source_root.resolve(strict=True),
        ModelSource(name=output.stem, entry=output, files=((output, output_signature),)),
        output_root.resolve(strict=True), source_verified=expected_source is not None,
    )


def _selected_model(value: str, label: str) -> tuple[ModelSource, Path]:
    entry = Path(value)
    if not entry.is_absolute() or entry.suffix.lower() != ".gguf":
        raise ComparisonError("INVALID_COMPARISON_MODEL", f"请选择{label}的绝对 GGUF 文件路径。")
    try:
        root = entry.parent.resolve(strict=True)
        source = read_model_source(root, root / entry.name)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ComparisonError(
            "COMPARISON_MODEL_UNAVAILABLE", f"无法读取{label}，请检查 GGUF 文件和分片是否完整。",
        ) from exc
    return source, root


def prepare_standalone_comparison(
    executable: Path | None, source_path: str, output_path: str,
) -> ComparisonPlan:
    source, source_root = _selected_model(source_path, "量化前模型")
    output, output_root = _selected_model(output_path, "量化后模型")
    source_paths = {path for path, _ in source.files}
    source_identities = {signature[:2] for _, signature in source.files if signature[1]}
    if any(path in source_paths or signature[:2] in source_identities for path, signature in output.files):
        raise ComparisonError("COMPARISON_MODELS_OVERLAP", "请选择两个不同的 GGUF 模型文件，量化前后不能使用同一文件或分片。")
    return _comparison_plan(executable, source, source_root, output, output_root, source_verified=False)


def read_perplexity(lines: Iterable[str]) -> tuple[float, int]:
    ppl = None
    chunks = None
    minimum_tokens = None
    for line in lines:
        if match := CHUNK_SUMMARY.search(line):
            count, context = map(int, match.groups())
            if context == CONTEXT_SIZE and 2 <= count <= MAX_CHUNKS:
                chunks = count
        if match := PPL_SUMMARY.search(line):
            score = float(match[1])
            if math.isfinite(score) and score >= 1:
                ppl = score
        if match := SHORT_SAMPLE.search(line):
            minimum_tokens = match[1]

    if minimum_tokens is not None:
        raise ComparisonError("COMPARISON_SAMPLE_TOO_SHORT", f"评测文本太短。当前设置至少需要 {minimum_tokens} 个 token。")
    if ppl is None or chunks is None:
        raise ComparisonError("PERPLEXITY_RESULT_UNAVAILABLE", "评测工具未输出完整的困惑度结果。请检查模型和可用内存，再重试。")
    return ppl, chunks
