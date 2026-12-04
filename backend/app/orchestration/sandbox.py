"""Local Sandbox Fallback Generator when VOLCENGINE_ARK_API_KEY is not configured.

Executes through the exact same PostgreSQL + ARQ + Redis Streams SSE + StorageProvider pipeline,
producing real viewable SVG posters, playable WAV audio, and structured Markdown storyboards.
"""

from __future__ import annotations

import html
import io
import math
import struct
import wave

PALETTE_SETS = [
    ("#0F172A", "#1E3A8A", "#F49D70", "#FDE68A"),
    ("#18121E", "#4C1D95", "#EC4899", "#FBCFE8"),
    ("#0B1917", "#065F46", "#34D399", "#A7F3D0"),
    ("#1C1917", "#7C2D12", "#FB923C", "#FED7AA"),
]


def synthesize_sandbox_text(prompt: str, upstream_context: str = "") -> str:
    clean_title = prompt.strip().splitlines()[0][:36] or "创意方案"
    ctx_note = f"\n> 已融合上游参考上下文：{upstream_context[:90]}\n" if upstream_context else ""
    return (
        f"# {clean_title}\n"
        f"{ctx_note}\n"
        f"## 镜头与创意拆解\n"
        f"1. **开场建立镜头（0-3s）**：柔和晨光切入主体特写，突出材质细节与空气感景深。\n"
        f"2. **核心叙事推进（3-8s）**：镜头缓慢推近并伴随自然光影流动，强化「{prompt[:42]}」的核心情绪。\n"
        f"3. **高潮定格画面（8-12s）**：主视觉构图稳定落幅，预留品牌标题与字幕安全区。\n\n"
        f"*(本地沙盒预览文本 · 在 `.env` 配置 `VOLCENGINE_ARK_API_KEY` 后自动调用豆包 Seed 2.1)*"
    )


def synthesize_sandbox_svg(
    prompt: str,
    *,
    kind: str = "image",
    ratio: str = "16:9",
    version: int = 1,
    watermark: bool = False,
    transparent_bg: bool = False,
) -> bytes:
    dims = {
        "1:1": (800, 800),
        "4:3": (960, 720),
        "3:4": (720, 960),
        "4:5": (800, 1000),
        "16:9": (1024, 576),
        "9:16": (576, 1024),
        "3:2": (960, 640),
        "2:3": (640, 960),
        "21:9": (1260, 540),
    }
    w, h = dims.get(ratio, (1024, 640))
    seed = sum(ord(c) for c in prompt) + version * 37
    c1, c2, c3, c4 = PALETTE_SETS[seed % len(PALETTE_SETS)]
    safe_prompt = html.escape(prompt.strip()[:44] or "Lumen Creative Visual")
    badge = "VIDEO PREVIEW · 5s" if kind == "video" else f"SEEDREAM SANDBOX · v{version}"
    wm_svg = (
        f'<text x="{w - 24}" y="{h - 20}" text-anchor="end" fill="rgba(255,255,255,0.45)" '
        f'font-family="Inter, sans-serif" font-size="13">AI Generated · Lumen</text>'
        if watermark
        else ""
    )

    bg_rect = (
        ""
        if transparent_bg
        else f'<rect width="{w}" height="{h}" fill="url(#bgGrad)" rx="0" />'
    )

    play_glyph = (
        f'<g transform="translate({w // 2}, {h // 2 - 18})">'
        f'<circle r="38" fill="rgba(0,0,0,0.42)" stroke="rgba(255,255,255,0.65)" stroke-width="1.5"/>'
        f'<polygon points="-10,-15 -10,15 16,0" fill="#ffffff"/>'
        f"</g>"
        if kind == "video"
        else ""
    )

    font_attr = 'font-family="Inter, PingFang SC, sans-serif"'
    meta_line = f"Lumen Canvas · Ratio {html.escape(ratio)} · Version v{version}"
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}">
  <defs>
    <linearGradient id="bgGrad" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="{c1}" />
      <stop offset="52%" stop-color="{c2}" />
      <stop offset="100%" stop-color="{c3}" />
    </linearGradient>
    <radialGradient id="glow" cx="68%" cy="34%" r="52%">
      <stop offset="0%" stop-color="{c4}" stop-opacity="0.72" />
      <stop offset="55%" stop-color="{c3}" stop-opacity="0.24" />
      <stop offset="100%" stop-color="{c1}" stop-opacity="0" />
    </radialGradient>
  </defs>
  {bg_rect}
  <rect width="{w}" height="{h}" fill="url(#glow)" />
  <circle cx="{int(w * 0.68)}" cy="{int(h * 0.36)}" r="{int(min(w, h) * 0.22)}" fill="{c4}" fill-opacity="0.22" />
  <circle cx="{int(w * 0.34)}" cy="{int(h * 0.62)}" r="{int(min(w, h) * 0.28)}" fill="{c3}" fill-opacity="0.18" />
  {play_glyph}
  <rect x="28" y="26" width="210" height="28" rx="14" fill="rgba(0,0,0,0.36)" />
  <text x="42" y="45" fill="#F8FAFC" {font_attr} font-size="12" font-weight="600">{badge}</text>
  <text x="32" y="{h - 52}" fill="#FFFFFF" {font_attr} font-size="22" font-weight="600">{safe_prompt}</text>
  <text x="32" y="{h - 24}" fill="rgba(255,255,255,0.7)" {font_attr} font-size="13">{meta_line}</text>
  {wm_svg}
</svg>"""
    return svg.encode("utf-8")


def synthesize_sandbox_wav(prompt: str, duration_sec: float = 2.4) -> bytes:
    """Synthesize a warm, gentle 2.4s major-9th ambient chord as a real playable WAV file."""
    sample_rate = 24000
    n_samples = int(sample_rate * duration_sec)
    seed = sum(ord(c) for c in prompt)
    base_freq = 220.0 if seed % 2 == 0 else 261.63
    freqs = [base_freq, base_freq * 1.25, base_freq * 1.5, base_freq * 1.875]

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(n_samples):
            t = i / sample_rate
            # Smooth attack & exponential decay envelope
            env = min(1.0, t / 0.18) * math.exp(-1.15 * t / duration_sec) * (1.0 - (t / duration_sec) * 0.35)
            val = sum(math.sin(2.0 * math.pi * f * t) for f in freqs) / len(freqs)
            pcm = max(-32767, min(32767, int(val * env * 18000)))
            frames.extend(struct.pack("<h", pcm))
        wf.writeframes(bytes(frames))
    return buf.getvalue()
