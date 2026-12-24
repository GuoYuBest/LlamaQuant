import { apiErrorMessage, getWorkspace, saveWorkspace, type Workspace, type WorkspaceUpdate } from './api';
import type { DirectoryPicker } from './directory-picker';
import { element, showMessage } from './dom';

export function bindWorkspaceSettings(onSave: (workspace: Workspace) => void, chooseDirectory: DirectoryPicker): HTMLButtonElement {
  const opener = element<HTMLButtonElement>('workspace-settings');
  const dialog = element<HTMLDialogElement>('settings-dialog');
  const form = element<HTMLFormElement>('settings-form');
  const fields = element<HTMLFieldSetElement>('settings-fields');
  const modelDirectory = element<HTMLInputElement>('settings-model-directory');
  const llamaDirectory = element<HTMLInputElement>('settings-llama-directory');
  const outputDirectory = element<HTMLInputElement>('settings-output-directory');
  const judgePath = element<HTMLInputElement>('settings-evaluation-judge');
  const baselinePath = element<HTMLInputElement>('settings-evaluation-baseline');
  const cancel = element<HTMLButtonElement>('settings-cancel');
  const save = element<HTMLButtonElement>('settings-save');
  const message = element('settings-message');
  const errorMessage = element('settings-error');

  let original: Workspace | null = null;
  let saving = false;
  let loadGeneration = 0;

  function renderBusy(loading = false): void {
    fields.disabled = loading || saving || !original;
    save.disabled = fields.disabled;
    cancel.disabled = saving;
    fields.setAttribute('aria-busy', String(loading || saving));
  }

  async function openSettings(): Promise<void> {
    const generation = ++loadGeneration;
    original = null;
    form.reset();
    showMessage(errorMessage);
    showMessage(message, '正在读取工作区设置…');
    renderBusy(true);
    dialog.showModal();

    try {
      const workspace = await getWorkspace();
      if (loadGeneration !== generation || !dialog.open) return;
      original = workspace;
      modelDirectory.value = workspace.modelDirectory;
      llamaDirectory.value = workspace.engine.directory ?? '';
      outputDirectory.value = workspace.outputDirectory;
      judgePath.value = workspace.evaluationJudgePath ?? '';
      baselinePath.value = workspace.evaluationBaselinePath ?? '';
    } catch (error) {
      if (loadGeneration !== generation || !dialog.open) return;
      showMessage(errorMessage, apiErrorMessage(error, '读取工作区设置失败，请重试。'));
    } finally {
      if (loadGeneration === generation && dialog.open) {
        showMessage(message);
        renderBusy();
        if (original) modelDirectory.focus();
      }
    }
  }

  async function submitSettings(): Promise<void> {
    if (!original || saving) return;

    const modelPath = modelDirectory.value.trim();
    const llamaPath = llamaDirectory.value.trim() || null;
    const outputPath = outputDirectory.value.trim();
    const evaluationJudgePath = judgePath.value.trim() || null;
    const evaluationBaselinePath = baselinePath.value.trim() || null;
    const update: WorkspaceUpdate = {};
    if (modelPath !== original.modelDirectory) update.modelDirectory = modelPath;
    if (llamaPath !== original.engine.directory) update.llamaDirectory = llamaPath;
    if (outputPath !== original.outputDirectory) update.outputDirectory = outputPath;
    if (evaluationJudgePath !== (original.evaluationJudgePath ?? null)) update.evaluationJudgePath = evaluationJudgePath;
    if (evaluationBaselinePath !== (original.evaluationBaselinePath ?? null)) update.evaluationBaselinePath = evaluationBaselinePath;

    if (!Object.keys(update).length) {
      dialog.close();
      return;
    }

    saving = true;
    showMessage(errorMessage);
    showMessage(message, '正在保存工作区设置…');
    renderBusy();

    try {
      const saved = await saveWorkspace(update);
      dialog.close();
      onSave(saved);
    } catch (error) {
      showMessage(errorMessage, apiErrorMessage(error, '保存设置失败，请重试。'));
    } finally {
      saving = false;
      showMessage(message);
      renderBusy();
    }
  }

  opener.addEventListener('click', () => { void openSettings(); });
  cancel.addEventListener('click', () => { dialog.close(); });
  form.addEventListener('submit', event => {
    event.preventDefault();
    void submitSettings();
  });
  dialog.addEventListener('cancel', event => {
    if (saving) event.preventDefault();
  });

  element('browse-model-directory').addEventListener('click', () => { chooseDirectory(modelDirectory); });
  element('browse-llama-directory').addEventListener('click', () => { chooseDirectory(llamaDirectory); });
  element('browse-output-directory').addEventListener('click', () => { chooseDirectory(outputDirectory); });
  element('browse-evaluation-judge').addEventListener('click', () => {
    chooseDirectory(judgePath, { initialDirectory: modelDirectory.value.trim() || null });
  });
  element('browse-evaluation-baseline').addEventListener('click', () => {
    chooseDirectory(baselinePath, { initialDirectory: modelDirectory.value.trim() || null });
  });

  return opener;
}
