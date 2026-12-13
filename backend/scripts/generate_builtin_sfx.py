"""Reproducible offline synthesis of Lumen's built-in SFX library (Timeline Studio).

Usage (from ``backend/``)::

    uv run python scripts/generate_builtin_sfx.py            # regenerate everything
    uv run python scripts/generate_builtin_sfx.py --only whoosh_fast_01,boom_low_01

Every sound is synthesised from FFmpeg lavfi sources (``aevalsrc`` / ``anoisesrc``) and filters
(time-varying biquad sweeps via ``asendcmd``, envelopes via ``aeval``, equal-power auto-panning,
convolution reverb with a synthetic decaying-noise IR through ``afir``, soft clipping, compression).
Output: stereo 44.1 kHz MP3 (libmp3lame; AAC ``.m4a`` fallback) + ``catalog.json`` in
``app/assets/sfx/``. Loudness: one-shots are normalised on max momentary loudness (≈ -12 LUFS,
UI blips ≈ -15 LUFS), long beds on integrated loudness (≈ -18 LUFS), all behind a lookahead
limiter at -1 dBTP (UI -3 dBTP). Seeds are fixed, so runs are reproducible.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

SR = 44100
OUT_DIR = Path(__file__).resolve().parent.parent / "app" / "assets" / "sfx"


def _ffmpeg() -> str:
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


def f_(x: float) -> str:
    """Compact float formatting for filter expressions."""
    s = f"{x:.6f}".rstrip("0").rstrip(".")
    return s if s not in ("", "-0") else "0"


# ---------------------------------------------------------------------------
# Expression helpers (all return FFmpeg eval-expression strings)
# ---------------------------------------------------------------------------


def ph_glide(f0: float, f1: float, T: float, tv: str = "t") -> str:
    """Phase (cycles) of an exponential glide f0→f1 over T seconds, then constant f1."""
    if abs(f1 - f0) < 1e-9:
        return f"({f_(f0)}*{tv})"
    k = math.log(f1 / f0) / T
    pt = (f1 - f0) / k
    return f"if(lt({tv},{f_(T)}),{f_(f0 / k)}*(exp({f_(k)}*{tv})-1),{f_(pt)}+{f_(f1)}*({tv}-{f_(T)}))"


def ph_approach(f0: float, f1: float, tau: float, tv: str = "t") -> str:
    """Phase (cycles) of f(t) = f1 + (f0-f1)·exp(-t/tau) (pitch drop / rise)."""
    return f"({f_(f1)}*{tv}+{f_((f0 - f1) * tau)}*(1-exp(-{tv}/{f_(tau)})))"


def env_exp(tau: float, attack: float = 0.001, tv: str = "t") -> str:
    return f"(1-exp(-{tv}/{f_(attack)}))*exp(-{tv}/{f_(tau)})"


def hump(tp: float, rise_pow: float, fall: float, fall_pow: float = 1.5) -> str:
    return f"if(lt(t,{f_(tp)}),(t/{f_(tp)})^{f_(rise_pow)},exp(-((t-{f_(tp)})/{f_(fall)})^{f_(fall_pow)}))"


def gated(t0: float, expr_with_tv: Callable[[str], str]) -> str:
    # clamp the local time at 0 so exp(-tv/tau) never overflows (0 * inf = NaN) before onset
    tv = f"max(t-{f_(t0)},0)"
    return f"gte(t,{f_(t0)})*({expr_with_tv(tv)})"


def saw_voice(phase: str, harmonics: int = 4) -> str:
    return "+".join(f"{f_(1.0 / k)}*sin({k}*2*PI*{phase})" for k in range(1, harmonics + 1))


# ---------------------------------------------------------------------------
# Graph builder
# ---------------------------------------------------------------------------


@dataclass
class Graph:
    dur: float
    tmp: Path
    chains: list[str] = field(default_factory=list)
    _n: int = 0

    def lbl(self, base: str = "x") -> str:
        self._n += 1
        return f"{base}{self._n}"

    def add(self, chain: str) -> None:
        self.chains.append(chain)

    def cmdfile(self, lines: list[str]) -> str:
        name = f"cmd{self._n}_{len(self.chains)}.txt"
        self._n += 1
        (self.tmp / name).write_text("\n".join(lines) + "\n", encoding="ascii")
        return name

    # --- sources ---
    def tone(self, expr: str, dur: float | None = None, expr_r: str | None = None) -> str:
        """Mono (or stereo if ``expr_r``) ``aevalsrc`` source → label."""
        out = self.lbl("t")
        d = self.dur if dur is None else dur
        exprs = expr if expr_r is None else f"{expr}|{expr_r}"
        self.add(f"aevalsrc=exprs='{exprs}':s={SR}:d={f_(d)}[{out}]")
        return out

    def noise(self, color: str, seed: int, amp: float = 0.8, post: str = "", dur: float | None = None) -> str:
        out = self.lbl("n")
        d = self.dur if dur is None else dur
        chain = f"anoisesrc=d={f_(d)}:c={color}:r={SR}:a={f_(amp)}:s={seed}:n=256"
        if post:
            chain += "," + post
        self.add(f"{chain}[{out}]")
        return out

    def stereo_noise(self, color: str, seed: int, amp: float = 0.8, dur: float | None = None) -> str:
        a = self.noise(color, seed, amp, dur=dur)
        b = self.noise(color, seed + 101, amp, dur=dur)
        out = self.lbl("sn")
        self.add(f"[{a}][{b}]amerge=inputs=2,aformat=channel_layouts=stereo[{out}]")
        return out

    # --- processing ---
    def chain(self, inp: str, filters: str) -> str:
        out = self.lbl("c")
        self.add(f"[{inp}]{filters}[{out}]")
        return out

    def env(self, inp: str, expr: str) -> str:
        return self.chain(inp, f"aeval=exprs='val(ch)*({expr})':c=same")

    def pan(self, inp: str, p_expr: str = "0") -> str:
        """Equal-power pan of a mono stream into stereo; ``p_expr`` in [-1, 1] (may use t)."""
        p = f"clip({p_expr},-1,1)"
        return self.chain(
            inp,
            f"aeval=exprs='val(0)*cos(PI/4*(1+{p}))|val(0)*sin(PI/4*(1+{p}))':c=stereo",
        )

    def sweep(
        self,
        inp: str,
        kind: str,
        fn: Callable[[float], float],
        *,
        q: float = 1.0,
        step: float = 0.01,
        extra: str = "",
        dur: float | None = None,
    ) -> str:
        """Biquad (``bandpass``/``lowpass``/``highpass``) whose cutoff follows ``fn(t)``."""
        name = f"{kind}@{self.lbl('f')}"
        d = self.dur if dur is None else dur
        lines = []
        steps = int(math.ceil(d / step)) + 1
        for i in range(steps):
            t = i * step
            lines.append(f"{t:.3f} {name} f {max(20.0, min(20000.0, fn(t))):.1f};")
        cmd = self.cmdfile(lines)
        f0 = max(20.0, min(20000.0, fn(0.0)))
        filt = f"asendcmd=f={cmd},{name}=f={f0:.1f}:width_type=q:w={f_(q)}"
        if extra:
            filt += "," + extra
        return self.chain(inp, filt)

    def mix(self, inputs: list[str], weights: list[float]) -> str:
        out = self.lbl("m")
        ins = "".join(f"[{i}]" for i in inputs)
        w = " ".join(f_(x) for x in weights)
        self.add(f"{ins}amix=inputs={len(inputs)}:weights='{w}':normalize=0:duration=longest[{out}]")
        return out

    def reverb(
        self, inp: str, *, tau: float, wet: float, damp: float = 6000.0, seed: int = 9000, hp: float = 150.0
    ) -> str:
        """Convolution reverb with a unit-energy synthetic stereo IR (decaying decorrelated noise)."""
        length = min(4.0, max(0.2, tau * 6.0))
        a = self.noise("white", seed, 0.5, dur=length)
        b = self.noise("white", seed + 7, 0.5, dur=length)
        ir = self.lbl("ir")
        envx = f"exp(-t/{f_(tau)})*(1-exp(-t/0.004))"
        self.add(
            f"[{a}][{b}]amerge=inputs=2,"
            f"aeval=exprs='val(0)*{envx}|val(1)*{envx}':c=stereo,"
            f"lowpass=f={f_(damp)},highpass=f={f_(hp)}[{ir}]"
        )
        d, w, wo, out = self.lbl("d"), self.lbl("w"), self.lbl("wo"), self.lbl("rv")
        self.add(f"[{inp}]aformat=channel_layouts=stereo,asplit=2[{d}][{w}]")
        self.add(f"[{w}][{ir}]afir=irnorm=2:irgain=1[{wo}]")
        self.add(f"[{d}][{wo}]amix=inputs=2:weights='1 {f_(wet)}':normalize=0:duration=first[{out}]")
        return out

    def finish(self, inp: str, *, fade_out: float = 0.012, fade_in: float = 0.002) -> None:
        d = self.dur
        self.add(
            f"[{inp}]aformat=channel_layouts=stereo,highpass=f=28,atrim=0:{f_(d)},asetpts=PTS-STARTPTS,"
            f"afade=t=in:d={f_(fade_in)},afade=t=out:st={f_(max(0.0, d - fade_out))}:d={f_(fade_out)},"
            f"aformat=sample_fmts=flt:sample_rates={SR}:channel_layouts=stereo[out]"
        )

    def finish_loop(self, inp: str, loop_len: float, xfade: float) -> None:
        """Seamless loop: stream must be ``loop_len + xfade`` long; head crossfades with the tail."""
        h, m, tl, h2, t2, xf, m2 = (self.lbl(s) for s in ("h", "md", "tl", "h", "tt", "xf", "md"))
        L, X = f_(loop_len), f_(xfade)
        self.add(f"[{inp}]aformat=channel_layouts=stereo,highpass=f=28,asplit=3[{h}][{m}][{tl}]")
        self.add(f"[{h}]atrim=0:{X},asetpts=PTS-STARTPTS,afade=t=in:d={X}:curve=qsin[{h2}]")
        self.add(f"[{tl}]atrim={L}:{f_(loop_len + xfade)},asetpts=PTS-STARTPTS,afade=t=out:d={X}:curve=qsin[{t2}]")
        self.add(f"[{h2}][{t2}]amix=inputs=2:normalize=0:duration=longest[{xf}]")
        self.add(f"[{m}]atrim={X}:{L},asetpts=PTS-STARTPTS[{m2}]")
        self.add(
            f"[{xf}][{m2}]concat=n=2:v=0:a=1,aformat=sample_fmts=flt:sample_rates={SR}:channel_layouts=stereo[out]"
        )

    def text(self) -> str:
        return ";\n".join(self.chains)


# ---------------------------------------------------------------------------
# Sound designs
# ---------------------------------------------------------------------------


def _bump_fn(f_start: float, f_peak: float, f_end: float, tp: float, fall: float) -> Callable[[float], float]:
    def fn(t: float) -> float:
        if t < tp:
            return f_start * (f_peak / f_start) ** (t / tp)
        return f_end + (f_peak - f_end) * math.exp(-(t - tp) / fall)

    return fn


def whoosh_fast(g: Graph) -> None:
    d = g.dur
    fn = _bump_fn(350, 5200, 1400, 0.46, 0.18)
    n = g.noise("pink", 1101, 0.9)
    wide = g.sweep(n, "bandpass", fn, q=0.9)
    n2 = g.noise("white", 1102, 0.6)
    tonal = g.sweep(n2, "bandpass", fn, q=3.0)
    body = g.mix([wide, tonal], [1.0, 0.45])
    body = g.env(body, hump(0.46, 2.2, 0.15, 1.5))
    st = g.pan(body, f"-0.85+1.7*t/{f_(d)}")
    g.finish(g.reverb(st, tau=0.22, wet=0.22, damp=7000, seed=1150))


def whoosh_slow(g: Graph) -> None:
    fn = _bump_fn(180, 2600, 650, 1.0, 0.35)
    a = g.noise("pink", 1201, 0.8)
    b = g.noise("brown", 1202, 0.9)
    src = g.mix([a, b], [1.0, 0.7])
    wide = g.sweep(src, "bandpass", fn, q=0.7)
    n2 = g.noise("pink", 1203, 0.7)
    tonal = g.sweep(n2, "bandpass", lambda t: fn(t) * 1.35, q=3.2)
    body = g.mix([wide, tonal], [1.0, 0.35])
    body = g.env(body, hump(1.0, 1.8, 0.38, 1.6))
    st = g.pan(body, f"0.8-1.6*t/{f_(g.dur)}")
    g.finish(g.reverb(st, tau=0.45, wet=0.28, damp=5000, seed=1250))


def air_sweep(g: Graph) -> None:
    src = g.stereo_noise("white", 1301, 0.7)
    swept = g.sweep(src, "bandpass", lambda t: 2400 * (9800 / 2400) ** min(1.0, t / 1.05), q=1.4)
    swept = g.chain(swept, "highpass=f=1200")
    body = g.env(swept, "sin(PI*clip(t/1.15,0,1))^2*(0.85+0.15*sin(2*PI*7*t))")
    g.finish(g.reverb(body, tau=0.32, wet=0.22, damp=10000, seed=1350))


def reverse_suck(g: Graph) -> None:
    burst = g.noise("pink", 1401, 0.9)
    burst = g.sweep(burst, "lowpass", lambda t: 1500 + 7500 * math.exp(-t / 0.12), q=0.8)
    burst = g.env(burst, env_exp(0.07, 0.001))
    thump = g.tone(f"0.8*sin(2*PI*{ph_approach(140, 55, 0.05)})*{env_exp(0.09, 0.001)}")
    mono = g.mix([burst, thump], [1.0, 0.7])
    st = g.pan(mono, "0")
    wet = g.reverb(st, tau=0.33, wet=0.95, damp=8000, seed=1450)
    # reverse → swelling suck-in that ends on the transient; tiny tail after the hit
    rev = g.chain(wet, f"atrim=0:{f_(g.dur - 0.06)},areverse,apad=pad_dur=0.06")
    g.finish(rev, fade_out=0.05)


def flash_cut(g: Graph) -> None:
    n = g.noise("white", 1501, 0.8)
    sw = g.sweep(n, "bandpass", lambda t: 2500 * (9000 / 2500) ** min(1.0, t / 0.12), q=1.1, step=0.005)
    sw = g.env(sw, "if(lt(t,0.015),t/0.015,exp(-(t-0.015)/0.06))")
    zip_ = g.tone(f"sin(2*PI*{ph_glide(3200, 900, 0.09)})*{env_exp(0.03, 0.001)}")
    mono = g.mix([sw, zip_], [1.0, 0.22])
    st = g.pan(mono, "-0.6+1.2*clip(t/0.15,0,1)")
    g.finish(g.reverb(st, tau=0.1, wet=0.16, damp=11000, seed=1550))


def low_sweep(g: Graph) -> None:
    hm = hump(0.55, 1.6, 0.45, 1.4)
    sub = g.tone(f"sin(2*PI*{ph_glide(140, 42, 1.2)})*({hm})")
    sub = g.pan(sub, "0")
    n = g.noise("brown", 1601, 0.9)
    nb = g.sweep(n, "lowpass", _bump_fn(200, 950, 240, 0.55, 0.35), q=0.9)
    nb = g.env(nb, hm)
    nb = g.pan(nb, f"-0.5+1.0*t/{f_(g.dur)}")
    mixed = g.mix([sub, nb], [1.0, 0.65])
    mixed = g.chain(mixed, "asoftclip=type=tanh:threshold=0.9")
    g.finish(g.reverb(mixed, tau=0.35, wet=0.18, damp=2500, seed=1650))


def boom_low(g: Graph) -> None:
    ph = ph_approach(120, 38, 0.09)
    sub = g.tone(f"sin(2*PI*{ph})*{env_exp(0.7, 0.002)}+0.25*sin(4*PI*{ph})*{env_exp(0.25, 0.002)}")
    tr = g.noise("pink", 2101, 0.9, post="lowpass=f=2200")
    tr = g.env(tr, env_exp(0.035, 0.0008))
    mono = g.mix([sub, tr], [1.0, 0.6])
    st = g.pan(mono, "0")
    rv = g.reverb(st, tau=0.7, wet=0.32, damp=3000, seed=2150, hp=60)
    g.finish(g.chain(rv, "asoftclip=type=tanh:threshold=0.85"), fade_out=0.05)


def hit_heavy(g: Graph) -> None:
    ph = ph_approach(180, 55, 0.035)
    body = g.tone(f"sin(2*PI*{ph})*{env_exp(0.28, 0.001)}+0.3*sin(2*PI*220*t)*{env_exp(0.06, 0.001)}")
    snap = g.noise("white", 2201, 0.9, post="bandpass=f=1800:width_type=q:w=0.7")
    snap = g.env(snap, env_exp(0.012, 0.0005))
    crack = g.noise("white", 2202, 0.7, post="highpass=f=5000")
    crack = g.env(crack, env_exp(0.004, 0.0003))
    mono = g.mix([body, snap, crack], [1.0, 0.9, 0.5])
    mono = g.chain(mono, "acompressor=threshold=0.25:ratio=4:attack=3:release=90:makeup=2")
    st = g.pan(mono, "0")
    g.finish(g.reverb(st, tau=0.42, wet=0.3, damp=5000, seed=2250), fade_out=0.04)


def drop_dive(g: Graph) -> None:
    ph = ph_glide(420, 38, 1.8)
    envx = "(1-exp(-t/0.01))*if(lt(t,1.35),1,0.5+0.5*cos(PI*clip((t-1.35)/0.75,0,1)))"
    tone = g.tone(f"({saw_voice(ph, 3)})*{envx}*0.6")
    n = g.noise("pink", 2301, 0.8)
    nb = g.sweep(n, "lowpass", lambda t: 6000 * (200 / 6000) ** min(1.0, t / 1.8), q=0.9)
    nb = g.env(nb, envx)
    mono = g.mix([tone, nb], [1.0, 0.28])
    mono = g.chain(mono, "asoftclip=type=tanh:threshold=0.8")
    st = g.pan(mono, "0.15*sin(2*PI*0.6*t)")
    g.finish(g.reverb(st, tau=0.5, wet=0.25, damp=4000, seed=2350), fade_out=0.05)


def knock_short(g: Graph) -> None:
    parts = [(190, 1.0, 0.045), (430, 0.6, 0.03), (980, 0.35, 0.015), (2100, 0.2, 0.008)]
    expr = "+".join(f"{f_(a)}*sin(2*PI*{f_(fr)}*t)*{env_exp(tau, 0.0005)}" for fr, a, tau in parts)
    body = g.tone(expr)
    click = g.noise("white", 2401, 0.8, post="bandpass=f=3000:width_type=q:w=1")
    click = g.env(click, env_exp(0.003, 0.0002))
    mono = g.mix([body, click], [1.0, 0.6])
    st = g.pan(mono, "0")
    g.finish(g.reverb(st, tau=0.08, wet=0.25, damp=6000, seed=2450), fade_out=0.03)


def metal_ting(g: Graph) -> None:
    f0 = 1240.0
    partials = [(2.76, 0.45, 0.55), (5.40, 0.25, 0.3), (8.93, 0.12, 0.15)]

    def side(detune: float) -> str:
        terms = [
            f"sin(2*PI*{f_(f0)}*t)*{env_exp(1.1, 0.001)}",
            f"0.6*sin(2*PI*{f_(f0 * detune)}*t)*{env_exp(1.0, 0.001)}",
        ]
        terms += [f"{f_(a)}*sin(2*PI*{f_(f0 * r)}*t)*{env_exp(tau, 0.001)}" for r, a, tau in partials]
        return "(" + "+".join(terms) + ")*0.45"

    bell = g.tone(side(1.0035), expr_r=side(0.9965))
    strike = g.noise("white", 2501, 0.6, post="highpass=f=4000")
    strike = g.env(strike, env_exp(0.003, 0.0002))
    strike = g.pan(strike, "0")
    mixed = g.mix([bell, strike], [1.0, 0.3])
    g.finish(g.reverb(mixed, tau=0.6, wet=0.3, damp=8000, seed=2550), fade_out=0.08)


def _riser(
    g: Graph, *, T: float, f0: float, f1: float, nf0: float, nf1: float, am0: float, am1: float, seed: int
) -> None:
    envx = f"if(lt(t,{f_(T)}),(t/{f_(T)})^2.2,exp(-(t-{f_(T)})/0.03))"
    # accelerating amplitude modulation: rate am0 → am1 linearly
    am = f"(0.78+0.22*sin(2*PI*({f_(am0)}*t+{f_((am1 - am0) / (2 * T))}*t*t)))"
    voices = [ph_glide(f0 * k, f1 * k, T) for k in (0.994, 1.0, 1.006)]
    left = f"({saw_voice(voices[0])}+0.7*({saw_voice(voices[1])}))*{envx}*{am}*0.35"
    right = f"({saw_voice(voices[2])}+0.7*({saw_voice(voices[1])}))*{envx}*{am}*0.35"
    tone = g.tone(left, expr_r=right)
    n = g.stereo_noise("white", seed, 0.7)
    nb = g.sweep(n, "highpass", lambda t: nf0 * (nf1 / nf0) ** min(1.0, t / T), q=0.8)
    nb = g.env(nb, envx)
    mixed = g.mix([tone, nb], [1.0, 0.5])
    g.finish(g.reverb(mixed, tau=0.4, wet=0.2, damp=9000, seed=seed + 50), fade_out=0.02)


def riser_2s(g: Graph) -> None:
    _riser(g, T=2.0, f0=180, f1=1100, nf0=300, nf1=6000, am0=4, am1=14, seed=3101)


def riser_4s(g: Graph) -> None:
    _riser(g, T=4.0, f0=110, f1=880, nf0=200, nf1=8000, am0=2, am1=14, seed=3201)


def heartbeat_accel(g: Graph) -> None:
    beats: list[tuple[float, float]] = []
    t = 0.08
    end = g.dur - 0.35
    while t < end:
        frac = t / end
        beats.append((t, 0.5 + 0.5 * frac))
        bpm = 62 + (150 - 62) * frac
        t += 60.0 / bpm

    def thump(tv: str, amp: float) -> str:
        return f"{f_(amp)}*sin(2*PI*{ph_approach(85, 48, 0.03, tv)})*{env_exp(0.07, 0.003, tv)}"

    terms = []
    for bt, a in beats:
        terms.append(gated(bt, lambda tv, a=a: thump(tv, a)))
        terms.append(gated(bt + 0.17, lambda tv, a=a: thump(tv, a * 0.65)))
    beat = g.tone("+".join(terms))
    beat = g.chain(beat, "lowpass=f=320,acompressor=threshold=0.3:ratio=3:attack=2:release=80:makeup=1.5")
    st = g.pan(beat, "0")
    g.finish(g.reverb(st, tau=0.15, wet=0.12, damp=2500, seed=3350, hp=60), fade_out=0.08)


def tension_high(g: Graph) -> None:
    T = g.dur

    def vib_tone(fr: float, rate: float, depth: float = 0.004) -> str:
        idx = fr * depth / rate
        return f"sin(2*PI*{f_(fr)}*t+{f_(idx)}*sin(2*PI*{f_(rate)}*t))"

    envx = f"(t/{f_(T)})^1.6"
    trem = "(0.6+0.4*sin(2*PI*(3*t+1.6*t*t)))"
    left = f"({vib_tone(2093, 5.5)}+0.7*{vib_tone(2960, 4.7)})*{envx}*{trem}*0.4"
    right = f"({vib_tone(2217.5, 5.1)}+0.7*{vib_tone(2966, 4.3)})*{envx}*{trem}*0.4"
    tone = g.tone(left, expr_r=right)
    hiss = g.stereo_noise("white", 3401, 0.5)
    hiss = g.chain(hiss, "highpass=f=6000,lowpass=f=12000")
    hiss = g.env(hiss, f"(t/{f_(T)})^2.5")
    mixed = g.mix([tone, hiss], [1.0, 0.35])
    g.finish(g.reverb(mixed, tau=0.5, wet=0.3, damp=9000, seed=3450), fade_out=0.015)


def ui_pop(g: Graph) -> None:
    ph = ph_approach(380, 1100, 0.012)
    tone = g.tone(f"(sin(2*PI*{ph})+0.15*sin(4*PI*{ph}))*(1-exp(-t/0.0015))*exp(-t/0.035)")
    st = g.pan(tone, "0")
    g.finish(g.reverb(st, tau=0.05, wet=0.12, damp=9000, seed=4150), fade_out=0.02)


def ui_click(g: Graph) -> None:
    tone = g.tone(f"0.6*sin(2*PI*1800*t)*{env_exp(0.005, 0.0002)}+0.25*sin(2*PI*600*t)*{env_exp(0.01, 0.0003)}")
    n = g.noise("white", 4201, 0.7, post="bandpass=f=4500:width_type=q:w=1")
    n = g.env(n, env_exp(0.0015, 0.0001))
    mono = g.mix([tone, n], [1.0, 0.5])
    g.finish(g.pan(mono, "0"), fade_out=0.01, fade_in=0.0005)


def ui_subtitle_pop(g: Graph) -> None:
    def tri(fr: float, tv: str) -> str:
        return f"(sin(2*PI*{f_(fr)}*{tv})-0.111*sin(6*PI*{f_(fr)}*{tv}))"

    expr = (
        gated(0.0, lambda tv: f"{tri(1046.5, tv)}*{env_exp(0.04, 0.002, tv)}")
        + "+"
        + gated(0.06, lambda tv: f"{tri(1568, tv)}*{env_exp(0.06, 0.002, tv)}")
    )
    tone = g.tone(expr)
    sw = g.noise("white", 4301, 0.5, post="bandpass=f=6000:width_type=q:w=1.2")
    sw = g.env(sw, "sin(PI*clip(t/0.06,0,1))^2")
    mono = g.mix([tone, sw], [1.0, 0.12])
    st = g.pan(mono, "0")
    g.finish(g.reverb(st, tau=0.1, wet=0.15, damp=10000, seed=4350), fade_out=0.03)


def _bell_note(fr: float, tau: float, tv: str) -> str:
    return (
        f"(sin(2*PI*{f_(fr)}*{tv})+0.3*sin(4*PI*{f_(fr)}*{tv})+0.1*sin(2*PI*{f_(fr * 3.01)}*{tv}))"
        f"*{env_exp(tau, 0.002, tv)}"
    )


def ui_notify(g: Graph) -> None:
    n1 = g.pan(g.tone(gated(0.0, lambda tv: _bell_note(1046.5, 0.22, tv))), "-0.25")
    n2 = g.pan(g.tone(gated(0.13, lambda tv: _bell_note(1568, 0.26, tv))), "0.25")
    mixed = g.mix([n1, n2], [0.8, 0.8])
    g.finish(g.reverb(mixed, tau=0.3, wet=0.25, damp=9000, seed=4450), fade_out=0.06)


def ui_confirm(g: Graph) -> None:
    def tri(fr: float, tv: str) -> str:
        return f"(sin(2*PI*{f_(fr)}*{tv})-0.111*sin(6*PI*{f_(fr)}*{tv})+0.04*sin(10*PI*{f_(fr)}*{tv}))"

    expr = (
        gated(0.0, lambda tv: f"{tri(784, tv)}*{env_exp(0.12, 0.003, tv)}")
        + "+"
        + gated(0.09, lambda tv: f"{tri(1174.7, tv)}*{env_exp(0.2, 0.003, tv)}")
    )
    st = g.pan(g.tone(expr), "0")
    g.finish(g.reverb(st, tau=0.18, wet=0.18, damp=9000, seed=4550), fade_out=0.05)


def shimmer(g: Graph) -> None:
    rng = random.Random(5101)
    scale = [1046.5, 1174.7, 1318.5, 1568.0, 1760.0, 2093.0, 2349.3, 2637.0, 3136.0, 3520.0, 4186.0]
    left_terms: list[str] = []
    right_terms: list[str] = []
    t = 0.0
    for i in range(14):
        fr = scale[min(len(scale) - 1, int(i * len(scale) / 14) + rng.choice((0, 0, 1)))]
        p = rng.uniform(-0.8, 0.8)
        gl = math.cos(math.pi / 4 * (1 + p))
        gr = math.sin(math.pi / 4 * (1 + p))
        amp = 0.32 * (0.7 + 0.3 * rng.random())
        note = lambda tv, fr=fr, amp=amp: (  # noqa: E731
            f"{f_(amp)}*(sin(2*PI*{f_(fr)}*{tv})+0.2*sin(4*PI*{f_(fr)}*{tv}))*{env_exp(0.5, 0.002, tv)}"
        )
        left_terms.append(f"{f_(gl)}*{gated(t, note)}")
        right_terms.append(f"{f_(gr)}*{gated(t, note)}")
        t += 0.06 + 0.05 * rng.random()
    bells = g.tone("+".join(left_terms), expr_r="+".join(right_terms))
    air = g.stereo_noise("white", 5102, 0.5)
    air = g.chain(air, "bandpass=f=8000:width_type=q:w=2")
    air = g.env(air, "sin(PI*clip(t/1.8,0,1))^2*(0.7+0.3*sin(2*PI*12*t))")
    mixed = g.mix([bells, air], [1.0, 0.12])
    mixed = g.chain(mixed, "chorus=0.7:0.9:45|55:0.35|0.3:0.25|0.4:2|2.5")
    g.finish(g.reverb(mixed, tau=0.9, wet=0.45, damp=9000, seed=5150), fade_out=0.15)


def stinger_suspense(g: Graph) -> None:
    boom = g.tone(f"0.8*sin(2*PI*{ph_approach(90, 30, 0.1)})*{env_exp(0.8, 0.002)}")
    boom = g.pan(boom, "0")

    def string_tone(fr: float, vib: float) -> str:
        ph = f"({f_(fr)}*t+{f_(fr * 0.003 / vib)}*sin(2*PI*{f_(vib)}*t))"
        return f"({saw_voice(ph, 6)})*{env_exp(1.2, 0.008)}*0.22"

    left = f"{string_tone(233.08, 5.2)}+0.6*{string_tone(349.23, 4.8)}"
    right = f"{string_tone(246.94, 5.6)}+0.6*{string_tone(349.23 * 1.003, 4.4)}"
    cluster = g.tone(left, expr_r=right)
    scr = g.stereo_noise("white", 5201, 0.6)
    scr = g.chain(scr, "bandpass=f=3200:width_type=q:w=4")
    scr = g.env(scr, env_exp(0.4, 0.004))
    mixed = g.mix([boom, cluster, scr], [1.0, 0.9, 0.18])
    mixed = g.chain(mixed, "asoftclip=type=tanh:threshold=0.85")
    g.finish(g.reverb(mixed, tau=1.0, wet=0.4, damp=6000, seed=5250), fade_out=0.15)


def glide(g: Graph) -> None:
    base = ph_glide(380, 1520, 0.8)
    vib = "0.015*1520/6*sin(2*PI*6*t)*clip((t-0.3)/0.3,0,1)"
    envx = "(1-exp(-t/0.03))*if(lt(t,0.85),1,0.5+0.5*cos(PI*clip((t-0.85)/0.2,0,1)))"
    tone = g.tone(f"(sin(2*PI*({base})+{vib})+0.15*sin(4*PI*({base})+2*{vib}))*{envx}")
    st = g.pan(tone, f"-0.4+0.8*t/{f_(g.dur)}")
    st = g.chain(st, "aecho=0.8:0.5:120:0.22")
    g.finish(g.reverb(st, tau=0.25, wet=0.18, damp=8000, seed=5350), fade_out=0.04)


AMB_LOOP = 10.0
AMB_XFADE = 2.0


def amb_wind(g: Graph) -> None:
    pink = g.stereo_noise("pink", 6101, 0.8)
    brown = g.stereo_noise("brown", 6201, 0.9)
    src = g.mix([pink, brown], [1.0, 0.6])
    gust = g.sweep(
        src,
        "bandpass",
        lambda t: 520 + 260 * math.sin(2 * math.pi * 0.07 * t) + 140 * math.sin(2 * math.pi * 0.19 * t + 1.3),
        q=0.8,
        step=0.02,
    )
    whistle_src = g.stereo_noise("white", 6301, 0.6)
    whistle = g.sweep(
        whistle_src, "bandpass", lambda t: 1400 + 500 * math.sin(2 * math.pi * 0.05 * t + 0.4), q=6.0, step=0.02
    )
    mixed = g.mix([gust, whistle], [1.0, 0.08])
    mixed = g.env(mixed, "0.55+0.3*sin(2*PI*0.11*t)+0.15*sin(2*PI*0.29*t+2)")
    mixed = g.chain(mixed, "lowpass=f=3000,highpass=f=80")
    g.finish_loop(mixed, AMB_LOOP, AMB_XFADE)


def amb_room(g: Graph) -> None:
    low = g.stereo_noise("brown", 6401, 0.9)
    low = g.chain(low, "lowpass=f=500,highpass=f=40")
    air = g.stereo_noise("pink", 6501, 0.6)
    air = g.chain(air, "highpass=f=3000,lowpass=f=9000")
    hum = g.pan(
        g.tone("0.012*sin(2*PI*50*t)+0.008*sin(2*PI*100*t)+0.004*sin(2*PI*150*t)"),
        "0",
    )
    mixed = g.mix([low, air, hum], [1.0, 0.08, 1.0])
    mixed = g.env(mixed, "0.9+0.1*sin(2*PI*0.05*t)")
    g.finish_loop(mixed, AMB_LOOP, AMB_XFADE)


def amb_scifi(g: Graph) -> None:
    def drone(detune: float) -> str:
        parts = [(55.0, 0.5, 0.07), (110.4, 0.35, 0.11), (164.7, 0.22, 0.05), (220.9, 0.16, 0.13), (331.0, 0.08, 0.09)]
        return "+".join(
            f"{f_(a)}*(0.7+0.3*sin(2*PI*{f_(r)}*t+{i}))*sin(2*PI*{f_(fr * detune)}*t)"
            for i, (fr, a, r) in enumerate(parts)
        )

    tones = g.tone(drone(1.0), expr_r=drone(1.0055))
    band = g.stereo_noise("pink", 6601, 0.7)
    band = g.sweep(band, "bandpass", lambda t: 1000 + 300 * math.sin(2 * math.pi * 0.08 * t), q=3.0, step=0.02)
    mixed = g.mix([tones, band], [1.0, 0.25])
    mixed = g.chain(mixed, "aphaser=in_gain=0.6:out_gain=0.9:delay=3:decay=0.5:speed=0.15:type=t")
    mixed = g.env(mixed, "0.85+0.15*sin(2*PI*0.5*t)")
    g.finish_loop(mixed, AMB_LOOP, AMB_XFADE)


@dataclass
class SfxDef:
    sfx_id: str
    title: str
    category: str
    dur: float
    build: Callable[[Graph], None]
    tags: list[str]
    norm: str = "oneshot"  # oneshot | ui | bed


SFX_DEFS: list[SfxDef] = [
    # transition (6)
    SfxDef(
        "whoosh_fast_01",
        "快速呼啸",
        "transition",
        0.8,
        whoosh_fast,
        ["呼啸", "转场", "快速", "嗖", "whoosh", "swoosh", "fast", "transition"],
    ),
    SfxDef(
        "whoosh_slow_01",
        "慢速呼啸",
        "transition",
        1.8,
        whoosh_slow,
        ["呼啸", "转场", "慢速", "whoosh", "slow", "pass by", "transition"],
    ),
    SfxDef(
        "air_sweep_01",
        "空气扫频",
        "transition",
        1.3,
        air_sweep,
        ["空气", "扫频", "转场", "air", "sweep", "swish", "transition"],
    ),
    SfxDef(
        "reverse_suck_01",
        "反转吸气",
        "transition",
        1.1,
        reverse_suck,
        ["反转", "吸气", "倒放", "蓄力", "reverse", "suck", "swell", "transition"],
    ),
    SfxDef(
        "flash_cut_01",
        "闪切",
        "transition",
        0.4,
        flash_cut,
        ["闪切", "快切", "嗖", "flash", "cut", "swipe", "zip", "transition"],
    ),
    SfxDef(
        "low_sweep_01",
        "低频扫过",
        "transition",
        1.6,
        low_sweep,
        ["低频", "扫过", "低音", "转场", "low", "bass", "sweep", "sub", "transition"],
    ),
    # impact (5)
    SfxDef(
        "boom_low_01",
        "低频 Boom",
        "impact",
        2.6,
        boom_low,
        ["低频", "轰", "爆", "冲击", "boom", "sub", "impact", "cinematic"],
    ),
    SfxDef(
        "hit_heavy_01",
        "重击 Hit",
        "impact",
        1.6,
        hit_heavy,
        ["重击", "打击", "冲击", "砰", "hit", "punch", "impact", "heavy"],
    ),
    SfxDef(
        "drop_dive_01",
        "下潜 Drop",
        "impact",
        2.2,
        drop_dive,
        ["下潜", "下坠", "降调", "drop", "dive", "down", "impact"],
    ),
    SfxDef(
        "knock_short_01",
        "短促敲击",
        "impact",
        0.45,
        knock_short,
        ["敲击", "敲门", "木头", "咚", "knock", "tap", "wood", "impact"],
    ),
    SfxDef(
        "metal_ting_01",
        "金属叮",
        "impact",
        2.2,
        metal_ting,
        ["金属", "叮", "铃", "ting", "metal", "ding", "bell", "impact"],
    ),
    # riser (4)
    SfxDef(
        "riser_2s_01",
        "2 秒拉升",
        "riser",
        2.1,
        riser_2s,
        ["拉升", "上升", "蓄力", "紧张", "riser", "rise", "build up", "2s"],
    ),
    SfxDef(
        "riser_4s_01",
        "4 秒拉升",
        "riser",
        4.2,
        riser_4s,
        ["拉升", "上升", "蓄力", "铺垫", "riser", "rise", "build up", "4s"],
    ),
    SfxDef(
        "heartbeat_accel_01",
        "心跳加速",
        "riser",
        4.5,
        heartbeat_accel,
        ["心跳", "加速", "紧张", "悬疑", "heartbeat", "pulse", "tension", "accelerate"],
    ),
    SfxDef(
        "tension_high_01",
        "高频张力",
        "riser",
        3.2,
        tension_high,
        ["高频", "张力", "紧张", "耳鸣", "tension", "high", "suspense", "drone"],
    ),
    # ui (5)
    SfxDef("ui_pop_01", "Pop 弹出", "ui", 0.18, ui_pop, ["弹出", "泡泡", "啵", "pop", "bubble", "ui"], norm="ui"),
    SfxDef(
        "ui_click_01",
        "轻点击",
        "ui",
        0.1,
        ui_click,
        ["点击", "按键", "咔哒", "click", "tap", "button", "ui"],
        norm="ui",
    ),
    SfxDef(
        "ui_subtitle_pop_01",
        "字幕弹出",
        "ui",
        0.32,
        ui_subtitle_pop,
        ["字幕", "弹出", "文字", "标题", "subtitle", "caption", "text", "pop", "ui"],
        norm="ui",
    ),
    SfxDef(
        "ui_notify_01",
        "提示音",
        "ui",
        0.9,
        ui_notify,
        ["提示", "通知", "叮咚", "notify", "notification", "chime", "alert", "ui"],
        norm="ui",
    ),
    SfxDef(
        "ui_confirm_01",
        "确认音",
        "ui",
        0.55,
        ui_confirm,
        ["确认", "成功", "完成", "confirm", "success", "ok", "ui"],
        norm="ui",
    ),
    # accent (3)
    SfxDef(
        "shimmer_01",
        "Shimmer 闪光",
        "accent",
        2.8,
        shimmer,
        ["闪光", "闪耀", "魔法", "亮晶晶", "shimmer", "sparkle", "magic", "glitter"],
    ),
    SfxDef(
        "stinger_suspense_01",
        "悬疑 Stinger",
        "accent",
        3.0,
        stinger_suspense,
        ["悬疑", "惊悚", "反转", "紧张", "stinger", "suspense", "horror", "reveal"],
    ),
    SfxDef(
        "glide_01",
        "滑音",
        "accent",
        1.1,
        glide,
        ["滑音", "上滑", "滑哨", "俏皮", "glide", "slide", "whistle", "cartoon"],
    ),
    # ambience (3)
    SfxDef(
        "amb_wind_01",
        "风声底床",
        "ambience",
        AMB_LOOP + AMB_XFADE,
        amb_wind,
        ["风声", "风", "户外", "底床", "环境", "wind", "outdoor", "ambience", "loop"],
        norm="bed",
    ),
    SfxDef(
        "amb_room_tone_01",
        "室内底噪",
        "ambience",
        AMB_LOOP + AMB_XFADE,
        amb_room,
        ["室内", "底噪", "房间", "安静", "环境", "room tone", "indoor", "ambience", "loop"],
        norm="bed",
    ),
    SfxDef(
        "amb_scifi_hum_01",
        "科幻嗡鸣",
        "ambience",
        AMB_LOOP + AMB_XFADE,
        amb_scifi,
        ["科幻", "嗡鸣", "飞船", "机械", "环境", "sci-fi", "hum", "drone", "ambience", "loop"],
        norm="bed",
    ),
]

NORM_TARGETS = {
    # mode: (measure, target LUFS, ceiling dBTP, max limiting dB)
    "oneshot": ("momentary", -12.0, -1.0, 4.0),
    "ui": ("momentary", -15.0, -3.0, 2.0),
    "bed": ("integrated", -18.0, -1.0, 2.0),
}


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _run(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        tail = "\n".join((proc.stderr or "").strip().splitlines()[-12:])
        raise RuntimeError(f"ffmpeg failed ({' '.join(cmd[:6])} ...):\n{tail}")
    return proc


def _measure(ffmpeg: str, wav: Path, cwd: Path) -> tuple[float, float, float]:
    """→ (integrated LUFS, max momentary LUFS, true peak dBTP)."""
    proc = _run(
        [
            ffmpeg,
            "-hide_banner",
            "-nostats",
            "-i",
            wav.name,
            "-af",
            "apad=pad_dur=0.5,ebur128=peak=true:framelog=info",
            "-f",
            "null",
            "-",
        ],
        cwd,
    )
    err = proc.stderr or ""
    moms = [float(m) for m in re.findall(r"\bM:\s*(-?[\d.]+)", err)]
    summary = err[err.rfind("Summary:") :] if "Summary:" in err else err
    mi = re.search(r"I:\s*(-?[\d.]+)\s*LUFS", summary)
    mp = re.search(r"Peak:\s*(-?[\d.]+|-inf)\s*dBFS", summary)
    integrated = float(mi.group(1)) if mi else -70.0
    peak = float(mp.group(1)) if mp and mp.group(1) != "-inf" else -90.0
    return integrated, (max(moms) if moms else -70.0), peak


def _encoder(ffmpeg: str) -> tuple[str, list[str]]:
    proc = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True)
    if "libmp3lame" in (proc.stdout or ""):
        return ".mp3", ["-c:a", "libmp3lame", "-b:a", "160k"]
    return ".m4a", ["-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart"]


def render_one(ffmpeg: str, sd: SfxDef, out_dir: Path, ext: str, enc: list[str]) -> dict:
    with tempfile.TemporaryDirectory(prefix="lumen_sfx_") as td:
        tmp = Path(td)
        g = Graph(dur=sd.dur, tmp=tmp)
        sd.build(g)
        (tmp / "graph.txt").write_text(g.text(), encoding="ascii")
        _run(
            [
                ffmpeg,
                "-hide_banner",
                "-y",
                "-v",
                "error",
                "-/filter_complex",
                "graph.txt",
                "-map",
                "[out]",
                "-c:a",
                "pcm_f32le",
                "raw.wav",
            ],
            tmp,
        )
        integrated, mom_max, peak = _measure(ffmpeg, tmp / "raw.wav", tmp)
        mode, target, ceiling, max_lim = NORM_TARGETS[sd.norm]
        measured = mom_max if mode == "momentary" else integrated
        gain = target - measured
        if peak + gain > ceiling + max_lim:
            gain = ceiling + max_lim - peak
        limit_lin = 10 ** (ceiling / 20.0)
        final_dur = AMB_LOOP if sd.norm == "bed" else sd.dur
        out_name = f"{sd.sfx_id}{ext}"
        _run(
            [
                ffmpeg,
                "-hide_banner",
                "-y",
                "-v",
                "error",
                "-i",
                "raw.wav",
                "-af",
                f"volume={gain:.2f}dB,alimiter=limit={limit_lin:.4f}:attack=1:release=40:level=0:latency=1,"
                f"atrim=0:{final_dur:.3f}",
                "-ar",
                str(SR),
                "-ac",
                "2",
                *enc,
                "-map_metadata",
                "-1",
                "-fflags",
                "+bitexact",
                "-flags:a",
                "+bitexact",
                str(out_dir / out_name),
            ],
            tmp,
        )
        verify_wav = tmp / "norm.wav"
        _run(
            [
                ffmpeg,
                "-hide_banner",
                "-y",
                "-v",
                "error",
                "-i",
                str(out_dir / out_name),
                "-c:a",
                "pcm_f32le",
                verify_wav.name,
            ],
            tmp,
        )
        i2, m2, p2 = _measure(ffmpeg, verify_wav, tmp)
    size = (out_dir / out_name).stat().st_size
    print(
        f"  {sd.sfx_id:<22} {final_dur:5.2f}s  {size / 1024:6.1f} KB  "
        f"I={i2:6.1f} LUFS  Mmax={m2:6.1f}  TP={p2:5.1f} dB  gain={gain:+.1f} dB"
    )
    return {
        "sfx_id": sd.sfx_id,
        "title": sd.title,
        "category": sd.category,
        "duration_sec": round(final_dur, 3),
        "tags": sd.tags,
        "quality_tier": "synth_good",
        "filename": out_name,
        "license": "generated-internal",
        "loudness": {"integrated_lufs": round(i2, 1), "momentary_max_lufs": round(m2, 1), "true_peak_db": round(p2, 1)},
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, default=OUT_DIR)
    ap.add_argument("--only", default="", help="comma separated sfx ids (catalog is merged)")
    args = ap.parse_args(argv)
    out_dir: Path = args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg = _ffmpeg()
    ext, enc = _encoder(ffmpeg)
    only = {s.strip() for s in args.only.split(",") if s.strip()}
    catalog_path = out_dir / "catalog.json"
    existing: dict[str, dict] = {}
    if only and catalog_path.is_file():
        try:
            for it in json.loads(catalog_path.read_text(encoding="utf-8")).get("items", []):
                existing[it["sfx_id"]] = it
        except Exception:
            existing = {}
    print(f"Generating built-in SFX → {out_dir} ({ext})")
    items: list[dict] = []
    for sd in SFX_DEFS:
        if only and sd.sfx_id not in only:
            if sd.sfx_id in existing:
                items.append(existing[sd.sfx_id])
            continue
        items.append(render_one(ffmpeg, sd, out_dir, ext, enc))
    keep = {it["filename"] for it in items}
    for p in out_dir.iterdir():
        if p.suffix in (".mp3", ".m4a", ".wav") and p.name not in keep:
            p.unlink()
    catalog = {
        "version": 1,
        "generator": "backend/scripts/generate_builtin_sfx.py",
        "license": "generated-internal",
        "items": items,
    }
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    total = sum((out_dir / it["filename"]).stat().st_size for it in items)
    print(f"Done: {len(items)} sounds, total {total / 1024 / 1024:.2f} MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
