from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat
from pydantic.alias_generators import to_camel


class ApiModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, validate_by_name=True)


class Health(ApiModel):
    status: Literal["ok"] = "ok"


class Engine(ApiModel):
    path: str | None
    directory: str | None


class Workspace(ApiModel):
    model_directory: str
    output_directory: str
    engine: Engine
    default_quantization: str
    quantization_options: list[str]
    evaluation_judge_path: str | None = None
    evaluation_baseline_path: str | None = None


DirectoryPath = Annotated[str, Field(min_length=1, max_length=32767)]
RequestId = Annotated[
    str, Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
]


class WorkspaceUpdate(ApiModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    model_directory: DirectoryPath | None = None
    output_directory: DirectoryPath | None = None
    llama_directory: DirectoryPath | None = None
    evaluation_judge_path: DirectoryPath | None = None
    evaluation_baseline_path: DirectoryPath | None = None


class DirectoryEntry(ApiModel):
    name: str
    path: str


class DirectoryListing(ApiModel):
    path: str | None
    parent_path: str | None
    directories: list[DirectoryEntry]
    files: list[DirectoryEntry] = Field(default_factory=list)


class ModelCandidate(ApiModel):
    id: str
    name: str
    relative_path: str
    size_bytes: int
    shard_count: int
    expected_shard_count: int


class Pagination(ApiModel):
    page: int
    page_size: int
    total_items: int
    total_pages: int


class ModelPage(ApiModel):
    data: list[ModelCandidate]
    pagination: Pagination


class ErrorDetail(ApiModel):
    code: str
    message: str


class ErrorResponse(ApiModel):
    error: ErrorDetail


class TaskStart(ApiModel):
    model_config = ConfigDict(extra="forbid")

    request_id: RequestId
    model_id: DirectoryPath
    model_directory: DirectoryPath
    output_directory: DirectoryPath
    engine_path: DirectoryPath
    quantization: Annotated[str, Field(pattern=r"^[A-Z0-9_]{1,24}$")]


TaskStatus = Literal[
    "CHECKING", "RUNNING", "PAUSED", "CANCELLING", "SUCCEEDED", "FAILED", "CANCELLED", "INTERRUPTED"
]


class TaskSnapshot(ApiModel):
    id: str
    model_name: str
    quantization: str
    output_path: str
    status: TaskStatus
    estimated_bytes: int | None = None
    elapsed_seconds: int = 0
    processed_tensors: int | None = None
    total_tensors: int | None = None
    error: ErrorDetail | None = None


class CurrentTask(ApiModel):
    task: TaskSnapshot | None


class TaskLogs(ApiModel):
    lines: list[str]
    next_cursor: int


class ComparisonCancel(ApiModel):
    model_config = ConfigDict(extra="forbid")

    request_id: RequestId


class ComparisonStart(ComparisonCancel):
    text: Annotated[str, Field(min_length=1, max_length=262144)]
    sample_name: Annotated[str, Field(min_length=1, max_length=255)] | None = None


class StandaloneComparisonStart(ComparisonStart):
    source_path: DirectoryPath
    output_path: DirectoryPath


ComparisonStatus = Literal["RUNNING", "CANCELLING", "SUCCEEDED", "FAILED", "CANCELLED", "INTERRUPTED"]
ComparisonPhase = Literal["SOURCE", "OUTPUT"]


class ComparisonMetrics(ApiModel):
    source_ppl: FiniteFloat
    output_ppl: FiniteFloat
    ppl_change_percent: FiniteFloat
    source_bytes: int
    output_bytes: int
    chunks: int


class ComparisonSnapshot(ApiModel):
    id: str
    status: ComparisonStatus
    phase: ComparisonPhase | None
    sample_name: str | None
    text_sha256: str
    engine_version: str
    context_size: int
    max_chunks: int
    source_verified: bool
    source_path: str | None = None
    output_path: str | None = None
    metrics: ComparisonMetrics | None = None
    error: ErrorDetail | None = None


EvaluationKind = Literal["extraction", "question-answering", "code-repair"]
EvaluationStatus = Literal[
    "RUNNING", "CANCELLING", "SUCCEEDED", "FAILED", "CANCELLED", "INTERRUPTED", "REVIEW_REQUIRED"
]
EvaluationPhase = Literal["SOURCE", "OUTPUT", "JUDGE", "PATCH_TESTS"]
EvaluationDigest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class EvaluationStart(ApiModel):
    model_config = ConfigDict(extra="forbid")

    request_id: RequestId
    kind: EvaluationKind
    sample_name: Annotated[str, Field(min_length=1, max_length=255)]
    text: Annotated[str, Field(min_length=1, max_length=1048576)]
    source_path: DirectoryPath
    output_path: DirectoryPath
    judge_path: DirectoryPath | None = None


class EvaluationDatasetSave(ApiModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)

    kind: EvaluationKind
    name: Annotated[str, Field(min_length=1, max_length=255)]
    text: Annotated[str, Field(min_length=1, max_length=1048576)]


class EvaluationDatasetSummary(ApiModel):
    id: EvaluationDigest
    kind: EvaluationKind
    name: str
    case_count: int
    open_count: int


class SoloEvaluationStart(ApiModel):
    model_config = ConfigDict(extra="forbid")

    request_id: RequestId
    kind: EvaluationKind
    dataset_id: EvaluationDigest
    model_path: DirectoryPath
    establish_baseline: bool = False
    expected_baseline_path: DirectoryPath | None = None


class EvaluationMetric(ApiModel):
    label: str
    source: str
    output: str
    change: str
    direction: Literal["higher", "lower", "equal"] | None = None


class EvaluationCase(ApiModel):
    id: str
    source: str
    output: str


class EvaluationResult(ApiModel):
    rows: list[EvaluationMetric]
    notes: list[str]
    cases: list[EvaluationCase]


class SoloEvaluationMeasure(ApiModel):
    key: str
    label: str
    value: FiniteFloat | None
    display: str
    unit: Literal["percentage-points", "points", "count", "seconds"]


class SoloEvaluationCase(ApiModel):
    id: str
    status: str


class SoloEvaluationScore(ApiModel):
    measures: list[SoloEvaluationMeasure]
    rank: Annotated[FiniteFloat, Field(ge=0, le=100)] | None
    notes: list[str]
    cases: list[SoloEvaluationCase]


class EvaluationSnapshot(ApiModel):
    id: str
    kind: EvaluationKind
    status: EvaluationStatus
    phase: EvaluationPhase | None
    sample_name: str
    source_path: str
    output_path: str
    judge_path: str | None
    case_count: int
    completed: int
    total: int
    elapsed_seconds: int
    engine_version: str
    result: EvaluationResult | None
    error: ErrorDetail | None
    model_path: str | None = None
    dataset_id: EvaluationDigest | None = None
    baseline_model_path: str | None = None
    baseline_evaluation_id: RequestId | None = None
    created_at: FiniteFloat | None = None
    establish_baseline: bool = False


class CurrentEvaluations(ApiModel):
    tasks: list[EvaluationSnapshot]


class EvaluationHistoryItem(ApiModel):
    id: RequestId
    kind: EvaluationKind
    dataset_id: EvaluationDigest | None
    sample_name: str
    model_path: str
    baseline_model_path: str | None
    status: EvaluationStatus
    score: str | None
    created_at: FiniteFloat | None
    establish_baseline: bool = False


class EvaluationBaselineStatus(ApiModel):
    kind: EvaluationKind
    dataset_id: EvaluationDigest
    state: Literal["ready", "missing", "unavailable"]
    evaluation_id: RequestId | None = None
    reason: str | None = None


class EvaluationLibrary(ApiModel):
    datasets: list[EvaluationDatasetSummary]
    history: list[EvaluationHistoryItem]
    pagination: Pagination
    baselines: list[EvaluationBaselineStatus] = Field(default_factory=list)


class EvaluationPatch(ApiModel):
    arm: Literal["source", "output"]
    case_id: str
    diff: str


class EvaluationReview(ApiModel):
    digest: EvaluationDigest
    patches: list[EvaluationPatch]
    notes: list[str]


class EvaluationApproval(ApiModel):
    model_config = ConfigDict(extra="forbid")

    digest: EvaluationDigest
