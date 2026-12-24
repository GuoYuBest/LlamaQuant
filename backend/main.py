import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .catalog import scan_models
from .directories import existing_directory, list_directories
from .jobs import JobError, Jobs
from .quantize import (
    DEFAULT_QUANTIZATION,
    QuantizationError,
    QuantizationPlan,
    engine_capabilities,
    prepare_quantization,
    read_model_source,
)
from .schemas import (
    ComparisonCancel,
    ComparisonSnapshot,
    ComparisonStart,
    CurrentEvaluations,
    CurrentTask,
    DirectoryListing,
    Engine,
    ErrorDetail,
    ErrorResponse,
    EvaluationApproval,
    EvaluationDatasetSave,
    EvaluationDatasetSummary,
    EvaluationLibrary,
    EvaluationReview,
    EvaluationSnapshot,
    EvaluationStart,
    Health,
    ModelPage,
    Pagination,
    RequestId,
    SoloEvaluationStart,
    StandaloneComparisonStart,
    TaskLogs,
    TaskSnapshot,
    TaskStart,
    Workspace,
    WorkspaceUpdate,
)
from .settings import Settings, WorkspacePreferences

DIRECTORY_ERRORS = {
    403: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
    503: {"model": ErrorResponse},
}
TASK_ERRORS = {**DIRECTORY_ERRORS, 404: {"model": ErrorResponse}, 409: {"model": ErrorResponse}}
logger = logging.getLogger(__name__)


class ApiError(HTTPException):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(status_code, detail={"code": code, "message": message})


