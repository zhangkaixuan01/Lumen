import { memo } from 'react';
import { Layers, Loader2, MapPin, Palette, RotateCcw, X } from 'lucide-react';
import { getModalityIcon } from '@/components/chat/chatHelpers';
import type { LumenNode, NodeModality, SelectedStyleRef } from '@/types/canvas';

export interface UploadedAssetPayload {
  id: string;
  media_type?: string;
  title?: string;
  url: string;
  thumbnail_url: string;
}

export interface AttachedComposerFile {
  id: string;
  file: File;
  modality: NodeModality;
  previewUrl: string;
  status: 'uploading' | 'done' | 'error';
  uploadedAsset?: UploadedAssetPayload;
  error?: string;
}

export interface ComposerAttachmentStripProps {
  effectiveRefIds: string[];
  selectedCanvasIds: string[];
  composerRefNodeIds: string[];
  nodesById: Map<string, LumenNode>;
  attachedFiles: AttachedComposerFile[];
  styleRefs?: SelectedStyleRef[];
  pointAnchor?: { x: number; y: number } | null;
  disabled?: boolean;
  onFocusNode: (nodeId: string) => void;
  onRemoveRefChip: (nodeId: string) => void;
  onRemoveStyleRef?: (styleId: string) => void;
  onRetryFile: (fileId: string) => void;
  onRemoveFile: (fileId: string) => void;
  onClearPointAnchor?: () => void;
  className?: string;
}

