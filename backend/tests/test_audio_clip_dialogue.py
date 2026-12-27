"""The subtitle waterfall may use only words that belong to the current audio version."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from app.models.canvas import CanvasNode
from app.orchestration import derived_outputs
from app.orchestration.audio_subtitles import _build_subtitle_markdown, _compact_audio_subtitle_payload
from app.orchestration.derived_outputs import DerivedChanges, stage_subtitle
from app.services.audio_clip import extract_subtitles_via_ark_waterfall
from app.services.audio_clip_dialogue import edited_dialogue
from app.services.subtitle_timing import SubtitleTimingError, parse_timed_text

TRACK = "1\n00:00:00,000 --> 00:00:02,000\n第一句\n\n2\n00:00:02,000 --> 00:00:04,000\n第二句"
SENTENCES = {
    "sentences": [
        {"text": "第一句", "start_time": 0, "end_time": 2000},
        {"text": "第二句", "start_time": 2000, "end_time": 4000},
    ]
}


async def _extract(output, prompt="旧提示词", hint="", duration=4):
    return await extract_subtitles_via_ark_waterfall(
        models=None,
        storage=None,
        node={
            "title": "录音 · 音频精修",
            "config": {"prompt": prompt, "params": {"purpose": "voice"}},
            "output": output,
        },
        audio_url="https://example.invalid/no-network.wav",
        dialogue_hint=hint,
        probed_duration=duration,
    )


async def test_gain_retains_complete_metadata_and_trim_retimes_both_languages():
    original = {
        "transcript": "第一句。第二句。",
        "subtitle_srt": TRACK,
        "subtitle_source_srt": TRACK.replace("第一句", "First").replace("第二句", "Second"),
        "subtitle": SENTENCES,
    }
    gain = edited_dialogue(original, start=0, end=None, duration=4, speed=1, output_duration=4)
    assert gain == {**original, "audio_clip_processed": True}
    assert (await _extract(gain))[0].count("-->") == 4
    cut = edited_dialogue(original, start=2, end=None, duration=4, speed=2, output_duration=1)
    assert cut["transcript"] == "第二句"
    assert cut["transcript_reference"] == original["transcript"]
    assert "subtitle" not in cut
    srt, _ = await _extract(cut, duration=1)
    assert "第一句" not in srt and "First" not in srt and "第二句" in srt and "Second" in srt
    assert srt.count("00:00:00,000 --> 00:00:01,000") == 2


@pytest.mark.parametrize("output", [{"subtitle": SENTENCES}, {"transcript": TRACK}, {"subtitle_srt": TRACK}])
async def test_excerpt_rebases_and_clamps_native_and_transcript_timing(output):
    cut = edited_dialogue(output, start=2.4, end=3.4, duration=4, speed=0.5, output_duration=2)
    srt, _ = await _extract(cut, duration=2)
    assert "00:00:00,000 --> 00:00:02,000" in srt and "第二句" in srt and "第一句" not in srt


async def test_unaligned_words_reference_only_and_stale_prompt_ignored():
    source = {"text": "第一句。第二句。", "subtitle": {"sentences": [{"text": "无时间"}]}}
    cut = edited_dialogue(source, start=2, end=None, duration=4, speed=1, output_duration=2)
    assert cut == {"transcript_reference": source["text"], "audio_clip_processed": True}
    assert await _extract(cut) == ("", "")
    assert "第二句" in (await _extract(cut, hint="第二句"))[0]
    assert await _extract({}, "录音 · 音频精修") == ("", "")
    assert await _extract({"source": "upload"}) == ("", "")
    assert "旧提示词" in (await _extract({"source": "generated"}))[0]


@pytest.mark.parametrize(
    "bad",
    [
        {"start_time": 600, "end_time": 450},
        {"start_time": -1, "end_time": 600},
        {"start_time": 600},
        {"end_time": 600},
        {"start_time": True, "end_time": 900},
        {"start_time": float("nan"), "end_time": 900},
        {"start_time": 2500, "end_time": 6000},
    ],
)
async def test_native_corruption_not_silently_dropped_even_after_compaction(bad):
    row = {**bad, "text": "坏句"}
    for raw in ({"sentences": [row]}, {"sentences": [SENTENCES["sentences"][0], row]}):
        compact = json.loads(json.dumps(_compact_audio_subtitle_payload(raw), allow_nan=False))
        for track in (raw, compact):
            with pytest.raises(SubtitleTimingError, match="坏句"):
                _build_subtitle_markdown("全文", raw_subtitle=track, total_duration=4)
            with pytest.raises(SubtitleTimingError, match="坏句"):
                await _extract({"subtitle": track})
        assert "手工修复" in (await _extract({"subtitle": compact}, hint="手工修复"))[0]


async def test_unavailable_full_native_track_is_explicit():
    rows = [{"start_time": i * 100, "end_time": i * 100 + 50, "text": "字"} for i in range(401)]
    compact = _compact_audio_subtitle_payload(rows)
    with pytest.raises(SubtitleTimingError, match="缓存不完整"):
        await _extract({"subtitle": compact})


@pytest.mark.parametrize("srt", [None, "1\n00:00:01,000 --> 00:00:00,500\n坏句"])
async def test_generation_keeps_paid_audio_but_never_spawns_defective_auxiliary_subtitles(monkeypatch, srt):
    persist = AsyncMock()
    monkeypatch.setattr(derived_outputs, "_persist_audio_subtitle", persist)
    node = CanvasNode(
        output={"url": "generated.wav", "active_version": 2, "versions": [{"version": 1}, {"version": 2}]}
    )
    changes = DerivedChanges()
    output = await stage_subtitle(
        db=None,
        node=node,
        changes=changes,
        merged_output=dict(node.output),
        prompt="旁白",
        result_entry={},
        raw_audio_subtitle_srt=srt,
        raw_audio_subtitle=[{"text": "坏句", "start": 1, "end": 0.5}],
        raw_audio_duration=2,
        is_ark_audio_15=False,
    )
    assert output.output["url"] == "generated.wav" and "坏句" in output.output["subtitle_error"]
    assert "subtitle_error" not in output.output["versions"][0]
    assert output.output["versions"][1]["subtitle_error"] == output.output["subtitle_error"]
    assert changes.spawned_sub_node is None
    persist.assert_not_awaited()


def test_years_and_page_numbers_not_inferred_as_millisecond_alignment():
    for phrase in ("见[2024-2025]年报", "请看[1-3]页"):
        srt, plain = parse_timed_text("[0-1]" + phrase, 3)
        assert plain == phrase and "00:00:00,000 --> 00:00:01,000" in srt
    assert parse_timed_text("[240-410]今[410-540]页", 3)[1] == "今页"
    assert "丙" in parse_timed_text("[0-80]甲[80-1900]乙[1900-2100]丙", 3)[1]


def test_trim_word_alignment_before_grouping_and_keep_speaker_labels():
    cut = edited_dialogue(
        {"transcript": "[spk1][0-0.4]早[0.4-0.8]晚[spk2][0.8-1]好"},
        start=0.4,
        end=1,
        duration=1,
        speed=1,
        output_duration=0.6,
    )
    assert "早" not in cut["subtitle_srt"]
    assert "[说话人1] 晚" in cut["subtitle_srt"]
    assert "[说话人2] 好" in cut["subtitle_srt"]
