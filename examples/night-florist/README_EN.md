# After Hours · 夜班花店

[Back to Lumen](../../README_EN.md) · [简体中文](./README.md) · **English** · [Download the subtitled MP4](https://raw.githubusercontent.com/zhangkaixuan01/Lumen/main/examples/night-florist/after-hours-en.mp4)

One shop is still lit on a rainy street. Someone walks out with a flower hidden behind their back.

[![After Hours in three shots. A shop lit up in the rain, a florist tying string, then a customer under an umbrella.](../../docs/assets/after-hours.jpg)](https://raw.githubusercontent.com/zhangkaixuan01/Lumen/main/examples/night-florist/after-hours-en.mp4)

**Change just the last line.** Replace “For me. I made it through today.” with “She comes home tomorrow.” Watch it again. What does the florist tying the string mean to you now?

## Get the clips

If you cloned the repository, open `examples/night-florist/`. You need the three numbered MP4 files and one subtitle track. You can also download the clips from the table below. We used AI-generated stills for the artwork and Lumen to hold each frame for 4, 6 and 5 seconds respectively. The clips are silent. You can edit and export the sequence without a model key.

| Time | Video clip | Still |
| --- | --- | --- |
| 0–4 s | [01 · Shop light](https://raw.githubusercontent.com/zhangkaixuan01/Lumen/main/examples/night-florist/01-rain.mp4) | [JPG](./01-rain.jpg) |
| 4–10 s | [02 · Bouquet](https://raw.githubusercontent.com/zhangkaixuan01/Lumen/main/examples/night-florist/02-bloom.mp4) | [JPG](./02-bloom.jpg) |
| 10–15 s | [03 · Walk home](https://raw.githubusercontent.com/zhangkaixuan01/Lumen/main/examples/night-florist/03-departure.mp4) | [JPG](./03-departure.jpg) |

Choose [English](./en.srt) or [Chinese](./zh.srt) subtitles. You can also copy the English track below.

```srt
1
00:00:00,800 --> 00:00:03,500
Still open this late?

2
00:00:05,600 --> 00:00:08,500
Who's it for?

3
00:00:11,300 --> 00:00:14,500
For me. I made it through today.
```

## Make your cut

Some controls are labeled in Chinese. The steps below include the labels you’ll see.

1. [Start Lumen](../../README_EN.md#run-locally), sign in and create a blank canvas in the workspace. Drop all three numbered MP4 files onto an empty area and let them finish uploading.
2. Open **分镜剪辑台** (timeline) in the top bar. Check the order on V1. Drag clips into 01, 02, 03 order if needed. The total should be about 15 seconds. On a fresh canvas the button appears once at least two videos are playable. Uploading only the JPGs won’t open the editor.
3. In **成片导出** (export), click **粘贴导入 SRT** (paste SRT). Paste the block above. Replace the third line of dialogue, keeping the timecodes. Click **解析上轨** (apply to track) and check for three cues on T1. Importing another SRT will replace them.
4. Choose **9:16**, **720P**, **24 fps** and **仅下载** (download only). Click **导出成片 MP4** to render. Once that finishes, click **下载 MP4** to download the file. To keep an editable project on the canvas, click **保存草稿** (save draft) first.

![Three cues on the subtitle track align with the clips on V1. The playhead is on the second shot.](../../docs/assets/after-hours-timeline-en.jpg)

## Try a new take with the director agent

Drop the [second still](./02-bloom.jpg) on the canvas, select it and try the prompt below. First add model credentials under 设置 → 模型服务 (Settings → Model providers). Chat, image analysis and generation may incur charges.

> Change only the selected second shot. Keep the white flower, kraft paper and cotton string. Frame it a little tighter so we can see the raindrops on the petals. Tell me what you’d change and wait for my approval before generating anything.

You can also compare the final line with the [Chinese cut](https://raw.githubusercontent.com/zhangkaixuan01/Lumen/main/examples/night-florist/after-hours-zh.mp4).
