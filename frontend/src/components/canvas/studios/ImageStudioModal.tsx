import {
  type PointerEvent as ReactPointerEvent,
  useCallback,
  useEffect,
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
  Layers,
  Maximize,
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
  IconButton,
  Input,
  SegmentedControl,
  type SegmentedOption,
  Slider,
  Switch,
  Textarea,
} from '@/components/ui';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { usePresence } from '@/hooks/usePresence';
import { executeNodeDirect, uploadAssetFile } from '@/lib/api';
import { LAYERS } from '@/lib/layers';
import {
  compositeMaskOverlayToFile,
  cropImageToFile,
  exportBinaryMaskAndBboxFromCanvas,
  relightImageToFile,
  resizeImageToFile,
  splitGridImageToFiles,
} from '@/lib/mediaTools';
import { flushPendingNodeMutations, useCanvasStore } from '@/store/useCanvasStore';
import { type ImageStudioTool, useRuntimeStore } from '@/store/useRuntimeStore';
import type { LumenMediaNode, LumenNode } from '@/types/canvas';

const EMPTY_NODES: LumenNode[] = [];
const MAX_MASK_SIDE = 1280;
const MAX_UNDO_STEPS = 15;
const SEEDREAM_55_MODEL_ID = 'volcengine:doubao-seedream-5-5-261028';

