import {
  cancelComparison, getComparison, isRejected, startComparison, taskRequestError,
  type Comparison, type ComparisonStatus, type StartComparisonRequest, type Task,
} from './api';
import { element, showMessage } from './dom';
import { formatSize } from './format';

const comparisonLabels: Record<ComparisonStatus, string> = {
  RUNNING: '评测中', CANCELLING: '取消中', SUCCEEDED: '评测完成',
  FAILED: '评测失败', CANCELLED: '已取消', INTERRUPTED: '已中断',
};
const phaseLabels = { SOURCE: '正在评测量化前模型', OUTPUT: '正在评测量化后模型' };
const maxTextLength = 262144;
const pendingKey = 'llamaquant.pending-comparison';
const pplNumber = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 6 });
const pplDifference = new Intl.NumberFormat('zh-CN', { signDisplay: 'exceptZero', maximumFractionDigits: 6 });
const percent = new Intl.NumberFormat('zh-CN', {
  style: 'percent', signDisplay: 'exceptZero', maximumFractionDigits: 4,
});

interface PendingComparison {
  taskId: string;
  requestId: string;
  fingerprint: string;
}

function loadPending(): PendingComparison | null {
  try {
    const saved = JSON.parse(sessionStorage.getItem(pendingKey) ?? 'null') as Partial<PendingComparison> | null;
    if (saved && typeof saved.taskId === 'string' && typeof saved.requestId === 'string' &&
        typeof saved.fingerprint === 'string') return saved as PendingComparison;
  } catch {
    // Retry information is optional when storage is unavailable.
  }
  return null;
}

async function fingerprint(sample: Omit<StartComparisonRequest, 'requestId'>): Promise<string> {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(JSON.stringify(sample)));
  return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('');
}

export function bindComparisonPanel(onChanged: () => void) {
  const panel = element<HTMLDetailsElement>('comparison-panel');

  function part<T extends HTMLElement = HTMLElement>(name: string): T {
    const found = panel.querySelector<T>(`[data-part="${name}"]`);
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
  const reportDetails = part<HTMLDetailsElement>('report-details');
  const sampleFingerprint = part('sample-fingerprint');
  const runError = part('run-error');
  const operationMessage = part('operation-message');
  const connectionMessage = part('connection-message');
  const availabilityMessage = part('availability-message');
  const form = part<HTMLFormElement>('form');
  const textInput = part<HTMLTextAreaElement>('text');
  const fileInput = part<HTMLInputElement>('file');
  const fileName = part('file-name');
  const chooseFile = part<HTMLButtonElement>('choose-file');
  const startButton = part<HTMLButtonElement>('start');
  const cancelButton = part<HTMLButtonElement>('cancel');
  const hint = part('sample-hint');

  hint.id = `${panel.id}-sample-hint`;
  textInput.id = `${panel.id}-text`;
  part<HTMLLabelElement>('text-label').htmlFor = textInput.id;
  textInput.setAttribute('aria-describedby', hint.id);
  results.setAttribute('aria-labelledby', 'ppl-title');

  let task: Task | null = null;
  let available = false;
  let availabilityReason = '';
  let loaded = false;
  let current: Comparison | null = null;
  let request: AbortController | null = null;
  let revision = 0;
  let operation: 'start' | 'cancel' | null = null;
  let pending = loadPending();
  let unconfirmedStart = false;
  let unconfirmedCancel = false;
  let sampleName: string | undefined;
  let readingFile = false;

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

  function render(): void {
    if (!task) return;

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
    evaluatedModels.hidden = false;
    evaluatedSource.textContent = current?.sourcePath || task.modelName;
    evaluatedOutput.textContent = current?.outputPath || task.outputPath;
    showMessage(sourceNote, metrics && !current?.sourceVerified ? '历史任务缺少源文件记录，本次以当前源文件为基线。' : '');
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

    cancelButton.hidden = current?.status !== 'RUNNING';
    cancelButton.disabled = !available || !loaded || operation !== null || unconfirmedCancel;
    cancelButton.textContent = operation === 'cancel' ? '正在取消…' : '取消评测';
    textInput.disabled = busy() || readingFile;
    chooseFile.disabled = textInput.disabled;
    startButton.disabled = !loaded || !available || busy() || readingFile || !textInput.value.trim();
    startButton.textContent = operation === 'start' ? '正在启动…' : '开始评测';
    showMessage(fileName, sampleName);
  }

  function update(): void {
    render();
    onChanged();
  }

  function setTask(next: Task | null): void {
    if (task?.id === next?.id) return;
    task = next;
    revision += 1;
    request?.abort();
    request = null;
    operation = null;
    readingFile = false;
    loaded = false;
    current = null;
    unconfirmedStart = Boolean(next && pending?.taskId === next.id);
    unconfirmedCancel = false;
    textInput.value = '';
    fileInput.value = '';
    sampleName = undefined;
    reportDetails.open = false;
    showMessage(operationMessage);
    showMessage(connectionMessage);
    panel.hidden = !next;
    const anchored = location.hash === `#${panel.id}`;
    panel.open = Boolean(next && anchored);
    render();
    if (next && anchored) {
      window.requestAnimationFrame(() => {
        if (task?.id === next.id && location.hash === '#comparison-panel') panel.scrollIntoView();
      });
    }
  }

  function setAvailable(next: boolean, reason = ''): void {
    if (available === next && availabilityReason === reason) return;
    available = next;
    availabilityReason = reason;
    render();
  }

  async function refresh(): Promise<void> {
    if (!task || request || operation) return;
    const target = task.id;
    const controller = new AbortController();
    request = controller;
    try {
      const snapshot = await getComparison(target, controller.signal);
      if (controller.signal.aborted) return;
      if (pending?.taskId === target && pending.requestId === snapshot?.id) {
        rememberPending(null);
        showMessage(operationMessage);
      }
      unconfirmedStart = false;
      if (unconfirmedCancel) {
        unconfirmedCancel = false;
        showMessage(operationMessage);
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
    if (!task || startButton.disabled) return;
    const target = task.id;
    const sample = { text: textInput.value, sampleName };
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
      const requestId = pending?.taskId === target && pending.fingerprint === digest ? pending.requestId : crypto.randomUUID();
      rememberPending({ taskId: target, requestId, fingerprint: digest });
      submitted = true;
      const snapshot = await startComparison(target, { ...sample, requestId });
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
    if (!task || !current || current.status !== 'RUNNING' || cancelButton.disabled) return;
    const target = task.id;
    const comparisonId = current.id;
    const attempt = ++revision;
    request?.abort();
    request = null;
    operation = 'cancel';
    showMessage(operationMessage);
    update();
    try {
      const snapshot = await cancelComparison(target, comparisonId);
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
  form.addEventListener('submit', event => {
    event.preventDefault();
    void submit();
  });
  cancelButton.addEventListener('click', () => { void cancel(); });

  return { setTask, setAvailable, refresh, busy };
}
