const decimal = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1 });

export function formatSize(bytes: number): string {
  if (bytes >= 1024 ** 3) return `${decimal.format(bytes / 1024 ** 3)} GiB`;
  if (bytes >= 1024 ** 2) return `${decimal.format(bytes / 1024 ** 2)} MiB`;
  if (bytes >= 1024) return `${decimal.format(bytes / 1024)} KiB`;
  return `${decimal.format(bytes)} B`;
}

export function formatElapsed(seconds: number): string {
  const wholeSeconds = Math.max(0, Math.floor(seconds));
  const hours = Math.floor(wholeSeconds / 3600);
  const minutes = Math.floor(wholeSeconds / 60) % 60;
  const remainder = String(wholeSeconds % 60).padStart(2, '0');
  return hours ? `${hours}:${String(minutes).padStart(2, '0')}:${remainder}` : `${minutes}:${remainder}`;
}
