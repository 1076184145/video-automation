# Video Automation

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue.svg)](https://www.python.org/)
[![FFmpeg](https://img.shields.io/badge/FFmpeg-required-orange.svg)](https://ffmpeg.org/)

[English](README.md) · [项目官网](https://www.video-automation.net) · [Windows 桌面版下载](https://github.com/1076184145/video-automation/releases) · [项目目录](docs/PROJECT_STRUCTURE.md)

**把本地长视频剪成短片。对照转写文稿检查粗剪，调整要保留的片段，再导出成片。**

Video Automation 适合整理口播、访谈、课程和直播回放。它读取电脑里已经录好的视频，按预设检测静音、静止画面和场景切换，用本地语音模型生成字幕。剪辑和渲染都保留原片，基础流程无需外部 AI 密钥。

![Video Automation 工作台](docs/assets/dashboard.png)

## Windows 桌面版三步上手

1. **打开桌面版。** 从 [GitHub Releases](https://github.com/1076184145/video-automation/releases) 下载安装包或便携压缩包，安装或解压后运行 `VideoAutomationLite.exe`。
2. **检查环境。** 打开「健康检查」。如果缺少 FFmpeg 或 FFprobe，点击「一键修复环境」。使用自动字幕还需要本地语音后端和模型，缺少时按健康检查提示安装。首次下载需要联网。[桌面版说明](docs/DESKTOP_LITE_README.md)
3. **开始第一个任务。** 在「新建任务」中拖入视频，选择「极速模式」，点击「开始处理」。渲染完成后打开任务，检查剪辑效果并下载 `final.mp4`。

## 日常使用流程

1. **导入素材。** 拖入本地文件，或从录播列表选择已有视频。「全选加入批量」自动跳过重复项。工作台每批最多 30 个文件。
2. **选择预设。** 想先读文稿可选「只分析」，要做竖屏短片可选「抖音一键出片」或「YouTube Shorts」。各预设的默认结果见下表。
3. **查看粗剪。** 软件转写语音、建议剪辑点，并按预设生成选中的视频。对照「保留片段文本」检查切点。启用剪辑边界精修后，程序会参考可用的词级时间戳，减少切在半个词上的情况。
4. **调整并保存。** 在「剪辑审核」中调整保留片段。有画面损坏时，先回看原片，再用「排除受损时间段」填写原片起止时间。点击「保存剪辑点」可重建预览。如需更新成片，在「重跑阶段」选择「生成成片」，再点击「重跑」。
5. **审核并导出。** 如果任务显示「待审核」，检查预览并处理阻塞项后，点击「审核通过」将任务标记为完成。可以下载成片、导出剪辑素材，或创建手动发布包。

### 怎么选预设？

| 工作台预设 | 适合场景 | 默认结果 |
|---|---|---|
| 极速模式 | 快速看一版粗剪 | 检测静音和转场，跳过静止画面检测，沿用原画幅 |
| 只分析 | 先读文稿、找切点 | 转写和检测结果，默认不渲染成片 |
| 抖音一键出片 | 抖音竖屏短片 | 1080 × 1920 竖屏成片，烧录字幕 |
| B站横屏成片 | 常规 B 站投稿 | 保留原画幅，烧录字幕 |
| YouTube Shorts | Shorts 竖屏短片 | 1080 × 1920 竖屏成片，烧录字幕 |

## 成品和工程文件在哪里？

默认任务目录是 `processing/jobs/<任务名>/`。其中的文件取决于执行过的步骤。

| 用途 | 文件或目录 | 使用方法 |
|---|---|---|
| 审片与成片 | `review.mp4`、`final.mp4` | 勾选「生成预览视频」可输出审片稿，勾选「生成最终视频」可输出成片。启用轻量网页预览时另有 `web_preview.mp4` |
| 多平台画幅 | `variants/<platform>.mp4` | 开启多画幅导出后，按平台取用对应版本 |
| 文稿与字幕 | `transcript.txt`、`transcript.srt` | TXT 是文稿，SRT 对应原片时间轴。给剪后视频配字幕时，可使用工程导出包中的字幕文件 |
| 封面与发布 | `cover_*.jpg`、`publish_packages/` | 选择封面，创建发布包后手动上传视频和文案 |
| Premiere Pro | `project_exports/premiere/` | 在 Premiere 中导入 `premiere_timeline.xml`，需要字幕时再导入同目录下的 `premiere_subtitles.srt` |
| 剪映 / CapCut | `project_exports/jianying_package/` | 手动导入视频和 `subtitles.srt`，具体步骤见包内的 `README_IMPORT.txt` |

需要回看剪辑依据时，可查看 `cuts.json` 中的保留片段、`clip_refinement.json` 中的切点调整，以及启用语义高光后生成的 `highlights.json`。`highlight_thumbnail.jpg` 是为封面抽取的参考帧。

## 隐私与联网

- 工作台默认只监听本机 `127.0.0.1:8765`。素材入口是本地文件，网页视频下载和直播录屏不在此流程内。平台登录和自动发布默认关闭。
- 本地模型和依赖就绪后，转写、剪辑和渲染可以离线完成。选择云端模型提取高光时，转写文本会发给所选服务商。使用 OpenRouter 生成封面时，选中的视频帧可能随提示词发给图像服务商。
- 在「设置」中新填的密钥存入操作系统凭据库，`.env` 保存引用。已有明文密钥可在设置页迁移。远程访问配置和安全问题报告方式见 [SECURITY.md](SECURITY.md)。

## 按需启用的功能

- **标题与翻译。** 文本功能可接入 OpenAI、Gemini、兼容 API（如 DeepSeek）或本地的 Ollama、`llama-server`。基础文案也可用本地规则生成。
- **无人值守高光。** 启用 `--unattended-highlights` 后，命令行可把转写交给所选文本模型，另存 30–75 秒的竖屏短片。使用本地端点可让文稿留在本机。[无人值守高光说明](docs/UNATTENDED_HIGHLIGHTS.md#中文说明)
- **封面。** 可选择图像服务商生成 AI 封面。如果没有配置封面密钥和本地图像模型，启用帧封面回退并安装 Pillow 后，就可以点击「生成视频帧封面」，在本机从原片取图。
- **渲染与音频。** 可启用 NVIDIA CUDA 转写、NVENC 编码、分段并行渲染、多画幅输出和 Demucs 人声分离。配置项见 [.env.example](.env.example)。

### 本地 AI 模型硬件参考

下表供选择本地 GGUF 文本模型和参考图模型时估算。按每次只加载一个模型、预留 1–2 GB 显存计算。常规剪辑无需安装这些模型。

| 可用显存 | 文本模型 | 参考图模型 | 建议系统内存 |
|---|---|---|---|
| 仅 CPU 或低于 6 GB | 1B–3B，Q4 | CPU 卸载，512–768 px | 16 GB+ |
| 8 GB | 7B–8B，Q4 | 2B–4B，4 bit，最高 768 px | 24–32 GB |
| 12–16 GB | 12B–14B，Q4/Q5 | 4B–8B，4 bit，768–1024 px | 32 GB+ |
| 24 GB 以上 | 20B–32B，Q4/Q5 | 8B–12B，4/8 bit，最高 1024 px | 64 GB+ |

本地模型依赖见 [requirements-local-ai.txt](requirements-local-ai.txt)。运行 GGUF 文本模型还需要 [llama.cpp 的 llama-server](https://github.com/ggml-org/llama.cpp/releases)。

## 开发者与源码运行

准备 Python 3.11+、Git，以及已加入 `PATH` 的 FFmpeg 和 FFprobe。以下命令会克隆仓库，安装 Faster-Whisper 转写环境并启动工作台。

**Windows PowerShell**

```powershell
git clone https://github.com/1076184145/video-automation.git
cd video-automation
py -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements-transcription-faster.txt
.\venv\Scripts\python.exe .\run_worker.py --serve
```

**macOS、Linux 或 WSL**（WSL 使用独立的 Linux 虚拟环境）

```bash
git clone https://github.com/1076184145/video-automation.git
cd video-automation
python3 -m venv venv
./venv/bin/python -m pip install -r requirements-transcription-faster.txt
./venv/bin/python run_worker.py --serve
```

保持终端开启，在浏览器打开 [本地工作台](http://127.0.0.1:8765/#/)。如需 FunASR 和 Faster-Whisper 回退，安装 `requirements-transcription-funasr.txt`。要检查依赖，可将上面启动命令中的 `--serve` 换成 `--health --json`。换成 `--help` 可查看完整命令。

## 常见问题

- **首次转写很慢或显存不足。** 首次运行可能要下载并加载语音模型，之后会复用本地文件。可在「设置」中改用较小模型或切换到 CPU。
- **任务中断了。** 任务队列和阶段进度会保存在本机。重启后打开任务页，使用页面给出的恢复或重试操作。
- **误删了录播列表里的素材。** 在 `.deleted_recordings` 回收区找到对应条目，按 `restore.json` 记录的原始路径和文件名手动移回 `payload.deleted`。

项目采用 [MIT 许可证](LICENSE)。第三方工具、模型和字体的许可见 [NOTICE](NOTICE)。参与开发请阅读 [贡献指南](CONTRIBUTING.md)。
