import { apiErrorMessage, getModels, getWorkspace, type ModelCandidate, type ModelPage, type Workspace } from './api';
import { bindDirectoryPicker } from './directory-picker';
import { element } from './dom';
import { bindFinetuningPanel } from './finetuning-panel';
import { formatSize } from './format';
import { bindTaskPanel } from './task-panel';
import { bindWorkspaceSettings } from './workspace-settings';
import './styles.css';

const connectionStatus = element('connection-status');
const modelDirectory = element('model-directory');
const outputDirectory = element('output-directory');
const enginePath = element('engine-path');
const refresh = element<HTMLButtonElement>('refresh');
const inventorySummary = element('inventory-summary');
const inventoryMessage = element('inventory-message');
const modelList = element<HTMLUListElement>('model-list');
const pagination = element('pagination');
const previousPage = element<HTMLButtonElement>('previous-page');
const nextPage = element<HTMLButtonElement>('next-page');
const pageLabel = element('page-label');
const selectedModel = element('selected-model');
const quantization = element<HTMLSelectElement>('quantization');
const outputPath = element('output-path');
const workbenches = [
  { view: element('quantization-workbench'), link: element<HTMLAnchorElement>('quantization-link') },
  { view: element('finetuning-workbench'), link: element<HTMLAnchorElement>('finetuning-link') },
  { view: element('standalone-comparison-panel'), link: element<HTMLAnchorElement>('evaluation-link') },
];
const comparisonAnchor = element<HTMLDetailsElement>('comparison-panel');
const workspaceEnvironment = element('workspace-environment');
const chooseDirectory = bindDirectoryPicker();
let workspace: Workspace | null = null;
bindFinetuningPanel(chooseDirectory);
const settingsButton = bindWorkspaceSettings(applyWorkspaceSettings, chooseDirectory);
const configureTask = bindTaskPanel({
  browseFile: chooseDirectory,
  getModelDirectory: () => workspace?.modelDirectory ?? null,
  getWorkspace: () => workspace,
  refreshWorkspace: async () => {
    const current = workspace;
    const latest = await getWorkspace();
    if (workspace === current) applyWorkspaceSettings(latest);
  },
});

let modelPage: ModelPage | null = null;
let selected: ModelCandidate | null = null;
let busy = false;

function showWorkbench(): void {
  const active = workbenches.find(({ link }) => link.hash === location.hash) ?? workbenches[0];
  for (const workbench of workbenches) {
    workbench.view.hidden = workbench !== active;
    if (workbench === active) workbench.link.setAttribute('aria-current', 'page');
    else workbench.link.removeAttribute('aria-current');
  }
  workspaceEnvironment.hidden = active.view.id === 'finetuning-workbench';
  document.title = `LlamaQuant · ${active.link.textContent}`;
  if (location.hash === '#comparison-panel' && !comparisonAnchor.hidden) {
    comparisonAnchor.open = true;
    comparisonAnchor.scrollIntoView();
  } else {
    window.scrollTo(0, 0);
  }
}

function showStatus(status: 'ready' | 'error', label: string): void {
  connectionStatus.dataset.status = status;
  connectionStatus.textContent = label;
}

function renderWorkspace(): void {
  if (!workspace) {
    modelDirectory.textContent = '模型目录不可用';
    outputDirectory.textContent = '—';
    enginePath.textContent = '—';
    quantization.disabled = true;
    quantization.replaceChildren(new Option('规格不可用', ''));
    return;
  }

  modelDirectory.textContent = workspace.modelDirectory;
  outputDirectory.textContent = workspace.outputDirectory;
  enginePath.textContent = workspace.engine.path ?? '未检测到 llama-quantize.exe';

  const preferred = quantization.value;
  const options = workspace.quantizationOptions;
  quantization.replaceChildren(...options.map(value => new Option(value, value)));
  quantization.disabled = options.length === 0;
  if (options.includes(preferred)) {
    quantization.value = preferred;
  } else if (options.includes(workspace.defaultQuantization)) {
    quantization.value = workspace.defaultQuantization;
  }
  if (!options.length) quantization.add(new Option('暂无可选规格', ''));
}

function renderSelection(): void {
  selectedModel.textContent = selected?.name ?? '请从模型库选择';
  outputPath.textContent = '—';
  if (selected && workspace && quantization.value) {
    const directory = workspace.outputDirectory;
    const separator = /^[a-z]:|\\/i.test(directory) ? '\\' : '/';
    const prefix = /[\\/]$/.test(directory) ? directory : `${directory}${separator}`;
    outputPath.textContent = `${prefix}${selected.name}-${quantization.value}.gguf`;
  }

  if (busy) return configureTask(null, '正在刷新模型库。');
  if (!workspace) return configureTask(null, '工作区不可用。请刷新模型重试。');
  if (!workspace.engine.path) return configureTask(null, '请在工作区设置中选择包含 llama-quantize.exe 的目录。');
  if (!selected) return configureTask(null, '请从模型库选择源模型。');
  if (!workspace.quantizationOptions.includes(quantization.value)) return configureTask(null, '当前量化工具没有可用规格。');
  configureTask({
    modelId: selected.id,
    modelDirectory: workspace.modelDirectory,
    outputDirectory: workspace.outputDirectory,
    enginePath: workspace.engine.path,
    quantization: quantization.value,
  });
}

