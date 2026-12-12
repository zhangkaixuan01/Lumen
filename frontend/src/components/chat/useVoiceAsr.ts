import { useCallback, useEffect, useRef, useState } from 'react';
import { TOKEN_STORAGE_KEY, wsBaseUrl } from '@/api/client';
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
    const sample = count > 0 ? accum / count : 0;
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
  const stoppedTextSnapshotRef = useRef<string | null>(null);
  const lastEmittedTextRef = useRef<string | null>(null);
  const audioCtxRef = useRef<AudioContext | null>(null);
  const processorRef = useRef<ScriptProcessorNode | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const speechRecRef = useRef<BrowserSpeechRecognitionInstance | null>(null);

  const clearCloseTimer = useCallback(() => {
    if (closeTimerRef.current !== null) {
      window.clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
  }, []);

  const stopAudioCapture = useCallback(() => {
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
  }, [clearCloseTimer, stopAudioCapture]);

  const stopDictation = useCallback(
    (opts?: { discardPending?: boolean }) => {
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
      if (opts?.discardPending) {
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

  useEffect(() => {
    return () => {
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
        setDictating(false);
      };
      rec.onerror = () => {
        if (speechRecRef.current === rec) {
          speechRecRef.current = null;
        }
        setDictating(false);
      };
      speechRecRef.current = rec;
      setDictating(true);
      onStartedRef.current?.();
      rec.start();
      return true;
    } catch {
      setDictating(false);
      return false;
    }
  }, [unsupportedMessage]);

  const startWebSocketPcmAsr = useCallback(async () => {
    hardCleanupStreaming();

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

    let openedAndStreaming = false;
    const token = localStorage.getItem(TOKEN_STORAGE_KEY) || '';
    const activeCanvasId = useCanvasStore.getState().activeCanvasId?.trim() || '';
    const params = new URLSearchParams();
    if (token) params.set('token', token);
    if (activeCanvasId) params.set('canvas_id', activeCanvasId);
    const qs = params.toString();
    const ws = new WebSocket(`${wsBaseUrl()}/asr/stream${qs ? `?${qs}` : ''}`);
    ws.binaryType = 'arraybuffer';
    wsRef.current = ws;

    ws.onopen = async () => {
      if (wsRef.current !== ws || closingGracefullyRef.current) return;
      try {
        const mediaStream = await navigator.mediaDevices.getUserMedia({
          audio: {
            channelCount: 1,
            sampleRate: 16000,
            echoCancellation: true,
            noiseSuppression: true,
          },
        });
        if (wsRef.current !== ws || closingGracefullyRef.current) {
          for (const t of mediaStream.getTracks()) t.stop();
          return;
        }
        streamRef.current = mediaStream;
        const audioCtx = new AudioCtxCtor({ sampleRate: 16000 });
        audioCtxRef.current = audioCtx;
        const source = audioCtx.createMediaStreamSource(mediaStream);
        const processor = audioCtx.createScriptProcessor(4096, 1, 1);
        processorRef.current = processor;

        processor.onaudioprocess = (ev) => {
          if (ws.readyState !== WebSocket.OPEN || closingGracefullyRef.current) return;
          const inputData = ev.inputBuffer.getChannelData(0);
          const pcmBuffer = downsampleTo16kPcm16(inputData, audioCtx.sampleRate);
          ws.send(pcmBuffer);
        };

        source.connect(processor);
        processor.connect(audioCtx.destination);
        openedAndStreaming = true;
        setDictating(true);
        onStartedRef.current?.();
      } catch {
        hardCleanupStreaming();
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
          if (!openedAndStreaming && !wasGracefulClosing) {
            startBrowserFallback();
          } else {
            useRuntimeStore.getState().setComposerBanner({
              kind: 'error',
              text: payload.error,
            });
            setDictating(false);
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
          setDictating(false);
        }
      } catch {
        // ignore non-JSON frames
      }
    };

    ws.onerror = () => {
      if (wsRef.current !== ws) return;
      const wasGracefulClosing = closingGracefullyRef.current;
      hardCleanupStreaming();
      if (!openedAndStreaming && !wasGracefulClosing) {
        startBrowserFallback();
      } else {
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
        setDictating(false);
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
        if (!openedAndStreaming && !wasGracefulClosing) {
          startBrowserFallback();
        } else {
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
    if (dictating) {
      stopDictation();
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
