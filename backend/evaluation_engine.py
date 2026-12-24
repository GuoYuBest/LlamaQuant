"""Run local chat inference using the evaluation job's owned process."""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import AbstractContextManager
from dataclasses import dataclass
from functools import lru_cache
from http.client import HTTPException
from pathlib import Path
from secrets import token_urlsafe
from threading import Thread
from typing import Literal
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

from .comparison import ComparisonError, _selected_model
from .processes import ManagedProcess
from .quantize import FileSignature, ModelSource, file_signature


class EvaluationError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


@dataclass(frozen=True)
class Prompt:
    prompt: str
    max_tokens: int
    json_schema: dict | None = None


@dataclass(frozen=True)
class Answer:
    content: str
    finish_reason: str
    prompt_tokens: int
    completion_tokens: int
    seconds: float


Arm = Literal["source", "output", "judge"]
OwnedProcess = Callable[[list[str]], AbstractContextManager[ManagedProcess]]
# Match the existing batch evaluator for each tested model.
_MODEL_SLOTS = 4
_MODEL_CONTEXT = 3072
_JUDGE_CONTEXT = 8192
_START_TIMEOUT = 180
_REPLY_TIMEOUT = 2400
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_SERVER_VERSION = re.compile(r"^version:\s*([^\r\n]+)", re.MULTILINE)
_BACKEND_OPTIONS = (
    "--model", "--host", "--port", "--alias", "--api-key", "--offline", "--no-webui",
    "--ctx-size", "--parallel", "--threads", "--gpu-layers", "--batch-size", "--ubatch-size",
    "--reasoning", "--no-context-shift", "--no-warmup", "--no-cache-prompt", "--cache-ram",
)


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_LOCAL_HTTP = build_opener(ProxyHandler({}), _NoRedirects())


