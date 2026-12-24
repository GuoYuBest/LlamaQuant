import {
  ApiError, approveEvaluationReview, cancelEvaluation, getCurrentEvaluations, getEvaluation, getEvaluationReview,
  isRejected, startEvaluation, taskRequestError,
  type EvaluationKind, type EvaluationReview, type EvaluationSnapshot, type EvaluationStatus,
  type StartEvaluationRequest,
} from './api';
import type { DirectoryPicker } from './directory-picker';
import { element, showMessage } from './dom';
import { evaluationModelPair, evaluationReports } from './evaluation-results';
import { formatElapsed } from './format';

type Report = typeof evaluationReports[number];
type MetricGroup = Report['groups'][number];
type ModelPair = Pick<StartEvaluationRequest, 'sourcePath' | 'outputPath'>;
type StartPayload = Omit<StartEvaluationRequest, 'requestId'>;

const datasetLimit = 1024 * 1024;
const pendingKey = 'llamaquant.pending-evaluations';
const statusLabels: Record<EvaluationStatus, string> = {
  RUNNING: '评测中', CANCELLING: '取消中', SUCCEEDED: '评测完成', FAILED: '评测失败',
  CANCELLED: '已取消', INTERRUPTED: '已中断', REVIEW_REQUIRED: '待审阅补丁',
};
const phaseLabels = { SOURCE: '模型 A 答题', OUTPUT: '模型 B 答题', JUDGE: '开放题盲评', PATCH_TESTS: '运行验收测试' };
const datasetHints: Record<EvaluationKind, string> = {
  extraction: '选择 UTF-8 JSONL，每行包含题目和期望 JSON。',
  'question-answering': '选择 UTF-8 JSONL，每行包含问题和标准答案或开放题评分规则。',
  'code-repair': '选择仓库评测题集的 code_repair/cases.jsonl，或由其中原始题目组成的子集。',
};

interface PendingStart {
  requestId: string;
  fingerprint: string;
}

interface Dataset {
  sampleName: string;
  text: string;
  hasOpenQuestions: boolean;
}

interface EvaluationOptions {
  browseFile: DirectoryPicker;
  getDirectories: () => { source: string | null; output: string | null };
  getModelPair: () => ModelPair;
  restoreModelPair: (pair: ModelPair) => void;
}

function addRow(table: HTMLTableSectionElement, name: string, values: readonly string[]): HTMLTableCellElement {
  const row = table.insertRow();
  const label = document.createElement('th');
  label.scope = 'row';
  label.textContent = name;
  row.append(label);
  for (const value of values) row.insertCell().textContent = value;
  return label;
}

function addMetricGroup(table: HTMLTableElement, group: MetricGroup): void {
  const rows = table.createTBody();
  const title = document.createElement('th');
  title.scope = 'rowgroup';
  title.colSpan = 4;
  title.textContent = group.name;
  const heading = rows.insertRow();
  heading.className = 'metric-group';
  heading.append(title);

  for (const metric of group.metrics) {
    const label = addRow(rows, metric.name, [metric.before, metric.after, metric.change]);
    if (metric.definition) {
      const explanation = document.createElement('span');
      explanation.textContent = metric.definition;
      label.append(explanation);
    }
  }
}

function addNotes(list: HTMLUListElement, notes: readonly string[]): void {
  list.replaceChildren(...notes.map(note => {
    const item = document.createElement('li');
    item.textContent = note;
    return item;
  }));
  list.hidden = notes.length === 0;
}

function filename(path: string): string {
  return path.split(/[\\/]/).at(-1) || path;
}

