import {
  cancelStandaloneComparison, getStandaloneComparison, isRejected,
  startStandaloneComparison, taskRequestError, type Comparison, type ComparisonStatus,
  type StartStandaloneComparisonRequest,
} from './api';
import type { DirectoryPicker } from './directory-picker';
import { element, showMessage } from './dom';
import { formatSize } from './format';

const comparisonLabels: Record<ComparisonStatus, string> = {
  RUNNING: '评测中', CANCELLING: '取消中', SUCCEEDED: '评测完成',
  FAILED: '评测失败', CANCELLED: '已取消', INTERRUPTED: '已中断',
};
const phaseLabels = { SOURCE: '正在评测模型 A', OUTPUT: '正在评测模型 B' };
const maxTextLength = 262144;
const pendingKey = 'llamaquant.pending-standalone-comparison';
const modelsKey = 'llamaquant.evaluation-models';
const pplNumber = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 6 });
const pplDifference = new Intl.NumberFormat('zh-CN', { signDisplay: 'exceptZero', maximumFractionDigits: 6 });
const percent = new Intl.NumberFormat('zh-CN', {
  style: 'percent', signDisplay: 'exceptZero', maximumFractionDigits: 4,
});

interface PendingComparison {
  requestId: string;
  fingerprint: string;
}

export interface StandaloneOptions {
  browseFile: DirectoryPicker;
  getDirectories: () => { source: string | null; output: string | null };
}

function loadPending(): PendingComparison | null {
  try {
    const saved = JSON.parse(sessionStorage.getItem(pendingKey) ?? 'null') as Partial<PendingComparison> | null;
    if (saved && typeof saved.requestId === 'string' &&
        typeof saved.fingerprint === 'string') return saved as PendingComparison;
  } catch {
    // Retry information is optional when storage is unavailable.
  }
  return null;
}

async function fingerprint(sample: Omit<StartStandaloneComparisonRequest, 'requestId'>): Promise<string> {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(JSON.stringify(sample)));
  return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('');
}

