import {
  ApiError, controlTask, getCurrentTask, getTask, getTaskLogs, isRejected, startTask, taskRequestError,
  type StartTaskRequest, type Task, type TaskAction, type TaskConfiguration, type TaskStatus,
} from './api';
import { bindComparisonPanel, type StandaloneOptions } from './comparison-panel';
import { element, showMessage } from './dom';
import { formatElapsed, formatSize } from './format';

const statusLabels: Record<TaskStatus, string> = {
  CHECKING: '预检中', RUNNING: '量化中', PAUSED: '已暂停', CANCELLING: '取消中',
  SUCCEEDED: '已完成', FAILED: '失败', CANCELLED: '已取消', INTERRUPTED: '已中断',
};
const activeStatuses = new Set<TaskStatus>(['CHECKING', 'RUNNING', 'PAUSED', 'CANCELLING']);
const actionStatuses: Record<TaskAction, ReadonlySet<TaskStatus>> = {
  pause: new Set(['RUNNING']), resume: new Set(['PAUSED']), cancel: new Set(['CHECKING', 'RUNNING', 'PAUSED']),
};
const pendingStartKey = 'llamaquant.pending-start';

interface PendingStart {
  requestId: string;
  request: StartTaskRequest | null;
}

function loadPendingStart(): PendingStart | null {
  try {
    const saved = sessionStorage.getItem(pendingStartKey);
    if (!saved) return null;
    const value = JSON.parse(saved) as Partial<StartTaskRequest> | null;
    if (!value || typeof value.requestId !== 'string' || !/^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/i.test(value.requestId)) return null;
    const fields = [value.modelId, value.modelDirectory, value.outputDirectory, value.enginePath, value.quantization];
    const replayable = fields.every(field => typeof field === 'string' && field.length > 0);
    return { requestId: value.requestId, request: replayable ? value as StartTaskRequest : null };
  } catch {
    return null;
  }
  return null;
}

function sameConfiguration(a: TaskConfiguration, b: TaskConfiguration): boolean {
  return a.modelId === b.modelId && a.modelDirectory === b.modelDirectory &&
    a.outputDirectory === b.outputDirectory && a.enginePath === b.enginePath && a.quantization === b.quantization;
}