function loadPending(): Partial<Record<EvaluationKind, PendingStart>> {
  try {
    const value = JSON.parse(sessionStorage.getItem(pendingKey) ?? 'null') as Partial<Record<EvaluationKind, PendingStart>> | null;
    if (!value || typeof value !== 'object') return {};
    return Object.fromEntries(Object.keys(datasetHints).flatMap(kind => {
      const saved = value[kind as EvaluationKind];
      return saved && typeof saved.requestId === 'string' && /^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/i.test(saved.requestId) &&
        typeof saved.fingerprint === 'string' && /^[\da-f]{64}$/.test(saved.fingerprint) ? [[kind, saved]] : [];
    }));
  } catch {
    return {};
  }
}

async function fingerprint(payload: StartPayload): Promise<string> {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(JSON.stringify(payload)));
  return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('');
}

function hasOpenQuestions(text: string): boolean {
  return text.split('\n').some(line => {
    try {
      const item = JSON.parse(line) as { kind?: unknown } | null;
      return item?.kind === 'open';
    } catch {
      // The server validates all dataset records before scheduling the run.
      return false;
    }
  });
}

function createCard(container: HTMLElement, template: HTMLTemplateElement, report: Report) {
  const kind = report.id;
  const section = template.content.cloneNode(true) as DocumentFragment;
  const details = section.querySelector('details')!;
  details.id = `evaluation-${kind}`;
  function part<T extends HTMLElement = HTMLElement>(name: string): T {
    const found = details.querySelector<T>(`[data-part="${name}"]`);
    if (!found) throw new Error(`Missing evaluation control: ${name}`);
    return found;
  }

  part('name').textContent = report.name;
  part('method').textContent = report.method;
  const hint = part('dataset-hint');
  hint.id = `${details.id}-dataset-hint`;
  hint.textContent = datasetHints[kind];
  const chooseFile = part<HTMLButtonElement>('choose-file');
  chooseFile.setAttribute('aria-describedby', hint.id);
  const judgePath = part<HTMLInputElement>('judge-path');
  const judgeField = part('judge-field');
  if (kind === 'question-answering') {
    judgePath.id = `${details.id}-judge`;
    part<HTMLLabelElement>('judge-label').htmlFor = judgePath.id;
  }
  const progress = part<HTMLProgressElement>('progress');
  progress.setAttribute('aria-label', `${report.name}评测进度`);
  part('metrics').setAttribute('aria-label', `${report.name}最近一次评测指标`);
  part('archive-summary').textContent = `查看已保存评测 · ${report.summary}`;
  const archiveModels = part('archive-models');
  archiveModels.textContent = `归档模型：${filename(evaluationModelPair.source)} → ${filename(evaluationModelPair.output)}`;
  archiveModels.title = `${evaluationModelPair.source}\n${evaluationModelPair.output}`;
  const counts = part('counts');
  for (const count of report.counts) {
    const item = document.createElement('div');
    const label = document.createElement('dt');
    const value = document.createElement('dd');
    label.textContent = count.label;
    value.textContent = count.value;
    item.append(label, value);
    counts.append(item);
  }
  const archiveTable = part<HTMLTableElement>('archive-metrics');
  archiveTable.setAttribute('aria-label', `${report.name}归档指标`);
  for (const group of report.groups) addMetricGroup(archiveTable, group);
  part('archive-note').textContent = report.note;
  container.append(section);

  return {
    kind, chooseFile, judgePath, judgeField, progress,
    browseJudge: part<HTMLButtonElement>('browse-judge'),
    form: part<HTMLFormElement>('form'),
    file: part<HTMLInputElement>('file'),
    fileName: part('file-name'),
    start: part<HTMLButtonElement>('start'),
    availability: part('availability'),
    error: part('error'),
    message: part('operation-message'),
    status: part('status'),
    current: part('current'),
    metadata: part('metadata'),
    modelPaths: part('evaluated-models'),
    modelNote: part('models-note'),
    progressNote: part('progress-note'),
    cancel: part<HTMLButtonElement>('cancel'),
    reviewPanel: part('review'),
    loadReview: part<HTMLButtonElement>('load-review'),
    reviewNotes: part<HTMLUListElement>('review-notes'),
    patches: part('patches'),
    approval: part('approval'),
    reviewed: part<HTMLInputElement>('reviewed'),
    approve: part<HTMLButtonElement>('approve'),
    result: part('result'),
    metricRows: part<HTMLTableSectionElement>('metric-rows'),
    resultNotes: part<HTMLUListElement>('result-notes'),
    caseDetails: part('case-details'),
    caseRows: part<HTMLTableSectionElement>('case-rows'),
    snapshot: null as EvaluationSnapshot | null,
    dataset: null as Dataset | null,
    reading: false,
    receiptChecked: false,
    unconfirmedAction: null as { id: string; status: EvaluationStatus } | null,
    reviewRequest: null as AbortController | null,
    review: null as EvaluationReview | null,
    renderedResult: null as string | null,
  };
}

