import {
  ApiError, approveEvaluationReview, cancelEvaluation, getCurrentEvaluations, getEvaluation, getEvaluationLibrary,
  getEvaluationReview, isRejected, saveEvaluationDataset, startSoloEvaluation, taskRequestError,
  type EvaluationBaselineState, type EvaluationDirection, type EvaluationHistoryItem, type EvaluationKind,
  type EvaluationReview, type EvaluationSnapshot, type EvaluationStatus, type SavedEvaluationDataset,
  type StartSoloEvaluationRequest, type Workspace,
} from './api';
import { element, showMessage } from './dom';
import { evaluationModelPair, evaluationReports, savedMetricDirection, savedSuiteMetrics } from './evaluation-results';
import { formatElapsed } from './format';

type Report = typeof evaluationReports[number];
type Metric = Report['groups'][number]['metrics'][number];
type StartPayload = Omit<StartSoloEvaluationRequest, 'requestId'>;
type Operation = 'start' | 'establish' | 'cancel' | 'approve';
type Result = NonNullable<EvaluationSnapshot['result']>;

const datasetLimit = 1024 * 1024;
const pendingKey = 'llamaquant.pending-solo-evaluations';
const datasetSaveKey = 'llamaquant.pending-evaluation-datasets';
const statusLabels: Record<EvaluationStatus, string> = {
  RUNNING: '评测中', CANCELLING: '取消中', SUCCEEDED: '评测完成', FAILED: '评测失败',
  CANCELLED: '已取消', INTERRUPTED: '已中断', REVIEW_REQUIRED: '待审阅补丁',
};
const legacyPhases = { SOURCE: '模型 A 答题', OUTPUT: '模型 B 答题', JUDGE: '开放题盲评', PATCH_TESTS: '运行验收测试' };
const soloPhases = { SOURCE: '待测模型答题', OUTPUT: '待测模型答题', JUDGE: '开放题评分', PATCH_TESTS: '运行验收测试' };
const baselinePhases = { ...soloPhases, SOURCE: '基线模型答题', OUTPUT: '基线模型答题' };
const dateFormat = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'short', timeStyle: 'short' });

interface PendingStart {
  requestId: string;
  fingerprint: string;
}

interface PendingDatasetSave {
  id: string;
  name: string;
  text?: string;
}

export interface EvaluationOptions {
  getModelPath: () => string;
  restoreModelPath: (path: string) => void;
  getWorkspace: () => Workspace | null;
  refreshWorkspace: () => Promise<void>;
}

function addRow(table: HTMLTableSectionElement, name: string, values: readonly string[]): HTMLTableRowElement {
  const row = table.insertRow();
  const label = document.createElement('th');
  label.scope = 'row';
  label.textContent = name;
  row.append(label);
  for (const value of values) row.insertCell().textContent = value;
  return row;
}

function addDifference(cell: HTMLTableCellElement, value: string, direction: EvaluationDirection | null): void {
  if (!direction) {
    cell.textContent = value;
    return;
  }
  const marker = document.createElement('span');
  marker.className = 'evaluation-difference evaluation-' + direction;
  const signed = value.replace(/^-/, '−');
  marker.textContent = direction === 'equal' ? '＝ 持平'
    : direction === 'higher' ? '↑ ' + (signed.startsWith('+') ? signed : '+' + signed) : '↓ ' + signed;
  cell.replaceChildren(marker);
}

