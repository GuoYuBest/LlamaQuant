from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import RLock, Thread
from typing import TYPE_CHECKING
from uuid import uuid4

from .comparison import (
    CONTEXT_SIZE,
    MAX_CHUNKS,
    ComparisonError,
    ComparisonPlan,
    prepare_comparison,
    prepare_standalone_comparison,
    read_perplexity,
    source_receipt,
)
from .evaluation_engine import EvaluationEngine, EvaluationError, prepare_engine, prepare_single_engine
from .evaluation_records import (
    DATASET_DIRECTORY,
    DEFAULT_DATASETS,
    EVALUATION_RECORDS_SCHEMA,
    EVALUATION_SELECT,
    comparison_result,
    dataset_summary,
    evaluation_model_identity,
    find_evaluation_baseline,
    history_item,
    is_baseline_establishment,
    scoring_protocol,
)
from .evaluation_scoring import (
    EvaluationDataset, load_review, parse_dataset, score_code, score_single_code, score_single_text,
    score_text, stage_code, stage_single_code,
)
from .processes import ManagedProcess
from .quantize import QuantizationError
from .schemas import (
    ComparisonMetrics,
    ComparisonPhase,
    ComparisonSnapshot,
    ComparisonStart,
    ErrorDetail,
    EvaluationBaselineStatus,
    EvaluationDatasetSave,
    EvaluationDatasetSummary,
    EvaluationKind,
    EvaluationLibrary,
    EvaluationResult,
    EvaluationReview,
    EvaluationSnapshot,
    EvaluationStart,
    Pagination,
    SoloEvaluationScore,
    SoloEvaluationStart,
    StandaloneComparisonStart,
    TaskLogs,
    TaskSnapshot,
    TaskStart,
)

if TYPE_CHECKING:
    from .quantize import QuantizationPlan

