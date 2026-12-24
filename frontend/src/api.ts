export interface Workspace {
  modelDirectory: string;
  outputDirectory: string;
  engine: { path: string | null; directory: string | null };
  defaultQuantization: string;
  quantizationOptions: string[];
  evaluationJudgePath?: string | null;
  evaluationBaselinePath?: string | null;
}

export interface ModelCandidate {
  id: string;
  name: string;
  relativePath: string;
  sizeBytes: number;
  shardCount: number;
  expectedShardCount: number;
}

export interface ModelPage {
  data: ModelCandidate[];
  pagination: {
    page: number;
    pageSize: number;
    totalItems: number;
    totalPages: number;
  };
}

export interface WorkspaceUpdate {
  modelDirectory?: string;
  outputDirectory?: string;
  llamaDirectory?: string | null;
  evaluationJudgePath?: string | null;
  evaluationBaselinePath?: string | null;
}

export interface DirectoryListing {
  path: string | null;
  parentPath: string | null;
  directories: Array<{ name: string; path: string }>;
  files?: Array<{ name: string; path: string }>;
}

export type TaskStatus = 'CHECKING' | 'RUNNING' | 'PAUSED' | 'CANCELLING' | 'SUCCEEDED' | 'FAILED' | 'CANCELLED' | 'INTERRUPTED';
export type TaskAction = 'pause' | 'resume' | 'cancel';

export interface TaskConfiguration {
  modelId: string;
  modelDirectory: string;
  outputDirectory: string;
  enginePath: string;
  quantization: string;
}

export interface StartTaskRequest extends TaskConfiguration {
  requestId: string;
}

export interface Task {
  id: string;
  modelName: string;
  quantization: string;
  outputPath: string;
  status: TaskStatus;
  estimatedBytes: number | null;
  elapsedSeconds: number;
  processedTensors: number | null;
  totalTensors: number | null;
  error: { code: string; message: string } | null;
}

export type ComparisonStatus = 'RUNNING' | 'CANCELLING' | 'SUCCEEDED' | 'FAILED' | 'CANCELLED' | 'INTERRUPTED';

export interface Comparison {
  id: string;
  status: ComparisonStatus;
  phase: 'SOURCE' | 'OUTPUT' | null;
  sampleName: string | null;
  contextSize: number;
  maxChunks: number;
  sourceVerified: boolean;
  sourcePath?: string | null;
  outputPath?: string | null;
  textSha256?: string;
  engineVersion?: string | null;
  metrics: {
    sourcePpl: number;
    outputPpl: number;
    pplChangePercent: number;
    sourceBytes: number;
    outputBytes: number;
    chunks: number;
  } | null;
  error: { code: string; message: string } | null;
}

export interface StartComparisonRequest {
  requestId: string;
  text: string;
  sampleName?: string;
}

export type EvaluationKind = 'extraction' | 'question-answering' | 'code-repair';
export type EvaluationStatus = ComparisonStatus | 'REVIEW_REQUIRED';
export type EvaluationDirection = 'higher' | 'lower' | 'equal';

export interface SavedEvaluationDataset {
  id: string;
  kind: EvaluationKind;
  name: string;
  caseCount: number;
  openCount: number;
}

export interface EvaluationHistoryItem {
  id: string;
  kind: EvaluationKind;
  datasetId: string | null;
  sampleName: string;
  modelPath: string;
  baselineModelPath: string | null;
  status: EvaluationStatus;
  score: string | null;
  createdAt: number | null;
  establishBaseline?: boolean;
}

export interface EvaluationBaselineState {
  kind: EvaluationKind;
  datasetId: string;
  state: 'ready' | 'missing' | 'unavailable';
  evaluationId: string | null;
  reason: string | null;
}

export interface EvaluationLibrary {
  datasets: SavedEvaluationDataset[];
  history: EvaluationHistoryItem[];
  pagination: ModelPage['pagination'];
  baselines: EvaluationBaselineState[];
}

export interface StartSoloEvaluationRequest {
  requestId: string;
  kind: EvaluationKind;
  datasetId: string;
  modelPath: string;
  expectedBaselinePath: string | null;
  establishBaseline?: boolean;
}

export interface EvaluationMetric {
  label: string;
  source: string;
  output: string;
  change: string;
  direction?: EvaluationDirection | null;
}

export interface EvaluationSnapshot {
  id: string;
  kind: EvaluationKind;
  status: EvaluationStatus;
  phase: 'SOURCE' | 'OUTPUT' | 'JUDGE' | 'PATCH_TESTS' | null;
  sampleName: string;
  sourcePath: string;
  outputPath: string;
  judgePath: string | null;
  caseCount: number;
  completed: number;
  total: number;
  elapsedSeconds: number;
  engineVersion: string;
  modelPath?: string | null;
  datasetId?: string | null;
  baselineModelPath?: string | null;
  baselineEvaluationId?: string | null;
  createdAt?: number | null;
  establishBaseline?: boolean;
  result: {
    rows: EvaluationMetric[];
    notes: string[];
    cases: Array<{ id: string; source: string; output: string }>;
  } | null;
  error: { code: string; message: string } | null;
}

export interface EvaluationReview {
  digest: string;
  patches: Array<{ arm: 'source' | 'output'; caseId: string; diff: string }>;
  notes: string[];
}

export class ApiError extends Error {
  constructor(message: string, readonly status: number, readonly code: string | null) {
    super(message);
  }
}

const localHeaders = { 'X-LlamaQuant-Local': '1' };

async function requestJson<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await fetch(path, { ...options, cache: 'no-store' });
  if (!response.ok) {
    const payload = await response.json().catch(() => null) as { error?: { message?: unknown; code?: unknown } } | null;
    const message = payload?.error?.message;
    const code = payload?.error?.code;
    throw new ApiError(
      typeof message === 'string' ? message : `后台请求失败（HTTP ${response.status}）`,
      response.status,
      typeof code === 'string' ? code : null,
    );
  }
  return response.json() as Promise<T>;
}

