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
import { IconButton, Kbd, Tooltip } from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { useI18n } from '@/lib/i18n';
import { LAYERS } from '@/lib/layers';
import { validateMediaUploadFile } from '@/lib/mediaTools';
import { findNonOverlappingPosition } from '@/lib/viewportGeometry';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';
import { useTeamStore } from '@/store/useTeamStore';
import type { NodeModality } from '@/types/canvas';

export interface CanvasCreationRailProps {
  getViewportCenter: () => { x: number; y: number };
  onFocusNode?: (nodeId: string) => void;
}

const CREATE_ITEMS: readonly {
  modality: NodeModality;
  labelKey: 'nodeText' | 'nodeImage' | 'nodeVideo' | 'nodeAudio';
  shortcut?: string;
  dotColor: string;
  Icon: typeof ImageIcon;
}[] = [
  {
    modality: 'text',
    labelKey: 'nodeText',
    shortcut: 'T',
    dotColor: 'var(--lm-mod-text)',
    Icon: Type,
  },
  {
    modality: 'image',
    labelKey: 'nodeImage',
    shortcut: 'I',
    dotColor: 'var(--lm-mod-image)',
    Icon: ImageIcon,
  },
  {
    modality: 'video',
    labelKey: 'nodeVideo',
    shortcut: 'V',
    dotColor: 'var(--lm-mod-video)',
    Icon: Video,
  },
  {
    modality: 'audio',
    labelKey: 'nodeAudio',
    dotColor: 'var(--lm-mod-audio)',
    Icon: Music,
  },
];

export const CanvasCreationRail = memo(function CanvasCreationRail({
  getViewportCenter,
  onFocusNode,
}: CanvasCreationRailProps) {
  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const activeSpaceType = useCanvasStore((s) => s.activeSpaceType);
  const activeCanvasTeamId = useCanvasStore(
    (s) => s.canvases.find((c) => c.id === s.activeCanvasId)?.team_id ?? null,
  );
  const storeActiveTeamId = useTeamStore((s) => s.activeTeamId);
  const teams = useTeamStore((s) => s.teams);
  const activeTeamId =
    activeSpaceType === 'team'
      ? activeCanvasTeamId ||
        storeActiveTeamId ||
        teams.find((t) => t.is_default)?.id ||
        teams[0]?.id ||
        null
      : null;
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
    const pos = findNonOverlappingPosition(getViewportCenter(), curNodes, 0);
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

    const baseCenter = getViewportCenter();
    let createdCount = 0;
    for (let i = 0; i < files.length; i += 1) {
      const file = files[i];
      const check = validateMediaUploadFile(file);
      if (!check.ok) {
        showToast(check.error || '不支持的文件格式', 'warning');
        continue;
      }
      try {
        const asset = await uploadAssetApi(file, {
          spaceType: activeSpaceType,
          teamId: activeTeamId,
        });
        const modality: NodeModality = check.modality;
        const curNodes = useCanvasStore.getState().nodes;
        const pos = findNonOverlappingPosition(baseCenter, curNodes, i);
        const cleanTitle = file.name.replace(/\.[^.]+$/, '').slice(0, 40) || '上传素材';
        const nid = addNode(modality, pos, {
          title: cleanTitle,
          executionMode: 'manual',
          params: { is_uploaded: true },
          output: {
            asset_id: asset.id,
            url: asset.url,
            thumbnail_url: asset.thumbnail_url || asset.url,
            mime_type: file.type,
            active_version: 1,
            versions: [
              {
                version: 1,
                prompt: cleanTitle,
                created_at: new Date().toISOString(),
                url: asset.url,
                thumbnail_url: asset.thumbnail_url || asset.url,
                mime_type: file.type,
              },
            ],
          },
        });
        if (nid) {
          setNodeRuntime(nid, { status: 'done', progress: 100 });
          createdCount += 1;
        }
      } catch (err) {
        showToast(err instanceof Error ? err.message : '上传素材失败', 'warning');
      }
    }
    if (createdCount > 0) {
      showToast(`已导入 ${createdCount} 个素材节点`, 'success');
    }
  };

  if (!canEditActiveCanvas) {
    return null;
  }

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
        accept="image/*,video/*,audio/*"
        onChange={(e) => void handleUploadFiles(e)}
        className="hidden"
      />

      <div className="flex flex-col items-center gap-1 rounded-full border border-line-strong/70 bg-elevated/88 p-1.5 shadow-lm-md backdrop-blur-xl">
        {/* Mode Controls */}
        <Tooltip label={locale === 'en' ? 'Select' : '选择工具'} shortcut="Esc" side="right">
          <IconButton
            size="md"
            active={isSelectActive}
            aria-label="选择工具"
            onClick={() => {
              setSpacePanning(false);
              setCanvasToolMode('select');
            }}
          >
            <MousePointer2 className="h-4 w-4 stroke-[1.75]" />
          </IconButton>
        </Tooltip>

        <Tooltip label={locale === 'en' ? 'Hand Pan' : '抓手平移'} shortcut="Space" side="right">
          <IconButton
            size="md"
            active={spacePanning}
            aria-label="抓手平移"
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

        <Tooltip label={locale === 'en' ? 'Upload Media' : '上传本地素材'} shortcut="U" side="right">
          <IconButton
            size="md"
            aria-label="上传本地素材"
            onClick={() => fileInputRef.current?.click()}
          >
            <Upload className="h-4 w-4 stroke-[1.75]" />
          </IconButton>
        </Tooltip>

        <div className="my-1 h-px w-5 bg-line" />

        {/* Annotation, Pin Comment & Asset Library */}
        <Tooltip label={locale === 'en' ? 'Mark for Agent' : '框选批注'} shortcut="A" side="right">
          <IconButton
            size="md"
            active={canvasToolMode === 'annotate'}
            aria-label="框选批注"
            onClick={() => {
              setSpacePanning(false);
              setCanvasToolMode(canvasToolMode === 'annotate' ? 'select' : 'annotate');
            }}
          >
            <PenTool className="h-4 w-4 stroke-[1.75]" />
          </IconButton>
        </Tooltip>

        <Tooltip label={locale === 'en' ? 'Pin Comment' : '添加评论'} shortcut="C" side="right">
          <IconButton
            size="md"
            active={canvasToolMode === 'comment'}
            aria-label="添加评论"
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
          className="lumen-anim-popover-side absolute top-1/2 left-[calc(100%+8px)] w-[196px] -translate-y-1/2 rounded-[10px] border border-line-strong bg-elevated p-1.5 shadow-lm-lg"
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
                  <span
                    style={{ backgroundColor: item.dotColor }}
                    className="h-1.5 w-1.5 rounded-full"
                  />
                  <Icon className="h-3.5 w-3.5" />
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
