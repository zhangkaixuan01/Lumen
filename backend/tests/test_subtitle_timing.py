"""Regression fixtures for audio-to-SRT, including a reconstruction of the field failure."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import audio_clip
from app.services.subtitle_timing import SubtitleTimingError

_WORDS = (
    "[0.24-0.41]寄[0.41-0.54]给[0.54-0.75]明[0.75-1.13]天[1.38-1.50]愿"
    "[1.50-1.77]你[1.77-1.97]醒[1.97-2.30]来[2.46-2.64]还[2.64-2.86]听"
    "[2.86-2.94]得[2.94-3.10]见[3.10-3.30]海"
)
_EXPECTED = """# 音频字幕 (SRT 时间轴)

1
00:00:00,240 --> 00:00:01,130
寄给明天

2
00:00:01,380 --> 00:00:03,300
愿你醒来还听得见海
"""


def parse(raw: str, duration: float = 3.54) -> tuple[str, str]:
    return audio_clip._parse_ark_timed_lines_to_srt_markdown(raw, total_duration=duration)


@pytest.mark.parametrize("text", [_WORDS, _WORDS.replace("[", "\n["), _WORDS.replace("[", " [")])
def test_compact_alignment_groups_at_speech_pause_and_round_trips(text):
    srt, plain = parse(text)
    assert srt == _EXPECTED
    assert plain == "寄给明天\n愿你醒来还听得见海"
    assert parse(srt) == (srt, plain)


@pytest.mark.parametrize(
    "text",
    [
        "[240-410]今[410-540]天",
        "[240ms-410ms]今[410ms-540ms]天",
        "[0,24~0,41]今[0.41s:0.54s]天",
        "[00:00:00.240-00:00:00.410]今[00:00.410-00:00.540]天",
    ],
)
def test_units(text):
    srt, plain = parse(text)
    assert "00:00:00,240 --> 00:00:00,540\n今天" in srt
    assert plain == "今天"


def test_speakers_and_stops_and_length():
    srt, plain = parse("[spk1][0-0.2]He[0.2-0.5]said.[0.5-0.8]好[spk2][0.8-1]My[1-1.2]turn")
    assert plain == "He said.\n好\nMy turn"
    assert "[说话人1] He said." in srt
    assert "[说话人1] 好" in srt
    assert "[说话人2] My turn" in srt
    _, plain = parse("".join(f"[{i / 10:.1f}-{(i + 1) / 10:.1f}]字" for i in range(35)))
    assert len(plain.splitlines()) == 2
    assert plain.replace("\n", "") == "字" * 35


def test_preserve_multi_line_srt_and_literal_numbers():
    text = (
        "1\n00:00:00,240 --> 00:00:01,130\n寄给明天 [12]\n请看[1-3]页\n2\n00:00:01,380 --> 00:00:03,300\n海[2024-2025]"
    )
    srt, plain = parse(text)
    assert srt.count("-->") == 2
    assert plain == "寄给明天 [12]\n请看[1-3]页\n海[2024-2025]"
    assert parse("[0.1-1.9]请看[1-3]页和[12]章")[1] == "请看[1-3]页和[12]章"
    assert parse("[0.1-1.9]这一季[2024-2025]")[1] == "这一季[2024-2025]"
    assert parse("[0.1-1.9]请在[12:30:00]集合")[1] == "请在[12:30:00]集合"


@pytest.mark.parametrize("text", ["", "（无人声）", "纯音乐", "不含时间码的正文", "这是第[12]个片段。"])
def test_untimed_or_silent_does_not_generate_timed_text(text):
    assert parse(text) == ("", "")


@pytest.mark.parametrize(
    "text",
    [
        "[0.10-3.80]超出音频",
        "[-0.10-1.20]负时间",
        "[0.10s-500s]错误秒数",
        "[2.30-3.45]晚[1.10-1.40]早",
        "[0.10-1.40]先[1.20-2.20]后",
        "[1.30-0.40]倒序",
        "[1.30-1.30]零",
        "[0.02-0.2][0.20-0.4]漏字",
        "[0.10-0.30]一个[0.30-?]损坏的时间码",
        "1\n00:00:00,240 --> 00:00:00,410\n寄[0.41-0.54]给",
        "1\n00:00:00,240 --> 00:00:00,410\n寄[1-1.5]给",
        "1\n00:00:00,240 --> 00:00:09,410\n很长",
        "1\n00:00:00,240 --> 00:00:01,410\n\n2\n00:00:01,420 --> 00:00:03,410\n缺少第一句",
    ],
)
def test_invalid_or_partially_timed_input_never_reaches_plain_text_fallback(text):
    with pytest.raises(SubtitleTimingError, match="未写入画布"):
        parse(text)


async def extract(output=None, hint="", models=None):
    return await audio_clip.extract_subtitles_via_ark_waterfall(
        models=models,
        storage=None,
        node={"title": "潮汐·来信", "output": output or {}},
        audio_url="https://example.invalid/test.wav",
        dialogue_hint=hint,
        probed_duration=3.54,
    )


async def test_cached_explicit_and_bilingual_tracks_skip_model(monkeypatch):
    generate = AsyncMock()
    monkeypatch.setattr(audio_clip, "_run_ark_tier2_subtitle_extraction", generate)
    registry = SimpleNamespace(settings=SimpleNamespace(volcengine_ark_api_key="test"))
    assert (await extract({"transcript": _WORDS}, models=registry))[0] == _EXPECTED
    assert (await extract(hint=_EXPECTED, models=registry))[0] == _EXPECTED
    native = {
        "subtitle_srt": "1\n00:00:00,000 --> 00:00:02,000\nHello",
        "subtitle_source_srt": "1\n00:00:00,000 --> 00:00:02,000\n你好",
    }
    bilingual, _ = await extract(native, models=registry)
    assert bilingual.count("-->") == 2 and "Hello" in bilingual and "你好" in bilingual
    generate.assert_not_awaited()
    with pytest.raises(SubtitleTimingError):
        await extract({"subtitle_srt": "1\n00:00:01,000 --> 00:00:03,200\n天[1.20-3.20]空"})
    assert await extract({"transcript": "纯音乐"}) == ("", "")


@pytest.mark.parametrize("duration", [None, 0])
async def test_legacy_native_track_with_unknown_duration_is_not_capped_by_an_estimate(duration):
    track = "1\n00:00:03,000 --> 00:00:10,000\n旧字幕"
    md, _ = await audio_clip.extract_subtitles_via_ark_waterfall(
        models=None,
        storage=None,
        node={"output": {"subtitle_srt": track}},
        audio_url="",
        probed_duration=duration,
    )
    assert track in md


async def test_paid_response_cannot_fall_back_to_publishing_broken_timecodes(monkeypatch):
    bad_reply = "[0.41-0.54]给[3.30-2.20]我"
    llm = SimpleNamespace(generate_text=AsyncMock(return_value=SimpleNamespace(text=bad_reply)))
    registry = SimpleNamespace(
        settings=SimpleNamespace(volcengine_ark_api_key="test", dashscope_api_key="test"),
        default_spec=lambda _: "ark:test",
        resolve_llm=lambda _: (llm, "test"),
    )
    audit = SimpleNamespace(bind=nullcontext, finish=AsyncMock())
    monkeypatch.setattr(audio_clip, "begin_audit", AsyncMock(return_value=audit))
    monkeypatch.setattr(
        audio_clip, "_prepare_ark_audio_inputs", AsyncMock(return_value=(["https://example.invalid/test.wav"], []))
    )
    with pytest.raises(SubtitleTimingError):
        await extract(models=registry)
    llm.generate_text.assert_awaited_once()
    audit.finish.assert_awaited_once()
    llm.generate_text.return_value = SimpleNamespace(text=_WORDS)
    assert (await extract(models=registry))[0] == _EXPECTED


@pytest.mark.parametrize("duration,expected", [(0.3, "00:00:00,300"), (0.65, "00:00:00,650"), (1.0, "00:00:01,000")])
async def test_short_weighted_fallback_never_extends_the_track(duration, expected):
    md, _ = await audio_clip.extract_subtitles_via_ark_waterfall(
        models=None,
        storage=None,
        node={},
        audio_url="",
        probed_duration=duration,
        dialogue_hint="明天" * 50 + "。甲。乙。丙。",
    )
    assert md.count("-->") == 4
    assert md.split("--> ")[-1].splitlines()[0] == expected
