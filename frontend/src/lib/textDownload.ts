import { parseSrtText } from './subtitleText';

export function downloadTextFile(filename: string, text: string, mime = 'text/plain;charset=utf-8'): void {
  const blob = new Blob([text], { type: mime });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  try {
    document.body.appendChild(a);
    a.click();
  } finally {
    a.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 60000);
  }
}

export function sanitizeFileBase(raw: string, fallback = '成片'): string {
  return raw.replace(/[\\/:*?"<>|]/g, '_').trim() || fallback;
}

// The editor can import loose snippets and skip headings or an orphaned
// index. A download preserves the original bytes, so every block must be usable.
const SRT_BLOCK = /^[ \t]*\d+[ \t]*\n[ \t]*\d{2,3}:\d\d:\d\d,\d{3}[ \t]+-->[ \t]+\d{2,3}:\d\d:\d\d,\d{3}[ \t]*\n[ \t]*\S/;

export function isSrtDocument(text: string) {
  const normalized = text.trim().replace(/\r\n?/g, '\n');
  if (!SRT_BLOCK.test(normalized)) return false;
  const blocks = normalized.split(/\n(?:[ \t]*\n)+/);
  if (!blocks.every(block => SRT_BLOCK.test(block))) return false;
  try {
    return parseSrtText(normalized).length === blocks.length;
  } catch {
    return false;
  }
}

export function downloadDocument(title: string, content: string) {
  const safe = title.replace(/[\p{Cc}\p{Cf}]/gu, '').replace(/\.(srt|txt)$/i, '').replace(/^\.+/, '');
  const stem = Array.from(sanitizeFileBase(safe, '文本')).slice(0, 50).join('');
  downloadTextFile(stem + (isSrtDocument(content) ? '.srt' : '.txt'), content);
}