@lru_cache(maxsize=8)
def _probe_server(executable: Path, _signature: FileSignature) -> str:
    def probe(flag: str) -> str:
        result = subprocess.run(
            [str(executable), flag], cwd=executable.parent, capture_output=True,
            encoding="utf-8", errors="replace", timeout=5, check=True,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        return result.stdout + result.stderr

    try:
        options = frozenset(re.findall(r"--[a-z][a-z-]*\b", probe("--help")))
        version = _SERVER_VERSION.search(probe("--version"))
    except (OSError, subprocess.SubprocessError) as exc:
        raise EvaluationError("EVALUATION_SERVER_UNAVAILABLE", "无法运行配置的 llama-server.exe。", 503) from exc
    if version is None or not options.issuperset(_BACKEND_OPTIONS):
        raise EvaluationError("EVALUATION_SERVER_UNSUPPORTED", "当前 llama-server.exe 缺少评测所需能力。")
    return version[1].strip()


def _test_port() -> int:
    # The child binds this port after it starts. Verify its random alias before sending any prompts.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reservation:
        reservation.bind(("127.0.0.1", 0))
        return reservation.getsockname()[1]


def _discard_stdout(process: ManagedProcess) -> None:
    try:
        while process.stdout.read(8192):
            pass
    except (OSError, ValueError):
        # The owning job closes the pipe when the child stops.
        pass


@dataclass(frozen=True)
class _ServerClient:
    port: int
    key: str
    alias: str

    def request(self, route: str, timeout: int, body: dict | None = None) -> dict:
        url = f"http://127.0.0.1:{self.port}{route}"
        headers = {"Authorization": f"Bearer {self.key}"}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        with _LOCAL_HTTP.open(Request(url, data=data, headers=headers), timeout=timeout) as response:
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
        try:
            if len(raw) <= _MAX_RESPONSE_BYTES:
                value = json.loads(raw)
                if isinstance(value, dict):
                    return value
        except (ValueError, UnicodeError):
            pass
        raise EvaluationError("EVALUATION_RESPONSE_INVALID", "本机推理返回了无效的响应。", 502)

    def ready(self, process: ManagedProcess, model: Path, check_stop: Callable[[], None]) -> None:
        deadline = time.monotonic() + _START_TIMEOUT
        while time.monotonic() < deadline:
            check_stop()
            if process.poll() is not None:
                raise EvaluationError("EVALUATION_SERVER_EXITED", "本机推理未能加载所选模型。", 503)
            try:
                reply = self.request("/health", 2)
            except HTTPError as exc:
                exc.close()
                if exc.code != 503:
                    raise EvaluationError("EVALUATION_SERVER_MISMATCH", "本机推理服务响应与预期不符。", 503) from exc
            except (OSError, HTTPException):
                pass
            else:
                if reply.get("status") == "ok":
                    break
            time.sleep(0.25)
        else:
            raise EvaluationError("EVALUATION_SERVER_TIMEOUT", "本机推理加载模型超时。", 503)
        try:
            props = self.request("/props", 5)
        except HTTPError as exc:
            exc.close()
            raise EvaluationError("EVALUATION_SERVER_MISMATCH", "无法校验本次推理服务的模型身份。", 503) from exc
        except (OSError, HTTPException) as exc:
            raise EvaluationError("EVALUATION_SERVER_MISMATCH", "无法校验本次推理服务的模型身份。", 503) from exc
        reported = props.get("model_path")
        if (
            props.get("model_alias") != self.alias
            or not isinstance(reported, str)
            or os.path.normcase(os.path.normpath(reported)) != os.path.normcase(os.fspath(model))
            or process.poll() is not None
        ):
            raise EvaluationError("EVALUATION_SERVER_MISMATCH", "本机推理服务加载了不同的模型。", 503)

    def answer(self, prompt: Prompt, check_stop: Callable[[], None]) -> Answer:
        check_stop()
        body = {
            "model": self.alias,
            "messages": [{"role": "user", "content": prompt.prompt}],
            "temperature": 0,
            "seed": 42,
            "cache_prompt": False,
            "chat_template_kwargs": {"enable_thinking": False},
            "max_tokens": prompt.max_tokens,
        }
        if prompt.json_schema is not None:
            body["response_format"] = {"type": "json_schema", "schema": prompt.json_schema}
        started = time.monotonic()
        try:
            reply = self.request("/v1/chat/completions", _REPLY_TIMEOUT, body)
        except HTTPError as exc:
            exc.close()
            check_stop()
            if exc.code == 400:
                raise EvaluationError("EVALUATION_PROMPT_REJECTED", "模型拒绝当前题目，请核对聊天模板或缩短题面。") from exc
            raise EvaluationError("EVALUATION_SERVER_REQUEST_FAILED", f"本机推理请求失败（HTTP {exc.code}）。", 502) from exc
        except UnicodeError as exc:
            raise EvaluationError("EVALUATION_PROMPT_INVALID", "题目必须能够编码为 UTF-8。") from exc
        except (OSError, HTTPException) as exc:
            check_stop()
            raise EvaluationError("EVALUATION_SERVER_REQUEST_FAILED", "本机推理请求中断或超时。", 502) from exc
        check_stop()
        try:
            choice, = reply["choices"]
            message = choice["message"]
            content = message.get("content")
            finish_reason = choice["finish_reason"]
            usage = reply["usage"]
            prompt_tokens = usage["prompt_tokens"]
            completion_tokens = usage["completion_tokens"]
            if (
                reply["model"] != self.alias or message["role"] != "assistant"
                or (content is not None and not isinstance(content, str))
                or not isinstance(finish_reason, str) or not finish_reason
                or any(type(count) is not int or count < 0 for count in (prompt_tokens, completion_tokens))
            ):
                raise ValueError("invalid completion")
            if content is not None:
                content.encode("utf-8")
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise EvaluationError("EVALUATION_RESPONSE_INVALID", "本机推理返回了无效的答案或 token 统计。", 502) from exc
        return Answer(content or "", finish_reason, prompt_tokens, completion_tokens, time.monotonic() - started)


@dataclass(frozen=True)
class EvaluationEngine:
    executable: Path
    signature: FileSignature
    version: str
    source: ModelSource
    output: ModelSource | None
    judge: ModelSource | None = None

    def validate(self) -> None:
        try:
            for model in (self.source, self.output, self.judge):
                if model is not None:
                    model.validate()
        except (OSError, ValueError) as exc:
            raise EvaluationError("EVALUATION_MODEL_CHANGED", "预检后所选模型文件发生变化，请重新评测。", 409) from exc
        try:
            if file_signature(self.executable) != self.signature:
                raise ValueError("llama-server changed")
        except (OSError, ValueError) as exc:
            raise EvaluationError("EVALUATION_SERVER_CHANGED", "评测期间 llama-server.exe 发生变化。", 409) from exc

    def run(
        self, arm: Arm, prompts: Sequence[Prompt], owned_process: OwnedProcess,
        check_stop: Callable[[], None], on_answer: Callable[[], None],
    ) -> list[Answer]:
        model = {"source": self.source, "output": self.output, "judge": self.judge}[arm]
        if model is None:
            raise EvaluationError("EVALUATION_JUDGE_REQUIRED", "请为开放题选择独立裁判模型。")
        if not prompts:
            return []
        check_stop()
        self.validate()
        workers = 1 if arm == "judge" else _MODEL_SLOTS
        context = _JUDGE_CONTEXT if arm == "judge" else _MODEL_CONTEXT
        if any(not 0 < prompt.max_tokens < context for prompt in prompts):
            raise EvaluationError("EVALUATION_PROMPT_INVALID", "题目的输出预算超出评测上下文。")
        try:
            port = _test_port()
        except OSError as exc:
            raise EvaluationError("EVALUATION_SERVER_UNAVAILABLE", "无法为本机推理服务分配端口。", 503) from exc
        client = _ServerClient(port, token_urlsafe(32), "llamaquant-" + uuid4().hex)
        args = [
            str(self.executable), "--model", str(model.entry), "--host", "127.0.0.1",
            "--port", str(client.port), "--alias", client.alias, "--api-key", client.key,
            "--offline", "--no-webui", "--ctx-size", str(context * workers), "--parallel", str(workers),
            "--threads", str(min(12, os.cpu_count() or 1)), "--gpu-layers", "0",
            "--batch-size", "256", "--ubatch-size", "128", "--reasoning", "off",
            "--no-context-shift", "--no-warmup", "--no-cache-prompt", "--cache-ram", "0",
        ]
        reader = None
        answers = {}
        try:
            # Close the owned process before joining HTTP requests, so an error wakes any requests in flight.
            with ThreadPoolExecutor(max_workers=workers) as pool, owned_process(args) as process:
                drain = Thread(target=_discard_stdout, args=(process,), daemon=True, name="llamaquant-eval-log")
                drain.start()
                reader = drain
                client.ready(process, model.entry, check_stop)
                pending = {pool.submit(client.answer, prompt, check_stop): i for i, prompt in enumerate(prompts)}
                try:
                    for future in as_completed(pending):
                        answers[pending[future]] = future.result()
                        check_stop()
                        on_answer()
                finally:
                    for future in pending:
                        future.cancel()
        except OSError as exc:
            check_stop()
            raise EvaluationError("EVALUATION_SERVER_UNAVAILABLE", "无法启动或关闭本机推理服务。", 503) from exc
        finally:
            if reader is not None:
                reader.join(timeout=2)
        check_stop()
        self.validate()
        return [answers[i] for i in range(len(prompts))]


def prepare_engine(
    executable: Path | None, source_path: str, output_path: str, judge_path: str | None,
) -> EvaluationEngine:
    return _prepare_engine(executable, source_path, output_path, judge_path)


def prepare_single_engine(executable: Path | None, model_path: str, judge_path: str | None) -> EvaluationEngine:
    return _prepare_engine(executable, model_path, None, judge_path)


def _prepare_engine(
    executable: Path | None, source_path: str, output_path: str | None, judge_path: str | None,
) -> EvaluationEngine:
    if executable is None:
        raise EvaluationError("EVALUATION_SERVER_NOT_FOUND", "请在工作区设置中选择含 llama-server.exe 的目录。")
    try:
        executable = executable.resolve(strict=True)
        signature = file_signature(executable)
    except (OSError, ValueError, RuntimeError) as exc:
        raise EvaluationError("EVALUATION_SERVER_NOT_FOUND", "当前 llama.cpp 目录没有可用的 llama-server.exe。") from exc
    try:
        source, _ = _selected_model(source_path, "待测模型" if output_path is None else "模型 A")
        output = _selected_model(output_path, "模型 B")[0] if output_path is not None else None
        judge = _selected_model(judge_path, "裁判模型")[0] if judge_path is not None else None
    except ComparisonError as exc:
        raise EvaluationError(exc.code, str(exc), exc.status_code) from exc
    paths = set()
    identities = set()
    for model in (source, output, judge):
        if model is None:
            continue
        model_paths = {os.path.normcase(os.fspath(path)) for path, _ in model.files}
        model_identities = {signature[:2] for _, signature in model.files if signature[1]}
        if paths & model_paths or identities & model_identities:
            message = "待测模型和裁判必须使用各自独立的模型文件。" if output is None else "模型 A、模型 B 和裁判必须使用各自独立的模型文件。"
            raise EvaluationError("EVALUATION_MODELS_OVERLAP", message)
        paths.update(model_paths)
        identities.update(model_identities)
    return EvaluationEngine(executable, signature, _probe_server(executable, signature), source, output, judge)