export function bindComparisonPanel(onChanged: () => void, options: StandaloneOptions) {
  const panel = element('standalone-comparison-panel');
  const controls = element('standalone-ppl-task');

  function part<T extends HTMLElement = HTMLElement>(name: string, root = controls): T {
    const found = root.querySelector<T>(`[data-part="${name}"]`);
    if (!found) throw new Error(`Missing comparison control: ${name}`);
    return found;
  }

  part('content').append(element<HTMLTemplateElement>('comparison-content-template').content.cloneNode(true));
  const status = part('status');
  const metadata = part('meta');
  const evaluatedModels = part('evaluated-models');
  const evaluatedSource = part('evaluated-source');
  const evaluatedOutput = part('evaluated-output');
  const sourceNote = part('source-note');
  const results = part('results');
  const sourcePpl = part('source-ppl');
  const outputPpl = part('output-ppl');
  const pplChange = part('ppl-change');
  const sourceSize = part('source-size');
  const outputSize = part('output-size');
  const sizeChange = part('size-change');
  const sizeRow = part('size-row');
  const reportDetails = part('report-details');
  const sampleFingerprint = part('sample-fingerprint');
  const runError = part('run-error');
  const operationMessage = part('operation-message');
  const connectionMessage = part('connection-message');
  const availabilityMessage = part('availability-message');
  const form = part<HTMLFormElement>('form');
  const sourcePath = part<HTMLInputElement>('source-path');
  const outputPath = part<HTMLInputElement>('output-path');
  const browseSource = part<HTMLButtonElement>('browse-source');
  const browseOutput = part<HTMLButtonElement>('browse-output');
  const textInput = part<HTMLTextAreaElement>('text');
  const fileInput = part<HTMLInputElement>('file');
  const fileName = part('file-name');
  const chooseFile = part<HTMLButtonElement>('choose-file');
  const startButton = part<HTMLButtonElement>('start');
  const cancelButton = part<HTMLButtonElement>('cancel');

  const hint = part('sample-hint');
  const overview = {
    sourceSize: part('overview-source-size', panel),
    outputSize: part('overview-output-size', panel),
    sizeChange: part('overview-size-change', panel),
    note: part('overview-note', panel),
  };
  hint.id = `${panel.id}-sample-hint`;
  textInput.id = `${panel.id}-text`;
  part<HTMLLabelElement>('text-label').htmlFor = textInput.id;
  textInput.setAttribute('aria-describedby', hint.id);
  results.setAttribute('aria-labelledby', 'ppl-title');
  for (const [label, input] of [['source', sourcePath], ['output', outputPath]] as const) {
    input.id = `${panel.id}-${label}`;
    part<HTMLLabelElement>(`${label}-label`).htmlFor = input.id;
  }
  part('model-settings', panel).append(part('model-fields'));
  try {
    const stored = JSON.parse(sessionStorage.getItem(modelsKey) ?? 'null') as { sourcePath?: unknown; outputPath?: unknown } | null;
    if (typeof stored?.sourcePath === 'string' && typeof stored.outputPath === 'string') {
      sourcePath.value = stored.sourcePath;
      outputPath.value = stored.outputPath;
    }
  } catch {
    // The last PPL run can still supply a model pair when storage is unavailable.
  }

  let available = false;
  let availabilityReason = '';
  let modelsLocked = false;
  let modelsEdited = Boolean(sourcePath.value || outputPath.value);
  let loaded = false;
  let current: Comparison | null = null;
  let request: AbortController | null = null;
  let revision = 0;
  let operation: 'start' | 'cancel' | null = null;
  let pending = loadPending();
  let unconfirmedStart = Boolean(pending);
  let sampleName: string | undefined;
  let readingFile = false;
  let unconfirmedCancel = false;

  function rememberPending(next: PendingComparison | null): void {
    pending = next;
    try {
      if (next) sessionStorage.setItem(pendingKey, JSON.stringify(next));
      else sessionStorage.removeItem(pendingKey);
    } catch {
      // The in-memory identifier still makes retries safe within this page.
    }
  }

  function busy(): boolean {
    return operation !== null || unconfirmedStart || current?.status === 'RUNNING' || current?.status === 'CANCELLING';
  }

  function getModelPair(): { sourcePath: string; outputPath: string } {
    return { sourcePath: sourcePath.value.trim(), outputPath: outputPath.value.trim() };
  }

  function restoreModelPair(pair: { sourcePath: string; outputPath: string }): void {
    if (modelsEdited || sourcePath.value || outputPath.value) return;
    sourcePath.value = pair.sourcePath;
    outputPath.value = pair.outputPath;
  }

  function render(): void {
    const metrics = current?.metrics;
    const label = current?.status === 'RUNNING' && current.phase
      ? phaseLabels[current.phase] : current ? comparisonLabels[current.status] : '待评测';
    showMessage(status, label);
    status.dataset.status = current?.status ?? 'IDLE';
    showMessage(metadata, current ? [
      current.sampleName || '粘贴文本',
      `${current.contextSize} token / 片段`,
      metrics ? `已评测 ${metrics.chunks} 个片段` : `最多 ${current.maxChunks} 个片段`,
      current.engineVersion,
    ].filter(Boolean).join(' · ') : '');
    metadata.title = current?.textSha256 ? `文本 SHA-256 ${current.textSha256}` : '';
    evaluatedModels.hidden = !current?.sourcePath || !current?.outputPath;
    evaluatedSource.textContent = current?.sourcePath ?? '';
    evaluatedOutput.textContent = current?.outputPath ?? '';
    const sameModelPair = current?.sourcePath === sourcePath.value.trim() && current?.outputPath === outputPath.value.trim();
    showMessage(sourceNote, metrics && !sameModelPair ? '下方为上次模型组合的结果，当前模型组合待评测。' : '');
    showMessage(runError, current?.error ? `${current.error.message}（${current.error.code}）` : '');
    showMessage(availabilityMessage, availabilityReason);

    results.hidden = !metrics;
    reportDetails.hidden = !metrics;
    const digest = current?.textSha256;
    showMessage(sampleFingerprint, digest ? `文本 SHA-256 ${digest.slice(0, 8)}…` : '');
    sampleFingerprint.title = digest ?? '';
    if (metrics) {
      sourcePpl.textContent = pplNumber.format(metrics.sourcePpl);
      outputPpl.textContent = pplNumber.format(metrics.outputPpl);
      const change = percent.format(metrics.pplChangePercent / 100);
      pplChange.textContent = `${pplDifference.format(metrics.outputPpl - metrics.sourcePpl)} (${change})`;
      sourceSize.textContent = formatSize(metrics.sourceBytes);
      outputSize.textContent = formatSize(metrics.outputBytes);
      sizeChange.textContent = percent.format(metrics.outputBytes / metrics.sourceBytes - 1);
    }
    sizeRow.hidden = sameModelPair;
    const measured = metrics && sameModelPair;
    overview.sourceSize.textContent = measured ? sourceSize.textContent : '待测';
    overview.outputSize.textContent = measured ? outputSize.textContent : '待测';
    overview.sizeChange.textContent = measured ? sizeChange.textContent : '—';
    overview.note.textContent = measured ? 'GGUF 大小来自最近一次 PPL 评测记录。推理指标待接入。'
      : 'GGUF 大小随 PPL 评测记录显示。推理指标待接入。';

    cancelButton.hidden = current?.status !== 'RUNNING';
    cancelButton.disabled = !available || operation !== null;
    cancelButton.textContent = operation === 'cancel' ? '正在取消…' : '取消评测';
    const assessing = current?.status === 'RUNNING' || current?.status === 'CANCELLING';
    textInput.disabled = assessing || operation !== null || readingFile;
    chooseFile.disabled = textInput.disabled;
    sourcePath.disabled = outputPath.disabled = modelsLocked || assessing || operation !== null;
    browseSource.disabled = browseOutput.disabled = sourcePath.disabled;
    const missingModel = !sourcePath.value.trim() || !outputPath.value.trim();
    startButton.disabled = !loaded || !available || busy() || readingFile || !textInput.value.trim() || !!missingModel;
    startButton.textContent = operation === 'start' ? '正在启动…' : '开始评测';
    showMessage(fileName, sampleName);
  }

  function update(): void {
    render();
    onChanged();
  }

  function setAvailable(next: boolean, reason = '', lockModels = false): void {
    if (available === next && availabilityReason === reason && modelsLocked === lockModels) return;
    available = next;
    availabilityReason = reason;
    modelsLocked = lockModels;
    render();
  }

  async function refresh(): Promise<void> {
    if (request || operation) return;
    const controller = new AbortController();
    request = controller;
    try {
      const snapshot = await getStandaloneComparison(controller.signal);
      if (controller.signal.aborted) return;
      if (pending && pending.requestId === snapshot?.id) {
        rememberPending(null);
        showMessage(operationMessage);
      }
      unconfirmedStart = false;
      if (unconfirmedCancel) {
        unconfirmedCancel = false;
        showMessage(operationMessage);
      }
      if (snapshot?.sourcePath && snapshot.outputPath) {
        restoreModelPair({ sourcePath: snapshot.sourcePath, outputPath: snapshot.outputPath });
      }
      current = snapshot;
      loaded = true;
      showMessage(connectionMessage);
      update();
    } catch (error) {
      if (controller.signal.aborted) return;
      loaded = false;
      showMessage(connectionMessage, taskRequestError(error, '读取评测状态失败，正在重试。'));
      update();
    } finally {
      if (request === controller) request = null;
    }
  }

  async function submit(): Promise<void> {
    if (startButton.disabled) return;
    const sample = { text: textInput.value, sampleName, ...getModelPair() };
    if (sample.text.length > maxTextLength) {
      showMessage(operationMessage, '评测文本最多可输入 262,144 个字符。');
      return;
    }
    const attempt = ++revision;
    request?.abort();
    request = null;
    operation = 'start';
    showMessage(operationMessage);
    update();
    let submitted = false;
    try {
      const digest = await fingerprint(sample);
      if (attempt !== revision) return;
      const requestId = pending?.fingerprint === digest ? pending.requestId : crypto.randomUUID();
      rememberPending({ requestId, fingerprint: digest });
      submitted = true;
      const snapshot = await startStandaloneComparison({ ...sample, requestId });
      if (attempt !== revision) return;
      current = snapshot;
      rememberPending(null);
    } catch (error) {
      if (attempt !== revision) return;
      if (submitted && !isRejected(error)) {
        unconfirmedStart = true;
        loaded = false;
        showMessage(operationMessage, '尚未确认启动结果。正在读取评测状态，使用相同设置重试会沿用本次请求。');
      } else {
        if (submitted) rememberPending(null);
        showMessage(operationMessage, taskRequestError(error, '无法启动评测。'));
      }
    } finally {
      if (attempt === revision) {
        operation = null;
        update();
        void refresh();
      }
    }
  }

  async function cancel(): Promise<void> {
    if (!current || current.status !== 'RUNNING' || cancelButton.disabled) return;
    const comparisonId = current.id;
    const attempt = ++revision;
    request?.abort();
    request = null;
    operation = 'cancel';
    unconfirmedCancel = false;
    showMessage(operationMessage);
    update();
    try {
      const snapshot = await cancelStandaloneComparison(comparisonId);
      if (attempt === revision) current = snapshot;
    } catch (error) {
      if (attempt !== revision) return;
      unconfirmedCancel = !isRejected(error);
      showMessage(operationMessage, unconfirmedCancel ? '尚未确认取消结果。正在读取评测状态。'
        : taskRequestError(error, '无法取消评测。'));
    } finally {
      if (attempt === revision) {
        operation = null;
        update();
        void refresh();
      }
    }
  }

  async function readFile(file: File): Promise<void> {
    if (file.size > maxTextLength * 4) {
      showMessage(operationMessage, '评测文本最多可输入 262,144 个字符。');
      return;
    }
    const attempt = revision;
    readingFile = true;
    showMessage(operationMessage);
    render();
    try {
      const text = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer());
      if (attempt !== revision) return;
      if (text.length > maxTextLength || !text.trim()) {
        showMessage(operationMessage, '请选择非空且不超过 262,144 个字符的文本文件。');
        return;
      }
      textInput.value = text;
      sampleName = Array.from(file.name).slice(0, 255).join('');
    } catch {
      if (attempt === revision) showMessage(operationMessage, '读取文件失败，请选择 UTF-8 文本文件。');
    } finally {
      if (attempt === revision) {
        readingFile = false;
        render();
      }
    }
  }

  chooseFile.addEventListener('click', () => fileInput.click());
  fileInput.addEventListener('change', () => {
    const file = fileInput.files?.[0];
    fileInput.value = '';
    if (file) void readFile(file);
  });
  textInput.addEventListener('input', () => {
    sampleName = undefined;
    render();
  });
  function modelInputChanged(): void {
    modelsEdited = true;
    try {
      sessionStorage.setItem(modelsKey, JSON.stringify(getModelPair()));
    } catch {
      // Keep using the current selection in this page.
    }
    update();
  }
  sourcePath.addEventListener('input', modelInputChanged);
  outputPath.addEventListener('input', modelInputChanged);
  browseSource.addEventListener('click', () => {
    options.browseFile(sourcePath, { initialDirectory: options.getDirectories().source });
  });
  browseOutput.addEventListener('click', () => {
    options.browseFile(outputPath, { initialDirectory: options.getDirectories().output });
  });
  form.addEventListener('submit', event => {
    event.preventDefault();
    void submit();
  });
  cancelButton.addEventListener('click', () => { void cancel(); });
  render();

  return { setAvailable, refresh, busy, getModelPair, restoreModelPair };
}