function addArchivedMetric(rows: HTMLTableSectionElement, metric: Metric, reverse = false): void {
  const values = reverse ? [metric.after, metric.before] : [metric.before, metric.after];
  let direction = savedMetricDirection(metric.change);
  let change = metric.change;
  if (reverse && direction === 'higher') {
    direction = 'lower';
    change = '−' + change.replace(/^\+/, '');
  } else if (reverse && direction === 'lower') {
    direction = 'higher';
    change = '+' + change.replace(/^[-−]/, '');
  }
  const row = addRow(rows, metric.name, [...values, change]);
  if (metric.definition) {
    const explanation = document.createElement('span');
    explanation.textContent = metric.definition;
    row.cells[0].append(explanation);
  }
  addDifference(row.cells[3], change, direction);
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

function comparablePath(path: string): string {
  return path.replaceAll('/', '\\').toLowerCase();
}

function loadPending(): Partial<Record<EvaluationKind, PendingStart>> {
  try {
    const stored = JSON.parse(sessionStorage.getItem(pendingKey) ?? 'null') as Partial<Record<EvaluationKind, PendingStart>> | null;
    return Object.fromEntries(evaluationReports.flatMap(({ id: kind }) => {
      const saved = stored?.[kind];
      return saved && typeof saved.requestId === 'string' && /^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/i.test(saved.requestId) &&
        typeof saved.fingerprint === 'string' && /^[\da-f]{64}$/.test(saved.fingerprint) ? [[kind, saved]] : [];
    }));
  } catch {
    return {};
  }
}

function loadDatasetSaves(): Partial<Record<EvaluationKind, PendingDatasetSave>> {
  try {
    const stored = JSON.parse(sessionStorage.getItem(datasetSaveKey) ?? 'null') as
      Partial<Record<EvaluationKind, PendingDatasetSave>> | null;
    return Object.fromEntries(evaluationReports.flatMap(({ id: kind }) => {
      const saved = stored?.[kind];
      return saved && typeof saved.id === 'string' && /^[\da-f]{64}$/.test(saved.id) &&
        typeof saved.name === 'string' && saved.name.length > 0 && Array.from(saved.name).length <= 255
        ? [[kind, { id: saved.id, name: saved.name }]] : [];
    }));
  } catch {
    return {};
  }
}

async function hashText(text: string): Promise<string> {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text));
  return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('');
}

function archiveSection(title: string, headings: string[]): { section: HTMLElement; table: HTMLTableElement } {
  const section = document.createElement('section');
  section.className = 'evaluation-archive';
  const heading = document.createElement('h5');
  heading.textContent = title;
  const table = document.createElement('table');
  table.className = 'comparison-results evaluation-metric-table';
  table.setAttribute('aria-label', title);
  const row = table.createTHead().insertRow();
  for (const column of ['指标', ...headings, '差值']) {
    const cell = document.createElement('th');
    cell.scope = 'col';
    cell.textContent = column;
    row.append(cell);
  }
  section.append(heading, table);
  return { section, table };
}

function appendArchives(target: HTMLElement, report: Report): void {
  const suite = archiveSection('100 题历史评测', ['Qwen3.6 35B', 'Gemma 4 12B']);
  const suiteRows = suite.table.createTBody();
  for (const metric of savedSuiteMetrics[report.id]) addArchivedMetric(suiteRows, metric, true);

  const original = archiveSection('26 题历史评测 · Qwen3.6 35B', ['BF16', 'Q4_K_M']);
  original.table.title = [filename(evaluationModelPair.source), filename(evaluationModelPair.output)].join(' → ');
  for (const group of report.groups) {
    const rows = original.table.createTBody();
    const title = document.createElement('th');
    title.scope = 'rowgroup';
    title.colSpan = 4;
    title.textContent = group.name;
    const heading = rows.insertRow();
    heading.className = 'metric-group';
    heading.append(title);
    for (const metric of group.metrics) addArchivedMetric(rows, metric);
  }
  const note = document.createElement('p');
  note.className = 'field-hint';
  note.textContent = report.note;
  original.section.append(note);
  target.append(suite.section, original.section);
}

