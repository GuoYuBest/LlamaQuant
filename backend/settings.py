import logging
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock

from .schemas import WorkspaceUpdate

PROJECT_ROOT = Path(__file__).resolve().parents[1]
logger = logging.getLogger(__name__)


def project_path(value: str | Path) -> Path:
    return (PROJECT_ROOT / Path(value).expanduser()).resolve()


@dataclass(frozen=True)
class Settings:
    model_directory: Path
    output_directory: Path
    quantize_executable: Path | None
    frontend_dist: Path = PROJECT_ROOT / "frontend" / "dist"
    workspace_file: Path = PROJECT_ROOT / ".llamaquant" / "workspace.json"

    @classmethod
    def from_environment(cls) -> "Settings":
        executable = os.environ.get("LLAMAQUANT_QUANTIZE_EXE")
        return cls(
            model_directory=project_path(os.environ.get("LLAMAQUANT_MODEL_DIR") or "models"),
            output_directory=project_path(os.environ.get("LLAMAQUANT_OUTPUT_DIR") or "outputs"),
            quantize_executable=project_path(executable) if executable else None,
        )

    def find_quantize_executable(self, directory: str | None = None) -> Path | None:
        candidate = Path(directory) / "llama-quantize.exe" if directory else self.quantize_executable
        if candidate is not None:
            return candidate if candidate.is_file() else None

        executable = shutil.which("llama-quantize.exe")
        return Path(executable).resolve() if executable else None

    def find_perplexity_executable(self, directory: str | None = None) -> Path | None:
        return self._find_llama_executable("llama-perplexity.exe", directory)

    def find_server_executable(self, directory: str | None = None) -> Path | None:
        return self._find_llama_executable("llama-server.exe", directory)

    def _find_llama_executable(self, filename: str, directory: str | None) -> Path | None:
        if directory:
            candidate = Path(directory) / filename
            return candidate if candidate.is_file() else None
        quantizer = self.quantize_executable or self.find_quantize_executable()
        if quantizer is not None:
            candidate = quantizer.with_name(filename)
            if candidate.is_file():
                return candidate
        executable = shutil.which(filename)
        return Path(executable).resolve() if executable else None


class WorkspacePreferences:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = Lock()
        self._current = self._read()

    def _read(self) -> WorkspaceUpdate:
        try:
            return WorkspaceUpdate.model_validate_json(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return WorkspaceUpdate()
        except (OSError, ValueError) as exc:
            logger.warning("Could not read workspace settings %s: %s", self.path, exc)
            return WorkspaceUpdate()

    def get(self) -> WorkspaceUpdate:
        with self._lock:
            return self._current

    def update(self, changes: WorkspaceUpdate) -> WorkspaceUpdate:
        with self._lock:
            updated = self._current.model_copy(update=changes.model_dump(exclude_unset=True))
            if updated == self._current:
                return self._current
            self._write(updated)
            self._current = updated
            return updated

    def _write(self, choices: WorkspaceUpdate) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        draft_path = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent, suffix=".tmp", delete=False
            ) as draft:
                draft_path = Path(draft.name)
                draft.write(choices.model_dump_json(by_alias=True, exclude_none=True, indent=2))
                draft.flush()
                os.fsync(draft.fileno())
            draft_path.replace(self.path)
        finally:
            if draft_path is not None:
                try:
                    draft_path.unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning("Could not remove workspace settings temporary file %s: %s", draft_path, exc)
