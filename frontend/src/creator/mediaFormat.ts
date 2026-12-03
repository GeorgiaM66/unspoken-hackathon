export function fileSize(bytes: number) {
  const units = ['bytes', 'KB', 'MB', 'GB'];
  let unit = 0;
  while (bytes >= 1000 && unit < units.length - 1) { bytes /= 1000; unit++; }
  return `${Number(bytes.toFixed(unit ? 2 : 0))} ${units[unit]}`;
}

export function mediaDuration(seconds: number) {
  const whole = Math.round(seconds);
  return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, '0')}`;
}

export function approximateLimit(bytes: number) {
  const mb = bytes / 1_000_000;
  return `about ${mb >= 100 ? Math.round(mb) : mb.toFixed(1)} MB`;
}
