import { useModalFocus } from '@/hooks/useDialogFocus';
import { navigateSegments } from '@/components/ui/Controls';
import { ImageStudioPlan, imageFileBase } from './ImageStudioPlan';
import { exportGrid, gridExportMessage, type GridExport } from './gridExport';
import { StudioSourceNotice, useStudioSource } from './studioSource';
import { connectDerivedProvenanceEdge, submitStudioNode, type StudioOperation, markStudioResultDone, useStudioOperation } from './studioActions';
import {
  type PointerEvent as ReactPointerEvent,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { createPortal } from 'react-dom';
import {
  AlertCircle,
  Camera,
  Crop,
  Eraser,
  Eye,
  EyeOff,
  Grid,
  Image as ImageIcon,
  Layers,
  Maximize,
  Maximize2,
  Paintbrush,
  RotateCcw,
  Sparkles,
  Sun,
  Trash2,
  Wand2,
  X,
} from 'lucide-react';
import {
  Badge,
  Button,
  Chip,
  HelpTip,
  IconButton,
  Input,
  SegmentedControl,
  type SegmentedOption,
  Slider,
  Switch,
  Textarea,
} from '@/components/ui';
import {
  clampImageResolutionForModel,
  getMissingProviderHintForNodeModel,
  getShortNodeModelLabel,
  IMAGE_MODELS,
  isDashScopeImageModel,
  isNodeModelProviderConfigured,
  isQwenImage30ProModel,
  isSeedream50FlashModel,
  isSeedream50ProModel,
  isWan27ImageProModel,
  resolveCanonicalNodeModel,
} from '@/config/models';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { usePresence } from '@/hooks/usePresence';
import { uploadAssetFile } from '@/lib/api';
import { resolveActiveCanvasUploadSpace } from '@/lib/canvasUpload';
import { LAYERS } from '@/lib/layers';
import {
  compositeMaskOverlayToFile,
  cropImageToFile,
  exportBinaryMaskAndBboxFromCanvas,
  loadImageElement,
  relightImageToFile,
  resizeImageToFile,
  splitGridImageToFiles,
} from '@/lib/mediaTools';
import { placeImageCopy } from './imageCopy';
import { useCanvasStore } from '@/store/useCanvasStore';
import { type ImageStudioTool, useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenMediaNode, LumenNode, NodeVersionItem } from '@/types/canvas';

const EMPTY_NODES: LumenNode[] = [];
const MAX_MASK_SIDE = 1280;
const MAX_UNDO_STEPS = 15;
const SEEDREAM_55_MODEL_ID = 'volcengine:doubao-seedream-5-5-261028';
const WAN_27_IMAGE_PRO_MODEL_ID = 'dashscope:wan2.7-image-pro';
const ARK_CUTOUT_EXCLUSIVE_HINT =
  '透明抠图与图层拆分为火山 Seedream 5.5 专属能力，请先配置火山方舟 API Key';

type StudioToolId = ImageStudioTool | 'outpaint';
type OutpaintRatioPreset = '16:9' | '9:16' | '1:1' | '4:3' | '3:4' | '21:9';
type StudioOutputSize = '2K' | '4K';

const OUTPAINT_RATIO_PRESETS: readonly OutpaintRatioPreset[] = [
  '16:9',
  '9:16',
  '1:1',
  '4:3',
  '3:4',
  '21:9',
] as const;

const OUTPAINT_DEFAULT_PROMPT =
  '自然无缝向外延展画面环境与背景，保持透视、光影色温与画风材质浑然一体';

const STUDIO_TOOL_OPTIONS: SegmentedOption<StudioToolId>[] = [
  { value: 'crop', label: '裁剪', icon: <Crop className="h-3.5 w-3.5" /> },
  { value: 'outpaint', label: '扩图', icon: <Maximize2 className="h-3.5 w-3.5" /> },
  { value: 'split', label: '宫格切分', icon: <Grid className="h-3.5 w-3.5" /> },
  { value: 'cutout', label: '抠图拆层', icon: <Layers className="h-3.5 w-3.5" /> },
  { value: 'relight', label: '打光', icon: <Sun className="h-3.5 w-3.5" /> },
  { value: 'inpaint', label: '局部重绘', icon: <Wand2 className="h-3.5 w-3.5" /> },
  { value: 'erase', label: '擦除', icon: <Eraser className="h-3.5 w-3.5" /> },
  { value: 'annotate', label: '标注', icon: <Paintbrush className="h-3.5 w-3.5" /> },
  { value: 'angle', label: '多角度', icon: <Camera className="h-3.5 w-3.5" /> },
  { value: 'resize', label: '调整像素', icon: <Maximize className="h-3.5 w-3.5" /> },
];

const ANNOTATE_SWATCHES = ['#ffffff', '#e5675f', '#4cb88a', '#6fa0e0', '#e0a84b'] as const;

const STUDIO_CANONICAL_RATIOS: Array<[string, number]> = [
  ['1:1', 1],
  ['16:9', 16 / 9],
  ['9:16', 9 / 16],
  ['4:3', 4 / 3],
  ['3:4', 3 / 4],
  ['4:5', 4 / 5],
  ['3:2', 3 / 2],
  ['2:3', 2 / 3],
  ['21:9', 21 / 9],
];

function parseAspectRatioNumber(ratioStr: string): number {
  const [rw, rh] = ratioStr.split(':').map(Number);
  if (!Number.isFinite(rw) || !Number.isFinite(rh) || rw <= 0 || rh <= 0) return 16 / 9;
  return rw / rh;
}

function computeAspectCropRect(
  preset: string,
  imgW: number,
  imgH: number,
): { x: number; y: number; w: number; h: number } {
  if (preset === 'free') {
    return { x: 0.1, y: 0.1, w: 0.8, h: 0.8 };
  }
  const [rw, rh] = preset.split(':').map(Number);
  if (!Number.isFinite(rw) || !Number.isFinite(rh) || rw <= 0 || rh <= 0) {
    return { x: 0.1, y: 0.1, w: 0.8, h: 0.8 };
  }
  const desired = rw / rh;
  const safeW = Math.max(1, imgW);
  const safeH = Math.max(1, imgH);
  const imgAspect = safeW / safeH;
  if (imgAspect >= desired) {
    const ch = 0.9;
    const cw = Math.max(0.05, Math.min(1, ch * (desired / imgAspect)));
    return { x: (1 - cw) / 2, y: (1 - ch) / 2, w: cw, h: ch };
  }
  const cw = 0.9;
  const ch = Math.max(0.05, Math.min(1, cw * (imgAspect / desired)));
  return { x: (1 - cw) / 2, y: (1 - ch) / 2, w: cw, h: ch };
}

function resolveKnownNodeImageDims(
  targetNode: LumenMediaNode | null | undefined,
  imgEl: HTMLImageElement | null,
  expectedUrl?: string,
): { w: number; h: number; known: boolean } {
  const out = targetNode?.data.output;
  if (out) {
    const activeVerNum = out.active_version ?? 1;
    const ver = out.versions?.find((v) => v.version === activeVerNum) as
      | (NodeVersionItem & { width?: unknown; height?: unknown })
      | undefined;
    const vw = Number(ver?.width ?? 0);
    const vh = Number(ver?.height ?? 0);
    if (Number.isFinite(vw) && Number.isFinite(vh) && vw > 0 && vh > 0) {
      return { w: Math.round(vw), h: Math.round(vh), known: true };
    }
    const ow = Number(out.width ?? 0);
    const oh = Number(out.height ?? 0);
    if (Number.isFinite(ow) && Number.isFinite(oh) && ow > 0 && oh > 0) {
      return { w: Math.round(ow), h: Math.round(oh), known: true };
    }
  }
  if (
    imgEl &&
    imgEl.complete &&
    imgEl.naturalWidth > 0 &&
    imgEl.naturalHeight > 0 &&
    (!expectedUrl ||
      imgEl.getAttribute('src') === expectedUrl ||
      imgEl.currentSrc === expectedUrl)
  ) {
    return {
      w: Math.round(imgEl.naturalWidth),
      h: Math.round(imgEl.naturalHeight),
      known: true,
    };
  }
  return { w: 1024, h: 1024, known: false };
}

function isStudioRefModelCappedAt2K(rawModel?: unknown): boolean {
  return (
    isWan27ImageProModel(rawModel) ||
    isQwenImage30ProModel(rawModel) ||
    isDashScopeImageModel(rawModel) ||
    isSeedream50ProModel(rawModel) ||
    isSeedream50FlashModel(rawModel)
  );
}

function computeDefaultOutpaintScale(
  srcW: number,
  srcH: number,
  targetRatio: OutpaintRatioPreset,
): number {
  const srcAspect = Math.max(1, srcW) / Math.max(1, srcH);
  const targetAspect = parseAspectRatioNumber(targetRatio);
  return Math.abs(Math.log(srcAspect / targetAspect)) < 0.14 ? 0.72 : 0.88;
}

function computeOutpaintFrameGeometry(
  srcW: number,
  srcH: number,
  targetRatio: OutpaintRatioPreset,
  scale: number,
  posX: number,
  posY: number,
): {
  canvasW: number;
  canvasH: number;
  innerX: number;
  innerY: number;
  innerW: number;
  innerH: number;
  targetAspect: number;
} {
  const targetAspect = parseAspectRatioNumber(targetRatio);
  const MAX_SIDE = 1536;
  const canvasW =
    targetAspect >= 1
      ? MAX_SIDE
      : Math.max(256, Math.round((MAX_SIDE * targetAspect) / 8) * 8);
  const canvasH =
    targetAspect >= 1
      ? Math.max(256, Math.round(MAX_SIDE / targetAspect / 8) * 8)
      : MAX_SIDE;

  const safeSrcW = Math.max(1, srcW);
  const safeSrcH = Math.max(1, srcH);
  const srcAspect = safeSrcW / safeSrcH;

  const maxFitW = srcAspect >= targetAspect ? canvasW : canvasH * srcAspect;
  const maxFitH = srcAspect >= targetAspect ? canvasW / srcAspect : canvasH;
  const clampedScale = Math.max(0.35, Math.min(0.92, scale));

  const innerW = Math.max(64, Math.min(canvasW - 16, Math.round(maxFitW * clampedScale)));
  const innerH = Math.max(64, Math.min(canvasH - 16, Math.round(maxFitH * clampedScale)));
  const clampedPosX = Math.max(0, Math.min(1, posX));
  const clampedPosY = Math.max(0, Math.min(1, posY));
  const innerX = Math.round((canvasW - innerW) * clampedPosX);
  const innerY = Math.round((canvasH - innerH) * clampedPosY);

  return {
    canvasW,
    canvasH,
    innerX,
    innerY,
    innerW,
    innerH,
    targetAspect,
  };
}

function canvasToPngFileLocal(canvas: HTMLCanvasElement, filename: string): Promise<File> {
  return new Promise((resolve, reject) => {
    canvas.toBlob((blob) => {
      if (!blob) {
        reject(new Error('生成扩图画布图像失败'));
        return;
      }
      resolve(
        new File([blob], filename.endsWith('.png') ? filename : `${filename}.png`, {
          type: 'image/png',
        }),
      );
    }, 'image/png');
  });
}

async function renderOutpaintPaddedBaseAndMaskFiles(
  imageUrl: string,
  targetRatio: OutpaintRatioPreset,
  scale: number,
  posX: number,
  posY: number,
  filePrefix: string,
): Promise<{
  paddedBaseFile: File;
  outpaintMaskFile: File;
  canvasW: number;
  canvasH: number;
}> {
  const img = await loadImageElement(imageUrl);
  const natW = Math.max(1, img.naturalWidth || img.width || 1024);
  const natH = Math.max(1, img.naturalHeight || img.height || 1024);
  const { canvasW, canvasH, innerX, innerY, innerW, innerH } = computeOutpaintFrameGeometry(
    natW,
    natH,
    targetRatio,
    scale,
    posX,
    posY,
  );

  // 1. Edge-clamped blurred-fill padded base PNG (NEVER black bars!)
  const baseCanvas = document.createElement('canvas');
  baseCanvas.width = canvasW;
  baseCanvas.height = canvasH;
  const bctx = baseCanvas.getContext('2d');
  if (!bctx) throw new Error('浏览器不支持 2D Canvas');

  bctx.drawImage(img, 0, 0, natW, natH, 0, 0, canvasW, canvasH);

  bctx.save();
  bctx.filter = 'blur(42px)';
  bctx.drawImage(img, 0, 0, natW, natH, -72, -72, canvasW + 144, canvasH + 144);
  bctx.restore();

  const edgeStripW = Math.max(1, Math.round(natW * 0.06));
  const edgeStripH = Math.max(1, Math.round(natH * 0.06));
  bctx.save();
  bctx.filter = 'blur(20px)';
  if (innerX > 0) {
    bctx.drawImage(img, 0, 0, edgeStripW, natH, -24, innerY - 16, innerX + 36, innerH + 32);
  }
  if (innerX + innerW < canvasW) {
    bctx.drawImage(
      img,
      natW - edgeStripW,
      0,
      edgeStripW,
      natH,
      innerX + innerW - 12,
      innerY - 16,
      canvasW - (innerX + innerW) + 36,
      innerH + 32,
    );
  }
  if (innerY > 0) {
    bctx.drawImage(img, 0, 0, natW, edgeStripH, innerX - 16, -24, innerW + 32, innerY + 36);
  }
  if (innerY + innerH < canvasH) {
    bctx.drawImage(
      img,
      0,
      natH - edgeStripH,
      natW,
      edgeStripH,
      innerX - 16,
      innerY + innerH - 12,
      innerW + 32,
      canvasH - (innerY + innerH) + 36,
    );
  }
  bctx.restore();

  bctx.filter = 'none';
  bctx.drawImage(img, 0, 0, natW, natH, innerX, innerY, innerW, innerH);

  // 2. Matching target-aspect binary outpaint mask PNG
  // Inner original rect = #000000 black (preserve 100%), outer expansion region = #FFFFFF white (generate)
  const maskCanvas = document.createElement('canvas');
  maskCanvas.width = canvasW;
  maskCanvas.height = canvasH;
  const mctx = maskCanvas.getContext('2d');
  if (!mctx) throw new Error('浏览器不支持 2D Canvas');
  mctx.fillStyle = '#FFFFFF';
  mctx.fillRect(0, 0, canvasW, canvasH);
  mctx.fillStyle = '#000000';
  mctx.fillRect(innerX, innerY, innerW, innerH);

  const [paddedBaseFile, outpaintMaskFile] = await Promise.all([
    canvasToPngFileLocal(baseCanvas, `${filePrefix}_outpaint_base.png`),
    canvasToPngFileLocal(maskCanvas, `${filePrefix}_outpaint_mask.png`),
  ]);

  return {
    paddedBaseFile,
    outpaintMaskFile,
    canvasW,
    canvasH,
  };
}

function inferCanonicalImageRatio(width?: number | null, height?: number | null): string | null {
  const w = Number(width);
  const h = Number(height);
  if (!Number.isFinite(w) || !Number.isFinite(h) || w <= 0 || h <= 0) return null;
  const ar = w / h;
  let best = '1:1';
  let bestDist = Number.POSITIVE_INFINITY;
  for (const [label, targetAr] of STUDIO_CANONICAL_RATIOS) {
    const dist = Math.abs(Math.log(ar / targetAr));
    if (dist < bestDist) {
      bestDist = dist;
      best = label;
    }
  }
  return best;
}

async function measureImageFileDimensions(
  file: File,
): Promise<{ w: number; h: number } | null> {
  if (typeof createImageBitmap === 'function') {
    try {
      const bmp = await createImageBitmap(file);
      const w = Math.round(bmp.width);
      const h = Math.round(bmp.height);
      bmp.close?.();
      if (w > 0 && h > 0) {
        return { w, h };
      }
    } catch {
      // Fall back to HTMLImageElement decode below
    }
  }
  if (typeof Image === 'undefined' || typeof URL === 'undefined' || !URL.createObjectURL) {
    return null;
  }
  const objUrl = URL.createObjectURL(file);
  try {
    const dims = await new Promise<{ w: number; h: number } | null>((resolve) => {
      const img = new Image();
      img.onload = () => {
        const w = Math.round(img.naturalWidth || img.width || 0);
        const h = Math.round(img.naturalHeight || img.height || 0);
        resolve(w > 0 && h > 0 ? { w, h } : null);
      };
      img.onerror = () => resolve(null);
      img.src = objUrl;
    });
    return dims;
  } finally {
    URL.revokeObjectURL(objUrl);
  }
}

function buildCleanStudioBaseParams(
  rawParams?: Record<string, unknown> | null,
  targetModel?: string,
  sourceRatio?: string | null,
): Record<string, unknown> {
  const next: Record<string, unknown> = {
    ...(rawParams ?? {}),
    is_uploaded: false,
  };
  delete next.source;
  delete next.layer_decomposition;
  delete next.layer_decomposition_options;
  delete next.mask_url;
  delete next.mask_bbox_pct;
  delete next._ephemeral_inpaint;
  delete next.reference_image_url;
  delete next.image_url;
  delete next.annotated_ref_url;
  delete next.studio_mode;
  delete next.image_process_mode;
  delete next.studio_action;
  delete next.action;
  delete next.cutout;
  delete next.max_images;
  delete next.layer_max_images;
  delete next.text_recognition;
  delete next.optimize_prompt_options;
  delete next.optimize_prompt_mode;
  delete next.sequential_image_generation;
  delete next.sequential_image_generation_options;
  delete next.enable_sequential;
  delete next.sequential_count;
  delete next.n;
  delete next.image_count;
  delete next.num_images;
  if (typeof sourceRatio === 'string' && sourceRatio.trim().length > 0) {
    next.ratio = sourceRatio.trim();
    delete next.aspect_ratio;
  }
  if (targetModel && isDashScopeImageModel(targetModel)) {
    delete next.transparent_bg;
    delete next.background;
  }
  if (targetModel && (next.size !== undefined || next.resolution !== undefined)) {
    const clamped = clampImageResolutionForModel(
      next.size ?? next.resolution,
      targetModel,
      '2K',
    );
    next.size = clamped;
    next.resolution = clamped;
  }
  return next;
}

export function ImageStudioModal() {
  const beginOperation = useStudioOperation('imageStudioNodeId');
  const nodeId = useRuntimeStore((s) => s.imageStudioNodeId);
  const rawActiveTool = useRuntimeStore((s) => s.imageStudioTool);
  const activeTool = rawActiveTool as StudioToolId;
  const openImageStudio = useRuntimeStore((s) => s.openImageStudio);
  const setNodeRuntime = useRuntimeStore((s) => s.setNodeRuntime);
  const setComposerBanner = useRuntimeStore((s) => s.setComposerBanner);
  const showToast = useRuntimeStore((s) => s.showToast);
  const providerStatus = useRuntimeStore((s) => s.providerStatus);
  const openSettingsModal = useRuntimeStore((s) => s.openSettingsModal);
  const isArkCutoutBlocked = providerStatus.loaded && !providerStatus.arkEnabled;

  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const nodes = useCanvasStore((s) => (nodeId ? s.nodes : EMPTY_NODES));
  const addNode = useCanvasStore((s) => s.addNode);
  const branchDownstreamNode = useCanvasStore((s) => s.branchDownstreamNode);

  const node = nodes.find(
    (n): n is LumenMediaNode =>
      n.id === nodeId && n.type === 'mediaNode' && n.data.modality === 'image',
  );
  const imgUrl = node?.data.output?.url || node?.data.output?.thumbnail_url || '';
  const open = Boolean(node && imgUrl);
  const isOpen = open;
  const presence = usePresence(open, 200);
  const modal = useModalFocus(open);
  const panelId = useId();
  const source = useStudioSource(open ? node : undefined);

  const lastNodeRef = useRef<LumenMediaNode | null>(null);
  const lastUrlRef = useRef('');
  if (node && imgUrl) {
    lastNodeRef.current = node;
    lastUrlRef.current = imgUrl;
  }

  const [busy, setBusy] = useState(false);
  const backdropPointerDownRef = useRef(false);

  // 1. Crop state
  const stageWrapRef = useRef<HTMLDivElement | null>(null);
  const stageImgRef = useRef<HTMLImageElement | null>(null);
  const relightDragRef = useRef<number | null>(null);
  const cropDragRef = useRef<{
    pointerId: number;
    startClientX: number;
    startClientY: number;
    startX: number;
    startY: number;
    w: number;
    h: number;
  } | null>(null);
  const [draggingCrop, setDraggingCrop] = useState(false);
  const [cropPreset, setCropPreset] = useState<string>('free');
  const [cropRect, setCropRect] = useState({ x: 0.1, y: 0.1, w: 0.8, h: 0.8 });

  // 2. Grid Split state (2x2, 3x3, 4x4)
  const [gridDim, setGridDim] = useState<2 | 3 | 4>(3);
  const [gridResult, setGridResult] = useState<GridExport | null>(null);

  // 3. Relight state
  const [lightPos, setLightPos] = useState({ x: 0.3, y: 0.25 });
  const [brightness, setBrightness] = useState(1.08);
  const [warmth, setWarmth] = useState(25);
  const [rimLight, setRimLight] = useState(35);

  // 4. Brush mask state (inpaint / erase / annotate)
  const maskCanvasRef = useRef<HTMLCanvasElement | null>(null);
  const drawingRef = useRef(false);
  const lastPtRef = useRef<{ x: number; y: number } | null>(null);
  const undoStackRef = useRef<ImageData[]>([]);
  const [undoCount, setUndoCount] = useState(0);
  const [brushMode, setBrushMode] = useState<'paint' | 'erase'>('paint');
  const [showBinaryMaskPreview, setShowBinaryMaskPreview] = useState(false);
  const [brushWarning, setBrushWarning] = useState<string | null>(null);
  const [brushSize, setBrushSize] = useState(26);
  const [brushColor, setBrushColor] = useState('#ffffff');
  const [editPrompt, setEditPrompt] = useState('');

  // 5. Multi-angle state (yaw divisible by step=15)
  const [yaw, setYaw] = useState(30);
  const [pitch, setPitch] = useState<'俯拍' | '平视' | '仰拍'>('平视');
  const [shotZoom, setShotZoom] = useState<'特写' | '中景' | '广角'>('中景');

  // 6. Resize & intrinsic size state (initialize synchronously from node output/version when known!)
  const initialKnownDims = resolveKnownNodeImageDims(node, null, imgUrl);
  const [origSize, setOrigSize] = useState({ w: initialKnownDims.w, h: initialKnownDims.h });
  const [origSizeKnown, setOrigSizeKnown] = useState(initialKnownDims.known);
  const [targetW, setTargetW] = useState(initialKnownDims.w);
  const [targetH, setTargetH] = useState(initialKnownDims.h);
  const [lockAspect, setLockAspect] = useState(true);

  // 7. Cutout & Layer decomposition state (Seedream 5.5)
  const [cutoutSubMode, setCutoutSubMode] = useState<'cutout' | 'layers'>('cutout');
  const [layerPrompt, setLayerPrompt] = useState('');
  const [layerMaxImages, setLayerMaxImages] = useState(15);
  const [layerTextRecognition, setLayerTextRecognition] = useState(false);

  // 8. Outpaint (扩图) state
  const [outpaintRatio, setOutpaintRatio] = useState<OutpaintRatioPreset>('16:9');
  const [outpaintScale, setOutpaintScale] = useState<number>(0.82);
  const [outpaintPosX, setOutpaintPosX] = useState<number>(0.5);
  const [outpaintPosY, setOutpaintPosY] = useState<number>(0.5);
  const [outpaintPrompt, setOutpaintPrompt] = useState<string>('');
  const outpaintDragRef = useRef<{
    pointerId: number;
    startClientX: number;
    startClientY: number;
    startPosX: number;
    startPosY: number;
    freeRatioX: number;
    freeRatioY: number;
  } | null>(null);
  const outpaintStageBoxRef = useRef<HTMLDivElement | null>(null);
  const [draggingOutpaint, setDraggingOutpaint] = useState(false);

  // 9. Studio AI Model & Output Resolution ('2K' | '4K') state
  const [studioModel, setStudioModel] = useState<string>(SEEDREAM_55_MODEL_ID);
  const [studioSize, setStudioSize] = useState<StudioOutputSize>('2K');

  const handleForceCloseStudio = () => {
    setBusy(false);
    openImageStudio(null);
  };

  useEscapeLayer(
    isOpen,
    () => {
      handleForceCloseStudio();
      return true;
    },
    LAYERS.STUDIO,
  );

  // Sync maskCanvas intrinsic dimensions to origSize capped at 1280px max side preserving aspect ratio
  const maskIntrinsicSize = useMemo(() => {
    const w = Math.max(1, origSize.w || 1024);
    const h = Math.max(1, origSize.h || 1024);
    const scale = Math.min(1, MAX_MASK_SIDE / Math.max(w, h));
    return {
      w: Math.max(64, Math.round(w * scale)),
      h: Math.max(64, Math.round(h * scale)),
    };
  }, [origSize.h, origSize.w]);

  const isBrushTool =
    activeTool === 'inpaint' || activeTool === 'erase' || activeTool === 'annotate';

  useEffect(() => {
    if (!open || !nodeId) {
      backdropPointerDownRef.current = false;
      relightDragRef.current = null;
      drawingRef.current = false;
      lastPtRef.current = null;
      undoStackRef.current = [];
      setUndoCount(0);
      const cvs = maskCanvasRef.current;
      if (cvs) {
        cvs.width = 0;
        cvs.height = 0;
      }
      return;
    }
    backdropPointerDownRef.current = false;
    relightDragRef.current = null;
    setBusy(false);
    cropDragRef.current = null;
    setDraggingCrop(false);
    setCropPreset('free');
    setCropRect({ x: 0.1, y: 0.1, w: 0.8, h: 0.8 });
    setGridDim(3);
    setGridResult(null);
    setLightPos({ x: 0.3, y: 0.25 });
    setBrightness(1.08);
    setWarmth(25);
    setRimLight(35);
    setBrushSize(26);
    setBrushMode('paint');
    setShowBinaryMaskPreview(false);
    setBrushWarning(null);
    setBrushColor('#ffffff');
    if (!source.changed) setEditPrompt('');
    setYaw(30);
    setPitch('平视');
    setShotZoom('中景');
    setLockAspect(true);
    setCutoutSubMode('cutout');
    if (!source.changed) setLayerPrompt('');
    setLayerMaxImages(15);
    setLayerTextRecognition(false);
    outpaintDragRef.current = null;
    setDraggingOutpaint(false);
    if (!source.changed) setOutpaintPrompt('');
    setOutpaintPosX(0.5);
    setOutpaintPosY(0.5);

    const curNode = useCanvasStore
      .getState()
      .nodes.find((n): n is LumenMediaNode => n.id === nodeId && n.type === 'mediaNode');
    const curNodeImgUrl = curNode?.data.output?.url || curNode?.data.output?.thumbnail_url || '';
    const knownDims = resolveKnownNodeImageDims(curNode, stageImgRef.current, curNodeImgUrl);
    setOrigSize({ w: knownDims.w, h: knownDims.h });
    setOrigSizeKnown(knownDims.known);
    setTargetW(knownDims.w);
    setTargetH(knownDims.h);

    const initialOutpaintRatio: OutpaintRatioPreset =
      knownDims.known && knownDims.w / Math.max(1, knownDims.h) > 1.65 ? '21:9' : '16:9';
    setOutpaintRatio(initialOutpaintRatio);
    setOutpaintScale(
      computeDefaultOutpaintScale(knownDims.w, knownDims.h, initialOutpaintRatio),
    );

    const curStatus = useRuntimeStore.getState().providerStatus;
    const rawModel = typeof curNode?.data.model === 'string' ? curNode.data.model.trim() : '';
    const isUp = Boolean(curNode?.data.params?.is_uploaded);
    let initStudioModel = SEEDREAM_55_MODEL_ID;
    if (rawModel && !isUp) {
      const canonical = resolveCanonicalNodeModel('image', rawModel);
      if (!curStatus.loaded || isNodeModelProviderConfigured('image', canonical, curStatus)) {
        initStudioModel = canonical;
      } else if (curStatus.arkEnabled) {
        initStudioModel = SEEDREAM_55_MODEL_ID;
      } else if (curStatus.dashscopeKeyEnabled) {
        initStudioModel = WAN_27_IMAGE_PRO_MODEL_ID;
      }
    } else if (curStatus.loaded) {
      if (curStatus.arkEnabled) {
        initStudioModel = SEEDREAM_55_MODEL_ID;
      } else if (curStatus.dashscopeKeyEnabled) {
        initStudioModel = WAN_27_IMAGE_PRO_MODEL_ID;
      }
    }
    setStudioModel(initStudioModel);
    const rawNodeRes = String(
      curNode?.data.params?.size ?? curNode?.data.params?.resolution ?? '2K',
    )
      .trim()
      .toUpperCase();
    setStudioSize(
      rawNodeRes === '4K' && !isStudioRefModelCappedAt2K(initStudioModel) ? '4K' : '2K',
    );

    undoStackRef.current = [];
    setUndoCount(0);
    lastPtRef.current = null;
    drawingRef.current = false;
    const cvs = maskCanvasRef.current;
    if (cvs) {
      cvs.getContext('2d')?.clearRect(0, 0, cvs.width, cvs.height);
    }
  }, [open, nodeId, source.key]);

  // Immediately sync dimensions whenever active node version / output dimensions update
  useEffect(() => {
    if (!open || !node) return;
    const known = resolveKnownNodeImageDims(node, stageImgRef.current, imgUrl);
    if (known.known && (!origSizeKnown || known.w !== origSize.w || known.h !== origSize.h)) {
      setOrigSize({ w: known.w, h: known.h });
      setOrigSizeKnown(true);
      setTargetW(known.w);
      setTargetH(known.h);
      if (activeTool === 'crop' && cropPreset !== 'free') {
        setCropRect(computeAspectCropRect(cropPreset, known.w, known.h));
      }
    }
  }, [
    open,
    node,
    imgUrl,
    origSizeKnown,
    origSize.w,
    origSize.h,
    activeTool,
    cropPreset,
  ]);

  const isCurrentStudioModelCapped2K = isStudioRefModelCappedAt2K(studioModel);
  useEffect(() => {
    if (isCurrentStudioModelCapped2K && studioSize === '4K') {
      setStudioSize('2K');
    }
  }, [isCurrentStudioModelCapped2K, studioSize]);
  const effectiveStudioSize: StudioOutputSize = isCurrentStudioModelCapped2K ? '2K' : studioSize;

  useLayoutEffect(() => {
    undoStackRef.current = [];
    setUndoCount(0);
    lastPtRef.current = null;
    drawingRef.current = false;
    setBrushMode('paint');
    setShowBinaryMaskPreview(false);
    setBrushWarning(null);
    const cvs = maskCanvasRef.current;
    if (cvs) {
      cvs.getContext('2d')?.clearRect(0, 0, cvs.width, cvs.height);
    }
  }, [activeTool, nodeId, source.key]);

  useLayoutEffect(() => {
    if (!open || !isBrushTool) return;
    const cvs = maskCanvasRef.current;
    if (!cvs) return;
    const hasActiveStrokes = drawingRef.current || undoStackRef.current.length > 0;
    if (hasActiveStrokes && cvs.width > 0 && cvs.height > 0) {
      return;
    }
    if (cvs.width !== maskIntrinsicSize.w) cvs.width = maskIntrinsicSize.w;
    if (cvs.height !== maskIntrinsicSize.h) cvs.height = maskIntrinsicSize.h;
  }, [
    open,
    isBrushTool,
    activeTool,
    nodeId,
    presence.mounted,
    maskIntrinsicSize.w,
    maskIntrinsicSize.h,
  ]);

  const activeNode = node ?? lastNodeRef.current;
  const activeImgUrl = imgUrl || lastUrlRef.current;

  if (!presence.mounted || !activeNode || !activeImgUrl || typeof document === 'undefined') {
    return null;
  }

  const spawnUploadedImageNode = async (
    op: StudioOperation,
    file: File,
    titleSuffix: string,
    posOffset = { dx: 320, dy: 0 },
    onCreated?: () => void,
  ) => {
    // A temporary lock is a failed cell, not a new session. Do not start
    // uploading another file while the source is locked.
    if (!op.writable()) return;
    const operation = activeTool === 'split' ? '宫格切分' : activeTool === 'crop' ? '裁剪' :
      activeTool === 'relight' ? '重打光' : activeTool === 'resize' ? '调整尺寸' : '画笔标注';
    const uploaded = await uploadAssetFile(file, { ...resolveActiveCanvasUploadSpace(), operation, signal: op.signal });
    if (!op.writable()) return;
    let w =
      typeof uploaded.width === 'number' && Number.isFinite(uploaded.width) && uploaded.width > 0
        ? Math.round(uploaded.width)
        : 0;
    let h =
      typeof uploaded.height === 'number' &&
      Number.isFinite(uploaded.height) &&
      uploaded.height > 0
        ? Math.round(uploaded.height)
        : 0;
    if (!w || !h) {
      const decoded = await measureImageFileDimensions(file);
      if (decoded) {
        w = decoded.w;
        h = decoded.h;
      }
    }
    const inferredRatio = w > 0 && h > 0 ? inferCanonicalImageRatio(w, h) : null;
    if (!op.writable()) return;
    const placement = placeImageCopy(useCanvasStore.getState().nodes, activeNode,
      { x: activeNode.position.x + posOffset.dx, y: activeNode.position.y + posOffset.dy },
      file, uploaded, w, h, inferredRatio, `${activeNode.data.title} · ${titleSuffix}`,
      `${activeNode.data.prompt || activeNode.data.title} (${titleSuffix})`, operation);
    const nid = addNode('image', placement.position, placement.patch);
    if (!nid) throw new Error('未能创建图片节点，请核对画布编辑权限');
    onCreated?.();
    // A local crop, tile or lighting export is a finished upload. It may have
    // provenance, but it cannot accept an upstream generation input.
    await connectDerivedProvenanceEdge(activeNode.id, nid, op.signal);
    if (!op.current()) return;
    const { nodes, edges } = useCanvasStore.getState();
    if (!nodes.some(n => n.id === nid)) throw new Error('未能确认新图片节点，请核对画布');
    markStudioResultDone(nid);
    if (!edges.some(e => e.source === activeNode.id && e.target === nid && e.data?.relation === 'derived')) {
      throw new Error('新图片节点已创建，但与原图的连线未确认，请核对画布');
    }
    return nid;
  };

  const applyAspectPreset = (preset: string) => {
    setCropPreset(preset);
    const liveW =
      stageImgRef.current && stageImgRef.current.naturalWidth > 0
        ? stageImgRef.current.naturalWidth
        : origSize.w;
    const liveH =
      stageImgRef.current && stageImgRef.current.naturalHeight > 0
        ? stageImgRef.current.naturalHeight
        : origSize.h;
    setCropRect(computeAspectCropRect(preset, liveW, liveH));
  };

  const fileBase = imageFileBase(activeNode.data.title, activeNode.data.output?.active_version);
  const handleConfirmCrop = async () => {
    if (!canEditActiveCanvas) return;
    const op = beginOperation(activeNode.id);
    setBusy(true);
    try {
      const file = await cropImageToFile(activeImgUrl, cropRect, `${fileBase}_裁剪.png`);
      if (!op.writable()) return;
      await spawnUploadedImageNode(op, file, '裁剪');
      if (!op.writable()) return;
      openImageStudio(null);
      setComposerBanner({ kind: 'delivered', agentText: '已裁剪并在右侧生成相连的新图片节点' });
    } catch (err) {
      if (!op.current()) return;
      const msg = err instanceof Error ? err.message : '裁剪导出失败';
      showToast(msg, 'warning');
      setComposerBanner({
        kind: 'error',
        text: msg,
      });
    } finally {
      if (op.ownsPanel()) setBusy(false);
    }
  };

  const handleConfirmGridSplit = async () => {
    if (!canEditActiveCanvas || busy || (gridResult && !gridResult.failed.length)) return;
    const op = beginOperation(activeNode.id);
    setBusy(true);
    try {
      const slices = await splitGridImageToFiles(
        activeImgUrl,
        gridDim,
        gridDim,
        activeNode.data.title,
      );
      const result = await exportGrid(gridDim, slices, gridResult, op.current, (sl, number, created) =>
        spawnUploadedImageNode(op, sl.file, '#' + number, {
          dx: 340 + sl.col * 290,
          dy: (sl.row - Math.floor(gridDim / 2)) * 270,
        }, created));
      if (!result) return;
      if (result.completed.length !== gridDim * gridDim) {
        setGridResult(result);
        setComposerBanner({ kind: 'error', text: gridExportMessage(result, gridDim * gridDim) });
        return;
      }
      openImageStudio(null);
      setComposerBanner({
        kind: 'delivered',
        agentText: `已按 ${gridDim}×${gridDim} 宫格切分为 ${slices.length} 个独立图片节点`,
      });
    } catch (err) {
      if (!op.current()) return;
      const msg = err instanceof Error ? err.message : '宫格切分失败';
      showToast(msg, 'warning');
      setComposerBanner({
        kind: 'error',
        text: msg,
      });
    } finally {
      if (op.ownsPanel()) setBusy(false);
    }
  };

  const handleRelightExport = async () => {
    if (!canEditActiveCanvas) return;
    const op = beginOperation(activeNode.id);
    setBusy(true);
    try {
      const file = await relightImageToFile(
        activeImgUrl,
        { lightX: lightPos.x, lightY: lightPos.y, brightness, warmth, rimLight },
        `${fileBase}_打光.png`,
      );
      if (!op.writable()) return;
      await spawnUploadedImageNode(op, file, '光影导出');
      if (!op.writable()) return;
      openImageStudio(null);
      setComposerBanner({ kind: 'delivered', agentText: '已将打光效果直接导出为新图片节点' });
    } catch (err) {
      if (!op.current()) return;
      const msg = err instanceof Error ? err.message : '打光导出失败';
      showToast(msg, 'warning');
      setComposerBanner({
        kind: 'error',
        text: msg,
      });
    } finally {
      if (op.ownsPanel()) setBusy(false);
    }
  };

  const resolveEffectiveStudioImageModel = (rawNodeModel?: string | null): string => {
    const curStatus = useRuntimeStore.getState().providerStatus;
    const trimmed = typeof rawNodeModel === 'string' ? rawNodeModel.trim() : '';
    const isUploadedSource = Boolean(activeNode.data.params?.is_uploaded);
    if (trimmed && !isUploadedSource) {
      const canonical = resolveCanonicalNodeModel('image', trimmed);
      if (!curStatus.loaded || isNodeModelProviderConfigured('image', canonical, curStatus)) {
        return canonical;
      }
    }
    if (!curStatus.loaded) {
      return resolveCanonicalNodeModel('image', trimmed || undefined);
    }
    if (curStatus.arkEnabled) {
      return SEEDREAM_55_MODEL_ID;
    }
    if (curStatus.dashscopeKeyEnabled) {
      return WAN_27_IMAGE_PRO_MODEL_ID;
    }
    return resolveCanonicalNodeModel('image', trimmed || undefined);
  };

  const guardConfiguredStudioImageModel = (targetModel: string): boolean => {
    const curStatus = useRuntimeStore.getState().providerStatus;
    if (curStatus.loaded && !isNodeModelProviderConfigured('image', targetModel, curStatus)) {
      showToast(getMissingProviderHintForNodeModel('image', targetModel), 'info');
      openSettingsModal(true, 'providers');
      return false;
    }
    return true;
  };

  const resolveSourceNodeRatio = (): string | null => {
    const outRatio = activeNode.data.output?.ratio;
    if (typeof outRatio === 'string' && outRatio.trim()) {
      return outRatio.trim().replace('：', ':');
    }
    const fromOutDims = inferCanonicalImageRatio(
      activeNode.data.output?.width,
      activeNode.data.output?.height,
    );
    if (fromOutDims) return fromOutDims;
    const imgEl = stageImgRef.current;
    if (imgEl && imgEl.complete && imgEl.naturalWidth > 0 && imgEl.naturalHeight > 0) {
      return inferCanonicalImageRatio(imgEl.naturalWidth, imgEl.naturalHeight);
    }
    return null;
  };

  const buildEphemeralStudioUploadOptions = () => {
    const activeCanvasId = useCanvasStore.getState().activeCanvasId;
    return {
      ...resolveActiveCanvasUploadSpace(),
      ephemeral: true,
      canvasId: activeCanvasId,
    } as Parameters<typeof uploadAssetFile>[1] & {
      ephemeral?: boolean;
      canvasId?: string | null;
    };
  };

  const resolveSelectedStudioAiModel = (): string => {
    const chosen = studioModel ? resolveCanonicalNodeModel('image', studioModel) : '';
    const curStatus = useRuntimeStore.getState().providerStatus;
    if (chosen && (!curStatus.loaded || isNodeModelProviderConfigured('image', chosen, curStatus))) {
      return chosen;
    }
    return resolveEffectiveStudioImageModel(chosen || activeNode.data.model);
  };

  const handleOutpaintGenerate = async () => {
    if (!canEditActiveCanvas || busy) return;
    const effectiveModel = resolveSelectedStudioAiModel();
    if (!guardConfiguredStudioImageModel(effectiveModel)) return;

    const op = beginOperation(activeNode.id);
    setBusy(true);
    try {
      const { paddedBaseFile, outpaintMaskFile } = await renderOutpaintPaddedBaseAndMaskFiles(
        activeImgUrl,
        outpaintRatio,
        outpaintScale,
        outpaintPosX,
        outpaintPosY,
        activeNode.id,
      );
      if (!op.writable()) return;

      const ephemeralOpts = { ...buildEphemeralStudioUploadOptions(), signal: op.signal };
      const [paddedBase, outpaintMask] = await Promise.all([
        uploadAssetFile(paddedBaseFile, ephemeralOpts),
        uploadAssetFile(outpaintMaskFile, ephemeralOpts),
      ]);
      if (!op.writable()) return;

      const modelShortLabel = getShortNodeModelLabel('image', effectiveModel);
      const cleanUserPrompt = outpaintPrompt.trim();
      const prompt = cleanUserPrompt || OUTPAINT_DEFAULT_PROMPT;
      const baseParams = buildCleanStudioBaseParams(
        activeNode.data.params,
        effectiveModel,
        outpaintRatio,
      );
      const nextParams: Record<string, unknown> = {
        ...baseParams,
        size: effectiveStudioSize,
        resolution: effectiveStudioSize,
        studio_mode: 'outpaint',
        studio_action: 'outpaint',
        ratio: outpaintRatio,
        reference_images: [paddedBase.url],
        mask_url: outpaintMask.url,
      };

      const newId = branchDownstreamNode(activeNode.id, 'image');
      if (!newId) return;
      setNodeRuntime(newId, {
        status: 'generating',
        progress: 20,
        message: `${modelShortLabel} · 扩图延展生成中...`,
      });
      openImageStudio(null);
      setComposerBanner({
        kind: 'delivered',
        agentText: `正在右侧新节点使用 ${modelShortLabel} 执行 ${outpaintRatio} 智能扩图`,
      });
      void submitStudioNode(activeNode.id, newId, {
        title: `${activeNode.data.title} · 扩图 ${outpaintRatio}`,
        prompt,
        model: effectiveModel,
        params: nextParams,
      }, '扩图生成失败');
    } catch (err) {
      if (!op.current()) return;
      const msg = err instanceof Error ? err.message : '生成扩图底图或遮罩失败';
      showToast(msg, 'warning');
      setComposerBanner({ kind: 'error', text: msg });
    } finally {
      if (op.ownsPanel()) setBusy(false);
    }
  };

  const handleRelightAiGenerate = () => {
    if (!canEditActiveCanvas) return;
    const effectiveModel = resolveSelectedStudioAiModel();
    if (!guardConfiguredStudioImageModel(effectiveModel)) return;
    const modelShortLabel = getShortNodeModelLabel('image', effectiveModel);
    const dirDesc = `${lightPos.x < 0.4 ? '左侧' : lightPos.x > 0.6 ? '右侧' : '正面'}${lightPos.y < 0.4 ? '顶光' : '柔光'}`;
    const tempDesc = warmth > 15 ? '暖金色调' : warmth < -15 ? '清冷蓝调' : '自然中性色温';
    const prompt = `${activeNode.data.prompt || activeNode.data.title} · [AI 重新打光：${dirDesc}，${tempDesc}，轮廓光强度 ${rimLight}%]`;
    const nextParams = {
      ...buildCleanStudioBaseParams(
        activeNode.data.params,
        effectiveModel,
        resolveSourceNodeRatio(),
      ),
      size: effectiveStudioSize,
      resolution: effectiveStudioSize,
      studio_mode: 'relight',
      studio_action: 'relight',
      reference_images: [activeImgUrl],
    };
    const newId = branchDownstreamNode(activeNode.id, 'image');
    if (!newId) return;
    setNodeRuntime(newId, {
      status: 'generating',
      progress: 20,
      message: `${modelShortLabel} 正在重打光...`,
    });
    openImageStudio(null);
    setComposerBanner({
      kind: 'delivered',
      agentText: `正在右侧新节点使用 ${modelShortLabel} 生成 AI 重打光结果`,
    });
    void submitStudioNode(activeNode.id, newId, {
      title: `${activeNode.data.title} · AI重打光`,
      prompt,
      model: effectiveModel,
      params: nextParams,
    }, '生成失败');
  };

  const getMaskCoords = (e: ReactPointerEvent<HTMLCanvasElement>) => {
    const cvs = maskCanvasRef.current;
    if (!cvs) return { x: 0, y: 0 };
    const rect = cvs.getBoundingClientRect();
    return {
      x: ((e.clientX - rect.left) / Math.max(1, rect.width)) * cvs.width,
      y: ((e.clientY - rect.top) / Math.max(1, rect.height)) * cvs.height,
    };
  };

  const drawStrokeSegment = (
    from: { x: number; y: number },
    to: { x: number; y: number },
  ) => {
    const cvs = maskCanvasRef.current;
    if (!cvs) return;
    const ctx = cvs.getContext('2d');
    if (!ctx) return;

    ctx.save();
    // Guardrail: strokeStyle MUST stay 100% opaque rgb(...) (alpha = 255); translucency is via CSS opacity on <canvas>
    ctx.globalCompositeOperation = brushMode === 'erase' ? 'destination-out' : 'source-over';
    ctx.strokeStyle =
      brushMode === 'erase'
        ? 'rgba(0, 0, 0, 1)'
        : activeTool === 'annotate'
          ? brushColor
          : activeTool === 'erase'
            ? 'rgb(229, 103, 95)'
            : 'rgb(238, 138, 69)';
    ctx.lineWidth = brushSize * 2;
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';
    ctx.beginPath();
    ctx.moveTo(from.x, from.y);
    ctx.lineTo(from.x === to.x && from.y === to.y ? to.x + 0.01 : to.x, to.y);
    ctx.stroke();
    ctx.restore();
  };

  const handleMaskPointerDown = (e: ReactPointerEvent<HTMLCanvasElement>) => {
    if (!canEditActiveCanvas || busy || !maskCanvasRef.current) return;
    const cvs = maskCanvasRef.current;
    const ctx = cvs.getContext('2d');
    if (ctx && cvs.width > 0 && cvs.height > 0) {
      const snap = ctx.getImageData(0, 0, cvs.width, cvs.height);
      if (undoStackRef.current.length >= MAX_UNDO_STEPS) {
        undoStackRef.current.shift();
      }
      undoStackRef.current.push(snap);
      setUndoCount(undoStackRef.current.length);
    }
    if (brushWarning) setBrushWarning(null);
    e.currentTarget.setPointerCapture?.(e.pointerId);
    drawingRef.current = true;
    const pt = getMaskCoords(e);
    lastPtRef.current = pt;
    drawStrokeSegment(pt, pt);
  };

  const handleMaskPointerMove = (e: ReactPointerEvent<HTMLCanvasElement>) => {
    if (!drawingRef.current || !maskCanvasRef.current) return;
    const pt = getMaskCoords(e);
    const prev = lastPtRef.current ?? pt;
    drawStrokeSegment(prev, pt);
    lastPtRef.current = pt;
  };

  const handleMaskPointerUp = (e: ReactPointerEvent<HTMLCanvasElement>) => {
    if (!drawingRef.current) return;
    drawingRef.current = false;
    lastPtRef.current = null;
    if (e.currentTarget.hasPointerCapture?.(e.pointerId)) {
      e.currentTarget.releasePointerCapture(e.pointerId);
    }
  };

  const handleUndoStroke = () => {
    const cvs = maskCanvasRef.current;
    if (!cvs || undoStackRef.current.length === 0) return;
    const ctx = cvs.getContext('2d');
    const prev = undoStackRef.current.pop();
    setUndoCount(undoStackRef.current.length);
    if (ctx && prev) {
      ctx.putImageData(prev, 0, 0);
    }
  };

  const handleClearMask = () => {
    const cvs = maskCanvasRef.current;
    if (!cvs) return;
    const ctx = cvs.getContext('2d');
    if (!ctx) return;
    if (cvs.width > 0 && cvs.height > 0) {
      const snap = ctx.getImageData(0, 0, cvs.width, cvs.height);
      const hasAny = snap.data.some((_, idx) => idx % 4 === 3 && snap.data[idx] > 16);
      if (hasAny) {
        if (undoStackRef.current.length >= MAX_UNDO_STEPS) {
          undoStackRef.current.shift();
        }
        undoStackRef.current.push(snap);
        setUndoCount(undoStackRef.current.length);
      }
    }
    ctx.clearRect(0, 0, cvs.width, cvs.height);
  };

  const handleSubmitBrushTask = async (saveCopy = false) => {
    if (!canEditActiveCanvas || !maskCanvasRef.current) return;
    const op = beginOperation(activeNode.id);
    setBrushWarning(null);
    setBusy(true);
    try {
      const { maskFile, hasPixels, bboxPct } = await exportBinaryMaskAndBboxFromCanvas(
        maskCanvasRef.current,
        `${activeNode.id}_${activeTool}_mask.png`,
      );
      if (!op.writable()) return;
      if (!hasPixels) {
        const warnText = '请先在图片上涂抹需要重绘或擦除的区域';
        setBrushWarning(warnText);
        showToast(warnText, 'warning');
        setBusy(false);
        return;
      }

      const effectiveModel = resolveSelectedStudioAiModel();
      const modelShortLabel = getShortNodeModelLabel('image', effectiveModel);
      const baseParams = buildCleanStudioBaseParams(
        activeNode.data.params,
        effectiveModel,
        resolveSourceNodeRatio(),
      );

      if (activeTool === 'annotate') {
        const compFile = await compositeMaskOverlayToFile(
          activeImgUrl,
          maskCanvasRef.current,
          `${fileBase}_标注.png`,
        );
        if (!op.writable()) return;
        const trimmedEditPrompt = saveCopy ? '' : editPrompt.trim();
        if (!trimmedEditPrompt) {
          await spawnUploadedImageNode(op, compFile, '画笔标注');
          if (!op.writable()) return;
          openImageStudio(null);
          setComposerBanner({ kind: 'delivered', agentText: '已将画笔标注保存为新参考节点' });
          return;
        }
        if (!guardConfiguredStudioImageModel(effectiveModel)) {
          setBusy(false);
          return;
        }
        const uploadedRef = await uploadAssetFile(compFile, { ...buildEphemeralStudioUploadOptions(), signal: op.signal });
        if (!op.writable()) return;
        const label = '按画笔标注修改';
        const prompt = `根据图片上的画笔标注进行编辑：${trimmedEditPrompt}。移除所有标注/涂鸦线条，保持原构图不变。`;
        const nextParams: Record<string, unknown> = {
          ...baseParams,
          size: effectiveStudioSize,
          resolution: effectiveStudioSize,
          studio_mode: 'annotate',
          reference_images: [uploadedRef.url],
          annotated_ref_url: uploadedRef.url,
        };
        delete nextParams.mask_url;
        delete nextParams.mask_bbox_pct;
        const newId = branchDownstreamNode(activeNode.id, 'image');
        if (!newId) return;
        setNodeRuntime(newId, {
          status: 'generating',
          progress: 20,
          message: `${modelShortLabel} · ${label}生成中...`,
        });
        openImageStudio(null);
        setComposerBanner({
          kind: 'delivered',
          agentText: `正在右侧新节点使用 ${modelShortLabel} 执行「${label}」`,
        });
        void submitStudioNode(activeNode.id, newId, {
          title: `${activeNode.data.title} · ${label}`,
          prompt,
          model: effectiveModel,
          params: nextParams,
        }, '生成失败');
        return;
      }

      if (!guardConfiguredStudioImageModel(effectiveModel)) {
        setBusy(false);
        return;
      }
      const uploadedMask = await uploadAssetFile(maskFile, { ...buildEphemeralStudioUploadOptions(), signal: op.signal });
      if (!op.writable()) return;
      const label = activeTool === 'erase' ? '智能擦除涂抹区域' : '局部重绘';
      const prompt = `${activeNode.data.prompt || activeNode.data.title} · [${label}：${editPrompt.trim() || '自然修复融合涂抹区域'}]`;
      const nextParams: Record<string, unknown> = {
        ...baseParams,
        size: effectiveStudioSize,
        resolution: effectiveStudioSize,
        studio_mode: activeTool === 'erase' ? 'erase' : 'inpaint',
        ...(activeTool === 'inpaint' ? { studio_action: 'inpaint' } : {}),
        mask_url: uploadedMask.url,
        mask_bbox_pct: bboxPct,
        reference_images: [activeImgUrl],
      };
      const newId = branchDownstreamNode(activeNode.id, 'image');
      if (!newId) return;
      setNodeRuntime(newId, {
        status: 'generating',
        progress: 20,
        message: `${modelShortLabel} · ${label}生成中...`,
      });
      openImageStudio(null);
      setComposerBanner({
        kind: 'delivered',
        agentText: `正在右侧新节点使用 ${modelShortLabel} 执行「${label}」`,
      });
      void submitStudioNode(activeNode.id, newId, {
        title: `${activeNode.data.title} · ${label}`,
        prompt,
        model: effectiveModel,
        params: nextParams,
      }, '生成失败');
    } catch (err) {
      if (!op.current()) return;
      const msg = err instanceof Error ? err.message : '提交涂抹编辑失败';
      showToast(msg, 'warning');
      setComposerBanner({
        kind: 'error',
        text: msg,
      });
    } finally {
      if (op.ownsPanel()) setBusy(false);
    }
  };

  const handleMultiAngleGenerate = () => {
    if (!canEditActiveCanvas) return;
    const effectiveModel = resolveSelectedStudioAiModel();
    if (!guardConfiguredStudioImageModel(effectiveModel)) return;
    const modelShortLabel = getShortNodeModelLabel('image', effectiveModel);
    const yawLabel = yaw === 0 ? '正面 0°' : yaw > 0 ? `右旋 ${yaw}°` : `左旋 ${Math.abs(yaw)}°`;
    const prompt = `${activeNode.data.prompt || activeNode.data.title} · [多角度重拍：水平旋转 ${yawLabel}，${pitch}视角，${shotZoom}景别，保持人物与主体细节完全一致]`;
    const nextParams = {
      ...buildCleanStudioBaseParams(
        activeNode.data.params,
        effectiveModel,
        resolveSourceNodeRatio(),
      ),
      size: effectiveStudioSize,
      resolution: effectiveStudioSize,
      studio_mode: 'multi_angle',
      reference_images: [activeImgUrl],
    };
    const newId = branchDownstreamNode(activeNode.id, 'image');
    if (!newId) return;
    setNodeRuntime(newId, {
      status: 'generating',
      progress: 20,
      message: `${modelShortLabel} · 多角度生成中...`,
    });
    openImageStudio(null);
    setComposerBanner({
      kind: 'delivered',
      agentText: `正在右侧使用 ${modelShortLabel} 生成「${yawLabel} · ${pitch}」新视角`,
    });
    void submitStudioNode(activeNode.id, newId, {
      title: `${activeNode.data.title} · ${yawLabel}${pitch}`,
      prompt,
      model: effectiveModel,
      params: nextParams,
    }, '生成失败');
  };

  const handleConfirmResize = async () => {
    if (!canEditActiveCanvas) return;
    const op = beginOperation(activeNode.id);
    setBusy(true);
    try {
      const file = await resizeImageToFile(
        activeImgUrl,
        targetW,
        targetH,
        `${fileBase}_${targetW}x${targetH}.png`,
      );
      if (!op.writable()) return;
      await spawnUploadedImageNode(op, file, `${targetW}×${targetH}`);
      if (!op.writable()) return;
      openImageStudio(null);
      setComposerBanner({
        kind: 'delivered',
        agentText: `已调整像素尺寸为 ${targetW}×${targetH} 并生成新节点`,
      });
    } catch (err) {
      if (!op.current()) return;
      const msg = err instanceof Error ? err.message : '调整尺寸失败';
      showToast(msg, 'warning');
      setComposerBanner({
        kind: 'error',
        text: msg,
      });
    } finally {
      if (op.ownsPanel()) setBusy(false);
    }
  };

  const cutoutParams = (layers: boolean) => {
    const base = buildCleanStudioBaseParams(activeNode.data.params, SEEDREAM_55_MODEL_ID, resolveSourceNodeRatio());
    delete base.background;
    if (!layers) return { ...base, studio_mode: 'cutout', cutout: true, transparent_bg: true };
    delete base.transparent_bg;
    if (String(base.size ?? '').trim().toUpperCase() === '4K') delete base.size;
    if (String(base.resolution ?? '').trim().toUpperCase() === '4K') delete base.resolution;
    return {
      ...base, layer_decomposition: true,
      layer_decomposition_options: {
        max_images: Math.max(4, Math.min(30, Math.round(layerMaxImages))),
        text_recognition: layerTextRecognition,
      },
    };
  };

  const handleSmartCutoutGenerate = () => {
    if (!canEditActiveCanvas || busy) return;
    if (isArkCutoutBlocked) {
      showToast(ARK_CUTOUT_EXCLUSIVE_HINT, 'info');
      openSettingsModal(true, 'providers');
      return;
    }
    const model = SEEDREAM_55_MODEL_ID;
    const prompt = '保留原图主体完整轮廓、细节与发丝边缘，精准去除背景输出纯透明底 PNG';
    const nextParams = { ...cutoutParams(false), reference_images: [activeImgUrl] };
    const newId = branchDownstreamNode(activeNode.id, 'image');
    if (!newId) return;
    setNodeRuntime(newId, {
      status: 'generating',
      progress: 20,
      message: '正在精准抠图去除背景...',
    });
    openImageStudio(null);
    showToast('已在右侧创建透明底 PNG 抠图节点并开始生成', 'info');
    setComposerBanner({
      kind: 'delivered',
      agentText: '正在右侧新节点执行一键主体抠图去背（Seedream 5.5 透明 PNG）',
    });
    void submitStudioNode(activeNode.id, newId, {
      title: `${activeNode.data.title} · 透明抠图`,
      prompt,
      model,
      params: nextParams,
    }, '主体抠图失败');
  };

  const handleLayerDecompositionGenerate = () => {
    if (!canEditActiveCanvas || busy) return;
    if (isArkCutoutBlocked) {
      showToast(ARK_CUTOUT_EXCLUSIVE_HINT, 'info');
      openSettingsModal(true, 'providers');
      return;
    }
    const model = SEEDREAM_55_MODEL_ID;
    const prompt = layerPrompt.trim();
    const nextParams = { ...cutoutParams(true), reference_images: [activeImgUrl] };
    const newId = branchDownstreamNode(activeNode.id, 'image');
    if (!newId) return;
    setNodeRuntime(newId, {
      status: 'generating',
      progress: 20,
      message: 'Seedream 5.5 正在智能拆解前景与背景图层...',
    });
    openImageStudio(null);
    showToast('Seedream 5.5 正在拆解图层，完成后将自动展开相连图层节点', 'info');
    setComposerBanner({
      kind: 'delivered',
      agentText: '正在使用 Seedream 5.5 智能拆解前景与背景图层...',
    });
    void submitStudioNode(activeNode.id, newId, {
      title: `${activeNode.data.title} · 图层拆解`,
      prompt,
      model,
      params: nextParams,
    }, '智能图层拆解失败');
  };

  const showCheckerboardStage =
    activeTool === 'cutout' || Boolean(activeNode.data.params?.transparent_bg);

  const warmthRatio = Math.min(1, Math.abs(warmth) / 80);
  const relightSpotRgba =
    warmth > 0
      ? `rgba(255, ${Math.round(236 - warmthRatio * 48)}, ${Math.round(212 - warmthRatio * 116)}, ${(0.3 + warmthRatio * 0.18).toFixed(2)})`
      : warmth < 0
        ? `rgba(${Math.round(236 - warmthRatio * 88)}, ${Math.round(245 - warmthRatio * 34)}, 255, ${(0.3 + warmthRatio * 0.18).toFixed(2)})`
        : 'rgba(255, 248, 240, 0.30)';
  const relightAmbientTintRgba =
    warmth > 0
      ? `rgba(255, 174, 68, ${(warmthRatio * 0.24).toFixed(2)})`
      : warmth < 0
        ? `rgba(88, 176, 255, ${(warmthRatio * 0.24).toFixed(2)})`
        : 'rgba(0, 0, 0, 0)';

  const outpaintPreviewGeom = computeOutpaintFrameGeometry(
    origSize.w,
    origSize.h,
    outpaintRatio,
    outpaintScale,
    outpaintPosX,
    outpaintPosY,
  );
  const showStudioAiModelSelector =
    activeTool === 'outpaint' ||
    activeTool === 'inpaint' ||
    activeTool === 'erase' ||
    activeTool === 'relight' ||
    activeTool === 'angle' ||
    (activeTool === 'annotate' && editPrompt.trim().length > 0);

  const planModel = activeTool === 'cutout' ? SEEDREAM_55_MODEL_ID : resolveSelectedStudioAiModel();
  const planBlock = activeTool === 'cutout' ? (isArkCutoutBlocked ? ARK_CUTOUT_EXCLUSIVE_HINT : undefined) :
    providerStatus.loaded && !isNodeModelProviderConfigured('image', planModel, providerStatus)
      ? getMissingProviderHintForNodeModel('image', planModel) : undefined;
  const renderStudioAiModelAndSizeSection = () => {
    if (!showStudioAiModelSelector) return null;
    return (
      <div className="space-y-2.5 rounded-[10px] border border-line bg-elevated p-3">
        <div className="flex items-center justify-between gap-2">
          <span className="text-[12px] font-semibold text-fg">生成模型与画质</span>
          {isCurrentStudioModelCapped2K && (
            <Badge tone="warn" className="shrink-0">
              图生图上限 2K
            </Badge>
          )}
        </div>
        <select
          value={studioModel}
          disabled={busy || !canEditActiveCanvas}
          onChange={(e) => {
            const nextModel = e.target.value;
            setStudioModel(nextModel);
            if (isStudioRefModelCappedAt2K(nextModel)) {
              setStudioSize('2K');
            }
          }}
          aria-label="选择图像工坊生成模型"
          className="h-8 w-full rounded-[8px] border border-line bg-control px-2.5 text-[12px] text-fg outline-none focus:border-accent"
        >
          {IMAGE_MODELS.map((m) => {
            const configured =
              !providerStatus.loaded ||
              isNodeModelProviderConfigured('image', m.id, providerStatus);
            return (
              <option key={m.id} value={m.id}>
                {m.label}
                {!configured ? '（未配置 Key）' : ''}
              </option>
            );
          })}
        </select>

        <div className="flex items-center justify-between gap-2">
          <span className="text-[12px] text-fg-muted">输出分辨率</span>
          <div className="inline-flex items-center gap-1 rounded-[8px] border border-line bg-control p-0.5">
            {(['2K', '4K'] as const).map((sz) => {
              const locked4K = sz === '4K' && isCurrentStudioModelCapped2K;
              const active = effectiveStudioSize === sz;
              return (
                <button
                  key={sz}
                  type="button"
                  disabled={busy || !canEditActiveCanvas || locked4K}
                  title={
                    locked4K
                      ? '当前模型在图生图/遮罩编辑模式下最高支持 2K'
                      : `输出 ${sz} 分辨率`
                  }
                  onClick={() => setStudioSize(sz)}
                  className={`h-6 rounded-[6px] px-2.5 text-[11px] font-semibold tabular-nums transition-colors ${
                    active
                      ? 'bg-panel text-fg shadow-lm-sm'
                      : locked4K
                        ? 'cursor-not-allowed text-fg-faint opacity-50'
                        : 'cursor-pointer text-fg-muted hover:text-fg'
                  }`}
                >
                  {sz}
                </button>
              );
            })}
          </div>
        </div>
      </div>
    );
  };

  return createPortal(
    <div
      {...modal}
      role="dialog"
      aria-modal="true"
      aria-label="图像编辑与创作工坊"
      style={{ zIndex: LAYERS.STUDIO }}
      onPointerDown={(e) => {
        backdropPointerDownRef.current = e.target === e.currentTarget;
      }}
      onPointerUp={(e) => {
        if (e.target !== e.currentTarget) {
          backdropPointerDownRef.current = false;
        }
      }}
      onClick={(e) => {
        const shouldClose = e.target === e.currentTarget && backdropPointerDownRef.current;
        backdropPointerDownRef.current = false;
        if (shouldClose) handleForceCloseStudio();
      }}
      className={`fixed inset-0 flex items-center justify-center p-4 sm:p-6 transition-opacity duration-180 ease-[cubic-bezier(0.2,0.8,0.2,1)] ${
        presence.active
          ? 'bg-scrim opacity-100'
          : 'pointer-events-none opacity-0'
      }`}
    >
      {source.pending && <StudioSourceNotice onContinue={source.accept} onClose={() => openImageStudio(null)} />}
      <div
        inert={source.pending}
        onClick={(e) => e.stopPropagation()}
        className={`flex max-h-[calc(100dvh-32px)] sm:max-h-[calc(100dvh-48px)] w-full max-w-[1080px] flex-col overflow-hidden rounded-[24px] border border-line bg-panel text-fg shadow-lm-lg transition-[opacity,transform] duration-200 ease-[cubic-bezier(0.2,0.8,0.2,1)] ${
          presence.active ? 'scale-100 opacity-100' : 'scale-[0.98] opacity-0'
        }`}
      >
        {/* Top Header Bar */}
        <header data-studio-toolbar className="grid min-h-[60px] shrink-0 grid-cols-[minmax(0,1fr)_auto] items-center justify-between gap-x-3 gap-y-1.5 border-b border-line px-5 py-2.5 sm:flex sm:px-6">
          {/* Left: Modality Icon + Source Node Title + Resolution Spec (hidden until real dimensions are known!) */}
          <div className="flex min-w-0 shrink-0 items-center gap-2">
            <ImageIcon className="h-3.5 w-3.5 shrink-0 text-fg-muted" strokeWidth={1.75} />
            <span className="max-w-[128px] truncate text-body font-semibold text-fg">
              {activeNode.data.title || '图片节点'}
            </span>
            {origSizeKnown && (
              <Badge className="tabular-nums">
                {origSize.w}×{origSize.h}
              </Badge>
            )}
          </div>

          {/* Center: Compact 10-tab studio switcher */}
          <div className="col-span-2 row-start-2 min-w-0 max-w-full overflow-x-auto">
            <div
              role="tablist"
              onKeyDown={navigateSegments}
              aria-label="图像工坊工具切换"
              className="lm-segments"
            >
              {STUDIO_TOOL_OPTIONS.map((opt) => {
                const active = opt.value === activeTool;
                const isCutoutLocked = opt.value === 'cutout' && isArkCutoutBlocked;
                return (
                  <button
                    key={opt.value}
                    type="button"
                    role="tab"
                    id={panelId + '-' + opt.value}
                    aria-controls={panelId}
                    tabIndex={active ? 0 : -1}
                    aria-selected={active}
                    title={isCutoutLocked ? ARK_CUTOUT_EXCLUSIVE_HINT : undefined}
                    onClick={() => {
                      if (!busy) openImageStudio(activeNode.id, opt.value as ImageStudioTool);
                    }}
                    className={`inline-flex min-h-[30px] shrink-0 items-center justify-center gap-1 px-2.5 text-caption font-medium whitespace-nowrap transition-colors duration-150 cursor-pointer ${
                      active
                        ? 'bg-panel text-fg shadow-lm-sm'
                        : isCutoutLocked
                          ? 'text-fg-faint opacity-65 hover:text-fg-muted'
                          : 'text-fg-muted hover:text-fg'
                    }`}
                  >
                    {opt.icon}
                    <span>{opt.label}</span>
                  </button>
                );
              })}
            </div>
          </div>

          {/* Right: Close IconButton (never traps user even during in-flight upload) */}
          <IconButton
            onClick={handleForceCloseStudio}
            aria-label="关闭图像工坊"
            className="lm-dismiss col-start-2 row-start-1 -mr-1.5"
          >
            <X className="h-4 w-4" />
          </IconButton>
        </header>

        {/* Interactive Stage + Right Control Inspector */}
        <div
          id={panelId}
          role="tabpanel"
          aria-labelledby={panelId + '-' + activeTool}
          className="lm-studio-layout grid min-h-0 flex-1 grid-cols-1 overflow-y-auto md:grid-cols-[minmax(0,1fr)_324px] md:overflow-hidden">
          {/* Media Preview Well — dark studio backdrop preserved across themes; min-h prevents short right sidebars (split/relight) from collapsing or clipping 16:9 images */}
          <div
            className={`relative flex min-h-[320px] min-w-0 items-center justify-center overflow-hidden rounded-[12px] border border-line p-4 md:min-h-[430px] ${
              showCheckerboardStage
                ? 'bg-[#14161c] [color-scheme:dark] bg-[linear-gradient(45deg,#252832_25%,transparent_25%),linear-gradient(-45deg,#252832_25%,transparent_25%),linear-gradient(45deg,transparent_75%,#252832_75%),linear-gradient(-45deg,transparent_75%,#252832_75%)] bg-[length:20px_20px] bg-[position:0_0,0_10px,10px_-10px,-10px_0]'
                : 'bg-[#0b0c0f] [color-scheme:dark]'
            }`}
          >
            {activeTool === 'cutout' && (
              <div className="pointer-events-none absolute top-3 left-3 z-10 inline-flex items-center gap-1.5 rounded-[6px] border border-white/25 bg-black/85 px-2.5 py-1 text-[11px] font-medium text-white shadow-md backdrop-blur-xs">
                <Layers className="h-3 w-3 text-accent" />
                <span>透明 Alpha 通道棋盘格预览</span>
              </div>
            )}

            {activeTool === 'outpaint' ? (
              <div className="relative flex h-full w-full items-center justify-center">
                <div className="pointer-events-none absolute top-0 left-0 z-10 inline-flex items-center gap-1.5 rounded-[6px] border border-white/25 bg-black/85 px-2.5 py-1 text-[11px] font-medium text-white shadow-md backdrop-blur-xs">
                  <Maximize2 className="h-3 w-3 text-accent" />
                  <span>扩图画幅 {outpaintRatio} · 拖动原图调整位置</span>
                </div>
                <div
                  ref={outpaintStageBoxRef}
                  style={{
                    aspectRatio: `${outpaintRatio.replace(':', ' / ')}`,
                    width:
                      outpaintPreviewGeom.targetAspect >= 1
                        ? 'min(100%, calc(min(52dvh, 100dvh - 220px) * ' +
                          outpaintPreviewGeom.targetAspect.toFixed(4) +
                          '))'
                        : 'auto',
                    height:
                      outpaintPreviewGeom.targetAspect < 1
                        ? 'min(52dvh, calc(100dvh - 220px))'
                        : 'auto',
                  }}
                  className="relative max-h-[min(52dvh,calc(100dvh-220px))] max-w-full overflow-hidden rounded-[10px] border-2 border-dashed border-accent/75 bg-[#151822] shadow-lm-md select-none"
                >
                  <img
                    src={activeImgUrl}
                    alt=""
                    aria-hidden="true"
                    draggable={false}
                    className="pointer-events-none absolute inset-0 h-full w-full scale-110 object-cover opacity-55 blur-xl"
                  />
                  <div
                    aria-hidden="true"
                    className="pointer-events-none absolute inset-0 bg-[radial-gradient(circle_at_center,transparent_30%,rgba(11,12,15,0.28)_100%)]"
                  />

                  <div
                    onPointerDown={(e) => {
                      if (busy || !canEditActiveCanvas) return;
                      e.preventDefault();
                      e.stopPropagation();
                      e.currentTarget.setPointerCapture?.(e.pointerId);
                      const freeRatioX =
                        (outpaintPreviewGeom.canvasW - outpaintPreviewGeom.innerW) /
                        Math.max(1, outpaintPreviewGeom.canvasW);
                      const freeRatioY =
                        (outpaintPreviewGeom.canvasH - outpaintPreviewGeom.innerH) /
                        Math.max(1, outpaintPreviewGeom.canvasH);
                      outpaintDragRef.current = {
                        pointerId: e.pointerId,
                        startClientX: e.clientX,
                        startClientY: e.clientY,
                        startPosX: outpaintPosX,
                        startPosY: outpaintPosY,
                        freeRatioX,
                        freeRatioY,
                      };
                      setDraggingOutpaint(true);
                    }}
                    onPointerMove={(e) => {
                      const drag = outpaintDragRef.current;
                      const box = outpaintStageBoxRef.current;
                      if (!drag || drag.pointerId !== e.pointerId || !box) return;
                      const rect = box.getBoundingClientRect();
                      if (rect.width <= 0 || rect.height <= 0) return;
                      if (drag.freeRatioX > 0.005) {
                        const dxNorm =
                          (e.clientX - drag.startClientX) / (rect.width * drag.freeRatioX);
                        setOutpaintPosX(
                          Number(Math.max(0, Math.min(1, drag.startPosX + dxNorm)).toFixed(3)),
                        );
                      }
                      if (drag.freeRatioY > 0.005) {
                        const dyNorm =
                          (e.clientY - drag.startClientY) / (rect.height * drag.freeRatioY);
                        setOutpaintPosY(
                          Number(Math.max(0, Math.min(1, drag.startPosY + dyNorm)).toFixed(3)),
                        );
                      }
                    }}
                    onPointerUp={(e) => {
                      const drag = outpaintDragRef.current;
                      if (!drag || drag.pointerId !== e.pointerId) return;
                      outpaintDragRef.current = null;
                      setDraggingOutpaint(false);
                      if (e.currentTarget.hasPointerCapture?.(e.pointerId)) {
                        e.currentTarget.releasePointerCapture(e.pointerId);
                      }
                    }}
                    onPointerCancel={(e) => {
                      const drag = outpaintDragRef.current;
                      if (!drag || drag.pointerId !== e.pointerId) return;
                      outpaintDragRef.current = null;
                      setDraggingOutpaint(false);
                      if (e.currentTarget.hasPointerCapture?.(e.pointerId)) {
                        e.currentTarget.releasePointerCapture(e.pointerId);
                      }
                    }}
                    style={{
                      left: `${(outpaintPreviewGeom.innerX / outpaintPreviewGeom.canvasW) * 100}%`,
                      top: `${(outpaintPreviewGeom.innerY / outpaintPreviewGeom.canvasH) * 100}%`,
                      width: `${(outpaintPreviewGeom.innerW / outpaintPreviewGeom.canvasW) * 100}%`,
                      height: `${(outpaintPreviewGeom.innerH / outpaintPreviewGeom.canvasH) * 100}%`,
                    }}
                    title="拖动调整原图在扩展画幅中的位置"
                    className={`absolute touch-none overflow-hidden rounded-[6px] ring-2 ring-white/90 shadow-lg ${
                      draggingOutpaint ? 'cursor-grabbing' : 'cursor-grab'
                    }`}
                  >
                    <img
                      key={activeImgUrl}
                      ref={stageImgRef}
                      src={activeImgUrl}
                      alt={activeNode.data.title}
                      loading="eager"
                      decoding="sync"
                      draggable={false}
                      onLoad={(e) => {
                        const nw = e.currentTarget.naturalWidth;
                        const nh = e.currentTarget.naturalHeight;
                        if (nw > 0 && nh > 0) {
                          setOrigSize({ w: nw, h: nh });
                          setOrigSizeKnown(true);
                          setTargetW(nw);
                          setTargetH(nh);
                        }
                      }}
                      className="block h-full w-full object-fill select-none"
                    />
                  </div>
                </div>
              </div>
            ) : (
              <div
                ref={stageWrapRef}
                className="relative flex h-fit w-fit max-h-full max-w-full min-w-0 items-center justify-center leading-none"
              >
                <img
                  key={activeImgUrl}
                  ref={stageImgRef}
                  src={activeImgUrl}
                  alt={activeNode.data.title}
                  loading="eager"
                  decoding="sync"
                  draggable={false}
                  onLoad={(e) => {
                    const nw = e.currentTarget.naturalWidth;
                    const nh = e.currentTarget.naturalHeight;
                    if (nw > 0 && nh > 0) {
                      setOrigSize({ w: nw, h: nh });
                      setOrigSizeKnown(true);
                      setTargetW(nw);
                      setTargetH(nh);
                      if (activeTool === 'crop' && cropPreset !== 'free') {
                        setCropRect(computeAspectCropRect(cropPreset, nw, nh));
                      }
                    }
                  }}
                  style={
                    activeTool === 'relight'
                      ? {
                          filter: `brightness(${brightness}) contrast(${1 + rimLight * 0.002})`,
                        }
                      : undefined
                  }
                  className="block max-h-[min(52dvh,calc(100dvh-216px))] max-w-full w-auto h-auto rounded-[8px] object-contain select-none"
                />

              {/* Crop Box Overlay — draggable to pan x/y */}
              {activeTool === 'crop' && (
                <div
                  onPointerDown={(e) => {
                    if (busy) return;
                    e.preventDefault();
                    e.stopPropagation();
                    e.currentTarget.setPointerCapture?.(e.pointerId);
                    cropDragRef.current = {
                      pointerId: e.pointerId,
                      startClientX: e.clientX,
                      startClientY: e.clientY,
                      startX: cropRect.x,
                      startY: cropRect.y,
                      w: cropRect.w,
                      h: cropRect.h,
                    };
                    setDraggingCrop(true);
                  }}
                  onPointerMove={(e) => {
                    const drag = cropDragRef.current;
                    const wrap = stageWrapRef.current;
                    if (!drag || drag.pointerId !== e.pointerId || !wrap) return;
                    const rect = wrap.getBoundingClientRect();
                    if (rect.width <= 0 || rect.height <= 0) return;
                    const dx = (e.clientX - drag.startClientX) / rect.width;
                    const dy = (e.clientY - drag.startClientY) / rect.height;
                    const nextX = Math.max(0, Math.min(1 - drag.w, drag.startX + dx));
                    const nextY = Math.max(0, Math.min(1 - drag.h, drag.startY + dy));
                    setCropRect((r) => ({ ...r, x: nextX, y: nextY }));
                  }}
                  onPointerUp={(e) => {
                    const drag = cropDragRef.current;
                    if (!drag || drag.pointerId !== e.pointerId) return;
                    cropDragRef.current = null;
                    setDraggingCrop(false);
                    if (e.currentTarget.hasPointerCapture?.(e.pointerId)) {
                      e.currentTarget.releasePointerCapture(e.pointerId);
                    }
                  }}
                  onPointerCancel={(e) => {
                    const drag = cropDragRef.current;
                    if (!drag || drag.pointerId !== e.pointerId) return;
                    cropDragRef.current = null;
                    setDraggingCrop(false);
                    if (e.currentTarget.hasPointerCapture?.(e.pointerId)) {
                      e.currentTarget.releasePointerCapture(e.pointerId);
                    }
                  }}
                  style={{
                    left: `${cropRect.x * 100}%`,
                    top: `${cropRect.y * 100}%`,
                    width: `${cropRect.w * 100}%`,
                    height: `${cropRect.h * 100}%`,
                  }}
                  title="按住拖动平移裁剪框"
                  className={`absolute touch-none border-2 border-accent shadow-[0_0_0_9999px_rgba(0,0,0,0.56)] ${
                    draggingCrop ? 'cursor-grabbing' : 'cursor-grab'
                  }`}
                />
              )}

              {/* Grid Split Lines Overlay */}
              {activeTool === 'split' && (
                <div
                  style={{
                    gridTemplateColumns: `repeat(${gridDim}, minmax(0, 1fr))`,
                    gridTemplateRows: `repeat(${gridDim}, minmax(0, 1fr))`,
                  }}
                  className="pointer-events-none absolute inset-0 grid border-2 border-white/90"
                >
                  {Array.from({ length: gridDim * gridDim }).map((_, i) => (
                    <div
                      key={i}
                      className="flex items-start justify-start border border-white/55 p-1.5"
                    >
                      <span className="rounded-[5px] bg-[#0b0c0f]/80 px-1.5 py-0.5 font-mono text-[11px] text-white tabular-nums">
                        #{i + 1}
                      </span>
                    </div>
                  ))}
                </div>
              )}

              {/* Relight Draggable Light Source Overlay */}
              {activeTool === 'relight' && (
                <div
                  onPointerDown={(e) => {
                    if (busy) return;
                    e.preventDefault();
                    e.stopPropagation();
                    e.currentTarget.setPointerCapture?.(e.pointerId);
                    relightDragRef.current = e.pointerId;
                    const rect = e.currentTarget.getBoundingClientRect();
                    if (rect.width > 0 && rect.height > 0) {
                      setLightPos({
                        x: Math.max(0.05, Math.min(0.95, (e.clientX - rect.left) / rect.width)),
                        y: Math.max(0.05, Math.min(0.95, (e.clientY - rect.top) / rect.height)),
                      });
                    }
                  }}
                  onPointerMove={(e) => {
                    if (relightDragRef.current !== e.pointerId) return;
                    const rect = e.currentTarget.getBoundingClientRect();
                    if (rect.width <= 0 || rect.height <= 0) return;
                    setLightPos({
                      x: Math.max(0.05, Math.min(0.95, (e.clientX - rect.left) / rect.width)),
                      y: Math.max(0.05, Math.min(0.95, (e.clientY - rect.top) / rect.height)),
                    });
                  }}
                  onPointerUp={(e) => {
                    if (relightDragRef.current !== e.pointerId) return;
                    relightDragRef.current = null;
                    if (e.currentTarget.hasPointerCapture?.(e.pointerId)) {
                      e.currentTarget.releasePointerCapture(e.pointerId);
                    }
                  }}
                  onPointerCancel={(e) => {
                    if (relightDragRef.current !== e.pointerId) return;
                    relightDragRef.current = null;
                    if (e.currentTarget.hasPointerCapture?.(e.pointerId)) {
                      e.currentTarget.releasePointerCapture(e.pointerId);
                    }
                  }}
                  style={{
                    background: `radial-gradient(circle at ${lightPos.x * 100}% ${lightPos.y * 100}%, ${relightSpotRgba}, rgba(0,0,0,0.45) 75%)`,
                  }}
                  className="absolute inset-0 touch-none cursor-crosshair rounded-[8px] select-none"
                >
                  {warmth !== 0 && (
                    <div
                      style={{ backgroundColor: relightAmbientTintRgba }}
                      className="pointer-events-none absolute inset-0 rounded-[8px] mix-blend-soft-light"
                    />
                  )}
                  <div
                    style={{
                      left: `${lightPos.x * 100}%`,
                      top: `${lightPos.y * 100}%`,
                    }}
                    className="pointer-events-none absolute flex h-7 w-7 -translate-x-1/2 -translate-y-1/2 items-center justify-center rounded-full border-2 border-white bg-accent text-accent-fg shadow-lm-md"
                  >
                    <Sun className="h-3.5 w-3.5" />
                  </div>
                </div>
              )}

              {/* Brush Canvas Overlay (Inpaint / Erase / Annotate) */}
              {isBrushTool && (
                <>
                  {showBinaryMaskPreview && (
                    <div
                      aria-hidden="true"
                      className="pointer-events-none absolute inset-0 rounded-[8px] bg-black"
                    />
                  )}
                  <canvas
                    ref={maskCanvasRef}
                    onPointerDown={handleMaskPointerDown}
                    onPointerMove={handleMaskPointerMove}
                    onPointerUp={handleMaskPointerUp}
                    onPointerCancel={handleMaskPointerUp}
                    style={
                      showBinaryMaskPreview ? { filter: 'brightness(0) invert(1)' } : undefined
                    }
                    className={`absolute inset-0 h-full w-full touch-none rounded-[8px] ${
                      canEditActiveCanvas ? 'cursor-crosshair' : 'cursor-not-allowed'
                    } ${
                      showBinaryMaskPreview
                        ? 'opacity-100'
                        : activeTool === 'annotate'
                          ? 'opacity-95'
                          : 'opacity-65'
                    }`}
                  />
                  {showBinaryMaskPreview && (
                    <div className="pointer-events-none absolute top-2.5 left-2.5 rounded-[6px] border border-white/25 bg-black/85 px-2.5 py-1 text-[11px] font-medium text-white shadow-md backdrop-blur-xs">
                      黑白遮罩预览（白色 = 重绘区域）
                    </div>
                  )}
                </>
              )}
              </div>
            )}
          </div>

          {/* Right Control Inspector */}
          <div className="flex min-h-0 flex-col justify-between rounded-[12px] border border-line bg-panel px-5 pt-5 pb-0 md:overflow-y-auto">
            {!canEditActiveCanvas && (
              <div className="mb-3 rounded-[8px] border border-warn/30 bg-warn/10 px-3 py-2 text-[12px] text-warn">
                当前画布为只读浏览模式，无法生成或导出新节点。
              </div>
            )}

            {activeTool === 'outpaint' && (
              <div className="space-y-3.5">
                <div className="text-[14px] font-semibold text-fg">智能扩图延展（Outpaint）</div>

                <div className="space-y-1.5">
                  <span className="block text-[12px] text-fg-muted">目标画幅比例</span>
                  <div className="grid grid-cols-3 gap-1.5">
                    {OUTPAINT_RATIO_PRESETS.map((r) => (
                      <Chip
                        key={r}
                        active={outpaintRatio === r}
                        onClick={() => {
                          setOutpaintRatio(r);
                          setOutpaintScale(
                            computeDefaultOutpaintScale(origSize.w, origSize.h, r),
                          );
                        }}
                        className="justify-center tabular-nums"
                      >
                        {r}
                      </Chip>
                    ))}
                  </div>
                </div>

                <div className="space-y-2.5 rounded-[10px] border border-line bg-elevated p-3">
                  <div className="space-y-1">
                    <div className="flex items-center justify-between text-[12px] text-fg-muted">
                      <span>原图占比缩放</span>
                      <span className="font-mono text-fg tabular-nums">
                        {Math.round(outpaintScale * 100)}%
                      </span>
                    </div>
                    <Slider
                      min={0.35}
                      max={0.92}
                      step={0.01}
                      disabled={busy}
                      value={outpaintScale}
                      onChange={setOutpaintScale}
                      ariaLabel="原图占比缩放"
                    />
                  </div>

                  <div className="space-y-1">
                    <div className="flex items-center justify-between text-[12px] text-fg-muted">
                      <span>快捷摆放对齐</span>
                      <div className="flex items-center gap-1">
                        {(
                          [
                            { label: '居中', x: 0.5, y: 0.5 },
                            { label: '靠左', x: 0.08, y: 0.5 },
                            { label: '靠右', x: 0.92, y: 0.5 },
                            { label: '靠上', x: 0.5, y: 0.08 },
                            { label: '靠下', x: 0.5, y: 0.92 },
                          ] as const
                        ).map((preset) => {
                          const isPresetActive =
                            Math.abs(outpaintPosX - preset.x) < 0.04 &&
                            Math.abs(outpaintPosY - preset.y) < 0.04;
                          return (
                            <button
                              key={preset.label}
                              type="button"
                              disabled={busy}
                              onClick={() => {
                                setOutpaintPosX(preset.x);
                                setOutpaintPosY(preset.y);
                              }}
                              className={`rounded-[5px] border px-1.5 py-0.5 text-[10px] font-medium transition-colors cursor-pointer ${
                                isPresetActive
                                  ? 'border-accent/45 bg-accent-soft text-accent'
                                  : 'border-line bg-control text-fg-muted hover:text-fg'
                              }`}
                            >
                              {preset.label}
                            </button>
                          );
                        })}
                      </div>
                    </div>
                  </div>

                  <div className="grid grid-cols-2 gap-2.5">
                    <div className="space-y-1">
                      <div className="flex items-center justify-between text-caption text-fg-muted">
                        <span>水平位置</span>
                        <span className="font-mono text-fg tabular-nums">
                          {Math.round(outpaintPosX * 100)}%
                        </span>
                      </div>
                      <Slider
                        min={0}
                        max={1}
                        step={0.01}
                        disabled={busy}
                        value={outpaintPosX}
                        onChange={setOutpaintPosX}
                        ariaLabel="水平位置"
                      />
                    </div>

                    <div className="space-y-1">
                      <div className="flex items-center justify-between text-caption text-fg-muted">
                        <span>垂直位置</span>
                        <span className="font-mono text-fg tabular-nums">
                          {Math.round(outpaintPosY * 100)}%
                        </span>
                      </div>
                      <Slider
                        min={0}
                        max={1}
                        step={0.01}
                        disabled={busy}
                        value={outpaintPosY}
                        onChange={setOutpaintPosY}
                        ariaLabel="垂直位置"
                      />
                    </div>
                  </div>
                </div>

                <div className="space-y-1">
                  <span className="block text-[12px] text-fg-muted">
                    扩图环境描述（可选，留空自动无缝延展）
                  </span>
                  <Textarea
                    rows={2}
                    disabled={busy}
                    value={outpaintPrompt}
                    onChange={(e) => setOutpaintPrompt(e.target.value)}
                    placeholder={`默认：${OUTPAINT_DEFAULT_PROMPT}`}
                    className="resize-none text-[12px]"
                  />
                </div>

                {renderStudioAiModelAndSizeSection()}
              </div>
            )}

            {activeTool === 'crop' && (
              <div className="space-y-3.5">
                <div className="text-[14px] font-semibold text-fg">裁剪比例与选区</div>

                <div className="grid grid-cols-4 gap-1.5">
                  {['free', '1:1', '4:5', '16:9', '9:16', '3:4', '4:3'].map((p) => (
                    <Chip
                      key={p}
                      active={cropPreset === p}
                      onClick={() => applyAspectPreset(p)}
                      className="justify-center tabular-nums"
                    >
                      {p === 'free' ? '自由' : p}
                    </Chip>
                  ))}
                </div>

                <div className="space-y-2.5 pt-1">
                  <div className="space-y-1">
                    <div className="flex items-center justify-between text-[12px] text-fg-muted">
                      <span>水平偏移</span>
                      <span className="font-mono text-fg tabular-nums">
                        {Math.round(cropRect.x * 100)}%
                      </span>
                    </div>
                    <Slider
                      min={0}
                      max={Math.max(0, 1 - cropRect.w)}
                      step={0.005}
                      value={cropRect.x}
                      onChange={(val) => setCropRect((r) => ({ ...r, x: val }))}
                      ariaLabel="水平偏移"
                    />
                  </div>

                  <div className="space-y-1">
                    <div className="flex items-center justify-between text-[12px] text-fg-muted">
                      <span>垂直偏移</span>
                      <span className="font-mono text-fg tabular-nums">
                        {Math.round(cropRect.y * 100)}%
                      </span>
                    </div>
                    <Slider
                      min={0}
                      max={Math.max(0, 1 - cropRect.h)}
                      step={0.005}
                      value={cropRect.y}
                      onChange={(val) => setCropRect((r) => ({ ...r, y: val }))}
                      ariaLabel="垂直偏移"
                    />
                  </div>

                  <div className="space-y-1">
                    <div className="flex items-center justify-between text-[12px] text-fg-muted">
                      <span>裁剪宽度</span>
                      <span className="font-mono text-fg tabular-nums">
                        {Math.round(cropRect.w * 100)}%
                      </span>
                    </div>
                    <Slider
                      min={0.05}
                      max={Math.max(0.05, 1 - cropRect.x)}
                      step={0.005}
                      value={cropRect.w}
                      onChange={(val) => {
                        if (cropPreset !== 'free') setCropPreset('free');
                        setCropRect((r) => ({ ...r, w: Math.max(0.05, val) }));
                      }}
                      ariaLabel="裁剪宽度"
                    />
                  </div>

                  <div className="space-y-1">
                    <div className="flex items-center justify-between text-[12px] text-fg-muted">
                      <span>裁剪高度</span>
                      <span className="font-mono text-fg tabular-nums">
                        {Math.round(cropRect.h * 100)}%
                      </span>
                    </div>
                    <Slider
                      min={0.05}
                      max={Math.max(0.05, 1 - cropRect.y)}
                      step={0.005}
                      value={cropRect.h}
                      onChange={(val) => {
                        if (cropPreset !== 'free') setCropPreset('free');
                        setCropRect((r) => ({ ...r, h: Math.max(0.05, val) }));
                      }}
                      ariaLabel="裁剪高度"
                    />
                  </div>
                </div>
              </div>
            )}

            {activeTool === 'split' && (
              <div className="space-y-4">
                <div className="text-[14px] font-semibold text-fg">快速切分宫格</div>
                {gridResult && (
                  <p role="alert" className="text-[12px] text-warn">{gridExportMessage(gridResult, gridDim * gridDim)}</p>
                )}

                <div className="grid grid-cols-3 gap-2">
                  {([2, 3, 4] as const).map((d) => (
                    <button
                      key={d}
                      type="button"
                      disabled={busy}
                      onClick={() => {
                        if (d !== gridDim) setGridResult(null);
                        setGridDim(d);
                      }}
                      className={`rounded-[8px] border py-2.5 text-[12px] font-semibold tabular-nums transition-colors cursor-pointer ${
                        gridDim === d
                          ? 'border-accent/45 bg-accent-soft text-accent'
                          : 'border-line bg-control text-fg-muted hover:border-line-strong hover:text-fg'
                      }`}
                    >
                      {d}×{d} ({d * d}张)
                    </button>
                  ))}
                </div>
              </div>
            )}

            {activeTool === 'cutout' && (
              <div className="space-y-3">
                <div className="text-[14px] font-semibold text-fg">智能抠图与分层拆解</div>

                {isArkCutoutBlocked && (
                  <div className="rounded-[10px] border border-warn/35 bg-warn/10 p-3 text-[12px] leading-relaxed text-warn">
                    <div className="flex items-start gap-1.5">
                      <AlertCircle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                      <div>
                        <div>{ARK_CUTOUT_EXCLUSIVE_HINT}</div>
                        <button
                          type="button"
                          onClick={() => openSettingsModal(true, 'providers')}
                          className="mt-1 font-semibold text-accent hover:underline cursor-pointer"
                        >
                          前往设置配置火山方舟 API Key →
                        </button>
                      </div>
                    </div>
                  </div>
                )}

                <SegmentedControl<'cutout' | 'layers'>
                  kind="radio" ariaLabel="抠图方式"
                  size="sm"
                  fullWidth
                  value={cutoutSubMode}
                  onChange={(next) => {
                    if (!busy) setCutoutSubMode(next);
                  }}
                  options={[
                    { value: 'cutout', label: '主体抠图去背' },
                    { value: 'layers', label: '智能图层拆解' },
                  ]}
                />

                {cutoutSubMode === 'cutout' ? (
                  <div className="flex items-center justify-between gap-2 rounded-[12px] border border-line bg-elevated px-3 py-2.5">
                    <span className="text-[13px] font-medium text-fg">主体抠图去背</span>
                    <Badge>透明 PNG</Badge>
                  </div>
                ) : (
                  /* Seedream 5.5 Layer Decomposition */
                  <div className="space-y-3 rounded-[12px] border border-line bg-elevated p-3">
                    <div className="text-[13px] font-semibold text-fg">
                      Seedream 5.5 智能图层拆解
                    </div>

                    <div className="space-y-1">
                      <span className="block text-[11px] font-medium text-fg-muted">
                        拆解指令（可选，留空自动全图拆解）
                      </span>
                      <Input
                        type="text"
                        value={layerPrompt}
                        disabled={busy}
                        onChange={(e) => setLayerPrompt(e.target.value)}
                        placeholder="例如，将人物与背景拆层"
                      />
                    </div>

                    <div className="space-y-1">
                      <div className="flex items-center justify-between text-caption text-fg-muted">
                        <span>最大图层数</span>
                        <span className="font-mono font-medium text-fg tabular-nums">
                          {layerMaxImages} 层
                        </span>
                      </div>
                      <Slider
                        min={4}
                        max={30}
                        step={1}
                        disabled={busy}
                        value={layerMaxImages}
                        onChange={setLayerMaxImages}
                        ariaLabel="最大拆解图层数"
                      />
                    </div>

                    <div className="flex items-center justify-between gap-3 rounded-[8px] border border-line bg-control/60 px-2.5 py-2">
                      <span className="inline-flex items-center gap-1 text-[12px] font-medium text-fg">
                        <span>富文本 OCR 文字识别</span>
                        <HelpTip
                          label="输出文字图层坐标、倾斜角、字号与排版元数据"
                          ariaLabel="富文本 OCR 文字识别说明"
                        />
                      </span>
                      <Switch
                        size="sm"
                        disabled={busy}
                        checked={layerTextRecognition}
                        onChange={setLayerTextRecognition}
                        ariaLabel="富文本 OCR 文字识别"
                      />
                    </div>
                  </div>
                )}
              </div>
            )}

            {activeTool === 'relight' && (
              <div className="space-y-3.5">
                <div className="text-[14px] font-semibold text-fg">交互式影棚打光</div>

                <div className="space-y-1">
                  <div className="flex items-center justify-between text-[12px] text-fg-muted">
                    <span>主光亮度</span>
                    <span className="font-mono text-fg tabular-nums">
                      {Math.round(brightness * 100)}%
                    </span>
                  </div>
                  <Slider
                    min={0.6}
                    max={1.5}
                    step={0.04}
                    value={brightness}
                    onChange={setBrightness}
                    ariaLabel="主光亮度"
                  />
                </div>

                <div className="space-y-1">
                  <div className="flex items-center justify-between text-[12px] text-fg-muted">
                    <span>色温冷暖</span>
                    <span className="font-mono text-fg tabular-nums">
                      {warmth > 0 ? `+${warmth} 暖光` : warmth < 0 ? `${warmth} 冷光` : '0 中性'}
                    </span>
                  </div>
                  <Slider
                    min={-80}
                    max={80}
                    step={5}
                    value={warmth}
                    onChange={setWarmth}
                    ariaLabel="色温冷暖"
                  />
                </div>

                <div className="space-y-1">
                  <div className="flex items-center justify-between text-[12px] text-fg-muted">
                    <span>轮廓光强度</span>
                    <span className="font-mono text-fg tabular-nums">{rimLight}%</span>
                  </div>
                  <Slider
                    min={0}
                    max={100}
                    step={5}
                    value={rimLight}
                    onChange={setRimLight}
                    ariaLabel="轮廓光强度"
                  />
                </div>

                {renderStudioAiModelAndSizeSection()}
              </div>
            )}

            {isBrushTool && (
              <div className="space-y-3">
                <div className="flex items-center justify-between gap-2">
                  <div className="text-[14px] font-semibold text-fg">
                    {activeTool === 'inpaint'
                      ? '局部重绘蒙版'
                      : activeTool === 'erase'
                        ? '涂抹擦除物体'
                        : '画笔涂抹标注'}
                  </div>
                  <Chip
                    active={showBinaryMaskPreview}
                    onClick={() => setShowBinaryMaskPreview((v) => !v)}
                    title="切换黑白二值遮罩预览"
                  >
                    {showBinaryMaskPreview ? (
                      <EyeOff className="h-3 w-3" />
                    ) : (
                      <Eye className="h-3 w-3" />
                    )}
                    <span>黑白遮罩</span>
                  </Chip>
                </div>

                {/* Paint vs Eraser Switch */}
                <SegmentedControl
                  kind="radio" ariaLabel="画笔模式"
                  size="sm"
                  fullWidth
                  value={brushMode}
                  onChange={setBrushMode}
                  options={[
                    {
                      value: 'paint',
                      label: '画笔涂抹',
                      icon: <Paintbrush className="h-3.5 w-3.5" />,
                    },
                    {
                      value: 'erase',
                      label: '橡皮擦',
                      icon: <Eraser className="h-3.5 w-3.5" />,
                    },
                  ]}
                />

                <div className="space-y-1">
                  <div className="flex items-center justify-between text-[12px] text-fg-muted">
                    <span>笔刷粗细</span>
                    <span className="font-mono text-fg tabular-nums">{brushSize}px</span>
                  </div>
                  <Slider
                    min={6}
                    max={96}
                    value={brushSize}
                    onChange={setBrushSize}
                    ariaLabel="笔刷粗细"
                  />
                </div>

                {activeTool === 'annotate' && brushMode === 'paint' && (
                  <div className="flex items-center gap-2">
                    {ANNOTATE_SWATCHES.map((c) => (
                      <button
                        key={c}
                        type="button"
                        onClick={() => setBrushColor(c)}
                        style={{ backgroundColor: c }}
                        aria-label={`画笔颜色 ${c}`}
                        className={`relative h-6 w-6 rounded-[6px] cursor-pointer ${
                          brushColor === c
                            ? 'ring-2 ring-accent ring-offset-2 ring-offset-panel'
                            : ''
                        }`}
                      >
                        <span className="pointer-events-none block h-full w-full rounded-[6px] ring-1 ring-inset ring-black/20 dark:ring-white/20" />
                      </button>
                    ))}
                  </div>
                )}

                {/* Undo + Clear Toolbar */}
                <div className="grid grid-cols-2 gap-2">
                  <Button
                    variant="secondary"
                    size="sm"
                    disabled={undoCount === 0 || busy || !canEditActiveCanvas}
                    onClick={handleUndoStroke}
                    icon={<RotateCcw className="h-3.5 w-3.5" />}
                    className="tabular-nums"
                  >
                    撤销{undoCount > 0 ? ` (${undoCount})` : ''}
                  </Button>
                  <Button
                    variant="secondary"
                    size="sm"
                    disabled={busy || !canEditActiveCanvas}
                    onClick={handleClearMask}
                    icon={<Trash2 className="h-3.5 w-3.5" />}
                  >
                    清空选区
                  </Button>
                </div>

                {activeTool !== 'erase' && (
                  <Textarea
                    rows={3}
                    value={editPrompt}
                    onChange={(e) => setEditPrompt(e.target.value)}
                    placeholder={
                      activeTool === 'inpaint'
                        ? '例如，把眼镜换成墨镜'
                        : '生成要求（留空仅导出标注图）'
                    }
                    className="resize-none"
                  />
                )}

                {brushWarning && (
                  <div className="flex items-center gap-1.5 rounded-[8px] border border-warn/30 bg-warn/10 px-2.5 py-2 text-[12px] font-medium text-warn">
                    <AlertCircle className="h-3.5 w-3.5 shrink-0" />
                    <span>{brushWarning}</span>
                  </div>
                )}

                {renderStudioAiModelAndSizeSection()}
              </div>
            )}

            {activeTool === 'angle' && (
              <div className="space-y-3.5">
                <div className="text-[14px] font-semibold text-fg">多角度机位控制</div>

                <div className="space-y-1">
                  <div className="flex items-center justify-between text-[12px] text-fg-muted">
                    <span>水平旋转角度</span>
                    <span className="font-mono text-fg tabular-nums">
                      {yaw === 0 ? '0° 正面' : yaw > 0 ? `+${yaw}° 右转` : `${yaw}° 左转`}
                    </span>
                  </div>
                  <Slider
                    min={-90}
                    max={90}
                    step={15}
                    value={yaw}
                    onChange={setYaw}
                    ariaLabel="水平旋转角度"
                  />
                </div>

                <div className="space-y-1.5">
                  <span className="block text-[12px] text-fg-muted">俯仰角度</span>
                  <SegmentedControl
                    kind="radio" ariaLabel="俯仰角"
                    size="sm"
                    fullWidth
                    value={pitch}
                    onChange={setPitch}
                    options={[
                      { value: '俯拍', label: '俯拍' },
                      { value: '平视', label: '平视' },
                      { value: '仰拍', label: '仰拍' },
                    ]}
                  />
                </div>

                <div className="space-y-1.5">
                  <span className="block text-[12px] text-fg-muted">镜头景别</span>
                  <SegmentedControl
                    kind="radio" ariaLabel="景别"
                    size="sm"
                    fullWidth
                    value={shotZoom}
                    onChange={setShotZoom}
                    options={[
                      { value: '特写', label: '特写' },
                      { value: '中景', label: '中景' },
                      { value: '广角', label: '广角' },
                    ]}
                  />
                </div>

                {renderStudioAiModelAndSizeSection()}
              </div>
            )}

            {activeTool === 'resize' && (
              <div className="space-y-3.5">
                <div>
                  <div className="text-[14px] font-semibold text-fg">调整像素尺寸</div>
                  <p className="mt-0.5 text-[12px] text-fg-muted tabular-nums">
                    原始尺寸：{origSize.w} × {origSize.h} px
                  </p>
                </div>

                <div className="grid grid-cols-2 gap-2.5">
                  <label className="block space-y-1">
                    <span className="block text-[12px] text-fg-muted">宽度 (W)</span>
                    <Input
                      type="number"
                      min={64}
                      max={4096}
                      value={targetW}
                      onChange={(e) => {
                        const nw = Number(e.target.value) || 64;
                        setTargetW(nw);
                        if (lockAspect && origSize.w > 0) {
                          setTargetH(Math.round((nw * origSize.h) / origSize.w));
                        }
                      }}
                      className="tabular-nums"
                    />
                  </label>
                  <label className="block space-y-1">
                    <span className="block text-[12px] text-fg-muted">高度 (H)</span>
                    <Input
                      type="number"
                      min={64}
                      max={4096}
                      value={targetH}
                      onChange={(e) => {
                        const nh = Number(e.target.value) || 64;
                        setTargetH(nh);
                        if (lockAspect && origSize.h > 0) {
                          setTargetW(Math.round((nh * origSize.w) / origSize.h));
                        }
                      }}
                      className="tabular-nums"
                    />
                  </label>
                </div>

                <div className="flex items-center justify-between rounded-[8px] border border-line bg-elevated px-3 py-2">
                  <span className="text-[12px] font-medium text-fg">保持原始宽高比</span>
                  <Switch
                    size="sm"
                    checked={lockAspect}
                    onChange={setLockAspect}
                    ariaLabel="保持原始宽高比"
                  />
                </div>
              </div>
            )}

            {/* Sticky Primary CTA Footer */}
            <div className="sticky bottom-0 mt-4 space-y-2 border-t border-line bg-panel pt-3 pb-5">
              <ImageStudioPlan tool={activeTool} title={activeNode.data.title} model={planModel}
                quoteParams={activeTool === 'cutout' ? cutoutParams(cutoutSubMode === 'layers') : { size: effectiveStudioSize }}
                size={effectiveStudioSize} input={origSizeKnown ? origSize : null} output={{ w: targetW, h: targetH }}
                rect={cropRect} grid={gridDim} hasPrompt={!!editPrompt.trim()} ratio={outpaintRatio}
                layers={cutoutSubMode === 'layers'} blocked={planBlock} configure={() => openSettingsModal(true, 'providers')} />
              {activeTool === 'outpaint' && (
                <Button
                  variant="primary"
                  loading={busy}
                  disabled={!canEditActiveCanvas || !!planBlock}
                  onClick={() => void handleOutpaintGenerate()}
                  icon={<Maximize2 className="h-3.5 w-3.5" />}
                  className="w-full"
                >
                  智能扩图（生成 {outpaintRatio} 新节点）
                </Button>
              )}

              {activeTool === 'crop' && (
                <Button
                  variant="primary"
                  loading={busy}
                  disabled={!canEditActiveCanvas}
                  onClick={() => void handleConfirmCrop()}
                  icon={<Crop className="h-3.5 w-3.5" />}
                  className="w-full"
                >
                  应用裁剪（生成相连新节点）
                </Button>
              )}

              {activeTool === 'split' && (
                <Button
                  variant="primary"
                  loading={busy}
                  disabled={!canEditActiveCanvas || busy || gridResult?.failed.length === 0}
                  onClick={() => void handleConfirmGridSplit()}
                  icon={<Grid className="h-3.5 w-3.5" />}
                  className="w-full tabular-nums"
                >
                  {gridResult ? gridResult.failed.length
                    ? `重试 ${gridResult.failed.length} 个失败切片` : '请核对画布上的切片'
                    : `切分为 ${gridDim * gridDim} 个图片节点`}
                </Button>
              )}

              {activeTool === 'cutout' && cutoutSubMode === 'cutout' && (
                <Button
                  variant="primary"
                  disabled={busy || !canEditActiveCanvas || isArkCutoutBlocked}
                  title={isArkCutoutBlocked ? ARK_CUTOUT_EXCLUSIVE_HINT : undefined}
                  onClick={handleSmartCutoutGenerate}
                  icon={<Sparkles className="h-3.5 w-3.5" />}
                  className="w-full"
                >
                  一键主体抠图去背
                </Button>
              )}

              {activeTool === 'cutout' && cutoutSubMode === 'layers' && (
                <Button
                  variant="primary"
                  disabled={busy || !canEditActiveCanvas || isArkCutoutBlocked}
                  title={isArkCutoutBlocked ? ARK_CUTOUT_EXCLUSIVE_HINT : undefined}
                  onClick={handleLayerDecompositionGenerate}
                  icon={<Layers className="h-3.5 w-3.5" />}
                  className="w-full"
                >
                  Seedream 5.5 智能图层拆解
                </Button>
              )}

              {activeTool === 'relight' && (
                <>
                  <Button
                    variant="secondary"
                    loading={busy}
                    disabled={!canEditActiveCanvas}
                    onClick={() => void handleRelightExport()}
                    className="w-full"
                  >
                    直接导出为新节点
                  </Button>
                  <Button
                    variant="primary"
                    disabled={busy || !canEditActiveCanvas || !!planBlock}
                    onClick={handleRelightAiGenerate}
                    icon={<Sparkles className="h-3.5 w-3.5" />}
                    className="w-full"
                  >
                    模型 AI 重打光生成
                  </Button>
                </>
              )}

              {activeTool === 'annotate' && editPrompt.trim() && (
                <Button variant="secondary" className="w-full" disabled={busy || !canEditActiveCanvas}
                  onClick={() => void handleSubmitBrushTask(true)}>仅保存标注副本</Button>
              )}
              {isBrushTool && (
                <Button
                  variant="primary"
                  loading={busy}
                  disabled={!canEditActiveCanvas || (showStudioAiModelSelector && !!planBlock)}
                  onClick={() => void handleSubmitBrushTask()}
                  className="w-full"
                >
                  {activeTool === 'erase' ? 'AI 擦除并生成' : activeTool === 'inpaint' ? 'AI 局部重绘' :
                    editPrompt.trim() ? '按标注 AI 生成' : '保存标注副本'}
                </Button>
              )}

              {activeTool === 'angle' && (
                <Button
                  variant="primary"
                  disabled={busy || !canEditActiveCanvas || !!planBlock}
                  onClick={handleMultiAngleGenerate}
                  icon={<Camera className="h-3.5 w-3.5" />}
                  className="w-full"
                >
                  生成新机位图片节点
                </Button>
              )}

              {activeTool === 'resize' && (
                <Button
                  variant="primary"
                  loading={busy}
                  disabled={!canEditActiveCanvas}
                  onClick={() => void handleConfirmResize()}
                  icon={<Maximize className="h-3.5 w-3.5" />}
                  className="w-full"
                >
                  导出新尺寸图片节点
                </Button>
              )}
            </div>
          </div>
        </div>
      </div>
    </div>,
    document.body,
  );
}