function createCard(container: HTMLElement, template: HTMLTemplateElement, report: Report) {
  const fragment = template.content.cloneNode(true) as DocumentFragment;
  const section = fragment.querySelector<HTMLElement>('.evaluation-card')!;
  section.id = 'evaluation-' + report.id;
  function part<T extends HTMLElement = HTMLElement>(name: string): T {
    const found = section.querySelector<T>('[data-part="' + name + '"]');
    if (!found) throw new Error('Missing evaluation control: ' + name);
    return found;
  }

  const heading = part('name');
  heading.id = section.id + '-title';
  heading.textContent = report.name;
  section.setAttribute('aria-labelledby', heading.id);
  const datasetLabel = part('dataset');
  datasetLabel.id = section.id + '-dataset';
  const chooseFile = part<HTMLButtonElement>('choose-file');
  chooseFile.setAttribute('aria-describedby', datasetLabel.id);
  const progress = part<HTMLProgressElement>('progress');
  progress.setAttribute('aria-label', report.name + '评测进度');
  part('metrics').setAttribute('aria-label', report.name + '最近一次评测指标');
  appendArchives(part('archives'), report);
  container.append(fragment);

  return {
    kind: report.id, chooseFile, datasetLabel, progress,
    form: part<HTMLFormElement>('form'),
    file: part<HTMLInputElement>('file'),
    start: part<HTMLButtonElement>('start'),
    establishBaseline: part<HTMLButtonElement>('establish-baseline'),
    availability: part('availability'),
    error: part('error'),
    message: part('operation-message'),
    status: part('status'),
    baseline: part('baseline'),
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
    candidateHeading: part('candidate-heading'),
    baselineHeading: part('baseline-heading'),
    metricRows: part<HTMLTableSectionElement>('metric-rows'),
    resultNotes: part<HTMLUListElement>('result-notes'),
    caseResults: part('case-results'),
    caseCandidateHeading: part('case-candidate-heading'),
    caseBaselineHeading: part('case-baseline-heading'),
    caseRows: part<HTMLTableSectionElement>('case-rows'),
    historyMessage: part('history-message'),
    historyError: part('history-error'),
    historyList: part<HTMLUListElement>('history-list'),
    historyDetail: part('history-detail'),
    historyTitle: part('history-title'),
    historyReturn: part<HTMLButtonElement>('history-return'),
    historyCandidateHeading: part('history-candidate-heading'),
    historyBaselineHeading: part('history-baseline-heading'),
    historyMetrics: part<HTMLTableSectionElement>('history-metrics'),
    historyNotes: part<HTMLUListElement>('history-notes'),
    historyCasesPanel: part('history-cases-panel'),
    historyCaseCandidateHeading: part('history-case-candidate-heading'),
    historyCaseBaselineHeading: part('history-case-baseline-heading'),
    historyCases: part<HTMLTableSectionElement>('history-cases'),
    historyRequest: null as AbortController | null,
    snapshot: null as EvaluationSnapshot | null,
    dataset: null as SavedEvaluationDataset | null,
    fixedBaseline: null as EvaluationBaselineState | null,
    datasetSave: null as PendingDatasetSave | null,
    reading: false,
    receiptChecked: false,
    checkingOperation: null as { evaluationId: string; status: EvaluationStatus } | null,
    reviewRequest: null as AbortController | null,
    review: null as EvaluationReview | null,
    renderedResult: null as string | null,
  };
}

type Card = ReturnType<typeof createCard>;

function isActive(snapshot: EvaluationSnapshot | null): boolean {
  return snapshot?.status === 'RUNNING' || snapshot?.status === 'CANCELLING';
}

function outcomeValues(snapshot: EvaluationSnapshot, item: { source: string; output: string }): [string, string] {
  return snapshot.establishBaseline ? [item.output, '—'] : [item.source, item.output];
}

function metricRows(table: HTMLTableSectionElement, snapshot: EvaluationSnapshot, result: Result): void {
  table.replaceChildren();
  for (const metric of result.rows) {
    const change = snapshot.establishBaseline ? '—' : metric.change;
    const row = addRow(table, metric.label, [...outcomeValues(snapshot, metric), change]);
    const direction = snapshot.modelPath ? metric.direction ?? null : savedMetricDirection(change);
    addDifference(row.cells[3], change, snapshot.establishBaseline ? null : direction);
  }
}

function caseRows(table: HTMLTableSectionElement, snapshot: EvaluationSnapshot, result: Result): void {
  table.replaceChildren();
  for (const row of result.cases) addRow(table, row.id, outcomeValues(snapshot, row));
}

function resultHeadings(snapshot: EvaluationSnapshot, baselineCells: HTMLElement[], candidateCells: HTMLElement[]): void {
  function write(cells: HTMLElement[], role: string, path: string | null | undefined): void {
    for (const cell of cells) {
      cell.textContent = role;
      cell.title = path ?? '';
      if (path) {
        const name = document.createElement('span');
        name.textContent = filename(path);
        cell.append(name);
      }
    }
  }
  const solo = Boolean(snapshot.modelPath);
  const left = snapshot.establishBaseline ? snapshot.modelPath : solo ? snapshot.baselineModelPath : snapshot.sourcePath;
  const right = snapshot.establishBaseline ? null : solo ? snapshot.modelPath : snapshot.outputPath;
  write(baselineCells, solo ? '基线模型' : '模型 A', left);
  write(candidateCells, solo ? '待测模型' : '模型 B', right);
}

function renderResult(card: Card, snapshot: EvaluationSnapshot): void {
  const result = snapshot.result;
  card.result.hidden = !result;
  if (!result) {
    card.renderedResult = null;
    return;
  }
  if (card.renderedResult === snapshot.id) return;
  card.renderedResult = snapshot.id;
  resultHeadings(snapshot, [card.baselineHeading, card.caseBaselineHeading], [card.candidateHeading, card.caseCandidateHeading]);
  metricRows(card.metricRows, snapshot, result);
  addNotes(card.resultNotes, result.notes);
  caseRows(card.caseRows, snapshot, result);
  card.caseResults.hidden = result.cases.length === 0;
}

