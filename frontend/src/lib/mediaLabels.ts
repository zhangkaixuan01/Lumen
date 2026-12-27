/** Round the entire timestamp first so 59.999 s carries to 01:00.00. */
export function formatMediaTime(seconds: number) {
  const cs = Number.isFinite(seconds) ? Math.max(0, Math.round(seconds * 100)) : 0;
  const pad = (n: number) => String(n).padStart(2, '0');
  return pad(Math.floor(cs / 6000)) + ':' + pad(Math.floor(cs / 100) % 60) + '.' + pad(cs % 100);
}

export function formatMediaDuration(seconds: number) {
  if (!Number.isFinite(seconds) || seconds <= 0) return '';
  if (seconds < 0.01) return '<0.01s';
  return Number(seconds.toFixed(2)) + 's';
}

export function capturedFrameLabels(
  title: string,
  mode: 'current' | 'first' | 'last',
  seconds?: number,
) {
  const source = title.trim() || '视频';
  const label = mode === 'first' ? '首帧截图' : mode === 'last' ? '尾帧截图'
    : seconds == null ? '抓拍帧' : '抓拍帧 (' + formatMediaTime(seconds) + ')';
  // Reserve room for the time marker even when the source title is very long.
  const fileStem = Array.from(source.replace(/[\\/:*?"<>|\u0000-\u001f]/g, '_')).slice(0, 48).join('');
  return {
    title: source + ' · ' + label,
    label,
    filename: fileStem + ' · ' + label.replace(':', '-') + '.png',
  };
}
