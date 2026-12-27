import type { NodeModality } from '@/types/canvas';

// Mirror assets._classify_upload_strict. In particular WebM has both audio and
// video variants. Extension-only WebM retains the server's video fallback.
const mediaTypes = {
  image: { label: '图片', mb: 30, formats: {
    jpg: ['image/jpeg', 'image/jpg', 'image/pjpeg'], jpeg: [], png: ['image/png'],
    webp: ['image/webp'], gif: ['image/gif'],
  } },
  video: { label: '视频', mb: 500, formats: {
    mp4: ['video/mp4'], mov: ['video/quicktime'], webm: ['video/webm'],
  } },
  audio: { label: '音频', mb: 50, formats: {
    mp3: ['audio/mpeg', 'audio/mp3'], wav: ['audio/wav', 'audio/x-wav', 'audio/wave', 'audio/vnd.wave'],
    flac: ['audio/flac', 'audio/x-flac'], aac: ['audio/aac', 'audio/x-aac', 'audio/vnd.dlna.adts', 'audio/aacp'],
    ogg: ['audio/ogg', 'application/ogg'], webm: ['audio/webm'],
    m4a: ['audio/mp4', 'audio/x-m4a', 'audio/m4a'],
  } },
  text: { label: '文档', mb: 20, formats: {
    txt: ['text/plain'], md: ['text/markdown', 'text/x-markdown'],
    csv: ['text/csv'], json: ['application/json'],
  } },
};

const extensions = new Map<string, NodeModality>();
const mimeTypes = new Map<string, { modality: NodeModality; ext: string }>();
for (const modality of Object.keys(mediaTypes) as NodeModality[]) {
  for (const [ext, names] of Object.entries(mediaTypes[modality].formats)) {
    if (!extensions.has(ext)) extensions.set(ext, modality);
    for (const name of names) mimeTypes.set(name, { modality, ext });
  }
}

function cleanMime(mime?: string | null) {
  return (mime ?? '').split(';')[0].trim().toLowerCase();
}

export function validateMediaUploadFile(file: File): { ok: boolean; modality: NodeModality; error?: string } {
  const ext = /.+\.([^.]+)$/.exec(file.name)?.[1].toLowerCase();
  const mime = cleanMime(file.type);
  const declared = mimeTypes.get(mime)?.modality;
  const byName = ext ? extensions.get(ext) : undefined;
  const modality = ext === 'webm' && declared === 'audio' && mime === 'audio/webm'
    ? 'audio' : byName ?? declared;
  const generic = !mime || ['application/octet-stream', 'binary/octet-stream'].includes(mime);
  const csvAlias = ext === 'csv' && mime === 'application/vnd.ms-excel';
  if (!modality || (ext && !byName) || (!generic && !csvAlias && declared !== modality)) {
    return {
      ok: false, modality: modality ?? 'image',
      error: '文件「' + file.name + '」的格式不支持或与扩展名不符（支持 JPG/PNG/WEBP/GIF、MP4/MOV/WEBM、MP3/WAV/FLAC/AAC/OGG/M4A、TXT/MD/CSV/JSON）',
    };
  }
  const { mb, label } = mediaTypes[modality];
  if (file.size > mb * 1024 * 1024) {
    return { ok: false, modality, error: label + '「' + file.name + '」超过 ' + mb + 'MB 上限' };
  }
  return { ok: true, modality };
}

export function mediaExtension(
  modality: NodeModality, url: string, mime?: string | null, fallback?: string,
): string {
  const type = cleanMime(mime);
  const declared = mimeTypes.get(type);
  if (declared?.modality === modality) return declared.ext;
  if (modality === 'audio' && type === 'audio/opus') return 'opus';
  const ext = /\.([a-z0-9]+)$/i.exec(url.split(/[?#]/)[0])?.[1].toLowerCase();
  if (ext && (Object.hasOwn(mediaTypes[modality].formats, ext) ||
      (modality === 'audio' && ext === 'opus') || (modality === 'video' && ext === 'm4v'))) {
    return ext === 'jpeg' ? 'jpg' : ext;
  }
  return fallback || ({ image: 'png', audio: 'mp3', video: 'mp4', text: 'txt' })[modality];
}

// A trusted media Content-Type on the response can refine an opaque URL.
export function mediaDownloadName(filename: string, responseMime: string) {
  const declared = mimeTypes.get(cleanMime(responseMime));
  if (!declared || declared.modality === 'text') return filename;
  return filename.replace(/\.([a-z0-9]+)$/i, (suffix, ext: string) => {
    const norm = ext.toLowerCase();
    if (!Object.hasOwn(mediaTypes[declared.modality].formats, norm)) return suffix;
    if (declared.ext === 'jpg' && norm === 'jpeg') return suffix;
    return '.' + declared.ext;
  });
}

export async function readNodeDocument(file: File): Promise<string> {
  const checked = validateMediaUploadFile(file);
  if (!checked.ok || checked.modality !== 'text') throw new Error(checked.error || '请选择文档');
  // File.text() silently substitutes malformed bytes. Never save a damaged
  // editable snapshot alongside the original document.
  const bytes = await (typeof file.arrayBuffer === 'function' ? file.arrayBuffer() : new Promise<ArrayBuffer>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result as ArrayBuffer);
    reader.onerror = () => reject(reader.error ?? new Error('读取文档失败'));
    reader.readAsArrayBuffer(file);
  }));
  let text: string;
  try {
    text = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
    if (text.includes('\0')) throw new Error();
  } catch {
    throw new Error('无法识别文档编码，请另存为 UTF-8 后重试');
  }
  return text;
}
