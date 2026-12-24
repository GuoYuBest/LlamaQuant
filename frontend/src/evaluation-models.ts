import { getStandaloneComparison, type Comparison } from './api';
import type { DirectoryPicker } from './directory-picker';
import { element } from './dom';
import { formatSize } from './format';

const modelsKey = 'llamaquant.evaluation-models';
const percent = new Intl.NumberFormat('zh-CN', {
  style: 'percent', signDisplay: 'exceptZero', maximumFractionDigits: 4,
});

interface ModelPair {
  sourcePath: string;
  outputPath: string;
}

export interface ModelPairOptions {
  browseFile: DirectoryPicker;
  getDirectories: () => { source: string | null; output: string | null };
}

export function bindEvaluationModels(onChanged: () => void, options: ModelPairOptions) {
  const panel = element('standalone-comparison-panel');

  function part<T extends HTMLElement = HTMLElement>(name: string): T {
    const found = panel.querySelector<T>(`[data-part="${name}"]`);
    if (!found) throw new Error(`Missing evaluation control: ${name}`);
    return found;
  }

  const sourcePath = part<HTMLInputElement>('source-path');
  const outputPath = part<HTMLInputElement>('output-path');
  const browseSource = part<HTMLButtonElement>('browse-source');
  const browseOutput = part<HTMLButtonElement>('browse-output');
  const sourceSize = part('overview-source-size');
  const outputSize = part('overview-output-size');
  const sizeChange = part('overview-size-change');
  const overviewNote = part('overview-note');

  try {
    const stored = JSON.parse(sessionStorage.getItem(modelsKey) ?? 'null') as Partial<ModelPair> | null;
    if (typeof stored?.sourcePath === 'string' && typeof stored.outputPath === 'string') {
      sourcePath.value = stored.sourcePath;
      outputPath.value = stored.outputPath;
    }
  } catch {
    // An older comparison or active evaluation can still supply the model pair.
  }

  let edited = Boolean(sourcePath.value || outputPath.value);
  let locked = false;
  let legacy: Comparison | null = null;
  let loading = false;

  function busy(): boolean {
    return legacy?.status === 'RUNNING' || legacy?.status === 'CANCELLING';
  }

  function getModelPair(): ModelPair {
    return { sourcePath: sourcePath.value.trim(), outputPath: outputPath.value.trim() };
  }

  function render(): void {
    const pair = getModelPair();
    const metrics = legacy?.sourcePath === pair.sourcePath && legacy.outputPath === pair.outputPath ? legacy.metrics : null;
    sourceSize.textContent = metrics ? formatSize(metrics.sourceBytes) : '待测';
    outputSize.textContent = metrics ? formatSize(metrics.outputBytes) : '待测';
    sizeChange.textContent = metrics ? percent.format(metrics.outputBytes / metrics.sourceBytes - 1) : '—';
    overviewNote.textContent = metrics ? 'GGUF 大小来自所选模型的历史评测记录。'
      : '选择与历史评测记录一致的模型时显示 GGUF 大小。';
    sourcePath.disabled = outputPath.disabled = browseSource.disabled = browseOutput.disabled = locked || busy();
  }

  function restoreModelPair(pair: ModelPair): void {
    if (edited || sourcePath.value || outputPath.value) return;
    sourcePath.value = pair.sourcePath;
    outputPath.value = pair.outputPath;
    render();
  }

  function setLocked(next: boolean): void {
    if (locked === next) return;
    locked = next;
    render();
  }

  async function refresh(): Promise<void> {
    if (loading) return;
    loading = true;
    try {
      legacy = await getStandaloneComparison();
      if (legacy?.sourcePath && legacy.outputPath) {
        restoreModelPair({ sourcePath: legacy.sourcePath, outputPath: legacy.outputPath });
      }
      render();
      onChanged();
    } catch {
      // The backend still arbitrates the execution slot if the legacy status is unavailable.
    } finally {
      loading = false;
    }
  }

  function modelInputChanged(): void {
    edited = true;
    try {
      sessionStorage.setItem(modelsKey, JSON.stringify(getModelPair()));
    } catch {
      // Keep using the current selection in this page.
    }
    render();
    onChanged();
  }

  sourcePath.addEventListener('input', modelInputChanged);
  outputPath.addEventListener('input', modelInputChanged);
  browseSource.addEventListener('click', () => {
    options.browseFile(sourcePath, { initialDirectory: options.getDirectories().source });
  });
  browseOutput.addEventListener('click', () => {
    options.browseFile(outputPath, { initialDirectory: options.getDirectories().output });
  });
  render();

  return { getModelPair, restoreModelPair, setLocked, refresh, busy };
}
