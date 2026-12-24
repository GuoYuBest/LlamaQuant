from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .evaluation_engine import EvaluationEngine
from .evaluation_scoring import EvaluationDataset
from .quantize import ModelSource
from .schemas import (
    EvaluationCase,
    EvaluationDatasetSummary,
    EvaluationHistoryItem,
    EvaluationMetric,
    EvaluationResult,
    SoloEvaluationMeasure,
    SoloEvaluationScore,
)


DATASET_DIRECTORY = Path(__file__).resolve().parent.parent / "评测集"
DEFAULT_DATASETS = {
    "extraction": "结构化提取.jsonl",
    "question-answering": "中文问答.jsonl",
    "code-repair": "代码修复.jsonl",
}
# Increment this revision when changing model settings, score meaning, or judge instructions.
SCORING_REVISION = "solo-evaluation-v1"

EVALUATION_RECORDS_SCHEMA = """
CREATE TABLE IF NOT EXISTS evaluation_datasets (
    kind TEXT NOT NULL,
    id TEXT NOT NULL,
    name TEXT NOT NULL,
    text TEXT NOT NULL,
    case_count INTEGER NOT NULL,
    open_count INTEGER NOT NULL,
    PRIMARY KEY (kind, id)
);
CREATE TABLE IF NOT EXISTS evaluation_dataset_selections (
    kind TEXT PRIMARY KEY,
    dataset_id TEXT NOT NULL,
    FOREIGN KEY (kind, dataset_id) REFERENCES evaluation_datasets(kind, id)
);
CREATE TABLE IF NOT EXISTS solo_evaluations (
    evaluation_id TEXT PRIMARY KEY REFERENCES evaluations(id),
    dataset_id TEXT NOT NULL,
    protocol_key TEXT NOT NULL,
    model_identity TEXT NOT NULL,
    baseline_id TEXT REFERENCES solo_evaluations(evaluation_id),
    created_at REAL NOT NULL,
    rank REAL,
    score_json TEXT
);
CREATE INDEX IF NOT EXISTS solo_evaluations_baseline ON solo_evaluations (dataset_id, protocol_key, rank);
"""

EVALUATION_SELECT = """SELECT e.*, s.dataset_id, s.baseline_id, s.created_at,
    b.output_path AS baseline_model_path
    FROM evaluations e
    LEFT JOIN solo_evaluations s ON e.id = s.evaluation_id
    LEFT JOIN evaluations b ON s.baseline_id = b.id"""


def dataset_summary(row: sqlite3.Row) -> EvaluationDatasetSummary:
    return EvaluationDatasetSummary(
        id=row["id"], kind=row["kind"], name=row["name"],
        case_count=row["case_count"], open_count=row["open_count"],
    )


def stable_digest(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def scoring_protocol(engine: EvaluationEngine, dataset: EvaluationDataset) -> str:
    return stable_digest({
        "revision": SCORING_REVISION,
        "kind": dataset.kind,
        "engine_version": engine.version,
        "engine_signature": engine.signature,
        "judge_signatures": [signature for _, signature in engine.judge.files] if engine.judge else None,
        "prompts": [asdict(prompt) for prompt in dataset.prompts],
        "fixtures": dataset.fixtures,
    })


def evaluation_model_identity(model: ModelSource) -> str:
    return stable_digest([signature for _, signature in model.files])


def find_evaluation_baseline(
    db: sqlite3.Connection, kind: str, dataset_id: str, protocol: str, fixed_model_identity: str | None = None,
) -> str | None:
    query = """SELECT s.evaluation_id FROM solo_evaluations s JOIN evaluations e ON e.id = s.evaluation_id
               WHERE e.kind = ? AND s.dataset_id = ? AND s.protocol_key = ?
                 AND e.status = 'SUCCEEDED' AND s.rank IS NOT NULL AND s.score_json IS NOT NULL"""
    if fixed_model_identity is None:
        row = db.execute(query + " ORDER BY s.rank DESC, e.rowid ASC LIMIT 1", (kind, dataset_id, protocol)).fetchone()
    else:
        row = db.execute(query + " AND s.model_identity = ? ORDER BY e.rowid ASC LIMIT 1",
                         (kind, dataset_id, protocol, fixed_model_identity)).fetchone()
    return row["evaluation_id"] if row is not None else None


def is_baseline_establishment(row: sqlite3.Row) -> bool:
    return row["dataset_id"] is not None and json.loads(row["request_json"]).get("establish_baseline") is True


def history_item(row: sqlite3.Row) -> EvaluationHistoryItem:
    result = EvaluationResult.model_validate_json(row["result_json"]) if row["result_json"] else None
    return EvaluationHistoryItem(
        id=row["id"], kind=row["kind"], dataset_id=row["dataset_id"], sample_name=row["sample_name"],
        model_path=row["output_path"],
        baseline_model_path=row["baseline_model_path"] if row["dataset_id"] else row["source_path"],
        status=row["status"], score=result.rows[0].output if result and result.rows else None,
        created_at=row["created_at"],
        establish_baseline=is_baseline_establishment(row),
    )


def _compare_measure(
    candidate: SoloEvaluationMeasure, baseline: SoloEvaluationMeasure | None, *, comparable: bool,
) -> EvaluationMetric:
    source = baseline.display if baseline else "—"
    if (not comparable or baseline is None or baseline.unit != candidate.unit
            or baseline.value is None or candidate.value is None):
        return EvaluationMetric(label=candidate.label, source=source, output=candidate.display, change="—")

    delta = candidate.value - baseline.value
    if delta == 0:
        return EvaluationMetric(label=candidate.label, source=source, output=candidate.display,
                                change="0", direction="equal")
    direction = "higher" if delta > 0 else "lower"
    if candidate.unit == "count":
        change = f"{delta:+g}"
    else:
        suffix = {"percentage-points": " 个百分点", "points": " 分", "seconds": " 秒"}[candidate.unit]
        if abs(delta) < 0.005:
            change = ("+" if delta > 0 else "−") + "<0.01" + suffix
        else:
            change = f"{delta:+.2f}{suffix}"
    return EvaluationMetric(label=candidate.label, source=source, output=candidate.display, change=change,
                            direction=direction)


def comparison_result(candidate: SoloEvaluationScore, baseline: SoloEvaluationScore | None) -> EvaluationResult:
    prior_measures = {measure.key: measure for measure in baseline.measures} if baseline else {}
    prior_cases = {case.id: case.status for case in baseline.cases} if baseline else {}
    comparable = candidate.rank is not None
    return EvaluationResult(
        rows=[_compare_measure(measure, prior_measures.get(measure.key), comparable=comparable)
              for measure in candidate.measures],
        notes=candidate.notes,
        cases=[EvaluationCase(id=case.id, source=prior_cases.get(case.id, "—"), output=case.status)
               for case in candidate.cases],
    )
