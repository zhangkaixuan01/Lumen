import { useCallback, useEffect, useRef, useState } from 'react';
import { currentSessionToken, wsBaseUrl } from '@/api/client';
import { claimActiveVoiceAsr, releaseActiveVoiceAsr } from '@/lib/voiceAsrCoordinator';
import { useCanvasStore } from '@/store/useCanvasStore';
import { useRuntimeStore } from '@/store/useRuntimeStore';

interface BrowserSpeechRecognitionInstance {
  lang: string;
  interimResults: boolean;
  continuous: boolean;
  onresult: ((ev: { results: ArrayLike<ArrayLike<{ transcript: string }>> }) => void) | null;
  onend: (() => void) | null;
  onerror?: (() => void) | null;
  start: () => void;
  stop: () => void;
}

export interface UseVoiceAsrOptions {
  onTranscript: (transcript: string) => void;
  getCurrentText?: () => string;
  onStarted?: () => void;
  unsupportedMessage?: string;
}

function downsampleTo16kPcm16(input: Float32Array, inputSampleRate: number): ArrayBuffer {
  const targetRate = 16000;
  if (input.length === 0) {
    return new Int16Array(0).buffer;
  }
  if (inputSampleRate === targetRate) {
    const pcm16 = new Int16Array(input.length);
    for (let i = 0; i < input.length; i += 1) {
      const s = Math.max(-1, Math.min(1, input[i]));
      pcm16[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
    }
    return pcm16.buffer;
  }
  const ratio = inputSampleRate / targetRate;
  const newLength = Math.max(1, Math.round(input.length / ratio));
  const pcm16 = new Int16Array(newLength);
  if (inputSampleRate < targetRate) {
    for (let i = 0; i < newLength; i += 1) {
      const srcPos = i * ratio;
      const idx0 = Math.min(input.length - 1, Math.floor(srcPos));
      const idx1 = Math.min(input.length - 1, idx0 + 1);
      const frac = srcPos - idx0;
      const sample = input[idx0] * (1 - frac) + input[idx1] * frac;
      const clamped = Math.max(-1, Math.min(1, sample));
      pcm16[i] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;
    }
    return pcm16.buffer;
  }
  let offsetResult = 0;
  let offsetBuffer = 0;
  while (offsetResult < pcm16.length) {
    const nextOffsetBuffer = Math.round((offsetResult + 1) * ratio);
    let accum = 0;
    let count = 0;
    for (let i = offsetBuffer; i < nextOffsetBuffer && i < input.length; i += 1) {
      accum += input[i];
      count += 1;
    }
    const sample =
      count > 0 ? accum / count : input[Math.min(input.length - 1, offsetBuffer)];
    const clamped = Math.max(-1, Math.min(1, sample));
    pcm16[offsetResult] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;
    offsetResult += 1;
    offsetBuffer = nextOffsetBuffer;
  }
  return pcm16.buffer;
}

/**
 * Unified voice ASR hook supporting 16kHz PCM WebSocket streaming (`/api/v1/asr/stream`)
 * when server speech credentials are configured, with automatic fallback to Web Speech API.
 */
export function useVoiceAsr({
  onTranscript,
  getCurrentText,
  onStarted,
  unsupportedMessage = '当前浏览器不支持语音输入，请使用 Chrome / Edge 或直接输入文字',
}: UseVoiceAsrOptions) {
  const [dictating, setDictating] = useState(false);

  const onTranscriptRef = useRef(onTranscript);
  const getCurrentTextRef = useRef(getCurrentText);
  const onStartedRef = useRef(onStarted);
  onTranscriptRef.current = onTranscript;
  getCurrentTextRef.current = getCurrentText;
  onStartedRef.current = onStarted;

  const baseTextRef = useRef('');
  const wsRef = useRef<WebSocket | null>(null);
  const closeTimerRef = useRef<number | null>(null);
  const closingGracefullyRef = useRef(false);
  const connectingRef = useRef(false);
  const unmountedRef = useRef(false);
  const stoppedTextSnapshotRef = useRef<string | null>(null);
  const lastEmittedTextRef = useRef<string | null>(null);
  const audioCtxRef = useRef<AudioContext | null>(null);
  const sourceRef = useRef<MediaStreamAudioSourceNode | null>(null);
  const processorRef = useRef<ScriptProcessorNode | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const speechRecRef = useRef<BrowserSpeechRecognitionInstance | null>(null);
  const stopDictationRef = useRef<(opts?: { discardPending?: boolean }) => void>(() => {});
  const coordinatorStopRef = useRef<() => void>(() => {
    stopDictationRef.current({ discardPending: true });
  });

  const clearCloseTimer = useCallback(() => {
    if (closeTimerRef.current !== null) {
      window.clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
  }, []);

  const stopAudioCapture = useCallback(() => {
    if (sourceRef.current) {
      try {
        sourceRef.current.disconnect();
      } catch {
        // ignore
      }
      sourceRef.current = null;
    }
    if (processorRef.current) {
      processorRef.current.onaudioprocess = null;
      try {
        processorRef.current.disconnect();
      } catch {
        // ignore
      }
      processorRef.current = null;
    }
    if (streamRef.current) {
      for (const track of streamRef.current.getTracks()) {
        track.stop();
      }
      streamRef.current = null;
    }
    if (audioCtxRef.current) {
      void audioCtxRef.current.close().catch(() => {});
      audioCtxRef.current = null;
    }
  }, []);

  const hardCleanupStreaming = useCallback(() => {
    connectingRef.current = false;
    clearCloseTimer();
    closingGracefullyRef.current = false;
    stoppedTextSnapshotRef.current = null;
    lastEmittedTextRef.current = null;
    stopAudioCapture();
    if (wsRef.current) {
      const ws = wsRef.current;
      wsRef.current = null;
      try {
        ws.close();
      } catch {
        // ignore
      }
    }
    releaseActiveVoiceAsr(coordinatorStopRef.current);
  }, [clearCloseTimer, stopAudioCapture]);

  const stopDictation = useCallback(
    (opts?: { discardPending?: boolean }) => {
      const wasConnecting = connectingRef.current;
      connectingRef.current = false;
      releaseActiveVoiceAsr(coordinatorStopRef.current);
      if (speechRecRef.current) {
        const rec = speechRecRef.current;
        speechRecRef.current = null;
        rec.onresult = null;
        rec.onend = null;
        rec.onerror = null;
        try {
          rec.stop();
        } catch {
          // ignore
        }
      }
      if (opts?.discardPending || wasConnecting) {
        hardCleanupStreaming();
        setDictating(false);
        return;
      }

      stopAudioCapture();
      setDictating(false);

      const ws = wsRef.current;
      if (!ws) return;

      if (ws.readyState === WebSocket.OPEN) {
        closingGracefullyRef.current = true;
        stoppedTextSnapshotRef.current = getCurrentTextRef.current?.() ?? null;
        try {
          ws.send('END');
        } catch {
          hardCleanupStreaming();
          return;
        }
        clearCloseTimer();
        closeTimerRef.current = window.setTimeout(() => {
          closeTimerRef.current = null;
          if (wsRef.current === ws) {
            wsRef.current = null;
            closingGracefullyRef.current = false;
            stoppedTextSnapshotRef.current = null;
            lastEmittedTextRef.current = null;
            try {
              ws.close();
            } catch {
              // ignore
            }
          }
        }, 8000);
      } else {
        hardCleanupStreaming();
      }
    },
    [clearCloseTimer, hardCleanupStreaming, stopAudioCapture],
  );
  stopDictationRef.current = stopDictation;

  useEffect(() => {
    unmountedRef.current = false;
    return () => {
      unmountedRef.current = true;
      connectingRef.current = false;
      releaseActiveVoiceAsr(coordinatorStopRef.current);
      if (speechRecRef.current) {
        const rec = speechRecRef.current;
        speechRecRef.current = null;
        rec.onresult = null;
        rec.onend = null;
        rec.onerror = null;
        try {
          rec.stop();
        } catch {
          // ignore
        }
      }
      hardCleanupStreaming();
    };
  }, [hardCleanupStreaming]);

  const startBrowserFallback = useCallback((): boolean => {
    if (unmountedRef.current) return false;
    claimActiveVoiceAsr(coordinatorStopRef.current);
    const SpeechRec =
      (
        window as unknown as {
          SpeechRecognition?: new () => BrowserSpeechRecognitionInstance;
          webkitSpeechRecognition?: new () => BrowserSpeechRecognitionInstance;
        }
      ).SpeechRecognition ||
      (
        window as unknown as {
          webkitSpeechRecognition?: new () => BrowserSpeechRecognitionInstance;
        }
      ).webkitSpeechRecognition;

    if (!SpeechRec) {
      releaseActiveVoiceAsr(coordinatorStopRef.current);
      useRuntimeStore.getState().setComposerBanner({
        kind: 'error',
        text: unsupportedMessage,
      });
      setDictating(false);
      return false;
    }

    const cur = getCurrentTextRef.current?.().trim() ?? '';
    baseTextRef.current = cur ? `${cur} ` : '';
    lastEmittedTextRef.current = null;

    try {
      const rec = new SpeechRec();
      rec.lang = 'zh-CN';
      rec.interimResults = true;
      rec.continuous = false;
      rec.onresult = (ev) => {
        if (speechRecRef.current !== rec) return;
        const recognized = Array.from(ev.results)
          .map((r) => r[0]?.transcript ?? '')
          .join('');
        if (recognized.length > 0) {
          const fullText = `${baseTextRef.current}${recognized}`;
          lastEmittedTextRef.current = fullText;
          onTranscriptRef.current(fullText);
        }
      };
      rec.onend = () => {
        if (speechRecRef.current === rec) {
          speechRecRef.current = null;
        }
        releaseActiveVoiceAsr(coordinatorStopRef.current);
        setDictating(false);
      };
      rec.onerror = () => {
        if (speechRecRef.current === rec) {
          speechRecRef.current = null;
        }
        releaseActiveVoiceAsr(coordinatorStopRef.current);
        setDictating(false);
      };
      speechRecRef.current = rec;
      setDictating(true);
      onStartedRef.current?.();
      rec.start();
      return true;
    } catch {
      speechRecRef.current = null;
      releaseActiveVoiceAsr(coordinatorStopRef.current);
      setDictating(false);
      return false;
    }
  }, [unsupportedMessage]);

  const startWebSocketPcmAsr = useCallback(async () => {
    hardCleanupStreaming();
    if (unmountedRef.current) return;

    const cur = getCurrentTextRef.current?.().trim() ?? '';
    baseTextRef.current = cur ? `${cur} ` : '';
    lastEmittedTextRef.current = null;

    const AudioCtxCtor =
      window.AudioContext ||
      (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;

    if (!AudioCtxCtor || !navigator.mediaDevices?.getUserMedia) {
      startBrowserFallback();
      return;
    }

    const token = currentSessionToken();
    if (token === undefined) return;
    connectingRef.current = true;
    claimActiveVoiceAsr(coordinatorStopRef.current);

    let openedAndStreaming = false;
    const activeCanvasId = useCanvasStore.getState().activeCanvasId?.trim() || '';
    const params = new URLSearchParams();
    if (token) params.set('token', token);
    if (activeCanvasId) params.set('canvas_id', activeCanvasId);
    const qs = params.toString();
    const ws = new WebSocket(`${wsBaseUrl()}/asr/stream${qs ? `?${qs}` : ''}`);
    ws.binaryType = 'arraybuffer';
    wsRef.current = ws;

    ws.onopen = async () => {
      if (wsRef.current !== ws || closingGracefullyRef.current || unmountedRef.current) return;
      let mediaStream: MediaStream | null = null;
      let audioCtx: AudioContext | null = null;
      try {
        mediaStream = await navigator.mediaDevices.getUserMedia({
          audio: {
            channelCount: 1,
            sampleRate: 16000,
            echoCancellation: true,
            noiseSuppression: true,
          },
        });
        if (wsRef.current !== ws || closingGracefullyRef.current || unmountedRef.current) {
          for (const t of mediaStream.getTracks()) t.stop();
          return;
        }
        streamRef.current = mediaStream;
        audioCtx = new AudioCtxCtor();
        audioCtxRef.current = audioCtx;
        if (audioCtx.state === 'suspended') {
          await audioCtx.resume();
        }
        if (wsRef.current !== ws || closingGracefullyRef.current || unmountedRef.current) {
          for (const t of mediaStream.getTracks()) t.stop();
          if (streamRef.current === mediaStream) streamRef.current = null;
          void audioCtx.close().catch(() => {});
          if (audioCtxRef.current === audioCtx) audioCtxRef.current = null;
          return;
        }
        const source = audioCtx.createMediaStreamSource(mediaStream);
        sourceRef.current = source;
        const processor = audioCtx.createScriptProcessor(4096, 1, 1);
        processorRef.current = processor;

        processor.onaudioprocess = (ev) => {
          if (ws.readyState !== WebSocket.OPEN || closingGracefullyRef.current) return;
          const inputData = ev.inputBuffer.getChannelData(0);
          const pcmBuffer = downsampleTo16kPcm16(inputData, audioCtx!.sampleRate);
          ws.send(pcmBuffer);
        };

        source.connect(processor);
        processor.connect(audioCtx.destination);
        connectingRef.current = false;
        openedAndStreaming = true;
        setDictating(true);
        onStartedRef.current?.();
      } catch (err) {
        const wasCancelled =
          wsRef.current !== ws || closingGracefullyRef.current || unmountedRef.current;
        if (mediaStream) {
          for (const t of mediaStream.getTracks()) t.stop();
        }
        if (audioCtx) {
          void audioCtx.close().catch(() => {});
        }
        hardCleanupStreaming();
        if (wasCancelled) {
          if (!unmountedRef.current) setDictating(false);
          return;
        }
        const errName =
          err && typeof err === 'object' && 'name' in err
            ? String((err as { name?: unknown }).name)
            : '';
        if (
          errName === 'NotAllowedError' ||
          errName === 'PermissionDeniedError' ||
          errName === 'NotFoundError' ||
          errName === 'NotReadableError'
        ) {
          const msg =
            errName === 'NotFoundError'
              ? '未检测到可用的麦克风设备，请检查麦克风连接后重试'
              : errName === 'NotReadableError'
                ? '麦克风正被其他应用占用或无法读取，请释放后重试'
                : '麦克风权限被拒绝，请在浏览器地址栏允许访问麦克风后重试';
          useRuntimeStore.getState().setComposerBanner({
            kind: 'error',
            text: msg,
          });
          useRuntimeStore.getState().showToast(msg, 'warning');
          setDictating(false);
          return;
        }
        startBrowserFallback();
      }
    };

    ws.onmessage = (ev) => {
      if (wsRef.current !== ws) return;
      try {
        const payload = JSON.parse(String(ev.data)) as {
          text?: string;
          transcript?: string;
          is_final?: boolean;
          error?: string;
        };
        if (payload.error) {
          const wasGracefulClosing = closingGracefullyRef.current;
          hardCleanupStreaming();
          if (!openedAndStreaming && !wasGracefulClosing && !unmountedRef.current) {
            startBrowserFallback();
          } else {
            useRuntimeStore.getState().setComposerBanner({
              kind: 'error',
              text: payload.error,
            });
            if (!unmountedRef.current) setDictating(false);
          }
          return;
        }
        const recognized = payload.text ?? payload.transcript;
        if (typeof recognized === 'string' && recognized.length > 0) {
          if (closingGracefullyRef.current) {
            if (
              payload.is_final &&
              (getCurrentTextRef.current?.() ?? '') ===
                (lastEmittedTextRef.current ?? stoppedTextSnapshotRef.current ?? '')
            ) {
              const fullText = `${baseTextRef.current}${recognized}`;
              lastEmittedTextRef.current = fullText;
              onTranscriptRef.current(fullText);
            }
          } else {
            const fullText = `${baseTextRef.current}${recognized}`;
            lastEmittedTextRef.current = fullText;
            onTranscriptRef.current(fullText);
          }
        }
        if (payload.is_final) {
          hardCleanupStreaming();
          if (!unmountedRef.current) setDictating(false);
        }
      } catch {
        // ignore non-JSON frames
      }
    };

    ws.onerror = () => {
      if (wsRef.current !== ws) return;
      const wasGracefulClosing = closingGracefullyRef.current;
      hardCleanupStreaming();
      if (!openedAndStreaming && !wasGracefulClosing && !unmountedRef.current) {
        startBrowserFallback();
      } else if (!unmountedRef.current) {
        setDictating(false);
      }
    };

    ws.onclose = (ev) => {
      if (ev.code === 4401 || ev.code === 4403) {
        if (speechRecRef.current) {
          const rec = speechRecRef.current;
          speechRecRef.current = null;
          rec.onresult = null;
          rec.onend = null;
          rec.onerror = null;
          try {
            rec.stop();
          } catch {
            // ignore
          }
        }
        hardCleanupStreaming();
        if (!unmountedRef.current) setDictating(false);
        if (typeof window !== 'undefined') {
          window.dispatchEvent(
            new CustomEvent(
              ev.code === 4401 ? 'lumen:auth-unauthorized' : 'lumen:password-change-required',
            ),
          );
        }
        return;
      }
      if (wsRef.current === ws) {
        const wasGracefulClosing = closingGracefullyRef.current;
        hardCleanupStreaming();
        if (!openedAndStreaming && !wasGracefulClosing && !unmountedRef.current) {
          startBrowserFallback();
        } else if (!unmountedRef.current) {
          setDictating(false);
        }
      }
    };
  }, [hardCleanupStreaming, startBrowserFallback]);

  const startDictation = useCallback(() => {
    stopDictation({ discardPending: true });
    const { loaded, speechEnabled, deepseekEnabled } = useRuntimeStore.getState().providerStatus;
    if (speechEnabled || (loaded && deepseekEnabled)) {
      void startWebSocketPcmAsr();
    } else {
      startBrowserFallback();
    }
  }, [startBrowserFallback, startWebSocketPcmAsr, stopDictation]);

  const toggleDictation = useCallback(() => {
    if (dictating || connectingRef.current) {
      stopDictation({ discardPending: connectingRef.current && !dictating });
      return;
    }
    startDictation();
  }, [dictating, startDictation, stopDictation]);

  return {
    dictating,
    startDictation,
    toggleDictation,
    stopDictation,
  };
}
