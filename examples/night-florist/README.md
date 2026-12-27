# 夜班花店 · After Hours

[返回 Lumen](../../README.md) · **简体中文** · [English](./README_EN.md) · [下载中文字幕版 MP4](https://raw.githubusercontent.com/zhangkaixuan01/Lumen/main/examples/night-florist/after-hours-zh.mp4)

雨停之前，街角只剩一家店亮着灯。来买花的人把花藏在了身后。

[![《夜班花店》三镜示例，依次是亮着灯的花店、系花的手和伞下的背影](../../docs/assets/after-hours.jpg)](https://raw.githubusercontent.com/zhangkaixuan01/Lumen/main/examples/night-florist/after-hours-zh.mp4)

**试试只改最后一句。** 把「送给今天的自己」改成「她明天就回来了」。再从头看一次，前面系紧棉线的动作有什么不同？

## 取用素材

已经克隆仓库的话，直接打开 `examples/night-florist/`。只需三段编号开头的 MP4 和一份字幕。也可以在下表中点击片名下载。这里的图片用 AI 制作，三段片段是用 Lumen 将静帧分别定格 4、6、5 秒导出的无声视频。练习剪辑和导出不需要模型密钥。

| 时间 | 视频片段 | 静帧 |
| --- | --- | --- |
| 0–4 秒 | [01 · 雨夜的门灯](https://raw.githubusercontent.com/zhangkaixuan01/Lumen/main/examples/night-florist/01-rain.mp4) | [JPG](./01-rain.jpg) |
| 4–10 秒 | [02 · 系花的手](https://raw.githubusercontent.com/zhangkaixuan01/Lumen/main/examples/night-florist/02-bloom.mp4) | [JPG](./02-bloom.jpg) |
| 10–15 秒 | [03 · 伞下的背影](https://raw.githubusercontent.com/zhangkaixuan01/Lumen/main/examples/night-florist/03-departure.mp4) | [JPG](./03-departure.jpg) |

字幕可选[中文](./zh.srt)或[英文](./en.srt)。以下中文时间码可直接复制。

```srt
1
00:00:00,800 --> 00:00:03,500
这么晚，还能买花吗？

2
00:00:05,600 --> 00:00:08,500
送给谁？

3
00:00:11,300 --> 00:00:14,500
送给今天的自己。
```

## 剪出自己的版本

1. [启动 Lumen](../../README.md#本地启动) 并登录，在工作区新建一张空白画布。将三段 MP4 一起拖到画布空白处，等上传完成。
2. 点击顶部的 **分镜剪辑台**。检查 V1 轨顺序为 01、02、03，时长约 15 秒。顺序不同可以拖动片段。若找不到入口，请先确认画布上至少有两段可播放的视频。只有三张 JPG 的空白画布不会显示这个入口。
3. 右侧选 **成片导出 → 粘贴导入 SRT**，粘贴上面的字幕，把第三句改成自己的台词，保留时间码。点 **解析上轨**，在 T1 上检查三条字幕。重新导入会替换当前字幕。
4. 选 **9:16**、**720P**、**24 fps** 和 **仅下载**。点 **导出成片 MP4**，等渲染完成，再点 **下载 MP4**。想留在画布上接着改，可以先点 **保存草稿**。

![三条字幕对应三段视频，播放头在第二镜上](../../docs/assets/after-hours-timeline.jpg)

## 接着试导演 Agent

把第二镜的 [JPG](./02-bloom.jpg) 拖到画布，选中图片，在对话中试试下面的修改要求。需先在「设置 → 模型服务」配置相应模型。对话、看图和生成都可能计费。

> 只修改选中的第二镜。保留这朵白花、牛皮纸和棉线，构图再近一点，能看清花瓣上的雨滴。请先告诉我你会怎么改，等我确认再生成。

更多操作见[创作者指南](../../docs/USER_GUIDE.md)。也可以对照[英文字幕版](https://raw.githubusercontent.com/zhangkaixuan01/Lumen/main/examples/night-florist/after-hours-en.mp4)的最后一句。
