import { getStandaloneComparison } from './api';
import type { DirectoryPicker } from './directory-picker';
import { element } from './dom';

const modelKey = 'llamaquant.evaluation-model';

export interface EvaluationModelOptions {
  browseFile: DirectoryPicker;
  getModelDirectory: () => string | null;
}

export function bindEvaluationModel(onChanged: () => void, options: EvaluationModelOptions) {
  const path = element<HTMLInputElement>('evaluation-model-path');
  const browse = element<HTMLButtonElement>('browse-evaluation-model');
  try {
    path.value = sessionStorage.getItem(modelKey) ?? '';
  } catch {
    // A saved run may restore the model when storage is unavailable.
  }

  let edited = Boolean(path.value);
  let locked = false;
  let legacyBusy = false;
  let loading = false;

  function getPath(): string {
    return path.value.trim();
  }

  function restorePath(value: string): void {
    if (!edited && !getPath()) path.value = value;
  }

  function render(): void {
    path.disabled = browse.disabled = locked || legacyBusy;
  }

  function setLocked(next: boolean): void {
    if (locked === next) return;
    locked = next;
    render();
  }

  async function refreshLegacyPpl(): Promise<void> {
    if (loading) return;
    loading = true;
    try {
      const snapshot = await getStandaloneComparison();
      const busy = snapshot?.status === 'RUNNING' || snapshot?.status === 'CANCELLING';
      if (busy !== legacyBusy) {
        legacyBusy = busy;
        render();
        onChanged();
      }
    } catch {
      // The backend still guards the execution slot when status is unavailable.
    } finally {
      loading = false;
    }
  }

  path.addEventListener('input', () => {
    edited = true;
    try {
      sessionStorage.setItem(modelKey, getPath());
    } catch {
      // Keep the current selection in memory.
    }
    onChanged();
  });
  browse.addEventListener('click', () => {
    options.browseFile(path, { initialDirectory: options.getModelDirectory() });
  });
  render();

  return { getPath, restorePath, setLocked, refreshLegacyPpl, legacyPplBusy: () => legacyBusy };
}