export function getWorkspace(): Promise<Workspace> {
  return requestJson('/api/workspace');
}

export function getModels(page: number): Promise<ModelPage> {
  return requestJson(`/api/models?page=${page}&pageSize=50`);
}

export function saveWorkspace(update: WorkspaceUpdate): Promise<Workspace> {
  return requestJson('/api/workspace', {
    method: 'PATCH',
    headers: { ...localHeaders, 'Content-Type': 'application/json' },
    body: JSON.stringify(update),
  });
}

export function getDirectories(path: string | null, signal: AbortSignal, includeGguf = false): Promise<DirectoryListing> {
  const params = new URLSearchParams();
  if (path !== null) params.set('path', path);
  if (includeGguf) params.set('includeGguf', 'true');
  const query = params.size ? `?${params}` : '';
  return requestJson(`/api/directories${query}`, { headers: localHeaders, signal });
}

export function startTask(request: StartTaskRequest): Promise<Task> {
  return requestJson('/api/tasks', {
    method: 'POST',
    headers: { ...localHeaders, 'Content-Type': 'application/json' },
    body: JSON.stringify(request),
  });
}

export function getCurrentTask(): Promise<{ task: Task | null }> {
  return requestJson('/api/tasks/current');
}

export function getTask(id: string): Promise<Task> {
  return requestJson(`/api/tasks/${encodeURIComponent(id)}`);
}

export function getTaskLogs(id: string, cursor: number): Promise<{ lines: string[]; nextCursor: number }> {
  return requestJson(`/api/tasks/${encodeURIComponent(id)}/logs?cursor=${cursor}`);
}

export function controlTask(id: string, action: TaskAction): Promise<Task> {
  return requestJson(`/api/tasks/${encodeURIComponent(id)}/${action}`, { method: 'POST', headers: localHeaders });
}

function comparisonPath(taskId: string): string {
  return `/api/tasks/${encodeURIComponent(taskId)}/comparison`;
}

export function getComparison(taskId: string, signal: AbortSignal): Promise<Comparison | null> {
  return requestJson(comparisonPath(taskId), { signal });
}

export function startComparison(taskId: string, request: StartComparisonRequest): Promise<Comparison> {
  return requestJson(comparisonPath(taskId), {
    method: 'POST',
    headers: { ...localHeaders, 'Content-Type': 'application/json' },
    body: JSON.stringify(request),
  });
}

export function cancelComparison(taskId: string, requestId: string): Promise<Comparison> {
  return requestJson(`${comparisonPath(taskId)}/cancel`, {
    method: 'POST',
    headers: { ...localHeaders, 'Content-Type': 'application/json' },
    body: JSON.stringify({ requestId }),
  });
}

export function getStandaloneComparison(): Promise<Comparison | null> {
  return requestJson('/api/comparisons/current', { headers: localHeaders });
}

function evaluationPath(id: string): string {
  return `/api/evaluations/${encodeURIComponent(id)}`;
}

export function getCurrentEvaluations(signal: AbortSignal): Promise<{ tasks: EvaluationSnapshot[] }> {
  return requestJson('/api/evaluations/current', { headers: localHeaders, signal });
}

export function getEvaluation(id: string, signal: AbortSignal): Promise<EvaluationSnapshot> {
  return requestJson(evaluationPath(id), { headers: localHeaders, signal });
}

export function getEvaluationLibrary(page: number, signal: AbortSignal): Promise<EvaluationLibrary> {
  const query = new URLSearchParams({ page: String(page), pageSize: '50' });
  return requestJson(`/api/evaluation-library?${query}`, { headers: localHeaders, signal });
}

export function saveEvaluationDataset(request: { kind: EvaluationKind; name: string; text: string }): Promise<SavedEvaluationDataset> {
  return requestJson('/api/evaluation-library/datasets', {
    method: 'POST',
    headers: { ...localHeaders, 'Content-Type': 'application/json' },
    body: JSON.stringify(request),
  });
}

export function startSoloEvaluation(request: StartSoloEvaluationRequest): Promise<EvaluationSnapshot> {
  return requestJson('/api/evaluations/solo', {
    method: 'POST',
    headers: { ...localHeaders, 'Content-Type': 'application/json' },
    body: JSON.stringify(request),
  });
}

export function cancelEvaluation(id: string): Promise<EvaluationSnapshot> {
  return requestJson(`${evaluationPath(id)}/cancel`, { method: 'POST', headers: localHeaders });
}

export function getEvaluationReview(id: string, signal: AbortSignal): Promise<EvaluationReview> {
  return requestJson(`${evaluationPath(id)}/review`, { headers: localHeaders, signal });
}

export function approveEvaluationReview(id: string, digest: string): Promise<EvaluationSnapshot> {
  return requestJson(`${evaluationPath(id)}/review`, {
    method: 'POST',
    headers: { ...localHeaders, 'Content-Type': 'application/json' },
    body: JSON.stringify({ digest }),
  });
}

export function isRejected(error: unknown): boolean {
  return error instanceof ApiError && Boolean(error.code) && error.status >= 400 && error.status < 500 && error.status !== 408;
}

export function taskRequestError(error: unknown, fallback: string): string {
  if (error instanceof ApiError && error.code) return `${error.message}（${error.code}）`;
  return apiErrorMessage(error, fallback);
}

export function apiErrorMessage(error: unknown, fallback: string): string {
  if (error instanceof TypeError) return '无法连接本机后台。启动后台服务后重试。';
  return error instanceof Error ? error.message : fallback;
}