export function bindTaskPanel(standaloneOptions: StandaloneOptions): (values: TaskConfiguration | null, reason?: string) => void {
  const startButton = element<HTMLButtonElement>('start-quantization');
  const startNote = element('execution-note');
  const startError = element('start-error');
  const taskStatus = element('task-status');
  const taskModel = element('task-model');
  const taskEmpty = element('task-empty');
  const details = element('task-details');
  const estimate = element('task-estimate');
  const elapsed = element('task-elapsed');
  const tensors = element('task-tensors');
  const progress = element<HTMLProgressElement>('task-progress');
  const actions = element('task-actions');
  const actionButtons: Record<TaskAction, HTMLButtonElement> = {
    pause: element('task-pause'), resume: element('task-resume'), cancel: element('task-cancel'),
  };
  const artifact = element('task-artifact');
  const artifactLabel = element('task-artifact-label');
  const evaluateArtifact = element('evaluate-artifact');
  const linkedComparisonModel = element('linked-comparison-model');
  const taskError = element('task-error');
  const pollError = element('task-poll-error');
  const controlError = element('task-control-error');
  const logError = element('task-log-error');
  const log = element('task-log');

  let configuration: TaskConfiguration | null = null;
  let blocked = '正在读取工作区。';
  let task: Task | null = null;
  let connected = false;
  let operation: 'start' | TaskAction | null = null;
  let revision = 0;
  let polling = false;
  let pollTimer: number | undefined;
  let cursor = 0;
  let logComplete = false;
  let pendingStart = loadPendingStart();
  let receiptChecked = false;
  let controlUnconfirmed = false;
  const comparison = bindComparisonPanel(render);
  const standaloneComparison = bindComparisonPanel(render, standaloneOptions);

  function rememberStart(request: StartTaskRequest | null): void {
    pendingStart = request ? { requestId: request.requestId, request } : null;
    receiptChecked = false;
    try {
      if (request) sessionStorage.setItem(pendingStartKey, JSON.stringify(request));
      else sessionStorage.removeItem(pendingStartKey);
    } catch {
      // The in-memory request still protects retries in this page.
    }
  }

  function render(): void {
    const active = task !== null && activeStatuses.has(task.status);
    const taskComparisonBusy = comparison.busy();
    const standaloneBusy = standaloneComparison.busy();
    const comparisonBusy = taskComparisonBusy || standaloneBusy;
    const retrying = pendingStart?.request && configuration && sameConfiguration(pendingStart.request, configuration);
    startButton.textContent = operation === 'start' ? '正在启动…' : retrying ? '重试启动' : '开始量化';
    startButton.disabled = Boolean(!configuration || !connected || active || comparisonBusy || operation || (pendingStart && !receiptChecked));
    const assessmentAvailable = connected && !active && !operation && (!pendingStart || receiptChecked);
    comparison.setAvailable(assessmentAvailable && !standaloneBusy, standaloneBusy ? '独立模型评测正在运行。' : '');
    const assessmentReason = active ? '当前量化任务结束后可开始评测。' : taskComparisonBusy ? '量化任务关联的评测正在运行。' : '';
    standaloneComparison.setAvailable(assessmentAvailable && !taskComparisonBusy, assessmentReason);

    let reason = blocked;
    if (operation === 'start') reason = '正在提交量化任务。';
    else if (pendingStart && !receiptChecked) reason = '正在确认上次启动请求。';
    else if (!connected) reason = '等待读取后台任务状态。';
    else if (active) reason = '当前任务结束后可开始下一次量化。';
    else if (comparisonBusy) reason = '当前评测结束后可开始下一次量化。';
    else if (retrying) reason = '上次启动未找到任务记录，重试将沿用原请求标识。';
    showMessage(startNote, reason);

    const label = task ? statusLabels[task.status] : connected ? '无任务' : '状态未知';
    if (taskStatus.textContent !== label) taskStatus.textContent = label;
    taskStatus.dataset.status = task?.status ?? 'IDLE';
    taskEmpty.hidden = Boolean(task);
    details.hidden = !task;
    showMessage(taskModel, task ? `${task.modelName} · ${task.quantization}` : '');
    showMessage(linkedComparisonModel, task?.status === 'SUCCEEDED' ? `${task.modelName} · ${task.quantization}` : '');
    if (!task) {
      taskEmpty.textContent = connected ? '启动量化后可在这里查看进度和日志。' : '正在读取后台任务。';
      return;
    }

    estimate.textContent = task.estimatedBytes === null ? '—' : formatSize(task.estimatedBytes);
    elapsed.textContent = formatElapsed(task.elapsedSeconds);
    const { processedTensors, totalTensors } = task;
    const knownProgress = processedTensors !== null && totalTensors !== null && totalTensors > 0;
    tensors.textContent = knownProgress ? `${processedTensors} / ${totalTensors}` : '未知';
    progress.hidden = !knownProgress && !active;
    if (knownProgress) {
      progress.max = totalTensors;
      progress.value = processedTensors;
    } else {
      progress.removeAttribute('value');
    }
    artifactLabel.textContent = task.status === 'SUCCEEDED' ? '已生成产物' : '目标产物';
    artifact.textContent = task.outputPath || '—';
    evaluateArtifact.hidden = task.status !== 'SUCCEEDED';
    showMessage(taskError, task.error ? `${task.error.message}（${task.error.code}）` : '');

    actions.hidden = !active || task.status === 'CANCELLING';
    for (const action of ['pause', 'resume', 'cancel'] as const) {
      const allowed = actionStatuses[action].has(task.status);
      actionButtons[action].hidden = !allowed;
      actionButtons[action].disabled = !connected || !allowed || operation !== null;
    }
  }

  function setTask(next: Task | null): void {
    const previousComparisonTarget = task?.status === 'SUCCEEDED' ? task.id : null;
    if (task?.id !== next?.id) {
      cursor = 0;
      logComplete = false;
      log.textContent = '暂无日志';
      showMessage(logError);
      showMessage(controlError);
    }
    task = next;
    const comparisonTarget = next?.status === 'SUCCEEDED' ? next.id : null;
    comparison.setTask(comparisonTarget);
    if (!previousComparisonTarget && comparisonTarget && location.hash === '#comparison-panel') {
      element('comparison-panel').scrollIntoView();
    }
  }

  async function updateLogs(snapshot: number): Promise<void> {
    const target = task;
    if (!target || logComplete) return;
    try {
      const { lines, nextCursor } = await getTaskLogs(target.id, cursor);
      if (snapshot !== revision || task?.id !== target.id) return;
      if (nextCursor > cursor) {
        const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight <= 24;
        if (lines.length) {
          if (!cursor) log.textContent = '';
          log.append(document.createTextNode(`${lines.join('\n')}\n`));
        }
        cursor = nextCursor;
        if (atBottom) log.scrollTop = log.scrollHeight;
      }
      logComplete = !activeStatuses.has(target.status) && lines.length === 0;
      showMessage(logError);
    } catch (error) {
      if (snapshot === revision) showMessage(logError, taskRequestError(error, '读取量化日志失败。'));
    }
  }

  function schedulePoll(delay: number): void {
    window.clearTimeout(pollTimer);
    pollTimer = window.setTimeout(() => { void poll(); }, delay);
  }

  async function poll(): Promise<void> {
    if (polling || operation) return;
    polling = true;
    const snapshot = revision;
    void standaloneComparison.refresh();

    try {
      let { task: current } = await getCurrentTask();
      if (snapshot !== revision) return;
      if (pendingStart?.requestId === current?.id && current) {
        rememberStart(null);
        showMessage(startError);
      } else if (pendingStart && !receiptChecked) {
        const receipt = await getTask(pendingStart.requestId).catch(error => {
          if (error instanceof ApiError && error.status === 404) return null;
          throw error;
        });
        if (snapshot !== revision) return;
        if (receipt) {
          current = current ?? receipt;
          rememberStart(null);
          showMessage(startError);
        } else {
          if (pendingStart?.request) receiptChecked = true;
          else rememberStart(null);
          showMessage(startError);
        }
      }
      connected = true;
      setTask(current);
      showMessage(pollError);
      if (controlUnconfirmed) {
        controlUnconfirmed = false;
        showMessage(controlError);
      }
      render();
      void comparison.refresh();
      await updateLogs(snapshot);
    } catch (error) {
      if (snapshot !== revision) return;
      connected = false;
      showMessage(pollError, taskRequestError(error, '读取任务状态失败，正在重试。'));
      render();
    } finally {
      polling = false;
      if (!operation) schedulePoll(snapshot === revision ? 1000 : 0);
    }
  }

  async function submit(): Promise<void> {
    if (startButton.disabled || !configuration) return;
    const previousRequest = pendingStart?.request;
    const request = previousRequest && sameConfiguration(previousRequest, configuration)
      ? previousRequest : { ...configuration, requestId: crypto.randomUUID() };
    rememberStart(request);
    revision += 1;
    operation = 'start';
    showMessage(startError);
    render();

    try {
      const started = await startTask(request);
      setTask(started);
      rememberStart(null);
    } catch (error) {
      if (isRejected(error)) {
        rememberStart(null);
        const message = taskRequestError(error, '启动失败。');
        const workspaceChanged = error instanceof ApiError && error.status === 409 && error.code === 'WORKSPACE_CHANGED';
        showMessage(startError, workspaceChanged ? `${message} 请点击「刷新模型」核对当前目录和量化工具。` : message);
      } else {
        showMessage(startError, '尚未确认启动结果。正在检查原请求的任务记录。');
      }
      connected = false;
    } finally {
      operation = null;
      render();
      schedulePoll(0);
    }
  }

  async function command(action: TaskAction): Promise<void> {
    if (!task || !connected || operation || !actionStatuses[action].has(task.status)) return;
    const id = task.id;
    revision += 1;
    operation = action;
    showMessage(controlError);
    render();

    try {
      setTask(await controlTask(id, action));
    } catch (error) {
      controlUnconfirmed = !isRejected(error);
      const message = controlUnconfirmed ? '尚未确认操作结果。正在读取当前任务状态。' : taskRequestError(error, '任务操作失败。');
      showMessage(controlError, message);
      connected = false;
    } finally {
      operation = null;
      render();
      schedulePoll(0);
    }
  }

  startButton.addEventListener('click', () => { void submit(); });
  for (const action of ['pause', 'resume', 'cancel'] as const) {
    actionButtons[action].addEventListener('click', () => { void command(action); });
  }
  schedulePoll(0);

  return (values, reason = '') => {
    configuration = values;
    blocked = reason;
    render();
  };
}