type Card = ReturnType<typeof createCard>;

function isActive(snapshot: EvaluationSnapshot | null): boolean {
  return snapshot?.status === 'RUNNING' || snapshot?.status === 'CANCELLING';
}

export function bindEvaluationTasks(onChanged: () => void, options: EvaluationOptions) {
  const container = element('evaluation-tasks');
  const template = element<HTMLTemplateElement>('evaluation-task-template');
  const cards = evaluationReports.map(report => createCard(container, template, report));
  const pending = loadPending();
  let request: AbortController | null = null;
  let operation: { card: Card; action: 'start' | 'cancel' | 'approve' } | null = null;
  let loaded = false;
  let available = false;
  let reason = '';
  let connectionError = '';

  function rememberPending(kind: EvaluationKind, value: PendingStart | null): void {
    if (value) pending[kind] = value;
    else delete pending[kind];
    try {
      sessionStorage.setItem(pendingKey, JSON.stringify(pending));
    } catch {
      // The in-memory key still protects retries in this page.
    }
  }

  function busy(): boolean {
    return operation !== null || cards.some(card => isActive(card.snapshot) || (pending[card.kind] && !card.receiptChecked));
  }

  function renderResult(card: Card, snapshot: EvaluationSnapshot): void {
    const result = snapshot.result;
    card.result.hidden = !result;
    if (!result || card.renderedResult === snapshot.id) return;
    card.renderedResult = snapshot.id;
    card.metricRows.replaceChildren();
    for (const row of result.rows) addRow(card.metricRows, row.label, [row.source, row.output, row.change]);
    addNotes(card.resultNotes, result.notes);
    card.caseRows.replaceChildren();
    for (const row of result.cases) addRow(card.caseRows, row.id, [row.source, row.output]);
    card.caseDetails.hidden = result.cases.length === 0;
  }

  function resetReview(card: Card): void {
    card.reviewRequest?.abort();
    card.reviewRequest = null;
    card.review = null;
    card.reviewed.checked = false;
    card.patches.replaceChildren();
    addNotes(card.reviewNotes, []);
  }

  function setSnapshot(card: Card, snapshot: EvaluationSnapshot | null): void {
    const unconfirmed = card.unconfirmedAction;
    if (unconfirmed && (snapshot?.id !== unconfirmed.id || snapshot.status !== unconfirmed.status)) {
      card.unconfirmedAction = null;
      showMessage(card.message);
    }
    if (card.snapshot?.id !== snapshot?.id || snapshot?.status !== 'REVIEW_REQUIRED') {
      if (card.review || card.reviewRequest) resetReview(card);
    }
    card.snapshot = snapshot;
  }

  function render(): void {
    const pair = options.getModelPair();
    const sessionBusy = busy();
    for (const card of cards) {
      const snapshot = card.snapshot;
      const running = isActive(snapshot);
      const awaitingReview = snapshot?.status === 'REVIEW_REQUIRED';
      const submitting = operation?.card === card;
      const judgePath = card.judgePath.value.trim();
      const needsJudge = card.dataset?.hasOpenQuestions === true;
      const judgeMissing = needsJudge && !judgePath;
      const judgeDuplicate = Boolean(needsJudge && judgePath && [pair.sourcePath, pair.outputPath].some(path =>
        path.replaceAll('/', '\\').toLowerCase() === judgePath.replaceAll('/', '\\').toLowerCase()));
      const pairMissing = !pair.sourcePath || !pair.outputPath;
      const unresolved = pending[card.kind] && !card.receiptChecked;
      const status = snapshot?.status;

      showMessage(card.status, status === 'RUNNING' && snapshot?.phase ? phaseLabels[snapshot.phase] : status ? statusLabels[status] : '待评测');
      card.status.dataset.status = status ?? 'IDLE';
      card.chooseFile.disabled = card.reading || sessionBusy || awaitingReview;
      card.judgeField.hidden = !needsJudge;
      card.judgePath.disabled = card.chooseFile.disabled;
      card.browseJudge.disabled = card.chooseFile.disabled;
      card.start.textContent = submitting && operation?.action === 'start' ? '正在启动…' : '开始评测';
      card.start.disabled = !available || !loaded || sessionBusy || card.reading || awaitingReview ||
        !card.dataset || pairMissing || Boolean(judgeMissing) || judgeDuplicate;
      showMessage(card.fileName, card.reading ? '正在读取评测集…' : card.dataset?.sampleName);
      let availability = '';
      if (!loaded) availability = connectionError;
      else if (unresolved) availability = '正在确认上一次启动请求。';
      else if (!available) availability = reason;
      else if (!running && !awaitingReview && sessionBusy) availability = '当前评测结束后可开始此任务。';
      else if (judgeMissing) availability = '此评测集含开放题，请选择裁判模型。';
      else if (judgeDuplicate) availability = '裁判模型需要与模型 A、B 不同。';
      else if (card.dataset && pairMissing) availability = '请先选择模型 A 和模型 B。';
      showMessage(card.availability, availability);

      card.current.hidden = !snapshot;
      if (!snapshot) continue;
      const phase = snapshot.phase ? phaseLabels[snapshot.phase] : '';
      showMessage(card.metadata, [snapshot.sampleName, `${snapshot.caseCount} 题`, snapshot.engineVersion].filter(Boolean).join(' · '));
      card.modelPaths.textContent = `A：${filename(snapshot.sourcePath)} · B：${filename(snapshot.outputPath)}`
        + (snapshot.judgePath ? ` · 裁判：${filename(snapshot.judgePath)}` : '');
      card.modelPaths.title = [snapshot.sourcePath, snapshot.outputPath, snapshot.judgePath].filter(Boolean).join('\n');
      showMessage(card.modelNote, pair.sourcePath && pair.outputPath &&
        (pair.sourcePath !== snapshot.sourcePath || pair.outputPath !== snapshot.outputPath)
        ? '这条记录使用上面标注的模型组合。' : '');
      showMessage(card.progressNote, [phase, `${snapshot.completed} / ${snapshot.total}`, `耗时 ${formatElapsed(snapshot.elapsedSeconds)}`].filter(Boolean).join(' · '));
      card.progress.hidden = !running;
      card.progress.max = Math.max(1, snapshot.total);
      card.progress.value = snapshot.completed;
      showMessage(card.error, snapshot.error ? `${snapshot.error.message}（${snapshot.error.code}）` : '');
      card.cancel.hidden = status !== 'RUNNING' && !awaitingReview;
      card.cancel.disabled = !loaded || operation !== null;
      card.cancel.textContent = submitting && operation?.action === 'cancel' ? '正在取消…' : '取消评测';
      card.reviewPanel.hidden = !awaitingReview;
      card.loadReview.disabled = Boolean(card.reviewRequest) || !loaded || operation !== null;
      card.loadReview.textContent = card.reviewRequest ? '正在读取…' : card.review ? '重新读取候选补丁' : '查看候选补丁';
      card.approval.hidden = !card.review;
      card.approve.disabled = !available || !loaded || sessionBusy || !card.review || !card.reviewed.checked;
      card.approve.textContent = submitting && operation?.action === 'approve' ? '正在启动验收…' : '开始验收测试';
      renderResult(card, snapshot);
    }
  }

  function update(): void {
    render();
    onChanged();
  }

  function setAvailable(next: boolean, why = ''): void {
    available = next;
    reason = why;
    render();
  }

  async function refresh(): Promise<void> {
    if (request || operation) return;
    const controller = new AbortController();
    request = controller;
    try {
      const { tasks } = await getCurrentEvaluations(controller.signal);
      if (controller.signal.aborted) return;
      const active = tasks.find(isActive) ?? tasks.find(snapshot => snapshot.status === 'REVIEW_REQUIRED');
      if (active) options.restoreModelPair(active);
      for (const card of cards) {
        let newest = tasks.find(snapshot => snapshot.kind === card.kind) ?? null;
        const saved = pending[card.kind];
        if (saved && newest?.id === saved.requestId) {
          rememberPending(card.kind, null);
          card.receiptChecked = true;
          showMessage(card.message);
        } else if (saved && !card.receiptChecked) {
          const receipt = await getEvaluation(saved.requestId, controller.signal).catch(error => {
            if (error instanceof ApiError && error.status === 404) return null;
            throw error;
          });
          if (controller.signal.aborted) return;
          card.receiptChecked = true;
          if (receipt) {
            newest = newest ?? receipt;
            rememberPending(card.kind, null);
            showMessage(card.message);
          }
        }
        setSnapshot(card, newest);
      }
      loaded = true;
      connectionError = '';
      update();
    } catch (error) {
      if (controller.signal.aborted) return;
      loaded = false;
      connectionError = taskRequestError(error, '读取评测任务失败，正在重试。');
      update();
    } finally {
      if (request === controller) request = null;
    }
  }

  async function readDataset(card: Card, file: File): Promise<void> {
    card.dataset = null;
    showMessage(card.message);
    if (file.size > datasetLimit) {
      showMessage(card.message, '评测集不能超过 1 MiB。');
      render();
      return;
    }
    card.reading = true;
    render();
    try {
      const text = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer());
      if (!text.trim()) {
        showMessage(card.message, '评测集为空，请选择包含题目的 JSONL 文件。');
        return;
      }
      card.dataset = {
        text, sampleName: Array.from(file.name).slice(0, 255).join(''),
        hasOpenQuestions: card.kind === 'question-answering' && hasOpenQuestions(text),
      };
    } catch {
      showMessage(card.message, '读取失败，请选择 UTF-8 编码的 JSONL 文件。');
    } finally {
      card.reading = false;
      render();
    }
  }

  async function runOperation(
    card: Card, action: 'start' | 'cancel' | 'approve', call: () => Promise<EvaluationSnapshot>,
    rejected: (error: unknown) => void,
  ): Promise<void> {
    if (operation) return;
    request?.abort();
    request = null;
    card.unconfirmedAction = null;
    operation = { card, action };
    showMessage(card.message);
    update();
    try {
      setSnapshot(card, await call());
    } catch (error) {
      rejected(error);
    } finally {
      operation = null;
      update();
      void refresh();
    }
  }

  async function submit(card: Card): Promise<void> {
    if (card.start.disabled || !card.dataset) return;
    const judgePath = card.judgePath.value.trim();
    const { sampleName, text } = card.dataset;
    const payload: StartPayload = {
      kind: card.kind, sampleName, text, ...options.getModelPair(),
      ...(card.dataset.hasOpenQuestions && judgePath ? { judgePath } : {}),
    };
    let submitted = false;
    await runOperation(card, 'start', async () => {
      const hash = await fingerprint(payload);
      const saved = pending[card.kind];
      const requestId = saved?.fingerprint === hash ? saved.requestId : crypto.randomUUID();
      rememberPending(card.kind, { requestId, fingerprint: hash });
      card.receiptChecked = false;
      submitted = true;
      const snapshot = await startEvaluation({ ...payload, requestId });
      rememberPending(card.kind, null);
      card.receiptChecked = true;
      return snapshot;
    }, error => {
      if (submitted && !isRejected(error)) {
        showMessage(card.message, '尚未确认启动结果。正在检查任务记录，使用相同设置重试会沿用本次请求。');
        return;
      }
      if (submitted) rememberPending(card.kind, null);
      showMessage(card.message, taskRequestError(error, '无法启动评测。'));
    });
  }

  async function loadReview(card: Card): Promise<void> {
    const id = card.snapshot?.id;
    if (!id || card.snapshot?.status !== 'REVIEW_REQUIRED' || card.loadReview.disabled) return;
    resetReview(card);
    showMessage(card.message);
    const controller = new AbortController();
    card.reviewRequest = controller;
    render();
    try {
      const review = await getEvaluationReview(id, controller.signal);
      if (controller.signal.aborted || card.snapshot?.id !== id) return;
      addNotes(card.reviewNotes, review.notes);
      card.patches.replaceChildren(...review.patches.map(patch => {
        const detail = document.createElement('details');
        detail.className = 'report-details';
        const summary = document.createElement('summary');
        summary.textContent = `模型 ${patch.arm === 'source' ? 'A' : 'B'} · ${patch.caseId}`;
        const diff = document.createElement('pre');
        diff.tabIndex = 0;
        diff.textContent = patch.diff;
        detail.append(summary, diff);
        return detail;
      }));
      card.review = review;
    } catch (error) {
      if (!controller.signal.aborted) showMessage(card.message, taskRequestError(error, '无法读取候选补丁。'));
    } finally {
      if (card.reviewRequest === controller) card.reviewRequest = null;
      render();
    }
  }

  for (const card of cards) {
    card.file.addEventListener('change', () => {
      const file = card.file.files?.[0];
      card.file.value = '';
      if (file) void readDataset(card, file);
    });
    card.chooseFile.addEventListener('click', () => card.file.click());
    card.judgePath.addEventListener('input', render);
    card.browseJudge.addEventListener('click', () => {
      options.browseFile(card.judgePath, { initialDirectory: options.getDirectories().source });
    });
    card.form.addEventListener('submit', event => {
      event.preventDefault();
      void submit(card);
    });
    card.cancel.addEventListener('click', () => {
      const snapshot = card.snapshot;
      if (!snapshot || card.cancel.disabled) return;
      void runOperation(card, 'cancel', () => cancelEvaluation(snapshot.id), error => {
        if (isRejected(error)) showMessage(card.message, taskRequestError(error, '无法取消评测。'));
        else {
          card.unconfirmedAction = { id: snapshot.id, status: snapshot.status };
          showMessage(card.message, '尚未确认取消结果。正在读取评测状态。');
        }
      });
    });
    card.loadReview.addEventListener('click', () => { void loadReview(card); });
    card.reviewed.addEventListener('change', render);
    card.approve.addEventListener('click', () => {
      const snapshot = card.snapshot;
      const digest = card.review?.digest;
      if (!snapshot || !digest || card.approve.disabled) return;
      void runOperation(card, 'approve', () => approveEvaluationReview(snapshot.id, digest), error => {
        if (isRejected(error)) showMessage(card.message, taskRequestError(error, '无法开始验收测试。'));
        else {
          card.unconfirmedAction = { id: snapshot.id, status: snapshot.status };
          showMessage(card.message, '尚未确认验收启动结果。正在读取评测状态。');
        }
      });
    });
  }
  render();

  return { busy, refresh, setAvailable };
}
