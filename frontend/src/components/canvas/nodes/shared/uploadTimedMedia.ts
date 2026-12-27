import { uploadAssetFile } from '@/api';
import { buildUploadedNodeOutput } from '@/api/library';
import { resolveActiveCanvasUploadSpace } from '@/lib/canvasUpload';
import { uploadNodeFields, uploadVersionInfo } from '@/lib/mediaNodeRules';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import type { MediaNodeData } from '@/types/canvas';
import { captureMediaTarget } from './mediaTarget';

// Runtime snapshots are replaced on reconnect. Track the newest local file
// selection independently, including after that upload has completed.
const activeUploads = new Map<string, symbol>();

// The caller validates file types and supplies the optional local audio probe.
// Always merge against the live version list after both asynchronous reads.
export async function uploadTimedMedia(
  id: string, initial: MediaNodeData, file: File,
  probe?: (file: File) => Promise<number | undefined | null>,
) {
  const target = captureMediaTarget(id);
  const video = initial.modality === 'video';
  const { setNodeRuntime } = useRuntimeStore.getState();
  setNodeRuntime(id, {
    status: 'generating', progress: 40, startedAt: new Date().toISOString(), message: video ? '上传视频中...' : '上传音频中...',
  });
  const token = Symbol();
  activeUploads.set(id, token);
  const owner = useRuntimeStore.getState().nodeRuntime[id];
  const ownsProgress = () => owner === useRuntimeStore.getState().nodeRuntime[id];
  try {
    const [asset, duration] = await Promise.all([
      uploadAssetFile(file, resolveActiveCanvasUploadSpace()), probe?.(file),
    ]);
    if (activeUploads.get(id) !== token) return;
    const latest = target.editable();
    if (!latest) return;
    // Reconciliation can replace our transient progress with an idle snapshot.
    // Only an active replacement owns the write. The status below is stricter.
    const runtime = useRuntimeStore.getState().nodeRuntime[id];
    if (!ownsProgress() && runtime && ['generating', 'planning', 'queued'].includes(runtime.status)) return;
    const current = latest.data.output;
    const { curVersions, prevCount, nextVer, hasPriorGeneratedVersions } =
      uploadVersionInfo(current, initial.output);
    const patch = buildUploadedNodeOutput(
      duration == null ? asset : { ...asset, duration },
      {
        file,
        mimeType: file.type || (video ? 'video/mp4' : asset.mime_type || 'audio/mpeg'),
        prompt: '本地上传: ' + file.name,
      },
    );
    const output = {
      ...current,
      ...patch,
      ...(video ? { is_draft: false } : {}),
      active_version: nextVer,
      active_version_id: null,
      versions: [...curVersions, { ...patch.versions[0], version: nextVer }],
      versions_count: Math.max(prevCount, curVersions.length) + 1,
      versions_max_version: nextVer,
    } as MediaNodeData['output'];
    if (video && output) delete output.vendor_task_id;
    if (!video && output && patch.duration === undefined) delete output.duration;
    const saved = await target.save({
      ...uploadNodeFields(initial, latest.data, file.name, hasPriorGeneratedVersions, video ? patch.ratio : undefined),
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