def error_response(
    status_code: int,
    code: str,
    message: str,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body = ErrorResponse(error=ErrorDetail(code=code, message=message))
    return JSONResponse(status_code=status_code, content=body.model_dump(), headers=headers)


def require_local_client(
    marker: Annotated[str | None, Header(alias="X-LlamaQuant-Local")] = None,
) -> None:
    if marker != "1":
        raise ApiError(403, "LOCAL_CLIENT_REQUIRED", "请从本机 WebUI 执行此操作。")


def task_manager(request: Request) -> Jobs:
    return request.app.state.jobs


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_environment()
    preferences = WorkspacePreferences(settings.workspace_file)

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        application.state.jobs = Jobs(settings.workspace_file.parent / "tasks.sqlite3")
        try:
            yield
        finally:
            await run_in_threadpool(application.state.jobs.shutdown)

    app = FastAPI(title="LlamaQuant", version="0.1.0", lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.exception_handler(HTTPException)
    async def handle_http_error(_request: Request, exception: HTTPException) -> JSONResponse:
        if isinstance(exception, ApiError):
            return error_response(exception.status_code, **exception.detail)
        codes = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}
        return error_response(
            exception.status_code,
            codes.get(exception.status_code, "HTTP_ERROR"),
            str(exception.detail),
            dict(exception.headers) if exception.headers else None,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_invalid_request(_request: Request, _exception: RequestValidationError) -> JSONResponse:
        return error_response(422, "INVALID_REQUEST", "请检查请求参数。")

    @app.exception_handler(JobError)
    async def handle_job_error(_request: Request, exception: JobError) -> JSONResponse:
        return error_response(exception.status_code, exception.code, exception.message)

    @app.get("/api/health")
    def health() -> Health:
        return Health()

    def describe_workspace(choices: WorkspaceUpdate) -> Workspace:
        executable = settings.find_quantize_executable(choices.llama_directory)
        return Workspace(
            model_directory=choices.model_directory or str(settings.model_directory),
            output_directory=choices.output_directory or str(settings.output_directory),
            engine=Engine(path=str(executable) if executable else None, directory=choices.llama_directory),
            default_quantization=DEFAULT_QUANTIZATION,
            quantization_options=list(engine_capabilities(executable).presets),
            evaluation_judge_path=choices.evaluation_judge_path,
            evaluation_baseline_path=choices.evaluation_baseline_path,
        )

    @app.get("/api/workspace")
    def workspace() -> Workspace:
        return describe_workspace(preferences.get())

    @app.patch("/api/workspace", dependencies=[Depends(require_local_client)], responses=DIRECTORY_ERRORS)
    def update_workspace(update: WorkspaceUpdate) -> Workspace:
        fields = {
            "model_directory": "模型库",
            "output_directory": "导出目录",
            "llama_directory": "llama.cpp 目录",
        }
        evaluation_models = {
            "evaluation_judge_path": ("INVALID_EVALUATION_JUDGE", "裁判模型"),
            "evaluation_baseline_path": ("INVALID_EVALUATION_BASELINE", "基线模型"),
        }
        changes = update.model_dump(exclude_unset=True)
        for field, value in changes.items():
            if value is None:
                continue
            if field in evaluation_models:
                try:
                    path = Path(value)
                    if not path.is_absolute() or path.suffix.lower() != ".gguf":
                        raise ValueError("An absolute GGUF path is required")
                    path = path.resolve(strict=True)
                    changes[field] = str(read_model_source(path.parent, path).entry)
                except (OSError, RuntimeError, ValueError) as exc:
                    code, label = evaluation_models[field]
                    raise ApiError(422, code, f"请选择可读取的完整 GGUF {label}。") from exc
                continue
            try:
                changes[field] = str(existing_directory(value))
            except (OSError, RuntimeError, ValueError) as exc:
                raise ApiError(422, "INVALID_DIRECTORY", f"{fields[field]}需要是可访问的绝对目录。") from exc
        try:
            choices = preferences.update(WorkspaceUpdate.model_validate(changes))
        except OSError as exc:
            logger.warning("Could not save workspace settings: %s", exc)
            raise ApiError(503, "WORKSPACE_SAVE_FAILED", "无法保存工作区设置，请检查目录权限。") from exc
        return describe_workspace(choices)

    @app.get("/api/directories", dependencies=[Depends(require_local_client)], responses=DIRECTORY_ERRORS)
    def directories(
        path: Annotated[str | None, Query(min_length=1, max_length=32767)] = None,
        include_gguf: Annotated[bool, Query(alias="includeGguf")] = False,
    ) -> DirectoryListing:
        try:
            return list_directories(path, include_gguf=include_gguf)
        except (FileNotFoundError, NotADirectoryError, RuntimeError, ValueError) as exc:
            raise ApiError(422, "INVALID_DIRECTORY", "请选择一个存在的绝对目录。") from exc
        except OSError as exc:
            logger.warning("Could not list directories: %s", exc)
            raise ApiError(503, "DIRECTORY_UNAVAILABLE", "无法浏览此目录，请检查目录权限。") from exc

    @app.get(
        "/api/models",
        responses={422: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
    )
    def models(
        page: Annotated[int, Query(ge=1)] = 1,
        page_size: Annotated[int, Query(alias="pageSize", ge=1, le=100)] = 50,
    ) -> ModelPage:
        saved_directory = preferences.get().model_directory
        directory = Path(saved_directory) if saved_directory else settings.model_directory
        try:
            candidates = scan_models(directory)
        except OSError as exc:
            logger.warning("Could not scan %s: %s", directory, exc)
            raise ApiError(503, "MODEL_DIRECTORY_UNAVAILABLE", "模型目录无法读取，请检查路径和权限。") from exc

        total = len(candidates)
        offset = (page - 1) * page_size
        return ModelPage(
            data=candidates[offset:offset + page_size],
            pagination=Pagination(
                page=page,
                page_size=page_size,
                total_items=total,
                total_pages=(total + page_size - 1) // page_size,
            ),
        )

    @app.get("/api/tasks/current")
    def current_task(jobs: Annotated[Jobs, Depends(task_manager)]) -> CurrentTask:
        return CurrentTask(task=jobs.current())

    @app.post("/api/tasks", dependencies=[Depends(require_local_client)], responses=TASK_ERRORS)
    def start_task(task: TaskStart, jobs: Annotated[Jobs, Depends(task_manager)]) -> TaskSnapshot:
        def plan() -> QuantizationPlan:
            choices = preferences.get()
            try:
                return prepare_quantization(
                    task,
                    Path(choices.model_directory or settings.model_directory),
                    Path(choices.output_directory or settings.output_directory),
                    settings.find_quantize_executable(choices.llama_directory),
                )
            except QuantizationError as exc:
                raise JobError(exc.status_code, exc.code, str(exc)) from exc

        return jobs.start(task, plan)

    @app.get("/api/tasks/{task_id}")
    def get_task(task_id: str, jobs: Annotated[Jobs, Depends(task_manager)]) -> TaskSnapshot:
        return jobs.get(task_id)

    @app.get("/api/tasks/{task_id}/logs")
    def task_logs(
        task_id: str,
        jobs: Annotated[Jobs, Depends(task_manager)],
        cursor: Annotated[int, Query(ge=0, le=2**53 - 1)] = 0,
    ) -> TaskLogs:
        return jobs.logs(task_id, cursor)

    @app.get("/api/tasks/{task_id}/comparison", responses=TASK_ERRORS)
    def task_comparison(task_id: str, jobs: Annotated[Jobs, Depends(task_manager)]) -> ComparisonSnapshot | None:
        return jobs.comparison(task_id)

    @app.post("/api/tasks/{task_id}/comparison", dependencies=[Depends(require_local_client)], responses=TASK_ERRORS)
    def start_comparison(
        task_id: str, request: ComparisonStart, jobs: Annotated[Jobs, Depends(task_manager)],
    ) -> ComparisonSnapshot:
        executable = settings.find_perplexity_executable(preferences.get().llama_directory)
        return jobs.start_comparison(task_id, request, executable)

    @app.post("/api/tasks/{task_id}/comparison/cancel", dependencies=[Depends(require_local_client)], responses=TASK_ERRORS)
    def cancel_comparison(
        task_id: str, request: ComparisonCancel, jobs: Annotated[Jobs, Depends(task_manager)],
    ) -> ComparisonSnapshot:
        return jobs.cancel_comparison(task_id, request.request_id)

    @app.get("/api/comparisons/current", dependencies=[Depends(require_local_client)], responses=TASK_ERRORS)
    def current_standalone_comparison(jobs: Annotated[Jobs, Depends(task_manager)]) -> ComparisonSnapshot | None:
        return jobs.comparison(None)

    @app.post("/api/comparisons", dependencies=[Depends(require_local_client)], responses=TASK_ERRORS)
    def start_standalone_comparison(
        request: StandaloneComparisonStart, jobs: Annotated[Jobs, Depends(task_manager)],
    ) -> ComparisonSnapshot:
        executable = settings.find_perplexity_executable(preferences.get().llama_directory)
        return jobs.start_comparison(None, request, executable)

    @app.post("/api/comparisons/{comparison_id}/cancel", dependencies=[Depends(require_local_client)], responses=TASK_ERRORS)
    def cancel_standalone_comparison(
        comparison_id: RequestId, jobs: Annotated[Jobs, Depends(task_manager)],
    ) -> ComparisonSnapshot:
        return jobs.cancel_comparison(None, comparison_id)

    @app.get("/api/evaluations/current", dependencies=[Depends(require_local_client)], responses=TASK_ERRORS)
    def current_evaluations(jobs: Annotated[Jobs, Depends(task_manager)]) -> CurrentEvaluations:
        return CurrentEvaluations(tasks=jobs.current_evaluations())

    @app.get("/api/evaluation-library", dependencies=[Depends(require_local_client)], responses=TASK_ERRORS)
    def evaluation_library(
        jobs: Annotated[Jobs, Depends(task_manager)], page: Annotated[int, Query(ge=1)] = 1,
        page_size: Annotated[int, Query(alias="pageSize", ge=1, le=100)] = 50,
    ) -> EvaluationLibrary:
        choices = preferences.get()
        baseline_path = choices.evaluation_baseline_path if page == 1 else None
        executable = settings.find_server_executable(choices.llama_directory) if baseline_path else None
        return jobs.evaluation_library(
            page, page_size, baseline_path=baseline_path, executable=executable, judge_path=choices.evaluation_judge_path,
        )

    @app.post("/api/evaluation-library/datasets", dependencies=[Depends(require_local_client)], responses=TASK_ERRORS)
    def save_evaluation_dataset(
        request: EvaluationDatasetSave, jobs: Annotated[Jobs, Depends(task_manager)],
    ) -> EvaluationDatasetSummary:
        return jobs.save_evaluation_dataset(request)

    @app.post("/api/evaluations/solo", status_code=202,
              dependencies=[Depends(require_local_client)], responses=TASK_ERRORS)
    def start_solo_evaluation(
        request: SoloEvaluationStart, jobs: Annotated[Jobs, Depends(task_manager)],
    ) -> EvaluationSnapshot:
        choices = preferences.get()
        executable = settings.find_server_executable(choices.llama_directory)
        return jobs.start_solo_evaluation(request, executable, choices.evaluation_judge_path,
                                          baseline_path=choices.evaluation_baseline_path)

    @app.post("/api/evaluations", status_code=202, dependencies=[Depends(require_local_client)], responses=TASK_ERRORS)
    def start_evaluation(request: EvaluationStart, jobs: Annotated[Jobs, Depends(task_manager)]) -> EvaluationSnapshot:
        executable = settings.find_server_executable(preferences.get().llama_directory)
        return jobs.start_evaluation(request, executable)

    @app.get("/api/evaluations/{evaluation_id}", dependencies=[Depends(require_local_client)], responses=TASK_ERRORS)
    def get_evaluation(evaluation_id: RequestId, jobs: Annotated[Jobs, Depends(task_manager)]) -> EvaluationSnapshot:
        return jobs.evaluation(evaluation_id)

    @app.post("/api/evaluations/{evaluation_id}/cancel", dependencies=[Depends(require_local_client)], responses=TASK_ERRORS)
    def cancel_evaluation(evaluation_id: RequestId, jobs: Annotated[Jobs, Depends(task_manager)]) -> EvaluationSnapshot:
        return jobs.cancel_evaluation(evaluation_id)

    @app.get("/api/evaluations/{evaluation_id}/review", dependencies=[Depends(require_local_client)], responses=TASK_ERRORS)
    def evaluation_review(evaluation_id: RequestId, jobs: Annotated[Jobs, Depends(task_manager)]) -> EvaluationReview:
        return jobs.evaluation_review(evaluation_id)

    @app.post(
        "/api/evaluations/{evaluation_id}/review", status_code=202,
        dependencies=[Depends(require_local_client)], responses=TASK_ERRORS,
    )
    def approve_evaluation(
        evaluation_id: RequestId, request: EvaluationApproval, jobs: Annotated[Jobs, Depends(task_manager)],
    ) -> EvaluationSnapshot:
        return jobs.approve_evaluation(evaluation_id, request.digest)

    @app.post("/api/tasks/{task_id}/{action}", dependencies=[Depends(require_local_client)], responses=TASK_ERRORS)
    def control_task(
        task_id: str,
        action: Literal["pause", "resume", "cancel"],
        jobs: Annotated[Jobs, Depends(task_manager)],
    ) -> TaskSnapshot:
        return {"pause": jobs.pause, "resume": jobs.resume, "cancel": jobs.cancel}[action](task_id)

    index = settings.frontend_dist / "index.html"
    assets = settings.frontend_dist / "assets"
    web_built = index.is_file() and assets.is_dir()
    if web_built:
        app.mount("/assets", StaticFiles(directory=assets), name="assets")

    @app.get("/", include_in_schema=False)
    def web_ui() -> FileResponse:
        if not web_built:
            raise ApiError(503, "WEB_UI_NOT_BUILT", "请先构建 WebUI，再启动后台。")
        return FileResponse(index, headers={"Cache-Control": "no-cache"})

    return app


app = create_app()