logger = logging.getLogger(__name__)
ACTIVE = ("CHECKING", "RUNNING", "PAUSED", "CANCELLING")
ACTIVE_QUERY = "status IN ('CHECKING', 'RUNNING', 'PAUSED', 'CANCELLING')"
ACTIVE_COMPARISONS = "status IN ('RUNNING', 'CANCELLING')"
ACTIVE_EVALUATIONS = ACTIVE_COMPARISONS
PROGRESS = re.compile(r"^\[\s*(\d+)\s*/\s*(\d+)\s*\]")

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    request_json TEXT NOT NULL,
    model_name TEXT NOT NULL,
    quantization TEXT NOT NULL,
    output_path TEXT NOT NULL,
    draft_path TEXT NOT NULL,
    draft_claimed INTEGER NOT NULL DEFAULT 0,
    engine_path TEXT NOT NULL,
    engine_version TEXT,
    status TEXT NOT NULL,
    started_at REAL NOT NULL,
    finished_at REAL,
    paused_at REAL,
    paused_seconds REAL NOT NULL DEFAULT 0,
    estimated_bytes INTEGER,
    processed_tensors INTEGER,
    total_tensors INTEGER,
    error_code TEXT,
    error_message TEXT,
    publish_receipt TEXT
);
CREATE TABLE IF NOT EXISTS task_logs (
    cursor INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    line TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS task_logs_read ON task_logs(task_id, cursor);
CREATE TABLE IF NOT EXISTS task_source_receipts (
    task_id TEXT PRIMARY KEY REFERENCES tasks(id),
    source_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS evaluations (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    request_json TEXT NOT NULL,
    sample_name TEXT NOT NULL,
    source_path TEXT NOT NULL,
    output_path TEXT NOT NULL,
    judge_path TEXT,
    engine_version TEXT NOT NULL,
    status TEXT NOT NULL,
    phase TEXT,
    case_count INTEGER NOT NULL,
    completed INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL,
    active_since REAL,
    elapsed_seconds REAL NOT NULL DEFAULT 0,
    review_digest TEXT,
    review_started INTEGER NOT NULL DEFAULT 0,
    result_json TEXT,
    error_code TEXT,
    error_message TEXT
);
CREATE INDEX IF NOT EXISTS evaluations_kind ON evaluations(kind);
"""

COMPARISONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS comparisons (
    id TEXT PRIMARY KEY,
    task_id TEXT REFERENCES tasks(id),
    source_path TEXT,
    output_path TEXT,
    sample_name TEXT,
    text_sha256 TEXT NOT NULL,
    corpus_name TEXT,
    engine_version TEXT NOT NULL,
    context_size INTEGER NOT NULL,
    max_chunks INTEGER NOT NULL,
    source_verified INTEGER NOT NULL,
    status TEXT NOT NULL,
    phase TEXT,
    metrics_json TEXT,
    error_code TEXT,
    error_message TEXT,
    CHECK (
        (task_id IS NULL AND source_path IS NOT NULL AND output_path IS NOT NULL) OR
        (task_id IS NOT NULL AND source_path IS NULL AND output_path IS NULL)
    )
)
"""


class JobError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


class _StopRequested(Exception):
    pass


@dataclass
class _ActiveJob:
    id: str
    process: ManagedProcess | None = None
    thread: Thread | None = None
    cancelled: bool = False
    draft_owned: bool = False


def _lock_workspace(path: Path):
    lease = path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            lease.seek(0)
            msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lease.close()
        raise
    return lease


def _snapshot(row: sqlite3.Row) -> TaskSnapshot:
    end = row["finished_at"] or row["paused_at"] or time.time()
    return TaskSnapshot(
        id=row["id"],
        model_name=row["model_name"],
        quantization=row["quantization"],
        output_path=row["output_path"],
        status=row["status"],
        estimated_bytes=row["estimated_bytes"],
        elapsed_seconds=int(max(0, end - row["started_at"] - row["paused_seconds"])),
        processed_tensors=row["processed_tensors"],
        total_tensors=row["total_tensors"],
        error=ErrorDetail(code=row["error_code"], message=row["error_message"]) if row["error_code"] else None,
    )


def _comparison_snapshot(row: sqlite3.Row) -> ComparisonSnapshot:
    return ComparisonSnapshot(
        id=row["id"], status=row["status"], phase=row["phase"], sample_name=row["sample_name"],
        text_sha256=row["text_sha256"], engine_version=row["engine_version"], context_size=row["context_size"],
        max_chunks=row["max_chunks"], source_verified=bool(row["source_verified"]),
        source_path=row["source_path"], output_path=row["output_path"],
        metrics=ComparisonMetrics.model_validate_json(row["metrics_json"]) if row["metrics_json"] else None,
        error=ErrorDetail(code=row["error_code"], message=row["error_message"]) if row["error_code"] else None,
    )


def _evaluation_snapshot(row: sqlite3.Row) -> EvaluationSnapshot:
    elapsed = row["elapsed_seconds"]
    if row["active_since"] is not None:
        elapsed += max(0, time.time() - row["active_since"])
    return EvaluationSnapshot(
        id=row["id"], kind=row["kind"], status=row["status"], phase=row["phase"],
        sample_name=row["sample_name"], source_path=row["source_path"], output_path=row["output_path"],
        judge_path=row["judge_path"], engine_version=row["engine_version"],
        case_count=row["case_count"], completed=row["completed"], total=row["total"],
        elapsed_seconds=int(elapsed),
        result=EvaluationResult.model_validate_json(row["result_json"]) if row["result_json"] else None,
        error=ErrorDetail(code=row["error_code"], message=row["error_message"]) if row["error_code"] else None,
        model_path=row["output_path"] if row["dataset_id"] else None, dataset_id=row["dataset_id"],
        baseline_model_path=row["baseline_model_path"], baseline_evaluation_id=row["baseline_id"],
        created_at=row["created_at"],
        establish_baseline=is_baseline_establishment(row),
    )


def _prepare_solo_engine(
    executable: Path | None, model_path: str, judge_path: str | None, dataset: EvaluationDataset,
) -> EvaluationEngine:
    if dataset.has_open and not judge_path:
        raise EvaluationError("JUDGE_MODEL_REQUIRED", "评测集含开放题，请先在工作区设置中配置独立裁判模型。")
    return prepare_single_engine(executable, model_path, judge_path if dataset.has_open else None)


def _normalized_model_path(path: str | None) -> str | None:
    return os.path.normcase(os.path.normpath(path)) if path else None


def _artifact_identity(path: Path) -> str:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise OSError("Quantization artifact is not a regular file")
    return json.dumps([info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns])


def _init_comparisons(db: sqlite3.Connection) -> None:
    db.execute("BEGIN IMMEDIATE")
    columns = {column["name"] for column in db.execute("PRAGMA table_info(comparisons)")}
    if columns and "source_path" not in columns:
        db.execute("ALTER TABLE comparisons RENAME TO comparisons_before_standalone")
        db.execute(COMPARISONS_SCHEMA)
        db.execute("""INSERT INTO comparisons (
            rowid, id, task_id, sample_name, text_sha256, corpus_name, engine_version,
            context_size, max_chunks, source_verified, status, phase, metrics_json, error_code, error_message
        ) SELECT rowid, id, task_id, sample_name, text_sha256, corpus_name, engine_version,
            context_size, max_chunks, source_verified, status, phase, metrics_json, error_code, error_message
            FROM comparisons_before_standalone""")
        db.execute("DROP TABLE comparisons_before_standalone")
    else:
        db.execute(COMPARISONS_SCHEMA)
    db.execute("CREATE INDEX IF NOT EXISTS comparisons_task ON comparisons(task_id)")


def _publish(draft: Path, output: Path) -> None:
    if os.name == "nt":
        draft.rename(output)
    else:
        os.link(draft, output)
        draft.unlink()


class Jobs:
    def __init__(self, database: Path) -> None:
        self._database = database
        self._lock = RLock()
        self._active: _ActiveJob | None = None
        self._closing = False
        database.parent.mkdir(parents=True, exist_ok=True)
        self._lease = _lock_workspace(database.with_name(database.name + ".lock"))
        try:
            with self._db() as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript(SCHEMA)
                db.executescript(EVALUATION_RECORDS_SCHEMA)
                _init_comparisons(db)
            self._recover()
            self._recover_comparisons()
            self._recover_evaluations()
            self._seed_evaluation_datasets()
        except BaseException:
            self._lease.close()
            raise

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self._database, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            with db:
                yield db

    def _recover(self) -> None:
        with self._db() as db:
            rows = db.execute(f"SELECT * FROM tasks WHERE {ACTIVE_QUERY}").fetchall()
        for row in rows:
            published = False
            if row["publish_receipt"]:
                try:
                    published = _artifact_identity(Path(row["output_path"])) == row["publish_receipt"]
                except FileNotFoundError:
                    pass

            # The workspace lease excludes another live instance. The Windows
            # job hosting its quantizer is closed when the previous owner exits.
            if row["draft_claimed"]:
                Path(row["draft_path"]).unlink(missing_ok=True)
            if published:
                self._finish(row["id"], "SUCCEEDED")
            elif row["status"] == "CANCELLING":
                self._finish(row["id"], "CANCELLED")
            else:
                self._finish(row["id"], "INTERRUPTED", "BACKEND_RESTARTED", "后台重新启动，量化任务已中断。")

    def _recover_comparisons(self) -> None:
        with self._db() as db:
            rows = db.execute(
                f"SELECT id, status, corpus_name FROM comparisons WHERE {ACTIVE_COMPARISONS} OR corpus_name IS NOT NULL"
            ).fetchall()
        for row in rows:
            status = row["status"]
            corpus = self._database.parent / row["corpus_name"] if row["corpus_name"] else None
            try:
                if corpus is not None:
                    corpus.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Could not clean interrupted comparison %s: %s", row["id"], exc)
                self._finish_comparison(
                    row["id"], "FAILED", error=ErrorDetail(code="COMPARISON_CLEANUP_FAILED", message="无法清理临时评测文本。"),
                    retain_corpus=True,
                )
                continue
            if status == "CANCELLING":
                self._finish_comparison(row["id"], "CANCELLED")
            elif status == "RUNNING":
                self._finish_comparison(row["id"], "INTERRUPTED", error=ErrorDetail(
                    code="BACKEND_RESTARTED", message="后台已重启，评测中断。",
                ))
            else:
                with self._db() as db:
                    db.execute("UPDATE comparisons SET corpus_name = NULL WHERE id = ?", (row["id"],))

    def _recover_evaluations(self) -> None:
        with self._db() as db:
            db.execute(
                f"""UPDATE evaluations SET
                    elapsed_seconds = elapsed_seconds + coalesce(max(0, ? - active_since), 0),
                    active_since = NULL, phase = NULL,
                    error_code = CASE WHEN status = 'RUNNING' THEN 'BACKEND_RESTARTED' END,
                    error_message = CASE WHEN status = 'RUNNING' THEN '后台已重启，评测中断。' END,
                    status = CASE WHEN status = 'CANCELLING' THEN 'CANCELLED' ELSE 'INTERRUPTED' END
                WHERE {ACTIVE_EVALUATIONS}""",
                (time.time(),),
            )

    def _find(self, db: sqlite3.Connection, task_id: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise JobError(404, "TASK_NOT_FOUND", "找不到该量化任务。")
        return row

    def get(self, task_id: str) -> TaskSnapshot:
        with self._db() as db:
            return _snapshot(self._find(db, task_id))

    def current(self) -> TaskSnapshot | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM tasks ORDER BY rowid DESC LIMIT 1").fetchone()
        return _snapshot(row) if row is not None else None

    def logs(self, task_id: str, cursor: int) -> TaskLogs:
        with self._db() as db:
            self._find(db, task_id)
            lines = db.execute(
                "SELECT cursor, line FROM task_logs WHERE task_id = ? AND cursor > ? ORDER BY cursor LIMIT 200",
                (task_id, cursor),
            ).fetchall()
        return TaskLogs(lines=[line["line"] for line in lines], next_cursor=lines[-1]["cursor"] if lines else cursor)

    def comparison(self, task_id: str | None) -> ComparisonSnapshot | None:
        with self._db() as db:
            if task_id is not None:
                self._find(db, task_id)
            row = db.execute(
                "SELECT * FROM comparisons WHERE task_id IS ? ORDER BY rowid DESC LIMIT 1", (task_id,),
            ).fetchone()
        return _comparison_snapshot(row) if row is not None else None

    def _comparison_replay(
        self, db: sqlite3.Connection, task_id: str | None, request: ComparisonStart, digest: str,
        source_path: str | None, output_path: str | None,
    ) -> ComparisonSnapshot | None:
        row = db.execute("SELECT * FROM comparisons WHERE id = ?", (request.request_id,)).fetchone()
        if row is None:
            return None
        if (
            row["task_id"] != task_id or row["text_sha256"] != digest or row["sample_name"] != request.sample_name
            or row["source_path"] != source_path or row["output_path"] != output_path
        ):
            raise JobError(409, "REQUEST_ID_REUSED", "此启动请求标识已用于不同的评测参数。")
        return _comparison_snapshot(row)

    def start_comparison(
        self, task_id: str | None, request: ComparisonStart, executable: Path | None,
    ) -> ComparisonSnapshot:
        if not request.text.strip() or "\x00" in request.text:
            raise JobError(422, "INVALID_COMPARISON_SAMPLE", "请选择或粘贴有效的评测文本。")
        try:
            text = request.text.encode("utf-8")
        except UnicodeError as exc:
            raise JobError(422, "INVALID_COMPARISON_SAMPLE", "评测文本必须能够编码为 UTF-8。") from exc
        digest = hashlib.sha256(text).hexdigest()
        source_path = request.source_path if isinstance(request, StandaloneComparisonStart) else None
        output_path = request.output_path if isinstance(request, StandaloneComparisonStart) else None
        task = None
        receipt = None
        with self._lock, self._db() as db:
            existing = self._comparison_replay(db, task_id, request, digest, source_path, output_path)
            if existing is not None:
                return existing
            if task_id is not None:
                task = self._find(db, task_id)
                if task["status"] != "SUCCEEDED":
                    raise JobError(409, "TASK_NOT_SUCCEEDED", "量化成功后才能评测对比。")
                receipt = db.execute(
                    "SELECT source_json FROM task_source_receipts WHERE task_id = ?", (task_id,),
                ).fetchone()
            self._check_idle(db)
        try:
            if task is None:
                assert source_path is not None and output_path is not None
                plan = prepare_standalone_comparison(executable, source_path, output_path)
            else:
                plan = prepare_comparison(
                    executable, task["request_json"], Path(task["output_path"]),
                    receipt["source_json"] if receipt is not None else None, task["publish_receipt"],
                )
        except (ComparisonError, QuantizationError) as exc:
            raise JobError(exc.status_code, exc.code, str(exc)) from exc

        comparison_id = request.request_id
        corpus = self._database.parent / f"comparison-{uuid4().hex}.txt"
        with self._lock:
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                existing = self._comparison_replay(db, task_id, request, digest, source_path, output_path)
                if existing is not None:
                    return existing
                self._check_idle(db)
                db.execute(
                    """INSERT INTO comparisons (
                        id, task_id, source_path, output_path, sample_name, text_sha256, corpus_name, engine_version,
                        context_size, max_chunks, source_verified, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'RUNNING')""",
                    (
                        comparison_id, task_id, source_path, output_path, request.sample_name, digest, corpus.name, plan.engine_version,
                        CONTEXT_SIZE, MAX_CHUNKS, plan.source_verified,
                    ),
                )
                initial = _comparison_snapshot(db.execute("SELECT * FROM comparisons WHERE id = ?", (comparison_id,)).fetchone())
            active = _ActiveJob(comparison_id)
            active.thread = Thread(
                target=self._run_comparison, args=(active, plan, corpus, text), name=f"compare-{comparison_id[:8]}",
            )
            self._active = active
            try:
                active.thread.start()
            except RuntimeError:
                self._active = None
                self._finish_comparison(comparison_id, "FAILED", error=ErrorDetail(
                    code="WORKER_START_FAILED", message="后台无法启动评测。",
                ))
                return self._comparison_by_id(task_id, comparison_id)
            return initial

    def _comparison_by_id(self, task_id: str | None, comparison_id: str) -> ComparisonSnapshot:
        with self._db() as db:
            row = db.execute("SELECT * FROM comparisons WHERE id = ? AND task_id IS ?", (comparison_id, task_id)).fetchone()
        if row is None:
            raise JobError(404, "COMPARISON_NOT_FOUND", "找不到该评测任务。")
        return _comparison_snapshot(row)

    def cancel_comparison(self, task_id: str | None, comparison_id: str) -> ComparisonSnapshot:
        with self._lock:
            comparison = self._comparison_by_id(task_id, comparison_id)
            if comparison.status in {"CANCELLING", "CANCELLED"}:
                return comparison
            active = self._active
            if comparison.status != "RUNNING" or active is None or active.id != comparison_id:
                raise JobError(409, "COMPARISON_NOT_ACTIVE", "该评测已经结束，无法取消。")
            process = active.process
            try:
                if process is not None and process.poll() is None:
                    process.terminate()
            except OSError as exc:
                logger.warning("Could not terminate comparison %s: %s", comparison_id, exc)
                raise JobError(503, "PROCESS_CONTROL_FAILED", "无法终止评测子进程。") from exc
            active.cancelled = True
            with self._db() as db:
                db.execute("UPDATE comparisons SET status = 'CANCELLING' WHERE id = ?", (comparison_id,))
            return self._comparison_by_id(task_id, comparison_id)

    def _find_evaluation(self, db: sqlite3.Connection, evaluation_id: str) -> sqlite3.Row:
        row = db.execute(EVALUATION_SELECT + " WHERE e.id = ?", (evaluation_id,)).fetchone()
        if row is None:
            raise JobError(404, "EVALUATION_NOT_FOUND", "找不到该评测任务。")
        return row

    def evaluation(self, evaluation_id: str) -> EvaluationSnapshot:
        with self._db() as db:
            return _evaluation_snapshot(self._find_evaluation(db, evaluation_id))

    def current_evaluations(self) -> list[EvaluationSnapshot]:
        with self._db() as db:
            rows = db.execute(
                EVALUATION_SELECT + """ WHERE e.rowid IN (
                    SELECT max(rowid) FROM evaluations GROUP BY kind
                ) ORDER BY e.rowid DESC"""
            ).fetchall()
        return [_evaluation_snapshot(row) for row in rows]

    def _evaluation_replay(
        self, db: sqlite3.Connection, evaluation_id: str, payload: str,
    ) -> EvaluationSnapshot | None:
        row = db.execute(EVALUATION_SELECT + " WHERE e.id = ?", (evaluation_id,)).fetchone()
        if row is None:
            return None
        if row["request_json"] != payload:
            raise JobError(409, "REQUEST_ID_REUSED", "此启动请求标识已用于不同的评测参数。")
        return _evaluation_snapshot(row)

    def _seed_evaluation_datasets(self) -> None:
        with self._db() as db:
            configured = {row["kind"] for row in db.execute("SELECT kind FROM evaluation_dataset_selections")}
        for kind, name in DEFAULT_DATASETS.items():
            if kind in configured:
                continue
            try:
                with (DATASET_DIRECTORY / name).open("rb") as dataset:
                    raw = dataset.read(1_048_577)
                request = EvaluationDatasetSave(kind=kind, name=name, text=raw.decode("utf-8"))
                self.save_evaluation_dataset(request)
            except FileNotFoundError:
                continue
            except (OSError, ValueError, JobError) as exc:
                logger.warning("Could not load default evaluation dataset %s: %s", name, exc)

    def save_evaluation_dataset(self, request: EvaluationDatasetSave) -> EvaluationDatasetSummary:
        try:
            dataset = parse_dataset(request.kind, request.text)
        except EvaluationError as exc:
            raise JobError(exc.status_code, exc.code, str(exc)) from exc
        # Browser uploads and local readers can differ only in the BOM or line endings.
        text = request.text.removeprefix("\ufeff").replace("\r\n", "\n")
        dataset_id = hashlib.sha256(text.encode("utf-8")).hexdigest()
        with self._lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """INSERT INTO evaluation_datasets(kind, id, name, text, case_count, open_count)
                   VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(kind, id) DO NOTHING""",
                (request.kind, dataset_id, request.name, text, len(dataset.cases), dataset.open_count),
            )
            db.execute(
                """INSERT INTO evaluation_dataset_selections(kind, dataset_id) VALUES (?, ?)
                   ON CONFLICT(kind) DO UPDATE SET dataset_id = excluded.dataset_id""",
                (request.kind, dataset_id),
            )
            row = db.execute(
                "SELECT * FROM evaluation_datasets WHERE kind = ? AND id = ?", (request.kind, dataset_id),
            ).fetchone()
            return dataset_summary(row)

    def _fixed_baseline_statuses(
        self, datasets: list[sqlite3.Row], executable: Path | None, judge_path: str | None, baseline_path: str,
    ) -> list[EvaluationBaselineStatus]:
        states = []
        for saved in datasets:
            kind, dataset_id = saved["kind"], saved["id"]
            try:
                dataset = parse_dataset(kind, saved["text"])
                engine = _prepare_solo_engine(executable, baseline_path, judge_path, dataset)
                engine.validate()
            except EvaluationError as exc:
                states.append(EvaluationBaselineStatus(
                    kind=kind, dataset_id=dataset_id, state="unavailable", reason=str(exc),
                ))
                continue
            protocol = scoring_protocol(engine, dataset)
            model_identity = evaluation_model_identity(engine.source)
            with self._db() as db:
                baseline_id = find_evaluation_baseline(db, kind, dataset_id, protocol, model_identity)
            states.append(EvaluationBaselineStatus(
                kind=kind, dataset_id=dataset_id, state="ready" if baseline_id else "missing",
                evaluation_id=baseline_id,
            ))
        return states

    def evaluation_library(
        self, page: int, page_size: int, *, baseline_path: str | None = None, executable: Path | None = None,
        judge_path: str | None = None,
    ) -> EvaluationLibrary:
        with self._db() as db:
            db.execute("BEGIN")
            datasets = db.execute("""SELECT d.* FROM evaluation_datasets d
                JOIN evaluation_dataset_selections s ON s.kind = d.kind AND s.dataset_id = d.id
                ORDER BY d.kind""").fetchall()
            total = db.execute("SELECT count(*) FROM evaluations").fetchone()[0]
            offset = (page - 1) * page_size
            rows = db.execute(EVALUATION_SELECT + " ORDER BY e.rowid DESC LIMIT ? OFFSET ?",
                              (page_size, offset)).fetchall() if offset < total else []
        return EvaluationLibrary(
            datasets=[dataset_summary(row) for row in datasets], history=[history_item(row) for row in rows],
            pagination=Pagination(page=page, page_size=page_size, total_items=total,
                                  total_pages=(total + page_size - 1) // page_size),
            baselines=self._fixed_baseline_statuses(datasets, executable, judge_path, baseline_path)
            if page == 1 and baseline_path else [],
        )

    def start_solo_evaluation(
        self, request: SoloEvaluationStart, executable: Path | None, judge_path: str | None, *,
        baseline_path: str | None = None,
    ) -> EvaluationSnapshot:
        evaluation_id = request.request_id
        payload = json.dumps({"mode": "solo", **request.model_dump(exclude={"request_id"}, exclude_defaults=True)},
                             ensure_ascii=False, sort_keys=True)
        with self._lock, self._db() as db:
            existing = self._evaluation_replay(db, evaluation_id, payload)
            if existing is not None:
                return existing
            normalized_baseline = _normalized_model_path(baseline_path)
            if ("expected_baseline_path" in request.model_fields_set
                    and _normalized_model_path(request.expected_baseline_path) != normalized_baseline):
                raise JobError(409, "WORKSPACE_CHANGED", "基线模型设置已变更，请刷新后重新核对。")
            if request.establish_baseline and (not baseline_path
                                               or _normalized_model_path(request.model_path) != normalized_baseline):
                raise JobError(409, "WORKSPACE_CHANGED", "请使用工作区设置中已保存的基线模型建立成绩。")
            self._check_idle(db)
            saved = db.execute("SELECT * FROM evaluation_datasets WHERE kind = ? AND id = ?",
                               (request.kind, request.dataset_id)).fetchone()
        if saved is None:
            raise JobError(404, "EVALUATION_DATASET_NOT_FOUND", "找不到这份已保存的评测集。")
        try:
            dataset = parse_dataset(request.kind, saved["text"])
            model_path = baseline_path if request.establish_baseline and baseline_path else request.model_path
            engine = _prepare_solo_engine(executable, model_path, judge_path, dataset)
            fixed_engine = None
            if baseline_path:
                fixed_engine = engine if request.establish_baseline else _prepare_solo_engine(
                    executable, baseline_path, judge_path, dataset,
                )
        except EvaluationError as exc:
            raise JobError(exc.status_code, exc.code, str(exc)) from exc
        protocol = scoring_protocol(engine, dataset)
        model_identity = evaluation_model_identity(engine.source)
        with self._lock:
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                existing = self._evaluation_replay(db, evaluation_id, payload)
                if existing is not None:
                    return existing
                self._check_idle(db)
                fixed_identity = None
                if fixed_engine is not None:
                    try:
                        engine.validate()
                        fixed_engine.validate()
                    except EvaluationError as exc:
                        raise JobError(exc.status_code, exc.code, str(exc)) from exc
                    fixed_identity = evaluation_model_identity(fixed_engine.source)
                baseline_id = find_evaluation_baseline(db, request.kind, request.dataset_id, protocol, fixed_identity)
                if request.establish_baseline and baseline_id is not None:
                    raise JobError(409, "EVALUATION_BASELINE_ALREADY_READY", "这份评测集已有固定基线成绩。")
                if fixed_identity is not None and baseline_id is None and not request.establish_baseline:
                    raise JobError(409, "EVALUATION_BASELINE_REQUIRED", "请先为这份评测集建立固定基线成绩。")
                created = time.time()
                db.execute(
                    """INSERT INTO evaluations(id, kind, request_json, sample_name, source_path, output_path, judge_path,
                         engine_version, status, phase, case_count, total, active_since)
                       VALUES (?, ?, ?, ?, '', ?, ?, ?, 'RUNNING', 'OUTPUT', ?, ?, ?)""",
                    (evaluation_id, request.kind, payload, saved["name"], str(engine.source.entry),
                     str(engine.judge.entry) if engine.judge else None, engine.version,
                     len(dataset.cases), len(dataset.cases) + dataset.open_count, created),
                )
                db.execute(
                    """INSERT INTO solo_evaluations(evaluation_id, dataset_id, protocol_key, model_identity,
                         baseline_id, created_at) VALUES (?, ?, ?, ?, ?, ?)""",
                    (evaluation_id, request.dataset_id, protocol, model_identity, baseline_id, created),
                )
            return self._start_evaluation_worker(
                evaluation_id, lambda active: self._generate_evaluation(active, request.kind, engine, dataset, single=True),
            )

    def start_evaluation(self, request: EvaluationStart, executable: Path | None) -> EvaluationSnapshot:
        evaluation_id = request.request_id
        try:
            text = request.text.encode("utf-8")
        except UnicodeError as exc:
            raise JobError(422, "INVALID_EVALUATION_DATASET", "评测集必须能编码为 UTF-8。") from exc
        if len(text) > 1048576:
            raise JobError(422, "INVALID_EVALUATION_DATASET", "评测集最大为 1 MiB。")
        payload = json.dumps({
            **request.model_dump(exclude={"request_id", "text"}),
            "dataset_sha256": hashlib.sha256(text).hexdigest(),
        }, ensure_ascii=False, sort_keys=True)
        with self._lock, self._db() as db:
            existing = self._evaluation_replay(db, evaluation_id, payload)
            if existing is not None:
                return existing
            self._check_idle(db)
        try:
            dataset = parse_dataset(request.kind, request.text)
            if dataset.has_open and not request.judge_path:
                raise EvaluationError("JUDGE_MODEL_REQUIRED", "评测集含开放题，请选择独立的盲评裁判模型。")
            judge_path = request.judge_path if dataset.has_open else None
            engine = prepare_engine(executable, request.source_path, request.output_path, judge_path)
        except EvaluationError as exc:
            raise JobError(exc.status_code, exc.code, str(exc)) from exc
        with self._lock:
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                existing = self._evaluation_replay(db, evaluation_id, payload)
                if existing is not None:
                    return existing
                self._check_idle(db)
                db.execute(
                    """INSERT INTO evaluations(
                        id, kind, request_json, sample_name, source_path, output_path, judge_path,
                        engine_version, status, phase, case_count, total, active_since
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'RUNNING', 'SOURCE', ?, ?, ?)""",
                    (evaluation_id, request.kind, payload, request.sample_name, request.source_path,
                     request.output_path, judge_path, engine.version, len(dataset.case_ids),
                     2 * (len(dataset.case_ids) + dataset.open_count), time.time()),
                )
            return self._start_evaluation_worker(
                evaluation_id, lambda active: self._generate_evaluation(active, request.kind, engine, dataset),
            )

    def _evaluation_directory(self, evaluation_id: str) -> Path:
        return self._database.parent / "evaluations" / evaluation_id

    def evaluation_review(self, evaluation_id: str) -> EvaluationReview:
        with self._db() as db:
            row = self._find_evaluation(db, evaluation_id)
        if row["status"] != "REVIEW_REQUIRED":
            raise JobError(409, "EVALUATION_REVIEW_UNAVAILABLE", "该任务目前没有待审阅的补丁。")
        try:
            review = EvaluationReview.model_validate(load_review(
                self._evaluation_directory(evaluation_id), single=row["dataset_id"] is not None,
            ))
        except EvaluationError as exc:
            raise JobError(exc.status_code, exc.code, str(exc)) from exc
        if review.digest != row["review_digest"]:
            raise JobError(409, "EVALUATION_REVIEW_CHANGED", "待审补丁已经变化，请重新开始代码修复评测。")
        return review

    def approve_evaluation(self, evaluation_id: str, digest: str) -> EvaluationSnapshot:
        with self._lock:
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                row = self._find_evaluation(db, evaluation_id)
                if row["review_digest"] != digest:
                    raise JobError(409, "EVALUATION_REVIEW_CHANGED", "待审补丁与审阅记录不匹配，请检查补丁。")
                if row["review_started"]:
                    return _evaluation_snapshot(row)
                if row["status"] != "REVIEW_REQUIRED":
                    raise JobError(409, "EVALUATION_REVIEW_UNAVAILABLE", "该任务目前没有待审阅的补丁。")
                self._check_idle(db)
                db.execute(
                    """UPDATE evaluations SET status = 'RUNNING', phase = 'PATCH_TESTS',
                        active_since = ?, review_started = 1 WHERE id = ?""",
                    (time.time(), evaluation_id),
                )
            return self._start_evaluation_worker(
                evaluation_id,
                lambda active: (self._test_evaluation_patches(active, digest, single=row["dataset_id"] is not None), None),
            )

    def cancel_evaluation(self, evaluation_id: str) -> EvaluationSnapshot:
        with self._lock, self._db() as db:
            row = self._find_evaluation(db, evaluation_id)
            if row["status"] in {"CANCELLING", "CANCELLED"}:
                return _evaluation_snapshot(row)
            if row["status"] == "REVIEW_REQUIRED":
                db.execute("UPDATE evaluations SET status = 'CANCELLED' WHERE id = ?", (evaluation_id,))
            else:
                active = self._active
                if row["status"] != "RUNNING" or active is None or active.id != evaluation_id:
                    raise JobError(409, "EVALUATION_NOT_ACTIVE", "该评测已经结束，无法取消。")
                try:
                    if active.process is not None and active.process.poll() is None:
                        active.process.terminate()
                except OSError as exc:
                    logger.warning("Could not terminate evaluation %s: %s", evaluation_id, exc)
                    raise JobError(503, "PROCESS_CONTROL_FAILED", "无法终止评测子进程。") from exc
                active.cancelled = True
                db.execute("UPDATE evaluations SET status = 'CANCELLING' WHERE id = ?", (evaluation_id,))
            return _evaluation_snapshot(self._find_evaluation(db, evaluation_id))

    def _start_evaluation_worker(
        self, evaluation_id: str,
        work: Callable[[_ActiveJob], tuple[EvaluationResult | SoloEvaluationScore | None, str | None]],
    ) -> EvaluationSnapshot:
        initial = self.evaluation(evaluation_id)
        active = _ActiveJob(evaluation_id)
        active.thread = Thread(
            target=self._run_evaluation, args=(active, work), name=f"evaluation-{evaluation_id[:8]}",
        )
        self._active = active
        try:
            active.thread.start()
        except RuntimeError:
            self._active = None
            self._finish_evaluation(evaluation_id, "FAILED", error=ErrorDetail(
                code="WORKER_START_FAILED", message="后台无法启动评测。",
            ))
            return self.evaluation(evaluation_id)
        return initial

    def _finish_evaluation(
        self, evaluation_id: str, status: str, *, result: EvaluationResult | SoloEvaluationScore | None = None,
        review_digest: str | None = None, error: ErrorDetail | None = None,
    ) -> None:
        with self._db() as db:
            if isinstance(result, SoloEvaluationScore):
                row = db.execute(
                    """SELECT best.score_json FROM solo_evaluations current
                       LEFT JOIN solo_evaluations best ON current.baseline_id = best.evaluation_id
                       WHERE current.evaluation_id = ?""", (evaluation_id,),
                ).fetchone()
                baseline = SoloEvaluationScore.model_validate_json(row["score_json"]) if row["score_json"] else None
                db.execute("UPDATE solo_evaluations SET rank = ?, score_json = ? WHERE evaluation_id = ?",
                           (result.rank, result.model_dump_json(), evaluation_id))
                result = comparison_result(result, baseline)
            db.execute(
                """UPDATE evaluations SET status = ?, phase = NULL, active_since = NULL,
                    elapsed_seconds = elapsed_seconds + coalesce(max(0, ? - active_since), 0),
                    review_digest = coalesce(?, review_digest), result_json = ?,
                    error_code = ?, error_message = ? WHERE id = ?""",
                (status, time.time(), review_digest, result.model_dump_json() if result else None,
                 error.code if error else None, error.message if error else None, evaluation_id),
            )

    def _run_evaluation(
        self, active: _ActiveJob,
        work: Callable[[_ActiveJob], tuple[EvaluationResult | SoloEvaluationScore | None, str | None]],
    ) -> None:
        result = review_digest = error = None
        status = "SUCCEEDED"
        try:
            result, review_digest = work(active)
            if review_digest is not None:
                status = "REVIEW_REQUIRED"
        except _StopRequested:
            status = "INTERRUPTED"
        except EvaluationError as exc:
            status = "FAILED"
            error = ErrorDetail(code=exc.code, message=str(exc))
        except Exception:
            logger.exception("Unexpected failure in evaluation %s", active.id)
            status = "FAILED"
            error = ErrorDetail(code="EVALUATION_FAILED", message="评测失败，请查看后台日志。")
        finally:
            with self._lock:
                try:
                    if active.cancelled:
                        status, error = "CANCELLED", None
                    elif self._closing:
                        status = "INTERRUPTED"
                        error = ErrorDetail(code="BACKEND_STOPPED", message="后台已停止，评测中断。")
                    self._finish_evaluation(
                        active.id, status, result=result if status == "SUCCEEDED" else None,
                        review_digest=review_digest if status == "REVIEW_REQUIRED" else None, error=error,
                    )
                finally:
                    if self._active is active:
                        self._active = None

    def _evaluation_phase(self, active: _ActiveJob, phase: str) -> None:
        with self._lock, self._db() as db:
            self._check_stop(active)
            db.execute("UPDATE evaluations SET phase = ? WHERE id = ?", (phase, active.id))

    def _generate_evaluation(
        self, active: _ActiveJob, kind: EvaluationKind, engine: EvaluationEngine, dataset: EvaluationDataset, *,
        single: bool = False,
    ) -> tuple[EvaluationResult | SoloEvaluationScore | None, str | None]:
        def check_stop() -> None:
            self._check_stop(active)

        def own(command: list[str]):
            return self._owned_process(active, command)

        def answer_received() -> None:
            with self._lock, self._db() as db:
                self._check_stop(active)
                db.execute("UPDATE evaluations SET completed = completed + 1 WHERE id = ?", (active.id,))

        self._evaluation_phase(active, "OUTPUT" if single else "SOURCE")
        source = engine.run("source", dataset.prompts, own, check_stop, answer_received)
        output = None
        if not single:
            self._evaluation_phase(active, "OUTPUT")
            output = engine.run("output", dataset.prompts, own, check_stop, answer_received)
        engine.validate()
        if kind == "code-repair":
            check_stop()
            directory = self._evaluation_directory(active.id)
            directory.mkdir(parents=True, exist_ok=False)
            staged = (stage_single_code(dataset, source, directory, own, check_stop) if output is None
                      else stage_code(dataset, source, output, directory, own, check_stop))
            review = EvaluationReview.model_validate(staged)
            if review.patches:
                return None, review.digest
            self._evaluation_phase(active, "PATCH_TESTS")
            return self._test_evaluation_patches(active, review.digest, single=single), None
        if dataset.has_open:
            self._evaluation_phase(active, "JUDGE")
        if output is None:
            result = score_single_text(dataset, source, engine, own, check_stop, answer_received)
            engine.validate()
            return SoloEvaluationScore.model_validate(result), None
        result = score_text(dataset, source, output, engine, own, check_stop, answer_received)
        engine.validate()
        return EvaluationResult.model_validate(result), None

    def _test_evaluation_patches(
        self, active: _ActiveJob, digest: str, *, single: bool = False,
    ) -> EvaluationResult | SoloEvaluationScore:
        score = score_single_code if single else score_code
        result = score(
            self._evaluation_directory(active.id), digest,
            lambda command: self._owned_process(active, command), lambda: self._check_stop(active),
        )
        return SoloEvaluationScore.model_validate(result) if single else EvaluationResult.model_validate(result)

    def _replay(self, db: sqlite3.Connection, task_id: str, payload: str) -> TaskSnapshot | None:
        row = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            return None
        if row["request_json"] != payload:
            raise JobError(409, "REQUEST_ID_REUSED", "此启动请求标识已用于不同的量化参数。")
        return _snapshot(row)

    def _check_idle(self, db: sqlite3.Connection) -> None:
        if self._closing:
            raise JobError(503, "BACKEND_STOPPING", "量化后台正在停止。")
        if db.execute(f"SELECT 1 FROM comparisons WHERE {ACTIVE_COMPARISONS} LIMIT 1").fetchone():
            raise JobError(409, "TASK_BUSY", "已有评测任务占用执行名额。")
        if db.execute(f"SELECT 1 FROM evaluations WHERE {ACTIVE_EVALUATIONS} LIMIT 1").fetchone():
            raise JobError(409, "TASK_BUSY", "已有评测任务占用执行名额。")
        busy = db.execute(f"SELECT id FROM tasks WHERE {ACTIVE_QUERY} LIMIT 1").fetchone()
        if busy is not None or self._active is not None:
            raise JobError(409, "TASK_BUSY", "已有量化任务占用执行名额。")

    def start(self, request: TaskStart, plan_factory: Callable[[], QuantizationPlan]) -> TaskSnapshot:
        task_id = str(request.request_id)
        payload = request.model_dump_json(exclude={"request_id"})
        with self._lock, self._db() as db:
            existing = self._replay(db, task_id, payload)
            if existing is not None:
                return existing
            self._check_idle(db)

        plan = plan_factory()
        draft = plan.output_path.parent / f".llamaquant-{task_id}.gguf.partial"
        with self._lock:
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                existing = self._replay(db, task_id, payload)
                if existing is not None:
                    return existing
                self._check_idle(db)
                if os.path.lexists(draft):
                    raise JobError(409, "TEMP_PATH_EXISTS", "此任务的临时文件已存在，请检查导出目录。")
                db.execute(
                    """INSERT INTO tasks (
                        id, request_json, model_name, quantization, output_path, draft_path,
                        engine_path, engine_version, status, started_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'CHECKING', ?)""",
                    (
                        task_id, payload, plan.source.name, plan.quantization, str(plan.output_path), str(draft),
                        str(plan.executable), plan.engine_version, time.time(),
                    ),
                )
                db.execute(
                    "INSERT INTO task_source_receipts (task_id, source_json) VALUES (?, ?)",
                    (task_id, source_receipt(plan.source)),
                )
                initial = _snapshot(self._find(db, task_id))
            active = _ActiveJob(task_id)
            active.thread = Thread(target=self._run, args=(active, plan, draft), name=f"quantize-{task_id[:8]}")
            self._active = active
            try:
                active.thread.start()
            except RuntimeError:
                self._active = None
                self._finish(task_id, "FAILED", "WORKER_START_FAILED", "后台无法启动量化任务。")
                return self.get(task_id)
            return initial

    def _get_active(self, task_id: str) -> _ActiveJob:
        if self._active is None or self._active.id != task_id:
            raise JobError(409, "TASK_NOT_ACTIVE", "该量化任务已结束或已中断。")
        return self._active

    def pause(self, task_id: str) -> TaskSnapshot:
        return self._toggle_pause(task_id, pause=True)

    def resume(self, task_id: str) -> TaskSnapshot:
        return self._toggle_pause(task_id, pause=False)

    def _toggle_pause(self, task_id: str, *, pause: bool) -> TaskSnapshot:
        source, target = ("RUNNING", "PAUSED") if pause else ("PAUSED", "RUNNING")
        with self._lock, self._db() as db:
            row = self._find(db, task_id)
            if row["status"] == target and self._active is not None and self._active.id == task_id:
                return _snapshot(row)
            if row["status"] != source:
                raise JobError(409, "TASK_STATE_CONFLICT", "该任务当前无法暂停或继续。")
            process = self._get_active(task_id).process
            if process is None or process.poll() is not None:
                raise JobError(409, "TASK_STATE_CONFLICT", "量化子进程已结束，请刷新任务状态。")
            change = process.pause if pause else process.resume
            restore = process.resume if pause else process.pause
            try:
                change()
            except ProcessLookupError as exc:
                raise JobError(409, "TASK_STATE_CONFLICT", "量化子进程已结束，请刷新任务状态。") from exc
            except OSError as exc:
                logger.warning("Could not change pause state for task %s: %s", task_id, exc)
                raise JobError(503, "PROCESS_CONTROL_FAILED", "无法暂停或继续量化子进程。") from exc

            now = time.time()
            total_pause = row["paused_seconds"] + (0 if pause else max(0, now - row["paused_at"]))
            try:
                db.execute(
                    "UPDATE tasks SET status = ?, paused_at = ?, paused_seconds = ? WHERE id = ?",
                    (target, now if pause else None, total_pause, task_id),
                )
                db.commit()
            except sqlite3.Error:
                try:
                    restore()
                except OSError:
                    logger.exception("Could not restore previous process state for task %s", task_id)
                raise
            return _snapshot(self._find(db, task_id))

    def cancel(self, task_id: str) -> TaskSnapshot:
        with self._lock, self._db() as db:
            row = self._find(db, task_id)
            if row["status"] in {"CANCELLING", "CANCELLED"}:
                return _snapshot(row)
            if row["status"] not in ACTIVE:
                raise JobError(409, "TASK_STATE_CONFLICT", "该任务已经结束，无法取消。")
            active = self._get_active(task_id)
            process = active.process
            if process is not None and process.poll() is None:
                try:
                    process.terminate()
                except OSError as exc:
                    logger.warning("Could not terminate task %s: %s", task_id, exc)
                    raise JobError(503, "PROCESS_CONTROL_FAILED", "无法终止量化子进程。") from exc
            active.cancelled = True
            paused_seconds = row["paused_seconds"]
            if row["paused_at"] is not None:
                paused_seconds += max(0, time.time() - row["paused_at"])
            db.execute(
                "UPDATE tasks SET status = 'CANCELLING', paused_at = NULL, paused_seconds = ? WHERE id = ?",
                (paused_seconds, task_id),
            )
            return _snapshot(self._find(db, task_id))

    def _check_stop(self, active: _ActiveJob) -> None:
        if active.cancelled or self._closing:
            raise _StopRequested

    def _append_logs(self, task_id: str, lines: list[str], progress: tuple[int, int] | None) -> None:
        if not lines:
            return
        with self._db() as db:
            db.executemany("INSERT INTO task_logs (task_id, line) VALUES (?, ?)", ((task_id, line) for line in lines))
            if progress is not None:
                db.execute(
                    "UPDATE tasks SET processed_tensors = ?, total_tensors = ? WHERE id = ?",
                    (*progress, task_id),
                )

    @contextmanager
    def _owned_process(
        self, active: _ActiveJob, command: list[str], *, quantizing: bool = False,
    ) -> Iterator[ManagedProcess]:
        process = None
        try:
            with self._lock:
                self._check_stop(active)
                process = ManagedProcess(command, cwd=Path(command[0]).parent)
                active.process = process
                if quantizing:
                    with self._db() as db:
                        db.execute("UPDATE tasks SET status = 'RUNNING' WHERE id = ?", (active.id,))
            yield process
        finally:
            if process is not None:
                with self._lock:
                    try:
                        process.close()
                    finally:
                        active.process = None

    def _run_process(self, active: _ActiveJob, command: list[str], *, quantizing: bool) -> tuple[int, list[str]]:
        with self._owned_process(active, command, quantizing=quantizing) as process:
            pending: list[str] = []
            dry_run_lines: list[str] = []
            progress = None
            last_write = 0.0
            for raw_line in process.stdout:
                line = raw_line.rstrip("\r\n")
                if not line:
                    continue
                pending.append(line)
                if quantizing:
                    match = PROGRESS.match(line)
                    if match is not None:
                        index, total = map(int, match.groups())
                        progress = (max(0, min(index - 1, total)), total)
                else:
                    dry_run_lines.append(line)
                if len(pending) >= 32 or time.monotonic() - last_write >= 0.25:
                    self._append_logs(active.id, pending, progress)
                    pending.clear()
                    last_write = time.monotonic()
            self._append_logs(active.id, pending, progress)
            return process.wait(), dry_run_lines

    def _measure_comparison(
        self, active: _ActiveJob, plan: ComparisonPlan, model: Path, corpus: Path, phase: ComparisonPhase,
    ) -> tuple[float, int]:
        with self._lock, self._db() as db:
            self._check_stop(active)
            db.execute("UPDATE comparisons SET phase = ? WHERE id = ?", (phase, active.id))

        summary = None
        failure = None
        with self._owned_process(active, plan.command(model, corpus)) as process:
            try:
                summary = read_perplexity(process.stdout)
            except ComparisonError as exc:
                failure = exc
            code = process.wait()
        self._check_stop(active)

        if failure is not None and failure.code == "COMPARISON_SAMPLE_TOO_SHORT":
            raise failure
        if code != 0:
            label = "源模型" if phase == "SOURCE" else "量化产物"
            raise ComparisonError("PERPLEXITY_TOOL_EXITED", f"{label}评测失败，工具退出码为 {code}。")
        if failure is not None:
            raise failure
        assert summary is not None
        return summary

    def _finish_comparison(
        self, comparison_id: str, status: str, *, metrics: ComparisonMetrics | None = None,
        error: ErrorDetail | None = None, retain_corpus: bool = False,
    ) -> None:
        with self._db() as db:
            db.execute(
                """UPDATE comparisons SET status = ?, metrics_json = ?,
                    corpus_name = CASE WHEN ? THEN corpus_name ELSE NULL END,
                    error_code = ?, error_message = ? WHERE id = ?""",
                (
                    status, metrics.model_dump_json() if metrics is not None else None, retain_corpus,
                    error.code if error else None, error.message if error else None, comparison_id,
                ),
            )

    def _verify_comparison_input(self, plan: ComparisonPlan, corpus: Path, text: bytes) -> None:
        plan.validate()
        if corpus.read_bytes() != text:
            raise ComparisonError("COMPARISON_SAMPLE_CHANGED", "评测过程中临时文本发生变化。", 409)

    def _run_comparison(self, active: _ActiveJob, plan: ComparisonPlan, corpus: Path, text: bytes) -> None:
        owned = False
        status = "SUCCEEDED"
        metrics = None
        error = None
        retain_corpus = False
        try:
            self._check_stop(active)
            with corpus.open("xb") as file:
                owned = True
                file.write(text)
            self._verify_comparison_input(plan, corpus, text)
            source_ppl, source_chunks = self._measure_comparison(active, plan, plan.source.entry, corpus, "SOURCE")
            self._verify_comparison_input(plan, corpus, text)
            output_ppl, output_chunks = self._measure_comparison(active, plan, plan.output.entry, corpus, "OUTPUT")
            self._verify_comparison_input(plan, corpus, text)
            if source_chunks != output_chunks:
                raise ComparisonError("COMPARISON_SAMPLE_MISMATCH", "两个模型实际评测的文本块数不同，无法比较。")
            metrics = ComparisonMetrics(
                source_ppl=source_ppl, output_ppl=output_ppl, ppl_change_percent=(output_ppl / source_ppl - 1) * 100,
                source_bytes=plan.source.size_bytes, output_bytes=plan.output.size_bytes, chunks=source_chunks,
            )
        except _StopRequested:
            status = "INTERRUPTED"
        except ComparisonError as exc:
            status = "FAILED"
            error = ErrorDetail(code=exc.code, message=str(exc))
        except Exception:
            logger.exception("Unexpected failure in comparison %s", active.id)
            status = "FAILED"
            error = ErrorDetail(code="COMPARISON_FAILED", message="评测失败，请查看后台日志。")
        finally:
            if owned:
                try:
                    corpus.unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning("Could not clean comparison %s: %s", active.id, exc)
                    retain_corpus = True
            with self._lock:
                try:
                    if retain_corpus:
                        status = "FAILED"
                        error = ErrorDetail(code="COMPARISON_CLEANUP_FAILED", message="无法清理临时评测文本。")
                    elif active.cancelled:
                        status, error = "CANCELLED", None
                    elif self._closing:
                        status = "INTERRUPTED"
                        error = ErrorDetail(code="BACKEND_STOPPED", message="后台已停止，评测中断。")
                    self._finish_comparison(
                        active.id, status, metrics=metrics if status == "SUCCEEDED" else None,
                        error=error, retain_corpus=retain_corpus,
                    )
                finally:
                    if self._active is active:
                        self._active = None

    def _finish(self, task_id: str, status: str, code: str | None = None, message: str | None = None) -> None:
        with self._db() as db:
            now = time.time()
            db.execute(
                """UPDATE tasks
                   SET status = ?, finished_at = ?, error_code = ?, error_message = ?,
                       paused_seconds = paused_seconds + CASE WHEN paused_at IS NULL
                           THEN 0 ELSE max(0, ? - paused_at) END, paused_at = NULL,
                       processed_tensors = CASE WHEN ? = 'SUCCEEDED'
                           THEN coalesce(total_tensors, processed_tensors) ELSE processed_tensors END
                   WHERE id = ?""",
                (status, now, code, message, now, status, task_id),
            )
        if self._active is not None and self._active.id == task_id:
            self._active = None

    def _fail(self, active: _ActiveJob, draft: Path, error: JobError) -> None:
        with self._lock:
            try:
                if active.draft_owned:
                    draft.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Could not clean task %s temporary artifact %s: %s", active.id, draft, exc)
                self._finish(active.id, "FAILED", "TEMP_CLEANUP_FAILED", f"无法清理临时文件 {draft.name}。")
                return
            if active.cancelled:
                self._finish(active.id, "CANCELLED")
            elif self._closing:
                self._finish(active.id, "INTERRUPTED", "BACKEND_STOPPED", "后台已停止，量化任务已中断。")
            else:
                self._finish(active.id, "FAILED", error.code, error.message)

    def _run(self, active: _ActiveJob, plan: QuantizationPlan, draft: Path) -> None:
        try:
            self._execute(active, plan, draft)
        except _StopRequested:
            self._fail(active, draft, JobError(409, "TASK_STOPPED", "量化任务已停止。"))
        except JobError as exc:
            self._fail(active, draft, exc)
        except Exception:
            logger.exception("Unexpected failure in task %s", active.id)
            self._fail(active, draft, JobError(503, "QUANTIZATION_FAILED", "量化任务失败，请查看后台日志。"))
        finally:
            with self._lock:
                if self._active is active:
                    self._active = None

    def _execute(self, active: _ActiveJob, plan: QuantizationPlan, draft: Path) -> None:
        from .quantize import estimate_size, validate_artifact

        code, preview = self._run_process(active, plan.dry_run_command(), quantizing=False)
        self._check_stop(active)
        if code != 0:
            raise JobError(422, "QUANTIZATION_PREFLIGHT_FAILED", "输入模型预检失败，请查看量化日志。")
        try:
            estimated_bytes = estimate_size(preview)
        except ValueError as exc:
            raise JobError(422, "QUANTIZATION_PREFLIGHT_FAILED", str(exc)) from exc
        if estimated_bytes is None or estimated_bytes <= 0:
            raise JobError(503, "ESTIMATE_UNAVAILABLE", "量化工具未返回可用的产物大小估算。")
        engine_version = next(
            (line.partition(":")[2].strip() for line in preview if line.startswith("version:")),
            plan.engine_version,
        )
        with self._db() as db:
            db.execute(
                "UPDATE tasks SET estimated_bytes = ?, engine_version = ? WHERE id = ?",
                (estimated_bytes, engine_version, active.id),
            )
        try:
            plan.source.validate()
        except (OSError, ValueError) as exc:
            raise JobError(422, "INPUT_CHANGED", "预检后模型文件发生变化，请刷新模型库并重新启动。") from exc
        if os.path.lexists(plan.output_path):
            raise JobError(409, "OUTPUT_EXISTS", "导出目录已有同名文件。")
        padding = max(16 * 1024**2, estimated_bytes // 100)
        if shutil.disk_usage(plan.output_path.parent).free < estimated_bytes + padding:
            raise JobError(422, "DISK_SPACE_INSUFFICIENT", "导出卷的可用空间不足。")

        with self._lock:
            self._check_stop(active)
            try:
                draft.touch(exist_ok=False)
            except FileExistsError as exc:
                raise JobError(409, "TEMP_PATH_EXISTS", "此任务的临时文件已存在，请检查导出目录。") from exc
            active.draft_owned = True
            with self._db() as db:
                db.execute("UPDATE tasks SET draft_claimed = 1 WHERE id = ?", (active.id,))

        code, _ = self._run_process(active, plan.command(draft), quantizing=True)
        self._check_stop(active)
        if code != 0:
            raise JobError(422, "QUANTIZER_EXITED", f"量化工具退出码为 {code}，请查看任务日志。")
        try:
            plan.source.validate()
        except (OSError, ValueError) as exc:
            raise JobError(422, "INPUT_CHANGED", "源模型在量化期间发生变化，无法发布产物。") from exc
        try:
            artifact_identity = _artifact_identity(draft)
            validate_artifact(draft)
            code, verification = self._run_process(active, plan.verify_command(draft), quantizing=False)
            self._check_stop(active)
            if code != 0 or (estimate_size(verification) or 0) <= 0:
                raise ValueError("GGUF verification did not succeed")
        except (OSError, ValueError) as exc:
            raise JobError(422, "INVALID_ARTIFACT", "无法验证量化产物，请查看量化日志。") from exc

        with self._lock:
            self._check_stop(active)
            try:
                if _artifact_identity(draft) != artifact_identity:
                    raise ValueError("GGUF artifact changed after verification")
            except (OSError, ValueError) as exc:
                raise JobError(422, "INVALID_ARTIFACT", "量化产物在验证后发生变化，无法发布。") from exc
            with self._db() as db:
                db.execute("UPDATE tasks SET publish_receipt = ? WHERE id = ?", (artifact_identity, active.id))
            try:
                _publish(draft, plan.output_path)
            except FileExistsError as exc:
                raise JobError(409, "OUTPUT_EXISTS", "导出目录已有同名文件。") from exc
            try:
                self._finish(active.id, "SUCCEEDED")
            except sqlite3.Error:
                # Recovery can identify the already published file by its receipt.
                logger.exception("Could not finish the database status for published task %s", active.id)

    def shutdown(self) -> None:
        with self._lock:
            self._closing = True
            active = self._active
            if active is not None and active.process is not None and active.process.poll() is None:
                active.process.terminate()
        if active is not None and active.thread is not None:
            active.thread.join(timeout=30)
            if active.thread.is_alive():
                raise RuntimeError("Quantization worker did not exit during shutdown")
        self._lease.close()