function resetReview(card: Card): void {
  card.reviewRequest?.abort();
  card.reviewRequest = null;
  card.review = null;
  card.reviewed.checked = false;
  card.patches.replaceChildren();
  addNotes(card.reviewNotes, []);
}

function resetHistoryDetail(card: Card): void {
  card.historyRequest?.abort();
  card.historyRequest = null;
  card.historyDetail.hidden = true;
  showMessage(card.historyError);
}

function renderHistory(card: Card, items: EvaluationHistoryItem[], status: string): void {
  const rows = items.filter(item => item.kind === card.kind);
  card.historyList.hidden = rows.length === 0;
  showMessage(card.historyMessage, status || (rows.length ? '' : '暂无本地运行记录。'));
  card.historyList.replaceChildren(...rows.map(record => {
    const item = document.createElement('li');
    const content = document.createElement('div');
    const title = document.createElement('p');
    title.className = 'evaluation-history-model';
    const baseline = record.baselineModelPath ? ' · 基线 ' + filename(record.baselineModelPath) : '';
    const kind = record.establishBaseline ? ' · 基线测评' : record.datasetId ? '' : ' · 历史双模型';
    title.textContent = filename(record.modelPath) + baseline + kind;
    title.title = [record.modelPath, record.baselineModelPath].filter(Boolean).join('\n');
    const info = document.createElement('p');
    info.className = 'field-hint';
    const date = record.createdAt ? dateFormat.format(record.createdAt * 1000) : '';
    info.textContent = [record.sampleName, record.score, statusLabels[record.status], date].filter(Boolean).join(' · ');
    content.append(title, info);
    item.append(content);
    if (record.status === 'SUCCEEDED') {
      const button = document.createElement('button');
      button.className = 'button';
      button.type = 'button';
      button.textContent = '查看结果';
      button.addEventListener('click', () => { void loadHistoryDetail(card, record.id); });
      item.append(button);
    }
    return item;
  }));
}

async function loadHistoryDetail(card: Card, id: string): Promise<void> {
  resetHistoryDetail(card);
  const controller = new AbortController();
  card.historyRequest = controller;
  try {
    const snapshot = await getEvaluation(id, controller.signal);
    if (controller.signal.aborted || !snapshot.result) return;
    card.historyTitle.textContent = [snapshot.sampleName, filename(snapshot.modelPath || snapshot.outputPath),
      snapshot.establishBaseline ? '基线测评' : ''].filter(Boolean).join(' · ');
    resultHeadings(snapshot, [card.historyBaselineHeading, card.historyCaseBaselineHeading],
      [card.historyCandidateHeading, card.historyCaseCandidateHeading]);
    metricRows(card.historyMetrics, snapshot, snapshot.result);
    addNotes(card.historyNotes, snapshot.result.notes);
    caseRows(card.historyCases, snapshot, snapshot.result);
    card.historyCasesPanel.hidden = snapshot.result.cases.length === 0;
    card.historyDetail.hidden = false;
    card.historyDetail.scrollIntoView({ block: 'nearest' });
    card.historyReturn.focus({ preventScroll: true });
  } catch (error) {
    if (!controller.signal.aborted) showMessage(card.historyError, taskRequestError(error, '无法读取历史结果。'));
  } finally {
    if (card.historyRequest === controller) card.historyRequest = null;
  }
}

