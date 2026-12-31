import { uploadAssetFile } from '@/api';
import { buildUploadedNodeOutput } from '@/api/library';
import { resolveActiveCanvasUploadSpace } from '@/lib/canvasUpload';
import { appendedUploadHistory, uploadNodeFields, uploadVersionInfo } from '@/lib/mediaNodeRules';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { MediaNodeData } from '@/types/canvas';
import { captureMediaTarget } from './mediaTarget';

// Runtime snapshots are replaced on reconnect. Track the newest local file
// selection independently, including after that upload has completed.
const activeUploads = new Map<string, symbol>();

// The caller validates file types and supplies the optional local audio probe.
// Always merge against the live version list after both asynchronous reads.
export async function uploadNodeMedia(
  id: string, initial: MediaNodeData, file: File,
  probe?: (file: File) => Promise<number | undefined | null>,
) {
  const target = captureMediaTarget(id);
  const { modality } = initial;
  const label = modality === 'video' ? '视频' : modality === 'audio' ? '音频' : '图片';
  const { setNodeRuntime } = useRuntimeStore.getState();
  setNodeRuntime(id, {
    status: 'generating', progress: 0, stage: '上传中', startedAt: new Date().toISOString(), message: '上传' + label + '中...',
  });
  const token = Symbol();
  activeUploads.set(id, token);
  const owner = useRuntimeStore.getState().nodeRuntime[id];
  const ownsProgress = () => owner === useRuntimeStore.getState().nodeRuntime[id];
  try {
    const [asset, duration] = await Promise.all([
      uploadAssetFile(file, { ...resolveActiveCanvasUploadSpace(), nodeModality: modality }), probe?.(file),
    ]);
    if (activeUploads.get(id) !== token) return;
    const latest = target.editable();
    if (!latest) return;
    // Reconciliation can replace our transient progress with an idle snapshot.
    // Only an active replacement owns the write. The status below is stricter.
    const runtime = useRuntimeStore.getState().nodeRuntime[id];
    if (!ownsProgress() && runtime && ['generating', 'planning', 'queued'].includes(runtime.status)) return;
    const current = latest.data.output;
    const history = uploadVersionInfo(current, initial.output);
    const patch = buildUploadedNodeOutput(
      duration == null ? asset : { ...asset, duration },
      {
        file,
        mimeType: file.type || (modality === 'video' ? 'video/mp4' : modality === 'audio' ? 'audio/mpeg' : undefined),
        prompt: '本地上传: ' + file.name,
      },
    );
    // Only history belongs to the node. The old file's storage identity,
    // cached frames, dimensions, lyrics and generation details do not.
    const output = {
      ...patch,
      ...(modality === 'video' ? { is_draft: false } : {}),
      ...appendedUploadHistory(current, history, patch.versions[0]),
    };
    const saved = await target.save({
      ...uploadNodeFields(initial, latest.data, file.name, history.hasPriorGeneratedVersions, patch.ratio),
      output,
    });
    if (saved && activeUploads.get(id) === token && ownsProgress()) setNodeRuntime(id, { status: 'done', progress: 100, message: '' });
  } catch (error) {
    if (activeUploads.get(id) !== token || !ownsProgress() || !target.canReportError()) return;
    setNodeRuntime(id, {
      status: 'failed', progress: 0, message: error instanceof Error ? error.message : '上传失败',
    });
  } finally {
    if (activeUploads.get(id) === token) activeUploads.delete(id);
  }
}
