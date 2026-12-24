export function element<T extends HTMLElement = HTMLElement>(id: string): T {
  const found = document.getElementById(id);
  if (!found) throw new Error(`Missing WebUI element: ${id}`);
  return found as T;
}

export function showMessage(target: HTMLElement, message = ''): void {
  if (target.textContent !== message) target.textContent = message;
  target.hidden = !message;
}
