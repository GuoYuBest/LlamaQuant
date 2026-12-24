import { apiErrorMessage, getDirectories, type DirectoryListing } from './api';
import { element, showMessage } from './dom';

export type DirectoryPicker = (field: HTMLInputElement, options?: { initialDirectory: string | null }) => void;

export function bindDirectoryPicker(): DirectoryPicker {
  const dialog = element<HTMLDialogElement>('directory-dialog');
  const title = element('directory-title');
  const drives = element<HTMLButtonElement>('directory-drives');
  const up = element<HTMLButtonElement>('directory-up');
  const use = element<HTMLButtonElement>('directory-use');
  const cancel = element<HTMLButtonElement>('directory-cancel');
  const location = element('directory-location');
  const message = element('directory-message');
  const errorMessage = element('directory-error');
  const list = element<HTMLUListElement>('directory-list');

  let target: HTMLInputElement | null = null;
  let current: DirectoryListing | null = null;
  let request: AbortController | null = null;
  let selectFile = false;

  function render(): void {
    const loading = request !== null;
    drives.disabled = loading || (current !== null && current.path === null);
    up.disabled = loading || !current?.path;
    use.disabled = loading || !current?.path;
    list.setAttribute('aria-busy', String(loading));
    list.querySelectorAll('button').forEach(row => { row.disabled = loading; });
  }

  function showListing(listing: DirectoryListing): void {
    current = listing;
    location.textContent = listing.path ?? '本机磁盘';
    const rows = [
      ...listing.directories.map(entry => ({ ...entry, isFile: false })),
      ...(selectFile ? (listing.files ?? []).map(entry => ({ ...entry, isFile: true })) : []),
    ];
    list.replaceChildren(...rows.map(entry => {
      const item = document.createElement('li');
      const button = document.createElement('button');
      button.className = 'directory-entry';
      button.type = 'button';
      button.textContent = entry.name;
      if (entry.isFile) button.classList.add('file-entry');
      button.addEventListener('click', () => {
        if (entry.isFile) select(entry.path);
        else void navigate(entry.path);
      });
      item.append(button);
      return item;
    }));
    list.hidden = !rows.length;
  }

  async function navigate(path: string | null, fallBackToDrives = false): Promise<void> {
    request?.abort();
    const controller = new AbortController();
    request = controller;
    const { signal } = controller;

    showMessage(errorMessage);
    showMessage(message, '正在读取文件夹…');
    render();

    try {
      let listing: DirectoryListing;
      let note = '';
      try {
        listing = await getDirectories(path, signal, selectFile);
      } catch (error) {
        if (!fallBackToDrives || path === null || signal.aborted) throw error;
        listing = await getDirectories(null, signal, selectFile);
        note = '无法打开当前路径，请选择磁盘。';
      }
      if (signal.aborted) return;
      showListing(listing);
      showMessage(message, note || (list.hidden ? (selectFile ? '这里没有可选的 GGUF 文件或子目录。' : '这里没有可浏览的子目录。') : ''));
    } catch (error) {
      if (signal.aborted) return;
      showMessage(message);
      showMessage(errorMessage, apiErrorMessage(error, '读取文件夹失败，请重试。'));
    } finally {
      if (request === controller) {
        request = null;
        render();
      }
    }
  }

  function select(path: string): void {
    if (!target || request) return;
    target.value = path;
    target.dispatchEvent(new Event('input', { bubbles: true }));
    dialog.close();
  }

  drives.addEventListener('click', () => { void navigate(null); });
  up.addEventListener('click', () => {
    if (current?.path) void navigate(current.parentPath);
  });
  use.addEventListener('click', () => {
    if (current?.path) select(current.path);
  });
  cancel.addEventListener('click', () => { dialog.close(); });
  dialog.addEventListener('close', () => {
    request?.abort();
    request = null;
    target = null;
  });

  return (field, options) => {
    target = field;
    selectFile = options !== undefined;
    current = null;
    list.replaceChildren();
    list.hidden = true;
    location.textContent = '';
    title.textContent = selectFile ? '选择 GGUF 文件' : '选择文件夹';
    list.setAttribute('aria-label', selectFile ? '文件夹和 GGUF 文件' : '本机文件夹');
    use.hidden = selectFile;
    const value = field.value.trim();
    const lastSeparator = Math.max(value.lastIndexOf('\\'), value.lastIndexOf('/'));
    const initial = options
      ? (lastSeparator >= 0 ? value.slice(0, lastSeparator + 1) : options.initialDirectory)
      : value || null;
    dialog.showModal();
    void navigate(initial, true);
  };
}
