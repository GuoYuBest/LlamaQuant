import type { DirectoryPicker } from './directory-picker';
import { element, showMessage } from './dom';
import { formatSize } from './format';

const PREVIEW_BYTES = 8 * 1024;

export function bindFinetuningPanel(chooseDirectory: DirectoryPicker): void {
  const modelDirectory = element<HTMLInputElement>('finetuning-model-directory');
  const outputDirectory = element<HTMLInputElement>('finetuning-output-directory');
  const dataset = element<HTMLInputElement>('finetuning-dataset');
  const datasetName = element('finetuning-dataset-name');
  const datasetError = element('finetuning-dataset-error');
  const preview = element<HTMLDetailsElement>('finetuning-dataset-preview');
  const previewText = element('finetuning-dataset-text');

  element('finetuning-browse-model').addEventListener('click', () => { chooseDirectory(modelDirectory); });
  element('finetuning-browse-output').addEventListener('click', () => { chooseDirectory(outputDirectory); });
  element('finetuning-choose-dataset').addEventListener('click', () => { dataset.click(); });
  dataset.addEventListener('change', async () => {
    const file = dataset.files?.[0];
    datasetName.textContent = '尚未选择文件';
    showMessage(datasetError);
    preview.hidden = true;
    preview.open = false;
    previewText.textContent = '';
    if (!file) return;

    if (!/\.jsonl?$/i.test(file.name)) {
      dataset.value = '';
      showMessage(datasetError, '请选择 JSON 或 JSONL 文件。');
      return;
    }
    datasetName.textContent = `${file.name} · ${formatSize(file.size)}`;
    if (!file.size) {
      dataset.value = '';
      showMessage(datasetError, '训练集文件为空。');
      return;
    }

    try {
      const bytes = await file.slice(0, PREVIEW_BYTES).arrayBuffer();
      if (dataset.files?.[0] !== file) return;
      const truncated = file.size > PREVIEW_BYTES;
      const text = new TextDecoder('utf-8', { fatal: true }).decode(bytes, { stream: truncated });
      previewText.textContent = truncated ? `${text}\n…` : text;
      preview.hidden = false;
    } catch {
      if (dataset.files?.[0] === file) showMessage(datasetError, '无法预览文件，请检查文件是否为 UTF-8。');
    }
  });
}
