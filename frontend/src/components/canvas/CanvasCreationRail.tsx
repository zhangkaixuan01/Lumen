import { localeText } from '@/lib/localeText';
import { creationKeys } from '@/lib/canvasShortcuts';
import { type ChangeEvent, memo, useEffect, useRef, useState } from 'react';
import {
  Hand,
  Image as ImageIcon,
  Layers,
  MessageSquarePlus,
  MousePointer2,
  Music,
  PenTool,
  Type,
  Upload,
  Video,
} from 'lucide-react';
import { uploadAssetApi } from '@/api';
import { buildUploadedNodeOutput } from '@/api/library';
import { IconButton, Kbd, Tooltip } from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { resolveActiveCanvasUploadSpace } from '@/lib/canvasUpload';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import { validateMediaUploadFile } from '@/lib/mediaTools';
import { placeEmptyNode } from '@/lib/viewportGeometry';
import { useCanvasStore } from '@/store/useCanvasStore';
import { getLastCanvasInteractionAt, useRuntimeStore } from '@/store/useRuntimeStore';
import type { NodeModality } from '@/types/canvas';

export interface CanvasCreationRailProps {
  getViewportCenter: () => { x: number; y: number };
  onFocusNode?: (nodeId: string) => void;
}

const CREATE_ITEMS: readonly {
  modality: NodeModality;
  labelKey: 'nodeText' | 'nodeImage' | 'nodeVideo' | 'nodeAudio';
  shortcut?: string;
  Icon: typeof ImageIcon;
}[] = [
  {
    modality: 'text',
    labelKey: 'nodeText',
    shortcut: creationKeys.text,
    Icon: Type,
  },
  {
    modality: 'image',
    labelKey: 'nodeImage',
    shortcut: creationKeys.image,
    Icon: ImageIcon,
  },
  {
    modality: 'video',
    labelKey: 'nodeVideo',
    shortcut: creationKeys.video,
    Icon: Video,
  },
  {
    modality: 'audio',
    shortcut: creationKeys.audio,
    labelKey: 'nodeAudio',
    Icon: Music,
  },
];