export const ComposerAttachmentStrip = memo(function ComposerAttachmentStrip({
  effectiveRefIds,
  selectedCanvasIds,
  composerRefNodeIds,
  nodesById,
  attachedFiles,
  styleRefs,
  pointAnchor,
  disabled = false,
  onFocusNode,
  onRemoveRefChip,
  onRemoveStyleRef,
  onRetryFile,
  onRemoveFile,
  onClearPointAnchor,
  className,
}: ComposerAttachmentStripProps) {
  if (
    effectiveRefIds.length === 0 &&
    attachedFiles.length === 0 &&
    (!styleRefs || styleRefs.length === 0) &&
    !pointAnchor
  ) {
    return null;
  }

  return (
    <div className={`flex flex-wrap items-center gap-1.5 pb-0.5 ${className ?? ''}`}>
      {/* Per-Turn Style / Media Format Reference Pills */}
      {styleRefs?.map((sref) => (
        <div
          key={sref.style_id}
          title={`本轮${sref.kind === 'format' ? '媒介规范' : '风格'}参考：${sref.title}${sref.default_ratio ? ` (${sref.default_ratio})` : ''}`}
          className={`inline-flex h-7 items-center gap-1.5 rounded-[6px] border border-accent/35 bg-accent-soft/75 pr-1.5 pl-2 text-[12px] font-medium text-accent ${
            disabled ? 'opacity-65' : ''
          }`}
        >
          <Palette className="h-3 w-3 shrink-0 text-accent" strokeWidth={1.75} />
          <span className="max-w-[144px] truncate">{sref.title}</span>
          {onRemoveStyleRef && (
            <button
              type="button"
              disabled={disabled}
              title="移除该本轮风格参考"
              aria-label={`移除风格参考 ${sref.title}`}
              onClick={() => onRemoveStyleRef(sref.style_id)}
              className="inline-flex h-4 w-4 items-center justify-center rounded-[4px] text-accent/80 transition-colors hover:bg-accent/15 hover:text-accent disabled:pointer-events-none disabled:opacity-45 cursor-pointer"
            >
              <X className="h-3 w-3" strokeWidth={1.75} />
            </button>
          )}
        </div>
      ))}
      {/* Point-and-Mark Coordinate Anchor Chip */}
      {pointAnchor && (
        <div
          title={`画布生成锚点 (${Math.round(pointAnchor.x)}, ${Math.round(pointAnchor.y)})`}
          className="inline-flex h-7 items-center gap-1.5 rounded-[6px] border border-accent/35 bg-accent-soft pr-1.5 pl-2 text-[12px] font-medium text-fg tabular-nums"
        >
          <MapPin className="h-3 w-3 shrink-0 text-accent" strokeWidth={1.75} />
          <span>
            坐标锚点 ({Math.round(pointAnchor.x)}, {Math.round(pointAnchor.y)})
          </span>
          {onClearPointAnchor && (
            <button
              type="button"
              disabled={disabled}
              title="移除坐标锚点"
              onClick={onClearPointAnchor}
              className="inline-flex h-4 w-4 items-center justify-center rounded-[4px] text-fg-muted transition-colors hover:bg-hover hover:text-fg disabled:pointer-events-none disabled:opacity-45 cursor-pointer"
            >
              <X className="h-3 w-3" strokeWidth={1.75} />
            </button>
          )}
        </div>
      )}

      {/* Canvas Reference Chips */}
      {effectiveRefIds.map((rid) => {
        const rn = nodesById.get(rid);
        if (!rn) return null;
        const isSelectedOnly =
          selectedCanvasIds.includes(rid) && !composerRefNodeIds.includes(rid);
        if (rn.type === 'groupNode') {
          return (
            <div
              key={rid}
              title={`${rn.data.title}${isSelectedOnly ? '（当前画布已选中）' : ''}`}
              className={`group/rref relative inline-flex h-7 items-center gap-1.5 rounded-[6px] border bg-control pr-1.5 pl-2 text-[12px] font-medium text-fg ${
                isSelectedOnly ? 'border-accent/45 ring-1 ring-accent-ring' : 'border-line'
              }`}
            >
              <button
                type="button"
                onClick={() => onFocusNode(rid)}
                className="inline-flex min-w-0 items-center gap-1.5 cursor-pointer"
              >
                <Layers className="h-3.5 w-3.5 shrink-0 text-fg-muted" strokeWidth={1.75} />
                <span className="max-w-[96px] truncate">{rn.data.title}</span>
              </button>
              <button
                type="button"
                disabled={disabled}
                title="从本次提问移除"
                onClick={() => onRemoveRefChip(rid)}
                className="inline-flex h-4 w-4 items-center justify-center rounded-[4px] text-fg-muted transition-colors hover:bg-hover hover:text-fg disabled:pointer-events-none disabled:opacity-45 cursor-pointer"
              >
                <X className="h-3 w-3" strokeWidth={1.75} />
              </button>
            </div>
          );
        }

        const thumb = rn.data.output?.thumbnail_url || rn.data.output?.url || '';
        const RIcon = getModalityIcon(rn.data.modality);
        const hasImg =
          (rn.data.modality === 'image' || rn.data.modality === 'video') && Boolean(thumb);

        return (
          <div
            key={rid}
            title={`${rn.data.title}${isSelectedOnly ? '（当前画布已选中）' : ''}`}
            className="group/rref relative"
          >
            <div
              onClick={() => onFocusNode(rid)}
              className={`relative flex h-9 w-9 items-center justify-center overflow-hidden rounded-[8px] border bg-control transition-colors cursor-pointer ${
                isSelectedOnly
                  ? 'border-accent ring-1 ring-accent-ring'
                  : 'border-line hover:border-line-strong'
              }`}
            >
              {hasImg ? (
                rn.data.modality === 'video' &&
                !thumb.match(/\.(png|jpe?g|webp|gif|svg)(\?|$)/i) ? (
                  <video
                    src={thumb}
                    muted
                    playsInline
                    preload="metadata"
                    className="h-full w-full object-cover"
                  />
                ) : (
                  <img
                    src={thumb}
                    alt={rn.data.title}
                    className="h-full w-full object-cover"
                  />
                )
              ) : (
                <RIcon className="h-4 w-4 text-fg-muted" strokeWidth={1.75} />
              )}
            </div>
            <button
              type="button"
              disabled={disabled}
              title="从本次提问移除"
              onClick={() => onRemoveRefChip(rid)}
              className="absolute -top-1.5 -right-1.5 flex h-4 w-4 items-center justify-center rounded-full border border-line-strong bg-elevated text-fg-muted opacity-0 shadow-lm-sm transition-opacity group-hover/rref:opacity-100 hover:bg-control hover:text-fg disabled:pointer-events-none disabled:opacity-45 group-hover/rref:disabled:opacity-45 cursor-pointer"
            >
              <X className="h-2.5 w-2.5" strokeWidth={2} />
            </button>
          </div>
        );
      })}

      {/* Local Upload-on-Add File Thumbnails */}
      {attachedFiles.map((item) => {
        const FIcon = getModalityIcon(item.modality);
        const isVisual = item.modality === 'image' || item.modality === 'video';

        return (
          <div
            key={item.id}
            title={
              item.status === 'error'
                ? `${item.file.name} — ${item.error || '上传失败，点击重试'}`
                : item.status === 'uploading'
                  ? `${item.file.name}（后台上传中...）`
                  : item.file.name
            }
            className="group/fref relative"
          >
            <div
              className={`relative flex h-9 w-9 items-center justify-center overflow-hidden rounded-[8px] border bg-control ${
                item.status === 'error'
                  ? 'border-danger ring-1 ring-danger/25'
                  : 'border-line'
              }`}
            >
              {isVisual && item.previewUrl ? (
                item.modality === 'video' ? (
                  <video
                    src={item.previewUrl}
                    muted
                    playsInline
                    preload="metadata"
                    className="h-full w-full object-cover"
                  />
                ) : (
                  <img
                    src={item.previewUrl}
                    alt={item.file.name}
                    className="h-full w-full object-cover"
                  />
                )
              ) : (
                <FIcon className="h-4 w-4 text-fg-muted" strokeWidth={1.75} />
              )}

              {item.status === 'uploading' && (
                <div className="absolute inset-0 flex items-center justify-center bg-scrim">
                  <Loader2 className="h-3.5 w-3.5 animate-spin text-white" />
                </div>
              )}

              {item.status === 'error' && (
                <button
                  type="button"
                  disabled={disabled}
                  title={item.error ? `${item.error}（点击重试）` : '上传失败，点击重试'}
                  onClick={() => onRetryFile(item.id)}
                  className="absolute inset-0 flex items-center justify-center bg-danger/85 text-white transition-opacity hover:opacity-95 disabled:pointer-events-none disabled:opacity-45 cursor-pointer"
                >
                  <RotateCcw className="h-3.5 w-3.5" strokeWidth={1.75} />
                </button>
              )}
            </div>

            <button
              type="button"
              disabled={disabled}
              title="移除该附件"
              onClick={() => onRemoveFile(item.id)}
              className="absolute -top-1.5 -right-1.5 flex h-4 w-4 items-center justify-center rounded-full border border-line-strong bg-elevated text-fg-muted opacity-0 shadow-lm-sm transition-opacity group-hover/fref:opacity-100 hover:bg-control hover:text-fg disabled:pointer-events-none disabled:opacity-45 group-hover/fref:disabled:opacity-45 cursor-pointer"
            >
              <X className="h-2.5 w-2.5" strokeWidth={2} />
            </button>
          </div>
        );
      })}
    </div>
  );
});