export function bindEvaluationTasks(onChanged: () => void, options: EvaluationOptions) {
  const container = element('evaluation-tasks');
  const template = element<HTMLTemplateElement>('evaluation-task-template');
  const cards = evaluationReports.map(report => createCard(container, template, report));
  const datasetSaves = loadDatasetSaves();
  for (const card of cards) card.datasetSave = datasetSaves[card.kind] ?? null;
  const pending = loadPending();
  let request: AbortController | null = null;
  let libraryRequest: AbortController | null = null;
  let libraryDirty = true;
  let libraryRead = false;
  let libraryError = '';
  let baselineSettings = '';
  let workspaceCheck: 'needed' | 'running' | null = null;
  let workspaceError = '';
  let operation: { card: Card; action: Operation } | null = null;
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
      // The in-memory key still protects retries within this page.
    }
  }

  function rememberDatasetSave(card: Card, value: PendingDatasetSave | null): void {
    card.datasetSave = value;
    try {
      const intents = cards.flatMap(({ kind, datasetSave }) =>
        datasetSave ? [[kind, { id: datasetSave.id, name: datasetSave.name }]] : []);
      sessionStorage.setItem(datasetSaveKey, JSON.stringify(Object.fromEntries(intents)));
    } catch {
      // Keep the pending save, including its text, in the current page.
    }
  }

  function busy(): boolean {
    return operation !== null || cards.some(card => isActive(card.snapshot) || card.checkingOperation !== null ||
      (pending[card.kind] && !card.receiptChecked));
  }

  function setSnapshot(card: Card, snapshot: EvaluationSnapshot | null): void {
    if (card.snapshot?.id !== snapshot?.id || card.snapshot?.status !== snapshot?.status) {
      libraryDirty = true;
      if (card.review || card.reviewRequest) resetReview(card);
    }
    card.snapshot = snapshot;
  }

  function render(): void {
    const modelPath = options.getModelPath();
    const workspace = options.getWorkspace();
    const judgePath = workspace?.evaluationJudgePath ?? null;
    const baselinePath = workspace?.evaluationBaselinePath ?? null;
    const settings = workspace ? JSON.stringify([baselinePath, judgePath, workspace.engine.directory]) : '';
    if (settings !== baselineSettings) {
      baselineSettings = settings;
      for (const card of cards) card.fixedBaseline = null;
      refreshSavedSelection();
    }
    const sessionBusy = busy();
    for (const card of cards) {
      const snapshot = card.snapshot;
      const solo = Boolean(snapshot?.modelPath);
      const establishing = Boolean(snapshot?.establishBaseline);
      const phases = establishing ? baselinePhases : solo ? soloPhases : legacyPhases;
      const running = isActive(snapshot);
      const awaitingReview = snapshot?.status === 'REVIEW_REQUIRED';
      const submitting = operation?.card === card;
      const needsJudge = Boolean(card.dataset?.openCount);
      const judgeMissing = needsJudge && !judgePath;
      const judgeDuplicate = Boolean(needsJudge && judgePath && modelPath &&
        comparablePath(modelPath) === comparablePath(judgePath));
      const unresolved = pending[card.kind] && !card.receiptChecked;
      const status = snapshot?.status;
      const shownModel = establishing ? baselinePath ?? '' : modelPath;
      const anotherSelection = Boolean(snapshot?.modelPath &&
        (comparablePath(snapshot.modelPath) !== comparablePath(shownModel) || snapshot.datasetId !== card.dataset?.id));
      const fixedBaseline = card.fixedBaseline?.datasetId === card.dataset?.id ? card.fixedBaseline : null;
      const baselineMissing = Boolean(baselinePath && fixedBaseline?.state === 'missing');
      const disabled = !workspace || workspaceCheck !== null || !available || !loaded || sessionBusy || card.reading || awaitingReview ||
        card.datasetSave !== null || !card.dataset;
      const resultLabel = status === 'SUCCEEDED' && establishing ? '基线测评完成' : status ? statusLabels[status] : '待评测';

      showMessage(card.status, status === 'RUNNING' && snapshot?.phase ? phases[snapshot.phase]
        : (!anotherSelection || running || awaitingReview) ? resultLabel : '待评测');
      card.status.dataset.status = !anotherSelection || running || awaitingReview ? status ?? 'IDLE' : 'IDLE';
      card.chooseFile.disabled = card.reading || sessionBusy || awaitingReview || (!libraryRead && !card.datasetSave);
      card.chooseFile.textContent = card.reading ? '正在保存…'
        : card.datasetSave ? (card.datasetSave.text === undefined ? '重选原文件重试' : '重试保存原评测集')
          : '选择并保存评测集';
      card.start.textContent = submitting && operation?.action === 'start' ? '正在启动…' : '开始评测';
      card.start.disabled = disabled || !modelPath || judgeMissing || judgeDuplicate ||
        Boolean(baselinePath && fixedBaseline?.state !== 'ready');
      card.establishBaseline.hidden = !baselineMissing;
      card.establishBaseline.disabled = disabled || !baselineMissing;
      card.establishBaseline.textContent = submitting && operation?.action === 'establish' ? '正在启动…' : '建立基线';
      showMessage(card.datasetLabel, card.datasetSave ? card.datasetSave.name + ' · 保存待确认' : card.dataset
        ? card.dataset.name + ' · ' + card.dataset.caseCount + ' 题 · 已保存'
        : libraryError || (libraryRead ? '尚未保存评测集' : '正在读取评测集…'));

      let availability = '';
      if (!loaded) availability = connectionError;
      else if (unresolved) availability = '正在确认上一次启动请求。';
      else if (card.checkingOperation) availability = '正在确认上一次操作。';
      else if (!available) availability = reason;
      else if (!running && !awaitingReview && sessionBusy) availability = '当前评测结束后可开始此任务。';
      else if (judgeMissing) availability = '此评测集含开放题，请在「工作区设置」选择裁判模型。';
      else if (judgeDuplicate) availability = '开放题裁判模型需要与待测模型不同。';
      else if (card.dataset && !modelPath && (!baselinePath || fixedBaseline?.state === 'ready')) availability = '请先选择待测模型。';
      showMessage(card.availability, availability);

      let baseline = '历史最佳基线将在评测开始时确定。';
      if (!workspace || workspaceCheck) {
        baseline = workspaceError || '正在读取工作区设置。';
      } else if (baselinePath) {
        const readiness = fixedBaseline?.state === 'ready' ? '已建立'
          : fixedBaseline?.state === 'missing' ? '待建立基线'
          : fixedBaseline?.state === 'unavailable' ? fixedBaseline.reason || '基线暂不可用'
          : card.dataset ? libraryError || '正在核对成绩' : '请选择评测集';
        baseline = ['固定基线', filename(baselinePath), readiness].join(' · ');
      } else if (solo && snapshot?.baselineModelPath) {
        baseline = (anotherSelection && !running && !awaitingReview ? '上次对比基线' : '本次对比基线')
          + ' · ' + filename(snapshot.baselineModelPath);
      } else if (solo && !establishing && !anotherSelection) {
        baseline = '本次缺少同题集、同规则下的历史最佳成绩。';
      }
      showMessage(card.baseline, baseline);
      card.baseline.title = workspaceCheck ? '' : baselinePath ?? snapshot?.baselineModelPath ?? '';

      card.current.hidden = !snapshot;
      if (!snapshot) continue;
      const phase = snapshot.phase ? phases[snapshot.phase] : '';
      showMessage(card.metadata, [snapshot.sampleName, snapshot.caseCount + ' 题', snapshot.engineVersion].filter(Boolean).join(' · '));
      const modelLabels = snapshot.modelPath
        ? [(establishing ? '基线模型 ' : '待测模型 ') + filename(snapshot.modelPath)]
        : ['历史双模型：' + filename(snapshot.sourcePath) + ' → ' + filename(snapshot.outputPath)];
      if (snapshot.baselineModelPath) modelLabels.push('对比基线 ' + filename(snapshot.baselineModelPath));
      if (snapshot.judgePath) modelLabels.push('裁判：' + filename(snapshot.judgePath));
      showMessage(card.modelPaths, modelLabels.join(' · '));
      card.modelPaths.title = [snapshot.modelPath ?? snapshot.sourcePath, solo ? snapshot.baselineModelPath : snapshot.outputPath, snapshot.judgePath]
        .filter(Boolean).join('\n');
      showMessage(card.modelNote, anotherSelection ? '上次记录使用上面标注的模型和评测集。' : '');
      showMessage(card.progressNote, running || awaitingReview
        ? [phase, snapshot.completed + ' / ' + snapshot.total, '耗时 ' + formatElapsed(snapshot.elapsedSeconds)].filter(Boolean).join(' · ') : '');
      card.progress.hidden = !running;
      card.progress.max = Math.max(1, snapshot.total);
      card.progress.value = snapshot.completed;
      showMessage(card.error, snapshot.error ? snapshot.error.message + '（' + snapshot.error.code + '）' : '');
      card.cancel.hidden = status !== 'RUNNING' && !awaitingReview;
      card.cancel.disabled = !loaded || operation !== null || card.checkingOperation !== null;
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

  async function refreshLibrary(): Promise<void> {
    if (!libraryDirty || libraryRequest || workspaceCheck) return;
    const controller = new AbortController();
    libraryRequest = controller;
    libraryDirty = false;
    try {
      const first = await getEvaluationLibrary(1, controller.signal);
      const history = new Map(first.history.map(record => [record.id, record]));
      for (let page = 2; page <= first.pagination.totalPages; page += 1) {
        const next = await getEvaluationLibrary(page, controller.signal);
        for (const record of next.history) history.set(record.id, record);
      }
      if (controller.signal.aborted) return;
      for (const card of cards) {
        if (!card.reading) {
          card.dataset = first.datasets.find(dataset => dataset.kind === card.kind) ?? null;
          card.fixedBaseline = first.baselines?.find(state => state.kind === card.kind && state.datasetId === card.dataset?.id) ?? null;
          if (card.datasetSave && card.dataset?.id === card.datasetSave.id) {
            rememberDatasetSave(card, null);
            showMessage(card.message);
          }
        }
        renderHistory(card, Array.from(history.values()), '');
      }
      libraryDirty ||= cards.some(card => card.datasetSave !== null);
      libraryRead = true;
      libraryError = '';
      render();
    } catch (error) {
      if (!controller.signal.aborted) {
        libraryError = taskRequestError(error, '无法读取已保存的评测数据。');
        for (const card of cards) showMessage(card.historyMessage, libraryError);
        libraryDirty = true;
        render();
      }
    } finally {
      if (libraryRequest === controller) libraryRequest = null;
    }
  }

  function refreshSavedSelection(): void {
    libraryDirty = true;
    libraryRequest?.abort();
    libraryRequest = null;
    void refreshLibrary();
  }

  async function checkWorkspace(): Promise<void> {
    if (workspaceCheck === 'running') return;
    workspaceCheck = 'running';
    for (const card of cards) card.fixedBaseline = null;
    refreshSavedSelection();
    render();
    try {
      await options.refreshWorkspace();
      workspaceCheck = null;
      workspaceError = '';
    } catch (error) {
      workspaceCheck = 'needed';
      workspaceError = taskRequestError(error, '无法刷新工作区设置，正在重试。');
    } finally {
      render();
      void refreshLibrary();
    }
  }

  async function refresh(): Promise<void> {
    if (workspaceCheck === 'needed') void checkWorkspace();
    void refreshLibrary();
    if (request || operation) return;
    const controller = new AbortController();
    request = controller;
    try {
      const { tasks } = await getCurrentEvaluations(controller.signal);
      if (controller.signal.aborted) return;
      const active = tasks.find(isActive) ?? tasks.find(snapshot => snapshot.status === 'REVIEW_REQUIRED');
      const restored = (!active?.establishBaseline && active?.modelPath) ||
        tasks.find(snapshot => snapshot.modelPath && !snapshot.establishBaseline)?.modelPath;
      if (restored) options.restoreModelPath(restored);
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
        if (card.checkingOperation) {
          const { evaluationId, status } = card.checkingOperation;
          if (newest?.id !== evaluationId || newest.status !== status) showMessage(card.message);
          card.checkingOperation = null;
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

  async function saveDataset(card: Card, file?: File): Promise<void> {
    if (card.reading || card.chooseFile.disabled) return;
    showMessage(card.message);
    if (file && file.size > datasetLimit) {
      showMessage(card.message, '评测集不能超过 1 MiB。');
      return;
    }
    card.reading = true;
    render();
    let submitted = false;
    let rejected = false;
    try {
      let intent = card.datasetSave;
      if (file) {
        const text = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer());
        if (!text.trim()) {
          showMessage(card.message, '评测集为空，请选择包含题目的 JSONL 文件。');
          return;
        }
        // Match the server's BOM and CRLF normalization when confirming the intended dataset.
        const id = await hashText(text.replace(/^\uFEFF/, '').replaceAll('\r\n', '\n'));
        if (intent && intent.id !== id) {
          showMessage(card.message, '请选择上次保存的原评测集文件，确认后可更换评测集。');
          return;
        }
        const name = intent?.name ?? Array.from(file.name).slice(0, 255).join('');
        intent = { id, name, text };
      }
      if (intent?.text === undefined) return;
      rememberDatasetSave(card, intent);
      submitted = true;
      card.dataset = await saveEvaluationDataset({ kind: card.kind, name: intent.name, text: intent.text });
      rememberDatasetSave(card, null);
    } catch (error) {
      rejected = submitted && isRejected(error);
      if (rejected) rememberDatasetSave(card, null);
      const message = !submitted ? '读取失败，请选择 UTF-8 编码的 JSONL 文件。'
        : rejected ? taskRequestError(error, '无法保存评测集。') : '保存结果待确认，正在读取已保存的评测集。';
      showMessage(card.message, message);
    } finally {
      card.reading = false;
      if (submitted && !rejected) refreshSavedSelection();
      render();
    }
  }

  async function runOperation(
    card: Card, action: Operation, call: () => Promise<EvaluationSnapshot>, rejected: (error: unknown) => void | Promise<void>,
  ): Promise<void> {
    if (operation) return;
    request?.abort();
    request = null;
    card.checkingOperation = null;
    operation = { card, action };
    showMessage(card.message);
    update();
    try {
      setSnapshot(card, await call());
    } catch (error) {
      await rejected(error);
    } finally {
      operation = null;
      update();
      void refresh();
    }
  }

  async function submit(card: Card, establish = false): Promise<void> {
    const button = establish ? card.establishBaseline : card.start;
    const workspace = options.getWorkspace();
    if (button.disabled || !card.dataset || !workspace) return;
    const baselinePath = workspace.evaluationBaselinePath ?? null;
    const modelPath = establish ? baselinePath : options.getModelPath();
    if (!modelPath) return;
    const selection = { kind: card.kind, datasetId: card.dataset.id, modelPath };
    const payload: StartPayload = {
      ...selection,
      expectedBaselinePath: baselinePath,
      ...(establish ? { establishBaseline: true } : {}),
    };
    let submitted = false;
    await runOperation(card, establish ? 'establish' : 'start', async () => {
      const hash = await hashText(JSON.stringify(payload));
      const saved = pending[card.kind];
      let requestId = saved?.fingerprint === hash ? saved.requestId : null;
      if (!requestId && saved && !establish && !baselinePath && saved.fingerprint === await hashText(JSON.stringify(selection))) {
        requestId = saved.requestId;
      }
      requestId ??= crypto.randomUUID();
      rememberPending(card.kind, { requestId, fingerprint: hash });
      card.receiptChecked = false;
      submitted = true;
      const snapshot = await startSoloEvaluation({ ...payload, requestId });
      rememberPending(card.kind, null);
      card.receiptChecked = true;
      return snapshot;
    }, async error => {
      if (submitted && !isRejected(error)) {
        showMessage(card.message, '尚未确认启动结果。正在检查任务记录，使用相同设置重试会沿用本次请求。');
        return;
      }
      if (submitted) rememberPending(card.kind, null);
      showMessage(card.message, taskRequestError(error, establish ? '无法建立基线。' : '无法启动评测。'));
      if (error instanceof ApiError && error.code === 'WORKSPACE_CHANGED') {
        await checkWorkspace();
      } else if (error instanceof ApiError &&
        (error.code === 'EVALUATION_BASELINE_REQUIRED' || error.code === 'EVALUATION_BASELINE_ALREADY_READY')) {
        card.fixedBaseline = null;
        refreshSavedSelection();
      }
    });
  }

  async function loadReview(card: Card): Promise<void> {
    const snapshot = card.snapshot;
    if (!snapshot || snapshot.status !== 'REVIEW_REQUIRED' || card.loadReview.disabled) return;
    resetReview(card);
    showMessage(card.message);
    const controller = new AbortController();
    card.reviewRequest = controller;
    render();
    try {
      const review = await getEvaluationReview(snapshot.id, controller.signal);
      if (controller.signal.aborted || card.snapshot?.id !== snapshot.id) return;
      addNotes(card.reviewNotes, review.notes);
      card.patches.replaceChildren(...review.patches.map(patch => {
        const section = document.createElement('section');
        section.className = 'evaluation-patch';
        const title = document.createElement('h5');
        const model = snapshot.establishBaseline ? '基线模型' : snapshot.modelPath ? '待测模型' : patch.arm === 'source' ? '模型 A' : '模型 B';
        title.textContent = model + ' · ' + patch.caseId;
        const diff = document.createElement('pre');
        diff.tabIndex = 0;
        diff.textContent = patch.diff;
        section.append(title, diff);
        return section;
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
      if (file) void saveDataset(card, file);
    });
    card.chooseFile.addEventListener('click', () => {
      if (card.datasetSave?.text !== undefined) void saveDataset(card);
      else card.file.click();
    });
    card.form.addEventListener('submit', event => {
      event.preventDefault();
      void submit(card);
    });
    card.establishBaseline.addEventListener('click', () => { void submit(card, true); });
    card.cancel.addEventListener('click', () => {
      const snapshot = card.snapshot;
      if (!snapshot || card.cancel.disabled) return;
      void runOperation(card, 'cancel', () => cancelEvaluation(snapshot.id), error => {
        if (isRejected(error)) showMessage(card.message, taskRequestError(error, '无法取消评测。'));
        else {
          card.checkingOperation = { evaluationId: snapshot.id, status: snapshot.status };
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
          card.checkingOperation = { evaluationId: snapshot.id, status: snapshot.status };
          showMessage(card.message, '尚未确认验收启动结果。正在读取评测状态。');
        }
      });
    });
    card.historyReturn.addEventListener('click', () => resetHistoryDetail(card));
  }
  window.addEventListener('focus', () => { void checkWorkspace(); });
  render();

  return { busy, refresh, setAvailable };
}