export const CanvasCreationRail = memo(function CanvasCreationRail({
  getViewportCenter,
  onFocusNode,
}: CanvasCreationRailProps) {
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const addNode = useCanvasStore((s) => s.addNode);

  const canvasToolMode = useRuntimeStore((s) => s.canvasToolMode);
  const setCanvasToolMode = useRuntimeStore((s) => s.setCanvasToolMode);
  const spacePanning = useRuntimeStore((s) => s.spacePanning);
  const setSpacePanning = useRuntimeStore((s) => s.setSpacePanning);
  const assetDrawerOpen = useRuntimeStore((s) => s.assetDrawerOpen);
  const libraryTab = useRuntimeStore((s) => s.libraryTab);
  const addMenuTick = useRuntimeStore((s) => s.addMenuTick);
  const uploadTriggerTick = useRuntimeStore((s) => s.uploadTriggerTick);
  const setNodeRuntime = useRuntimeStore((s) => s.setNodeRuntime);
  const showToast = useRuntimeStore((s) => s.showToast);

  const { locale, t } = useI18n();

  const [quickAddOpen, setQuickAddOpen] = useState(false);
  const lastAddTickRef = useRef(addMenuTick);
  const lastUploadTickRef = useRef(uploadTriggerTick);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const railRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (addMenuTick !== lastAddTickRef.current) {
      lastAddTickRef.current = addMenuTick;
      if (canEditActiveCanvas) {
        setQuickAddOpen((v) => !v);
      }
    }
  }, [addMenuTick, canEditActiveCanvas]);

  useEffect(() => {
    if (uploadTriggerTick !== lastUploadTickRef.current) {
      lastUploadTickRef.current = uploadTriggerTick;
      if (canEditActiveCanvas) {
        fileInputRef.current?.click();
      }
    }
  }, [uploadTriggerTick, canEditActiveCanvas]);

  useEffect(() => {
    if (!canEditActiveCanvas) {
      setQuickAddOpen(false);
    }
  }, [canEditActiveCanvas]);

  useEscapeLayer(
    quickAddOpen && canEditActiveCanvas,
    () => {
      setQuickAddOpen(false);
      return true;
    },
    LAYERS.INLINE_POPOVER,
  );

  useEffect(() => {
    if (!quickAddOpen) return;
    const onDown = (e: PointerEvent) => {
      const tgt = e.target as Node | null;
      if (tgt && railRef.current && !railRef.current.contains(tgt)) {
        setQuickAddOpen(false);
      }
    };
    window.addEventListener('pointerdown', onDown, true);
    return () => window.removeEventListener('pointerdown', onDown, true);
  }, [quickAddOpen]);

  const handleSpawnModality = (modality: NodeModality) => {
    if (!canEditActiveCanvas) return;
    setQuickAddOpen(false);
    if (canvasToolMode === 'comment') {
      setCanvasToolMode('select');
    }
    setSpacePanning(false);
    const curNodes = useCanvasStore.getState().nodes;
    const pos = placeEmptyNode(getViewportCenter(), curNodes, modality);
    const id = addNode(modality, pos);
    if (id && onFocusNode) {
      onFocusNode(id);
    }
  };

  const handleUploadFiles = async (e: ChangeEvent<HTMLInputElement>) => {
    const files = Array.from(e.target.files ?? []);
    e.target.value = '';
    if (!canEditActiveCanvas || files.length === 0) return;
    setQuickAddOpen(false);

    const originCanvasId = useCanvasStore.getState().activeCanvasId;
    const baseCenter = getViewportCenter();
    const startedAt = Date.now();
    const createdIds: string[] = [];
    for (let i = 0; i < files.length; i += 1) {
      if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
      const file = files[i];
      const check = validateMediaUploadFile(file);
      if (!check.ok) {
        showToast(check.error || '不支持的文件格式', 'warning');
        continue;
      }
      try {
        const asset = await uploadAssetApi(file, { ...resolveActiveCanvasUploadSpace(), nodeModality: check.modality });
        if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
        const modality: NodeModality = check.modality;
        const cleanTitle = file.name.replace(/\.[^.]+$/, '').slice(0, 40) || '上传素材';
        const nid = addNode(modality, baseCenter, {
          title: cleanTitle,
          executionMode: 'manual',
          params: { is_uploaded: true, source: 'upload' },
          output: buildUploadedNodeOutput(asset, {
            file,
            mimeType: file.type || undefined,
            prompt: cleanTitle,
          }),
        });
        if (nid) {
          setNodeRuntime(nid, { status: 'done', progress: 100 });
          createdIds.push(nid);
        }
      } catch (err) {
        if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
        showToast(err instanceof Error ? err.message : '上传素材失败', 'warning');
      }
    }
    if (originCanvasId && useCanvasStore.getState().activeCanvasId !== originCanvasId) return;
    if (createdIds.length > 0) {
      // A partial import must not replace the actionable file error with success.
      if (createdIds.length === files.length) {
        showToast(`已导入 ${createdIds.length} 个素材节点`, 'success');
      }
      const runtime = useRuntimeStore.getState();
      if (
        createdIds.length > 1 &&
        runtime.canvasToolMode === 'select' &&
        !runtime.localEditingNodeId &&
        getLastCanvasInteractionAt() <= startedAt
      ) {
        runtime.requestViewportFocus({ nodeIds: createdIds, ts: Date.now() });
      }
    }
  };

  if (!canEditActiveCanvas) {
    return null;
  }

  const selectLabel = localeText(locale, '选择工具', '選擇工具', 'Select');
  const handLabel = localeText(locale, '抓手平移', '抓手平移', 'Hand Pan');
  const uploadLabel = localeText(locale, '上传本地素材', '上傳本機素材', 'Upload Media');
  const annotationLabel = localeText(locale, '框选批注', '框選批註', 'Mark for Agent');
  const commentLabel = localeText(locale, '添加评论', '新增評論', 'Team comment');
  const isSelectActive = canvasToolMode === 'select' && !spacePanning;

  return (
    <div
      ref={railRef}
      data-creation-rail="true"
      style={{ zIndex: quickAddOpen ? LAYERS.INLINE_POPOVER : LAYERS.CANVAS_CHROME }}
      className="pointer-events-auto absolute top-1/2 left-3 -translate-y-1/2 select-none"
    >
      <input
        ref={fileInputRef}
        type="file"
        multiple
        accept="image/*,video/*,audio/*,.txt,.md,.csv,.json"
        onChange={(e) => void handleUploadFiles(e)}
        className="hidden"
      />

      <div className="lumen-creation-tools flex flex-col items-center gap-1 rounded-full border border-line-strong/70 lm-floating-tools p-1.5">
        {/* Mode Controls */}
        <Tooltip label={selectLabel} shortcut="Esc" side="right">
          <IconButton
            size="md"
            active={isSelectActive}
            aria-pressed={isSelectActive}
            aria-label={selectLabel}
            onClick={() => {
              setSpacePanning(false);
              setCanvasToolMode('select');
            }}
          >
            <MousePointer2 className="h-4 w-4 stroke-[1.75]" />
          </IconButton>
        </Tooltip>

        <Tooltip label={handLabel} shortcut="Space" side="right">
          <IconButton
            size="md"
            active={spacePanning}
            aria-pressed={spacePanning}
            aria-label={handLabel}
            onClick={() => {
              setCanvasToolMode('select');
              setSpacePanning(!spacePanning);
            }}
          >
            <Hand className="h-4 w-4 stroke-[1.75]" />
          </IconButton>
        </Tooltip>

        <div className="my-1 h-px w-5 bg-line" />

        {/* Modality Creation */}
        {CREATE_ITEMS.map((item) => {
          const Icon = item.Icon;
          const label = t.canvas[item.labelKey];
          return (
            <Tooltip key={item.modality} label={label} shortcut={item.shortcut} side="right">
              <IconButton
                size="md"
                aria-label={label}
                onClick={() => handleSpawnModality(item.modality)}
              >
                <Icon className="h-4 w-4 stroke-[1.75]" />
              </IconButton>
            </Tooltip>
          );
        })}

        <Tooltip label={uploadLabel} shortcut="U" side="right">
          <IconButton
            size="md"
            aria-label={uploadLabel}
            onClick={() => fileInputRef.current?.click()}
          >
            <Upload className="h-4 w-4 stroke-[1.75]" />
          </IconButton>
        </Tooltip>

        <div className="my-1 h-px w-5 bg-line" />

        {/* Annotation, Pin Comment & Asset Library */}
        <Tooltip label={annotationLabel} shortcut="A" side="right">
          <IconButton
            size="md"
            active={!spacePanning && canvasToolMode === 'annotate'}
            aria-pressed={!spacePanning && canvasToolMode === 'annotate'}
            aria-label={annotationLabel}
            onClick={() => {
              setSpacePanning(false);
              setCanvasToolMode(canvasToolMode === 'annotate' ? 'select' : 'annotate');
            }}
          >
            <PenTool className="h-4 w-4 stroke-[1.75]" />
          </IconButton>
        </Tooltip>

        <Tooltip label={commentLabel} shortcut="C" side="right">
          <IconButton
            size="md"
            active={!spacePanning && canvasToolMode === 'comment'}
            aria-pressed={!spacePanning && canvasToolMode === 'comment'}
            aria-label={commentLabel}
            onClick={() => {
              setSpacePanning(false);
              setCanvasToolMode(canvasToolMode === 'comment' ? 'select' : 'comment');
            }}
          >
            <MessageSquarePlus className="h-4 w-4 stroke-[1.75]" />
          </IconButton>
        </Tooltip>

        <Tooltip label={t.canvas.assets} shortcut="L" side="right">
          <IconButton
            size="md"
            data-library-trigger="true"
            active={assetDrawerOpen && libraryTab === 'assets'}
            aria-label={t.canvas.assets}
            onClick={() => {
              const rt = useRuntimeStore.getState();
              if (rt.assetDrawerOpen && rt.libraryTab === 'assets') {
                rt.setAssetDrawerOpen(false);
              } else {
                rt.openLibraryDrawer(true, 'assets');
              }
            }}
          >
            <Layers className="h-4 w-4 stroke-[1.75]" />
          </IconButton>
        </Tooltip>
      </div>

      {/* Quick-Create Popover triggered by 'N' shortcut */}
      {quickAddOpen && (
        <div
          style={{ zIndex: LAYERS.INLINE_POPOVER }}
          className="lumen-anim-popover-side absolute top-1/2 left-[calc(100%+8px)] max-h-[calc(var(--lumen-stage-h,100vh)-72px)] overflow-y-auto w-[196px] -translate-y-1/2 rounded-[10px] border border-line-strong bg-elevated p-1.5 shadow-lm-lg"
        >
          <div className="px-2 py-1 text-[11px] font-medium text-fg-faint">
            {locale === 'en' ? 'Create Node' : '新建节点'}
          </div>
          {CREATE_ITEMS.map((item) => {
            const Icon = item.Icon;
            return (
              <button
                key={item.modality}
                type="button"
                onClick={() => handleSpawnModality(item.modality)}
                className="flex h-8 w-full items-center justify-between gap-2 rounded-[7px] px-2 text-[13px] text-fg-muted hover:bg-hover hover:text-fg cursor-pointer"
              >
                <span className="inline-flex items-center gap-2">
                  <Icon className="h-3.5 w-3.5 shrink-0" strokeWidth={1.75} />
                  <span>{t.canvas[item.labelKey]}</span>
                </span>
                {item.shortcut && <Kbd>{item.shortcut}</Kbd>}
              </button>
            );
          })}
          <div className="my-1 h-px bg-line" />
          <button
            type="button"
            onClick={() => fileInputRef.current?.click()}
            className="flex h-8 w-full items-center justify-between gap-2 rounded-[7px] px-2 text-[13px] text-fg-muted hover:bg-hover hover:text-fg cursor-pointer"
          >
            <span className="inline-flex items-center gap-2">
              <Upload className="h-3.5 w-3.5" />
              <span>{locale === 'en' ? 'Upload Media' : '导入本地素材'}</span>
            </span>
            <Kbd>U</Kbd>
          </button>
        </div>
      )}
    </div>
  );
});