const STUDIO_TOOL_OPTIONS: SegmentedOption<ImageStudioTool>[] = [
  { value: 'crop', label: '裁剪', icon: <Crop className="h-3.5 w-3.5" /> },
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

function buildCleanStudioBaseParams(
  rawParams?: Record<string, unknown> | null,
): Record<string, unknown> {
  const next: Record<string, unknown> = {
    ...(rawParams ?? {}),
    is_uploaded: false,
  };
  delete next.layer_decomposition;
  delete next.layer_decomposition_options;
  delete next.mask_url;
  delete next.mask_bbox_pct;
  delete next._ephemeral_inpaint;
  delete next.reference_image_url;
  delete next.image_url;
  delete next.annotated_ref_url;
  delete next.max_images;
  delete next.layer_max_images;
  delete next.text_recognition;
  delete next.optimize_prompt_options;
  delete next.optimize_prompt_mode;
  delete next.sequential_image_generation;
  delete next.sequential_image_generation_options;
  return next;
}

export function ImageStudioModal() {
  const nodeId = useRuntimeStore((s) => s.imageStudioNodeId);
  const activeTool = useRuntimeStore((s) => s.imageStudioTool);
  const openImageStudio = useRuntimeStore((s) => s.openImageStudio);
  const setNodeRuntime = useRuntimeStore((s) => s.setNodeRuntime);
  const setComposerBanner = useRuntimeStore((s) => s.setComposerBanner);
  const showToast = useRuntimeStore((s) => s.showToast);

  const canEditActiveCanvas = useCanvasStore((s) => s.canEditActiveCanvas);
  const nodes = useCanvasStore((s) => (nodeId ? s.nodes : EMPTY_NODES));
  const addNode = useCanvasStore((s) => s.addNode);
  const onConnect = useCanvasStore((s) => s.onConnect);
  const branchDownstreamNode = useCanvasStore((s) => s.branchDownstreamNode);
  const updateNodeData = useCanvasStore((s) => s.updateNodeData);

  const node = nodes.find(
    (n): n is LumenMediaNode =>
      n.id === nodeId && n.type === 'mediaNode' && n.data.modality === 'image',
  );
  const imgUrl = node?.data.output?.url || node?.data.output?.thumbnail_url || '';
  const open = Boolean(node && imgUrl);
  const isOpen = open;
  const presence = usePresence(open, 200);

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

  // 3. Relight state
  const [lightPos, setLightPos] = useState({ x: 0.3, y: 0.25 });
  const [brightness, setBrightness] = useState(1.08);
  const [warmth, setWarmth] = useState(25);
  const [rimLight, setRimLight] = useState(35);

  // 4. Brush mask state (inpaint / erase / annotate)
  const maskCanvasRef = useRef<HTMLCanvasElement | null>(null);
  const binaryPreviewCanvasRef = useRef<HTMLCanvasElement | null>(null);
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

  // 5. Multi-angle state
  const [yaw, setYaw] = useState(35);
  const [pitch, setPitch] = useState<'俯拍' | '平视' | '仰拍'>('平视');
  const [shotZoom, setShotZoom] = useState<'特写' | '中景' | '广角'>('中景');

  // 6. Resize & intrinsic size state
  const [origSize, setOrigSize] = useState({ w: 1024, h: 1024 });
  const [targetW, setTargetW] = useState(1024);
  const [targetH, setTargetH] = useState(1024);
  const [lockAspect, setLockAspect] = useState(true);

  // 7. Layer decomposition state (Seedream 5.5)
  const [layerPrompt, setLayerPrompt] = useState('');
  const [layerMaxImages, setLayerMaxImages] = useState(15);
  const [layerTextRecognition, setLayerTextRecognition] = useState(false);

  useEscapeLayer(
    isOpen,
    () => {
      if (!busy) openImageStudio(null);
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

  const syncBinaryMaskPreviewCanvas = useCallback(() => {
    const srcCvs = maskCanvasRef.current;
    const dstCvs = binaryPreviewCanvasRef.current;
    if (!srcCvs || !dstCvs) return;
    const srcCtx = srcCvs.getContext('2d');
    const dstCtx = dstCvs.getContext('2d');
    if (!srcCtx || !dstCtx) return;

    const w = srcCvs.width;
    const h = srcCvs.height;
    if (w <= 0 || h <= 0) return;
    if (dstCvs.width !== w) dstCvs.width = w;
    if (dstCvs.height !== h) dstCvs.height = h;

    const srcImg = srcCtx.getImageData(0, 0, w, h);
    const outImg = dstCtx.createImageData(w, h);
    const s = srcImg.data;
    const d = outImg.data;

    for (let i = 0; i < s.length; i += 4) {
      const fg = s[i + 3] > 16 ? 255 : 0;
      d[i] = fg;
      d[i + 1] = fg;
      d[i + 2] = fg;
      d[i + 3] = 255;
    }
    dstCtx.putImageData(outImg, 0, 0);
  }, []);

  const isBrushTool =
    activeTool === 'inpaint' || activeTool === 'erase' || activeTool === 'annotate';

  useEffect(() => {
    if (!open || !nodeId) {
      backdropPointerDownRef.current = false;
      relightDragRef.current = null;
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
    setLightPos({ x: 0.3, y: 0.25 });
    setBrightness(1.08);
    setWarmth(25);
    setRimLight(35);
    setBrushSize(26);
    setBrushMode('paint');
    setShowBinaryMaskPreview(false);
    setBrushWarning(null);
    setBrushColor('#ffffff');
    setEditPrompt('');
    setYaw(35);
    setPitch('平视');
    setShotZoom('中景');
    setLockAspect(true);
    setLayerPrompt('');
    setLayerMaxImages(15);
    setLayerTextRecognition(false);
    const loadedImg = stageImgRef.current;
    const curNodeImgUrl = useCanvasStore
      .getState()
      .nodes.find((n): n is LumenMediaNode => n.id === nodeId && n.type === 'mediaNode')?.data
      .output?.url;
    const readyNatural =
      Boolean(loadedImg && loadedImg.complete && loadedImg.naturalWidth > 0) &&
      (!curNodeImgUrl || loadedImg?.getAttribute('src') === curNodeImgUrl);
    const initW = readyNatural ? loadedImg!.naturalWidth : 1024;
    const initH = readyNatural ? loadedImg!.naturalHeight || 1024 : 1024;
    setOrigSize({ w: initW, h: initH });
    setTargetW(initW);
    setTargetH(initH);
    undoStackRef.current = [];
    setUndoCount(0);
    lastPtRef.current = null;
    drawingRef.current = false;
    const cvs = maskCanvasRef.current;
    if (cvs) {
      cvs.getContext('2d')?.clearRect(0, 0, cvs.width, cvs.height);
    }
  }, [open, nodeId]);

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
  }, [activeTool, nodeId]);

  useLayoutEffect(() => {
    if (!isBrushTool) return;
    const cvs = maskCanvasRef.current;
    if (!cvs) return;
    const hasActiveStrokes = drawingRef.current || undoStackRef.current.length > 0;
    if (hasActiveStrokes && cvs.width > 0 && cvs.height > 0) {
      return;
    }
    if (cvs.width !== maskIntrinsicSize.w) cvs.width = maskIntrinsicSize.w;
    if (cvs.height !== maskIntrinsicSize.h) cvs.height = maskIntrinsicSize.h;
    const binCvs = binaryPreviewCanvasRef.current;
    if (binCvs) {
      if (binCvs.width !== maskIntrinsicSize.w) binCvs.width = maskIntrinsicSize.w;
      if (binCvs.height !== maskIntrinsicSize.h) binCvs.height = maskIntrinsicSize.h;
    }
  }, [
    isBrushTool,
    activeTool,
    nodeId,
    presence.mounted,
    maskIntrinsicSize.w,
    maskIntrinsicSize.h,
  ]);

  useEffect(() => {
    if (showBinaryMaskPreview) {
      syncBinaryMaskPreviewCanvas();
    }
  }, [showBinaryMaskPreview, syncBinaryMaskPreviewCanvas]);

  const activeNode = node ?? lastNodeRef.current;
  const activeImgUrl = imgUrl || lastUrlRef.current;

  if (!presence.mounted || !activeNode || !activeImgUrl || typeof document === 'undefined') {
    return null;
  }

  const spawnUploadedImageNode = async (
    file: File,
    titleSuffix: string,
    posOffset = { dx: 320, dy: 0 },
  ) => {
    const uploaded = await uploadAssetFile(file);
    const nid = addNode(
      'image',
      { x: activeNode.position.x + posOffset.dx, y: activeNode.position.y + posOffset.dy },
      {
        title: `${activeNode.data.title} · ${titleSuffix}`,
        executionMode: 'manual',
        prompt: `${activeNode.data.prompt || activeNode.data.title} (${titleSuffix})`,
        output: {
          url: uploaded.url,
          thumbnail_url: uploaded.thumbnail_url,
          active_version: 1,
          versions: [
            {
              version: 1,
              prompt: titleSuffix,
              created_at: new Date().toISOString(),
              url: uploaded.url,
              thumbnail_url: uploaded.thumbnail_url,
            },
          ],
        },
      },
    );
    onConnect({ source: activeNode.id, target: nid, sourceHandle: null, targetHandle: null });
    setNodeRuntime(nid, { status: 'done', progress: 100 });
    return nid;
  };

  const applyAspectPreset = (preset: string) => {
    setCropPreset(preset);
    if (preset === 'free') {
      setCropRect({ x: 0.1, y: 0.1, w: 0.8, h: 0.8 });
      return;
    }
    const [rw, rh] = preset.split(':').map(Number);
    const desired = rw / rh;
    const imgAspect = origSize.w / Math.max(1, origSize.h);
    const nw = desired / imgAspect;
    const nh = imgAspect / desired;
    if (nw < nh) {
      const cw = Math.max(0.05, Math.min(1, nw * 0.9));
      setCropRect({ x: (1 - cw) / 2, y: 0.05, w: cw, h: 0.9 });
    } else {
      const ch = Math.max(0.05, Math.min(1, nh * 0.9));
      setCropRect({ x: 0.05, y: (1 - ch) / 2, w: 0.9, h: ch });
    }
  };

  const handleConfirmCrop = async () => {
    if (!canEditActiveCanvas) return;
    setBusy(true);
    try {
      const file = await cropImageToFile(activeImgUrl, cropRect, `${activeNode.id}_crop.png`);
      await spawnUploadedImageNode(file, '裁剪');
      openImageStudio(null);
      setComposerBanner({ kind: 'delivered', agentText: '已裁剪并在右侧生成相连的新图片节点' });
    } catch (err) {
      setComposerBanner({
        kind: 'error',
        text: err instanceof Error ? err.message : '裁剪导出失败',
      });
    } finally {
      setBusy(false);
    }
  };

  const handleConfirmGridSplit = async () => {
    if (!canEditActiveCanvas) return;
    setBusy(true);
    try {
      const slices = await splitGridImageToFiles(
        activeImgUrl,
        gridDim,
        gridDim,
        activeNode.data.title,
      );
      for (const sl of slices) {
        await spawnUploadedImageNode(sl.file, `#${sl.row * gridDim + sl.col + 1}`, {
          dx: 340 + sl.col * 290,
          dy: (sl.row - Math.floor(gridDim / 2)) * 270,
        });
      }
      openImageStudio(null);
      setComposerBanner({
        kind: 'delivered',
        agentText: `已按 ${gridDim}×${gridDim} 宫格切分为 ${slices.length} 个独立图片节点`,
      });
    } catch (err) {
      setComposerBanner({
        kind: 'error',
        text: err instanceof Error ? err.message : '宫格切分失败',
      });
    } finally {
      setBusy(false);
    }
  };

  const handleRelightExport = async () => {
    if (!canEditActiveCanvas) return;
    setBusy(true);
    try {
      const file = await relightImageToFile(
        activeImgUrl,
        { lightX: lightPos.x, lightY: lightPos.y, brightness, warmth, rimLight },
        `${activeNode.id}_relight.png`,
      );
      await spawnUploadedImageNode(file, '光影导出');
      openImageStudio(null);
      setComposerBanner({ kind: 'delivered', agentText: '已将打光效果直接导出为新图片节点' });
    } catch (err) {
      setComposerBanner({
        kind: 'error',
        text: err instanceof Error ? err.message : '打光导出失败',
      });
    } finally {
      setBusy(false);
    }
  };

  const handleRelightAiGenerate = () => {
    if (!canEditActiveCanvas) return;
    const dirDesc = `${lightPos.x < 0.4 ? '左侧' : lightPos.x > 0.6 ? '右侧' : '正面'}${lightPos.y < 0.4 ? '顶光' : '柔光'}`;
    const tempDesc = warmth > 15 ? '暖金色调' : warmth < -15 ? '清冷蓝调' : '自然中性色温';
    const prompt = `${activeNode.data.prompt || activeNode.data.title} · [AI 重新打光：${dirDesc}，${tempDesc}，轮廓光强度 ${rimLight}%]`;
    const nextParams = {
      ...buildCleanStudioBaseParams(activeNode.data.params),
      reference_images: [activeImgUrl],
    };
    const newId = branchDownstreamNode(activeNode.id, 'image');
    if (!newId) return;
    setNodeRuntime(newId, { status: 'generating', progress: 20, message: 'Seedream 正在重打光...' });
    openImageStudio(null);
    setComposerBanner({ kind: 'delivered', agentText: '正在右侧新节点生成 AI 重打光结果' });
    void (async () => {
      try {
        await updateNodeData(newId, {
          title: `${activeNode.data.title} · AI重打光`,
          prompt,
          model: activeNode.data.model,
          params: nextParams,
        });
        await flushPendingNodeMutations([newId]);
        await executeNodeDirect(newId, prompt, activeNode.data.model, nextParams);
      } catch (err) {
        const msg = err instanceof Error ? err.message : '生成失败';
        setNodeRuntime(newId, { status: 'failed', progress: 0, message: msg });
        setComposerBanner({ kind: 'error', text: msg });
      }
    })();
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

    if (showBinaryMaskPreview) {
      syncBinaryMaskPreviewCanvas();
    }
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
      if (showBinaryMaskPreview) {
        syncBinaryMaskPreviewCanvas();
      }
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
    if (showBinaryMaskPreview) {
      syncBinaryMaskPreviewCanvas();
    }
  };

  const handleSubmitBrushTask = async () => {
    if (!canEditActiveCanvas || !maskCanvasRef.current) return;
    setBrushWarning(null);
    setBusy(true);
    try {
      const { maskFile, hasPixels, bboxPct } = await exportBinaryMaskAndBboxFromCanvas(
        maskCanvasRef.current,
        `${activeNode.id}_${activeTool}_mask.png`,
      );
      if (!hasPixels) {
        const warnText = '请先在图片上涂抹需要重绘或擦除的区域';
        setBrushWarning(warnText);
        showToast(warnText, 'warning');
        setBusy(false);
        return;
      }

      const baseParams = buildCleanStudioBaseParams(activeNode.data.params);

      if (activeTool === 'annotate') {
        const compFile = await compositeMaskOverlayToFile(
          activeImgUrl,
          maskCanvasRef.current,
          `${activeNode.id}_${activeTool}.png`,
        );
        const trimmedEditPrompt = editPrompt.trim();
        if (!trimmedEditPrompt) {
          await spawnUploadedImageNode(compFile, '画笔标注');
          openImageStudio(null);
          setComposerBanner({ kind: 'delivered', agentText: '已将画笔标注保存为新参考节点' });
          return;
        }
        const uploadedRef = await uploadAssetFile(compFile);
        const label = '按画笔标注修改';
        const prompt = `根据图片上的画笔标注进行编辑：${trimmedEditPrompt}。移除所有标注/涂鸦线条，保持原构图不变。`;
        const nextParams: Record<string, unknown> = {
          ...baseParams,
          reference_images: [uploadedRef.url],
          annotated_ref_url: uploadedRef.url,
        };
        delete nextParams.mask_url;
        delete nextParams.mask_bbox_pct;
        const newId = branchDownstreamNode(activeNode.id, 'image');
        if (!newId) return;
        setNodeRuntime(newId, { status: 'generating', progress: 20, message: `${label}生成中...` });
        openImageStudio(null);
        setComposerBanner({ kind: 'delivered', agentText: `正在右侧新节点执行「${label}」` });
        void (async () => {
          try {
            await updateNodeData(newId, {
              title: `${activeNode.data.title} · ${label}`,
              prompt,
              model: activeNode.data.model,
              params: nextParams,
            });
            await flushPendingNodeMutations([newId]);
            await executeNodeDirect(newId, prompt, activeNode.data.model, nextParams);
          } catch (err) {
            const msg = err instanceof Error ? err.message : '生成失败';
            setNodeRuntime(newId, { status: 'failed', progress: 0, message: msg });
            setComposerBanner({ kind: 'error', text: msg });
          }
        })();
        return;
      }

      const uploadedMask = await uploadAssetFile(maskFile);
      const label = activeTool === 'erase' ? '智能擦除涂抹区域' : '局部重绘';
      const prompt = `${activeNode.data.prompt || activeNode.data.title} · [${label}：${editPrompt.trim() || '自然修复融合涂抹区域'}]`;
      const nextParams: Record<string, unknown> = {
        ...baseParams,
        mask_url: uploadedMask.url,
        mask_bbox_pct: bboxPct,
        reference_images: [activeImgUrl],
      };
      const newId = branchDownstreamNode(activeNode.id, 'image');
      if (!newId) return;
      setNodeRuntime(newId, { status: 'generating', progress: 20, message: `${label}生成中...` });
      openImageStudio(null);
      setComposerBanner({ kind: 'delivered', agentText: `正在右侧新节点执行「${label}」` });
      void (async () => {
        try {
          await updateNodeData(newId, {
            title: `${activeNode.data.title} · ${label}`,
            prompt,
            model: activeNode.data.model,
            params: nextParams,
          });
          await flushPendingNodeMutations([newId]);
          await executeNodeDirect(newId, prompt, activeNode.data.model, nextParams);
        } catch (err) {
          const msg = err instanceof Error ? err.message : '生成失败';
          setNodeRuntime(newId, { status: 'failed', progress: 0, message: msg });
          setComposerBanner({ kind: 'error', text: msg });
        }
      })();
    } catch (err) {
      setComposerBanner({
        kind: 'error',
        text: err instanceof Error ? err.message : '提交涂抹编辑失败',
      });
    } finally {
      setBusy(false);
    }
  };

  const handleMultiAngleGenerate = () => {
    if (!canEditActiveCanvas) return;
    const yawLabel = yaw === 0 ? '正面 0°' : yaw > 0 ? `右旋 ${yaw}°` : `左旋 ${Math.abs(yaw)}°`;
    const prompt = `${activeNode.data.prompt || activeNode.data.title} · [多角度重拍：水平旋转 ${yawLabel}，${pitch}视角，${shotZoom}景别，保持人物与主体细节完全一致]`;
    const nextParams = {
      ...buildCleanStudioBaseParams(activeNode.data.params),
      reference_images: [activeImgUrl],
    };
    const newId = branchDownstreamNode(activeNode.id, 'image');
    if (!newId) return;
    setNodeRuntime(newId, { status: 'generating', progress: 20, message: '多角度生成中...' });
    openImageStudio(null);
    setComposerBanner({ kind: 'delivered', agentText: `正在右侧生成「${yawLabel} · ${pitch}」新视角` });
    void (async () => {
      try {
        await updateNodeData(newId, {
          title: `${activeNode.data.title} · ${yawLabel}${pitch}`,
          prompt,
          model: activeNode.data.model,
          params: nextParams,
        });
        await flushPendingNodeMutations([newId]);
        await executeNodeDirect(newId, prompt, activeNode.data.model, nextParams);
      } catch (err) {
        const msg = err instanceof Error ? err.message : '生成失败';
        setNodeRuntime(newId, { status: 'failed', progress: 0, message: msg });
        setComposerBanner({ kind: 'error', text: msg });
      }
    })();
  };

  const handleConfirmResize = async () => {
    if (!canEditActiveCanvas) return;
    setBusy(true);
    try {
      const file = await resizeImageToFile(
        activeImgUrl,
        targetW,
        targetH,
        `${activeNode.id}_${targetW}x${targetH}.png`,
      );
      await spawnUploadedImageNode(file, `${targetW}×${targetH}`);
      openImageStudio(null);
      setComposerBanner({
        kind: 'delivered',
        agentText: `已调整像素尺寸为 ${targetW}×${targetH} 并生成新节点`,
      });
    } catch (err) {
      setComposerBanner({
        kind: 'error',
        text: err instanceof Error ? err.message : '调整尺寸失败',
      });
    } finally {
      setBusy(false);
    }
  };

  const handleSmartCutoutGenerate = () => {
    if (!canEditActiveCanvas || busy) return;
    const model = SEEDREAM_55_MODEL_ID;
    const prompt = '保留原图主体完整轮廓、细节与发丝边缘，精准去除背景输出纯透明底 PNG';
    const nextParams: Record<string, unknown> = {
      ...buildCleanStudioBaseParams(activeNode.data.params),
      transparent_bg: true,
      reference_images: [activeImgUrl],
    };
    delete nextParams.background;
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
    void Promise.resolve(
      updateNodeData(newId, {
        title: `${activeNode.data.title} · 透明抠图`,
        prompt,
        model,
        params: nextParams,
      }),
    )
      .then(() => flushPendingNodeMutations([newId]))
      .then(() => executeNodeDirect(newId, prompt, model, nextParams))
      .catch((err) => {
        const msg = err instanceof Error ? err.message : '主体抠图失败';
        setNodeRuntime(newId, { status: 'failed', progress: 0, message: msg });
        setComposerBanner({ kind: 'error', text: msg });
      });
  };

  const handleLayerDecompositionGenerate = () => {
    if (!canEditActiveCanvas || busy) return;
    const model = SEEDREAM_55_MODEL_ID;
    const prompt = layerPrompt.trim();
    const clampedMaxImages = Math.max(4, Math.min(30, Math.round(layerMaxImages)));
    const nextParams: Record<string, unknown> = {
      ...buildCleanStudioBaseParams(activeNode.data.params),
      layer_decomposition: true,
      layer_decomposition_options: {
        max_images: clampedMaxImages,
        text_recognition: layerTextRecognition,
      },
      reference_images: [activeImgUrl],
    };
    delete nextParams.transparent_bg;
    delete nextParams.background;
    if (String(nextParams.size ?? '').trim().toUpperCase() === '4K') {
      delete nextParams.size;
    }
    if (String(nextParams.resolution ?? '').trim().toUpperCase() === '4K') {
      delete nextParams.resolution;
    }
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
    void Promise.resolve(
      updateNodeData(newId, {
        title: `${activeNode.data.title} · 图层拆解`,
        prompt,
        model,
        params: nextParams,
      }),
    )
      .then(() => flushPendingNodeMutations([newId]))
      .then(() => executeNodeDirect(newId, prompt, model, nextParams))
      .catch((err) => {
        const msg = err instanceof Error ? err.message : '智能图层拆解失败';
        setNodeRuntime(newId, { status: 'failed', progress: 0, message: msg });
        setComposerBanner({ kind: 'error', text: msg });
      });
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

  return createPortal(
    <div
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
        const shouldClose =
          e.target === e.currentTarget && backdropPointerDownRef.current && !busy;
        backdropPointerDownRef.current = false;
        if (shouldClose) openImageStudio(null);
      }}
      className={`fixed inset-0 flex items-center justify-center p-4 sm:p-6 transition-opacity duration-180 ease-[cubic-bezier(0.2,0.8,0.2,1)] ${
        presence.active
          ? 'bg-scrim opacity-100 backdrop-blur-[6px]'
          : 'pointer-events-none opacity-0'
      }`}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className={`flex max-h-[calc(100dvh-32px)] sm:max-h-[calc(100dvh-48px)] w-full max-w-[1080px] flex-col overflow-hidden rounded-[22px] border border-line-strong/80 bg-shell/96 text-fg shadow-lm-lg backdrop-blur-2xl transition-[opacity,transform] duration-200 ease-[cubic-bezier(0.2,0.8,0.2,1)] ${
          presence.active ? 'scale-100 opacity-100' : 'scale-[0.98] opacity-0'
        }`}
      >
        {/* Top Header Bar */}
        <header className="flex min-h-[56px] shrink-0 items-center justify-between gap-3 border-b border-line px-5 py-2.5 sm:px-6">
          {/* Left: Modality Dot + Source Node Title + Resolution Spec */}
          <div className="flex min-w-0 shrink-0 items-center gap-2">
            <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-[var(--lm-mod-image)]" />
            <span className="max-w-[128px] truncate text-[13px] font-semibold text-fg">
              {activeNode.data.title || '图片节点'}
            </span>
            <Badge className="tabular-nums">
              {origSize.w}×{origSize.h}
            </Badge>
          </div>

          {/* Center: Compact 9-tab studio switcher */}
          <div className="min-w-0 max-w-full overflow-x-auto">
            <div
              role="tablist"
              aria-label="图像工坊工具切换"
              className="inline-flex items-center gap-0.5 rounded-full border border-line bg-control/85 p-0.5"
            >
              {STUDIO_TOOL_OPTIONS.map((opt) => {
                const active = opt.value === activeTool;
                return (
                  <button
                    key={opt.value}
                    type="button"
                    role="tab"
                    aria-selected={active}
                    onClick={() => {
                      if (!busy) openImageStudio(activeNode.id, opt.value);
                    }}
                    className={`inline-flex h-6 shrink-0 items-center justify-center gap-1 rounded-full px-2.5 text-[12px] font-medium whitespace-nowrap transition-all duration-150 cursor-pointer ${
                      active
                        ? 'bg-panel text-fg shadow-lm-sm'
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

          {/* Right: Close IconButton */}
          <IconButton
            disabled={busy}
            onClick={() => {
              if (!busy) openImageStudio(null);
            }}
            aria-label="关闭图像工坊"
            className="-mr-1.5"
          >
            <X className="h-4 w-4" />
          </IconButton>
        </header>

        {/* Interactive Stage + Right Control Inspector */}
        <div className="grid min-h-0 flex-1 grid-cols-1 gap-5 overflow-y-auto p-5 sm:p-6 md:grid-cols-[minmax(0,1fr)_324px] md:overflow-hidden">
          {/* Media Preview Well — dark studio backdrop preserved across themes */}
          <div
            className={`relative flex min-h-[260px] min-w-0 items-center justify-center overflow-hidden rounded-[12px] border border-line p-4 md:min-h-0 ${
              showCheckerboardStage
                ? 'bg-[#14161c] [color-scheme:dark] bg-[linear-gradient(45deg,#252832_25%,transparent_25%),linear-gradient(-45deg,#252832_25%,transparent_25%),linear-gradient(45deg,transparent_75%,#252832_75%),linear-gradient(-45deg,transparent_75%,#252832_75%)] bg-[length:20px_20px] bg-[position:0_0,0_10px,10px_-10px,-10px_0]'
                : 'bg-[#0b0c0f] [color-scheme:dark]'
            }`}
          >
            {activeTool === 'cutout' && (
              <div className="pointer-events-none absolute top-3 left-3 z-10 inline-flex items-center gap-1.5 rounded-[6px] border border-white/15 bg-[#0b0c0f]/85 px-2 py-1 text-[11px] font-medium text-white backdrop-blur-xs">
                <Layers className="h-3 w-3 text-accent" />
                <span>透明 Alpha 通道棋盘格预览</span>
              </div>
            )}

            {/* Tight ZERO-padding wrapper around <img className="block ..."> */}
            <div ref={stageWrapRef} className="relative inline-block max-w-full min-w-0">
              <img
                ref={stageImgRef}
                src={activeImgUrl}
                alt={activeNode.data.title}
                draggable={false}
                onLoad={(e) => {
                  const w = e.currentTarget.naturalWidth || 1024;
                  const h = e.currentTarget.naturalHeight || 1024;
                  setOrigSize({ w, h });
                  setTargetW(w);
                  setTargetH(h);
                }}
                style={
                  activeTool === 'relight'
                    ? {
                        filter: `brightness(${brightness}) contrast(${1 + rimLight * 0.002})`,
                      }
                    : undefined
                }
                className="block max-h-[44dvh] max-w-full w-auto h-auto rounded-[8px] object-contain select-none"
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
                  <canvas
                    ref={maskCanvasRef}
                    onPointerDown={handleMaskPointerDown}
                    onPointerMove={handleMaskPointerMove}
                    onPointerUp={handleMaskPointerUp}
                    onPointerCancel={handleMaskPointerUp}
                    className={`absolute inset-0 h-full w-full touch-none rounded-[8px] ${
                      canEditActiveCanvas ? 'cursor-crosshair' : 'cursor-not-allowed'
                    } ${activeTool === 'annotate' ? 'opacity-95' : 'opacity-65'}`}
                  />
                  <canvas
                    ref={binaryPreviewCanvasRef}
                    className={`pointer-events-none absolute inset-0 h-full w-full rounded-[8px] transition-opacity duration-150 ${
                      showBinaryMaskPreview ? 'opacity-95' : 'opacity-0'
                    }`}
                  />
                  {showBinaryMaskPreview && (
                    <div className="pointer-events-none absolute top-2.5 left-2.5 rounded-[6px] border border-white/20 bg-[#0b0c0f]/85 px-2.5 py-1 text-[11px] font-medium text-white backdrop-blur-xs">
                      黑白遮罩预览（白色 = 重绘区域）
                    </div>
                  )}
                </>
              )}
            </div>
          </div>

          {/* Right Control Inspector */}
          <div className="flex min-h-0 flex-col justify-between rounded-[12px] border border-line bg-panel px-5 pt-5 pb-0 md:overflow-y-auto">
            {!canEditActiveCanvas && (
              <div className="mb-3 rounded-[8px] border border-warn/30 bg-warn/10 px-3 py-2 text-[12px] text-warn">
                当前画布为只读浏览模式，无法生成或导出新节点。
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
                <div>
                  <div className="text-[14px] font-semibold text-fg">快速切分宫格</div>
                  <p className="mt-1 text-[12px] leading-relaxed text-fg-muted">
                    将多机位九宫格或四宫格故事板拆为独立图片节点，保留原节点并自动连线排布。
                  </p>
                </div>

                <div className="grid grid-cols-3 gap-2">
                  {([2, 3, 4] as const).map((d) => (
                    <button
                      key={d}
                      type="button"
                      onClick={() => setGridDim(d)}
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
                <div>
                  <div className="text-[14px] font-semibold text-fg">智能抠图与分层拆解</div>
                  <p className="mt-1 text-[12px] leading-relaxed text-fg-muted">
                    提取高精度发丝级透明底 PNG，或利用 Seedream 5.5 将画面拆解为独立前景与背景图层。
                  </p>
                </div>

                {/* Card 1: 1-Click Smart Cutout */}
                <div className="space-y-2 rounded-[12px] border border-line bg-elevated p-3">
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[13px] font-semibold text-fg">
                      一键主体抠图去背（透明 PNG）
                    </span>
                    <Badge>Alpha PNG</Badge>
                  </div>
                  <p className="text-[12px] leading-relaxed text-fg-muted">
                    完整保留人物或产品主体轮廓与发丝边缘，精准去除背景，生成透明底图片节点。
                  </p>
                </div>

                {/* Card 2: Seedream 5.5 Layer Decomposition */}
                <div className="space-y-3 rounded-[12px] border border-line bg-elevated p-3">
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[13px] font-semibold text-fg">
                      Seedream 5.5 智能图层拆解
                    </span>
                    <Badge tone="accent">最多 99 层 + OCR</Badge>
                  </div>
                  <p className="text-[12px] leading-relaxed text-fg-muted">
                    Seedream 5.5 支持最高 99 层拆解与富文本 OCR（5.0 最高支持 16 层），自动展开为相连的透明 PNG 图层节点。
                  </p>

                  <div className="space-y-1">
                    <span className="block text-[11px] font-medium text-fg-muted">
                      拆解指令（可选，留空自动全图拆解）
                    </span>
                    <Input
                      type="text"
                      value={layerPrompt}
                      disabled={busy}
                      onChange={(e) => setLayerPrompt(e.target.value)}
                      placeholder="例如：将人物、标题文字、装饰元素与背景分别拆层..."
                    />
                  </div>

                  <div className="space-y-1">
                    <div className="flex items-center justify-between text-[11px] text-fg-muted">
                      <span>最大图层数 (max_images)</span>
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
                    <div className="min-w-0">
                      <div className="text-[12px] font-medium text-fg">富文本 OCR 文字识别</div>
                      <div className="text-[10px] leading-snug text-fg-faint">
                        输出文字图层坐标、倾斜角、字号与排版元数据
                      </div>
                    </div>
                    <Switch
                      size="sm"
                      disabled={busy}
                      checked={layerTextRecognition}
                      onChange={setLayerTextRecognition}
                      ariaLabel="富文本 OCR 文字识别"
                    />
                  </div>
                </div>
              </div>
            )}

            {activeTool === 'relight' && (
              <div className="space-y-3.5">
                <div>
                  <div className="text-[14px] font-semibold text-fg">交互式影棚打光</div>
                  <p className="mt-1 text-[12px] leading-relaxed text-fg-muted">
                    点击左侧画面移动光源位置，可直接导出新节点或调用模型重绘光影。
                  </p>
                </div>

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

                <p className="text-[12px] leading-relaxed text-fg-muted">
                  在左侧画面按住鼠标或触控笔连续涂抹目标区域，支持橡皮擦修边与多步撤销。
                </p>

                {/* Paint vs Eraser Switch */}
                <SegmentedControl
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
                        ? '描述涂抹区域要替换成什么（例如：换成墨镜、增加花束）...'
                        : '可选：输入按标注生成的说明（留空则仅导出标注参考图）...'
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
                  disabled={!canEditActiveCanvas}
                  onClick={() => void handleConfirmGridSplit()}
                  icon={<Grid className="h-3.5 w-3.5" />}
                  className="w-full tabular-nums"
                >
                  切分为 {gridDim * gridDim} 个图片节点
                </Button>
              )}

              {activeTool === 'cutout' && (
                <>
                  <Button
                    variant="primary"
                    disabled={busy || !canEditActiveCanvas}
                    onClick={handleSmartCutoutGenerate}
                    icon={<Sparkles className="h-3.5 w-3.5" />}
                    className="w-full"
                  >
                    一键主体抠图去背
                  </Button>
                  <Button
                    variant="secondary"
                    disabled={busy || !canEditActiveCanvas}
                    onClick={handleLayerDecompositionGenerate}
                    icon={<Layers className="h-3.5 w-3.5 text-accent" />}
                    className="w-full"
                  >
                    Seedream 5.5 智能图层拆解
                  </Button>
                </>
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
                    disabled={busy || !canEditActiveCanvas}
                    onClick={handleRelightAiGenerate}
                    icon={<Sparkles className="h-3.5 w-3.5" />}
                    className="w-full"
                  >
                    模型 AI 重打光生成
                  </Button>
                </>
              )}

              {isBrushTool && (
                <Button
                  variant="primary"
                  loading={busy}
                  disabled={!canEditActiveCanvas}
                  onClick={() => void handleSubmitBrushTask()}
                  className="w-full"
                >
                  {activeTool === 'erase' ? '擦除并生成新节点' : '确认执行'}
                </Button>
              )}

              {activeTool === 'angle' && (
                <Button
                  variant="primary"
                  disabled={busy || !canEditActiveCanvas}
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

              <div className="text-[11px] leading-relaxed text-fg-faint">
                非破坏性编辑：原节点完整保留，处理结果将自动排布在右侧相连节点中。
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>,
    document.body,
  );
}