function createModelRow(model: ModelCandidate): HTMLLIElement {
  const item = document.createElement('li');
  const complete = model.shardCount === model.expectedShardCount;
  const button = document.createElement('button');
  button.className = 'model-row';
  button.type = 'button';
  button.dataset.id = model.id;
  button.disabled = !complete;
  button.setAttribute('aria-pressed', String(selected?.id === model.id));

  const icon = document.createElement('span');
  icon.className = 'file-icon';
  icon.setAttribute('aria-hidden', 'true');

  const label = document.createElement('span');
  label.className = 'model-label';
  const title = document.createElement('strong');
  title.textContent = model.name;
  const relativePath = document.createElement('span');
  relativePath.className = 'model-path';
  relativePath.textContent = model.relativePath;
  label.append(title, relativePath);

  const metadata = document.createElement('span');
  metadata.className = 'model-meta';
  const size = document.createElement('span');
  size.textContent = formatSize(model.sizeBytes);
  metadata.append(size);
  if (model.expectedShardCount > 1) {
    const shards = document.createElement('span');
    shards.className = complete ? 'shard-count' : 'shard-count missing';
    shards.textContent = complete ? `${model.shardCount} 个分片` : `缺少分片 ${model.shardCount}/${model.expectedShardCount}`;
    metadata.append(shards);
  }

  button.append(icon, label, metadata);
  if (complete) {
    button.addEventListener('click', () => {
      selected = model;
      modelList.querySelectorAll<HTMLButtonElement>('.model-row').forEach(row => {
        row.setAttribute('aria-pressed', String(row === button));
      });
      renderSelection();
    });
  }
  item.append(button);
  return item;
}

function showInventoryMessage(message: string, isError = false): void {
  inventoryMessage.textContent = message;
  inventoryMessage.classList.toggle('is-error', isError);
  inventoryMessage.hidden = !message;
}

function updatePagination(): void {
  const pageInfo = modelPage?.pagination;
  pagination.hidden = !pageInfo || pageInfo.totalPages <= 1;
  if (!pageInfo) return;

  pageLabel.textContent = `第 ${pageInfo.page} / ${pageInfo.totalPages} 页`;
  previousPage.disabled = busy || pageInfo.page <= 1;
  nextPage.disabled = busy || pageInfo.page >= pageInfo.totalPages;
}

function renderInventory(): void {
  const models = modelPage?.data ?? [];
  const selectedId = selected?.id;
  selected = models.find(model => model.id === selectedId && model.shardCount === model.expectedShardCount) ?? null;
  inventorySummary.textContent = `${modelPage?.pagination.totalItems ?? 0} 个 GGUF 模型`;
  showInventoryMessage(models.length ? '' : '当前目录未发现 GGUF 模型。添加模型后刷新列表。');
  modelList.replaceChildren(...models.map(createModelRow));
  modelList.hidden = models.length === 0;
  updatePagination();
  renderSelection();
}

function clearInventory(): void {
  modelPage = null;
  selected = null;
  modelList.replaceChildren();
  modelList.hidden = true;
}

function applyWorkspace(next: Workspace): boolean {
  const libraryChanged = workspace !== null && workspace.modelDirectory !== next.modelDirectory;
  workspace = next;
  showStatus('ready', '本机后台已连接');
  renderWorkspace();
  if (libraryChanged) {
    clearInventory();
    updatePagination();
  }
  renderSelection();
  return libraryChanged;
}

function applyWorkspaceSettings(next: Workspace): void {
  const libraryChanged = applyWorkspace(next);
  if (libraryChanged || !modelPage) void loadInventory(1);
}

async function loadInventory(page: number, loadWorkspace = false): Promise<void> {
  if (busy) return;
  busy = true;
  refresh.disabled = true;
  settingsButton.disabled = true;
  modelList.setAttribute('aria-busy', 'true');
  inventorySummary.textContent = '正在扫描模型';
  showInventoryMessage('');
  updatePagination();
  renderSelection();

  try {
    if (loadWorkspace) {
      try {
        if (applyWorkspace(await getWorkspace())) page = 1;
      } catch (error) {
        workspace = null;
        showStatus('error', '本机后台连接失败');
        renderWorkspace();
        throw error;
      }
    }
    try {
      modelPage = await getModels(page);
      if (page > 1 && page > modelPage.pagination.totalPages) modelPage = await getModels(1);
    } catch (error) {
      if (error instanceof TypeError) showStatus('error', '本机后台连接失败');
      throw error;
    }
    renderInventory();
  } catch (error) {
    clearInventory();
    inventorySummary.textContent = '模型列表读取失败';
    showInventoryMessage(apiErrorMessage(error, '请刷新列表重试。'), true);
    renderSelection();
  } finally {
    busy = false;
    refresh.disabled = false;
    settingsButton.disabled = false;
    modelList.removeAttribute('aria-busy');
    updatePagination();
    renderSelection();
  }
}

refresh.addEventListener('click', () => { void loadInventory(modelPage?.pagination.page ?? 1, true); });
previousPage.addEventListener('click', () => {
  if (modelPage && modelPage.pagination.page > 1) void loadInventory(modelPage.pagination.page - 1);
});
nextPage.addEventListener('click', () => {
  if (modelPage && modelPage.pagination.page < modelPage.pagination.totalPages) void loadInventory(modelPage.pagination.page + 1);
});
quantization.addEventListener('change', renderSelection);

window.addEventListener('hashchange', showWorkbench);
showWorkbench();
void loadInventory(1, true);
