# Video Automation

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue.svg)](https://www.python.org/)
[![FFmpeg](https://img.shields.io/badge/FFmpeg-required-orange.svg)](https://ffmpeg.org/)

**English: [README.md](README.md)** · **官网：[video-automation.net](https://www.video-automation.net)**

把电脑里的长视频整理成可审核的短视频，自动去掉长停顿，并生成文稿、字幕、封面和剪辑软件导出文件。除非你主动开启外部 AI 服务，否则所有处理都在你自己的电脑上完成。

![Video Automation 工作台](docs/assets/dashboard.png)

> Video Automation 只处理你电脑里的本地视频文件，不提供网页视频下载或直播录制。处理过程不会修改原视频；平台登录和自动发布默认关闭。

## 5 分钟上手

### Windows 桌面版（推荐）

1. 前往 [GitHub Releases](https://github.com/1076184145/video-automation/releases) 下载最新的 Windows 标准版安装包或免安装压缩包（文件名以 `VideoAutomationStandard-` 开头）。
2. 安装或解压后，运行 `VideoAutomationStandard.exe`（v0.2.26 及更早版本名为 `VideoAutomationLite.exe`）。
3. 打开 **健康检查**。如果提示缺少 FFmpeg 或 FFprobe，点击 **一键修复环境** 联网下载即可。如果还需要自动字幕，按提示在 **设置** 中配置本地 Whisper（只做粗剪可以先跳过）。
4. 打开 **新建任务**，拖入一个本地视频；也可以在录播列表里点 **全选加入批量**（每次最多 30 个，自动跳过重复项）。
5. 选一个预设（比如 **极速模式**、**抖音** 或 **B 站**），点击开始处理。
6. 等任务完成后点开详情页，检查效果并下载 `final.mp4`。

基础剪辑和本地字幕流程不需要任何 API Key。工作台支持浅色/深色主题和窄窗口布局，新建任务里的批量加入与删除按钮分开放置，避免误点。

> **关于处理速度与显卡加速：** 如果只用 CPU 做语音转写，耗时可能超过视频本身的时长，首次使用语音模型时还需要联网下载。第一次处理前，建议先打开 **健康检查**，按指南确认转写和视频编码的显卡加速设置。[Windows GPU 设置指南](docs/DESKTOP_README.md#check-processing-speed)

### 从源码运行

需要提前准备：

- Python 3.11 或更高版本
- 已加入系统 `PATH` 的 FFmpeg 和 FFprobe
- Git
- 可选：NVIDIA 显卡（用于加速语音转写和视频导出）

Windows PowerShell：

```powershell
git clone https://github.com/1076184145/video-automation.git
cd video-automation
py -m venv venv
.\venv\Scripts\python.exe -m pip install --upgrade pip
.\venv\Scripts\python.exe -m pip install -r requirements-transcription-faster.txt
.\venv\Scripts\python.exe .\run_worker.py --serve
```

macOS 或 Linux：

```bash
git clone https://github.com/1076184145/video-automation.git
cd video-automation
python3 -m venv venv
./venv/bin/python -m pip install --upgrade pip
./venv/bin/python -m pip install -r requirements-transcription-faster.txt
./venv/bin/python run_worker.py --serve
```

- 上面的命令会安装默认使用的轻量 **Faster-Whisper** 语音转写环境。
- 如需使用 OpenAI Whisper 命令行版，改用 `requirements.txt`；如需 FunASR（搭配 Faster-Whisper 作为备用），改用 `requirements-transcription-funasr.txt`；桌面打包、Pillow（本地封面）和 Demucs（人声分离）等可选依赖在 `requirements-optional.txt`。
- 如果使用 WSL，必须在 WSL 内单独创建 Linux 虚拟环境，不能直接共用 Windows 下的虚拟环境。

启动后在浏览器打开交互式终端打印的私密会话链接，使用期间不要关闭终端窗口。桌面应用自动认证；直接打开 [http://127.0.0.1:8765/#/](http://127.0.0.1:8765/#/) 需要输入会话令牌，请勿分享令牌。

### 可选：本地开源 AI 模型（Hugging Face）

常规剪辑和自动字幕**不需要**安装这些模型。只有在你想完全离线使用 AI 生成标题、高光或封面时，才按自己显卡的可用显存挑选模型（下表按“同时只加载一个模型、额外预留 1–2 GB 显存”保守估算）：

| 可用显存 | 本地文本模型（文案 / 高光） | 本地参考图模型（封面） | 建议电脑内存 |
|---|---|---|---|
| 仅 CPU 或低于 6 GB | 1B–3B GGUF，Q4 | 切到 CPU 运行或改用外部服务；512–768 px | 16 GB+ |
| 8 GB | 7B–8B GGUF，Q4 | 2B–4B，4 bit；最高 768 px | 24–32 GB |
| 12–16 GB | 12B–14B GGUF，Q4/Q5 | 4B–8B，4 bit；768–1024 px | 32 GB+ |
| 24 GB 以上 | 20B–32B GGUF，Q4/Q5 | 8B–12B，4/8 bit；最高 1024 px | 64 GB+ |

你可以从 Hugging Face 的[文本生成模型列表](https://huggingface.co/models?pipeline_tag=text-generation&sort=trending)和[图生图模型列表](https://huggingface.co/models?pipeline_tag=image-to-image&sort=trending)里挑选模型，使用前请确认各自的开源协议和运行兼容性。运行环境需要安装 `requirements-local-ai.txt` 和 [llama.cpp](https://github.com/ggml-org/llama.cpp/releases)。具体的模型名称、权重文件、缓存和日志都只保存在本地目录（`.env`、`models/`、`config/` 等），不会提交到 Git。

## 日常怎么用

### 方式一：三步流程（推荐，自己把控精剪）

每个视频都有一个带 ①②③ 步骤条的页面：

1. **① 粗剪：** 在「新建任务」中选好录像，软件自动检测静音和静止画面，缩短长停顿，并按原视频画面比例生成粗剪 MP4（这一步先不做语音转写）。随后可以点击 **导出剪映素材包**，得到粗剪视频、剪辑清单和可选的分段素材。注意：素材包需要手动导入，不是可直接打开的剪映草稿。
2. **② 你的剪辑：** 把素材包手动导入剪映 / CapCut（或导出 Premiere Pro XML）按自己的节奏精剪，剪好后导出 MP4，回到第 ② 步带回软件。
3. **③ 竖屏成片：** 软件转写你剪好的视频，排成 9:16 竖屏，烧录字幕并生成最终视频。
   - **视频本身已带字幕：** 第 ② 步带回视频时，关掉 **把字幕烧录到画面上** 即可避免叠两层字幕；文稿和 SRT 字幕文件仍会正常生成。
   - **参数与重跑：** 修改字幕样式或停顿参数默认只影响当前视频，点击 **保存为后续视频的默认值** 才会应用到以后的新视频。点击 **重跑此阶段** 只重跑当前一步，完成后会停下来等你审核。

### 方式二：全自动（一键跑完）

选择下方预设即可一次跑完整个流程，是否停下来等你审核由预设决定：

- **极速模式**、**抖音**、**B 站**、**YouTube Shorts**：直接生成最终视频。
- **只分析**（或者手动关闭 **生成最终视频**）：只做转写和停顿检测，完成后停在「待审核」，先不生成成片。

预设只是推荐起点，你在「新建任务」里手动打开或关闭的开关会以你的选择为准：

| 预设 | 适合场景 |
|---|---|
| **极速模式** | 尽快拿到成片，减少可选分析步骤 |
| **只分析** | 先看文稿和剪辑点，暂不导出成片 |
| **抖音** | 9:16 竖屏短视频 |
| **B 站** | 常规 B 站视频 |
| **YouTube Shorts** | 9:16 竖屏 Shorts 短视频 |

### 审核与微调（两种方式都支持）

两种流程都可以在「新建任务」拖入本地视频，或从 `input/recordings` 里选取文件。页面底部的状态栏会实时显示任务队列和日志；点开任意视频页面都可以试听剪口、调整切点、改错别字或下载成品：
- **审片标记：** 在预览区打开「审片标记」，也可从成片或下载区进入「审阅成片」。按 `M` 暂停并填写时间点意见，或标记时间区间；`Ctrl+Enter` 保存。意见和截图与所选视频的版本及播放时间绑定，重新渲染不会静默套用旧意见；复制或恢复任务后也可能需要明确归档，才可开启新审片。可本地导出 Markdown/JSON 修改清单（含截图路径与可用的字幕、原片时间映射），不会修改剪辑、重新渲染或调用外部 AI。
- **排除坏画面：** 如果原片里有确认花屏或损坏的片段，在「剪辑审核 → 剪辑片段 → 排除受损时间段」填入原视频的起止时间，保存剪辑点后重生成预览即可。支持撤销，不会修改原视频；之前已经导出的成片需要另外重新生成。注意：日志里出现的时间戳警告不一定代表画面损坏，请先回看确认。
- **文稿实时联动：** **保留片段文本** 会随着你的剪辑实时更新；想修改原始全文可以展开完整转写编辑。如果某句话被切了一半且缺少逐词时间戳，界面会标出「部分保留」提醒你检查。
- **极短片段与空剪辑保护：** 很短的片段只有在没检测到语音时才会停下来请你确认；点击 **审核通过** 确认后视频保持不变。如果你把所有片段都删空了，需要先恢复至少一段才能导出成片、发布包、平台分段、工程文件或翻译成片；之前版本生成的文件仍保留在下载区的 **来自之前的剪辑单**。

## 主要功能

### 本地核心功能（免费、无需 API Key）

- **批量导入与断点续传：** 支持单个或批量导入视频，每个阶段都有进度显示，出错可重试，可安全取消或删除任务；应用重启后任务队列不丢失。
- **自动找停顿，尽量不切半句话：** 检测静音、静止画面、场景切换和坏帧，并自动给出剪辑建议。微调切点时会尽量避开正在说出口的词，同时不把无效或损坏画面剪进来。（注：静止画面检测只用来避免误切正在演示或说话的画面；如果使用 FFmpeg 8 等软件暂无法读取静止画面信息的版本，剪辑会自动改为仅按声音判断。）
- **本地语音转写与字幕清理：** 兼容本地 Whisper / Faster-Whisper，默认自动检测语言（只有在整段或整批素材确定都是同一种语言时，才建议手动固定 `zh`、`en`、`ja` 或 `ko`；选错语言会生成看似通顺但内容错误的字幕）。生成字幕前会自动清理乱码、模型反复重复同一句话的异常输出，以及静音段误识别出的乱字；改正个别错别字时，其余词语的时间保持不变。
- **防卡死与旧字幕保护：** 语音转写独立运行，一旦卡住或出错会自动中止并切换到备用模型，不会一直占住整个任务队列。重新转写时如果没有识别到语音（例如提取出的音频完全无声），不会覆盖之前已经做好的字幕；如果确实要清空旧字幕，请在转写编辑器里删除各行并保存后再重试。
- **竖屏排版（1080 × 1920）与三种画面方式：** 新的竖屏视频默认保留完整画面，上下用同画面的模糊背景补满（`VERTICAL_MODE=blur`），不再像旧版未配置时那样默认裁切两侧。相比 `crop`（裁切铺满，主体更大但会切掉两侧），`blur` 主体略小、渲染稍慢；也可以选 `pad`（黑边）。可以在「新建任务」（全自动）或带回剪辑时给单个视频单独选画面方式，也可以在 `.env` 里设置 `VERTICAL_MODE`（例如 `crop`）作为所有新视频的默认方式。已经排版好的旧视频不受影响。
- **剪辑软件导出与手动发布包：** 支持导出 Premiere Pro XML、剪映 / CapCut 素材包（需手动导入，非可编辑草稿）以及各平台手动上传包。剪辑片段、转写文本或视频有改动后，旧导出文件不再作为最新结果提供，重新导出即可更新。
- **项目管理与界面体验：** 支持项目归档、保存常用配置配方、创作者设置、历史审核版本、可横向滚动的剪辑表、浏览器预览与高清 `final.mp4`，并支持系统的“减少动态效果”设置。

### 按需启用的进阶与 AI 功能

- **AI 封面、标题简介、翻译与高光片段：**
  - **高光分析与封面抽帧：** AI 会通读整篇转写，找出精彩片段的起止时间，直接用于高光剪辑和封面参考。使用支持参考图的 OpenRouter 图片模型时，软件会先在本地对比多个高分片段，挑出一张主体清晰居中、无重复或分屏干扰的画面帧；只有你明确点击外部 AI 封面功能时，才会把这一帧连同提示词发给服务商。剪掉部分讲话后，新封面只参考成片保留下来的画面、文稿和高光，不再沿用旧标题和简介，封面标题栏也会留空（不填则显示文件名）。
  - **无 Key 时的本地兜底：** 没配置封面 API Key 和本地封面模型时，只要开启了兜底选项并安装了 Pillow，就能用 **生成视频帧封面** 在本机制作封面；标题文案也支持回退到本地规则生成。
  - **OpenRouter 封面设置注意：** 使用 OpenRouter 生成封面时，软件只会读取 `COVER_API_KEY`（或「设置」里的 **封面 API Key**），不会发送 `OPENAI_API_KEY`（如果之前把 OpenRouter Key 填在了 `OPENAI_API_KEY`，请按 [`.env.example`](.env.example) 迁移）。设置 `COVER_PROVIDER=openrouter` 时，请同时把 `COVER_BASE_URL` 设为 `https://openrouter.ai/api/v1` 或你的兼容地址，留着默认 OpenAI 地址会在发请求前被直接拦截。
  - **翻译成片注意：** 翻译成片使用的是已保存的翻译字幕，改过原转写后请先重新翻译字幕再渲染。翻译字幕没有逐词时间戳：剪掉某句话里的几个字后，整行译文仍会完整显示；漏译的行会保留原语言，发布前请检查一遍。
  - **失败兜底：** 语义高光服务出错时会保留上一次成功的 `highlights.json`，只把服务商、模型、状态和错误码记在 `highlights_attempt.json`（不存提示词、文稿和 API Key）；结构化结果支持自动校验重试和可选备用服务商（`LLM_FALLBACK_PROVIDER`）。
- **NVIDIA 显卡加速：** 支持 CUDA 转写加速与 NVENC 视频编码加速；多任务同时运行时会自动排队使用显卡，避免互相抢占出错。
- **更多可选能力：** 按平台批量导出多种画幅（`PLATFORM_VARIANTS_ENABLED`）、分段并行渲染（`RENDER_SEGMENT_PARALLEL_ENABLED`）、Faster-Whisper 本地转写（默认 `medium` 主模型、`small` 备用模型，兼容旧 FunASR 配置）、Demucs 人声分离，以及可单独配置的发布连接器（手动发布包始终可作为备用）。

### 密钥保存与配置说明

外部 AI 功能需要你填写对应服务商的 API Key，本地 Hugging Face 模式不需要。在 **设置** 中新填的密钥会保存到操作系统的凭据库，本地 `.env` 里只保留引用；如果 `.env` 里已有明文密钥，可以通过设置页提示一键迁移（只有在系统凭据库确认写入并读取成功后才会删掉明文，迁移失败则原样保留）。**健康检查** 可以查看软件实际找到的工具路径，目录和工具配置都在 **设置** 里修改。全部配置项见 [`.env.example`](.env.example)。

## 输出文件在哪里？

每个任务保存在 `processing/jobs/<任务名>/` 目录下：

| 文件或目录 | 用途 |
|---|---|
| `final.mp4` | 高清最终成片（开启多画幅导出时另有 `variants/<平台>.mp4`） |
| `web_preview.mp4` | 体积更小、便于在浏览器播放的预览视频 |
| `transcript.txt` / `.srt` | 转写文稿和 SRT 字幕 |
| `cuts.json` | 自动建议或你修改过的剪辑片段清单 |
| `highlights.json` / `highlight_cut.json` | AI 高光分析结果，以及按目标时长生成的精彩剪辑方案 |
| `highlights_attempt.json` | 最近一次高光 AI 调用的状态和不含隐私信息的错误码 |
| `clip_refinement.json` | 切点微调的检查与恢复记录 |
| `highlight_thumbnail.jpg` | 为封面生成在本地抽取的参考帧 |
| `cover_*.jpg` | 生成或选中的封面图 |
| `publish_packages/` | 手动上传所需的视频和文案 |
| `project_exports/` | Premiere Pro XML 或剪映 / CapCut 素材包（需手动导入） |

## 常见问题

**提示缺少 FFmpeg 或 FFprobe**

打开 **健康检查**，点击 **一键修复环境**。源码用户也可以运行：

```powershell
.\venv\Scripts\python.exe .\run_worker.py --health
```

如果缺少 Python AI 运行库，**健康检查** 会提供可复制的安装命令和备用方案，不会在后台悄悄下载大型依赖。

**第一次处理很慢**

语音模型第一次使用时需要联网下载并初始化。后续任务会直接复用本地已下载的模型，启动会快很多。

**点击取消后，任务没有立刻停止**

为了防止留下损坏文件，软件会先将任务状态改为 **正在取消**，同时在后台安全停掉正在跑的转写或渲染进程并释放资源。新视频完整生成前，之前已经完成的成片不会被替换。如果软件曾异常关闭，重启后可以在任务页恢复或删除残留的旧任务。

**显卡（CUDA / NVENC）处理失败**

在 **设置** 中换一个更小的语音模型，或者把转写和视频编码改回 CPU。如果只是单个视频渲染失败，可以在该视频页面点 **改用 libx264（CPU）重试**，只对这个视频用 CPU 重跑这一步。

**点 AI 按钮提示缺少 API Key**

不影响本地免费剪辑和字幕流程。只有用到对应的云端 AI 功能时才需要配置服务商 Key。

**误删了录播列表里的文件怎么恢复？**

在录播列表逐个点 ×，或勾选/全选后点 **删除所选** 并确认后，未被任务引用的文件会移入 `.deleted_recordings` 回收区（删除失败的文件会留在原地并提示），不会立即释放磁盘空间。如需恢复，查看对应目录中 `restore.json` 记录的原路径，把 `payload.deleted` 手动移回原路径并改回原文件名即可。

**任务文件保存在哪儿？**

在 `processing/jobs/` 目录。不要把这个目录、`.env`、日志、私人视频或导出文件提交到 Git。

**遇到问题怎么提交反馈？**

使用 Python 服务时，可以在 **设置 → 反馈问题** 中生成并检查已隐去敏感信息的诊断报告。分享前可以取消勾选近期日志，或保存为文本文件自行删改。点击 **前往 GitHub 反馈** 会复制报告并打开空白反馈页，粘贴提交即可；也可以选择自动填入表单，但请注意自动填表会把报告内容带在网址参数中。

## 开发者命令

命令行还支持可选的自动高光切片功能：使用 `--unattended-highlights` 可以自动挑出精彩片段，单独输出 30–75 秒的竖屏 MP4（详见[无人值守高光说明](docs/UNATTENDED_HIGHLIGHTS.md#中文说明)）。还可以按需开启 `HIGHLIGHT_GRAPH_ENABLED=true`（多角度筛选候选）和 `HIGHLIGHT_LLM_CHECKER_ENABLED=true`（全文复核后再去重），两项默认关闭，失败会保留明确状态。

```powershell
# 查看全部命令行参数
.\venv\Scripts\python.exe .\run_worker.py --help

# 输出 JSON 格式的健康检查结果
.\venv\Scripts\python.exe .\run_worker.py --health --json

# 处理单个本地视频
.\venv\Scripts\python.exe .\run_worker.py --once "D:\path\video.mp4" --profile douyin --progress

# 预览 30 天前已完成任务中可清理的临时文件（不实际删除）
.\venv\Scripts\python.exe .\run_worker.py --cleanup-days 30 --cleanup-mode intermediates --dry-run

# 只清理已完成任务的音频缓存和中间临时文件
.\venv\Scripts\python.exe .\run_worker.py --cleanup-days 30 --cleanup-mode intermediates

# 运行基础冒烟检查（模块导入、命令行帮助、本地 API）
.\venv\Scripts\python.exe .\tools\ci_smoke.py
```

本地 Web 服务默认只允许本机访问（监听 `127.0.0.1:8765`），直接绑定外部地址会被默认拒绝。只有显式设置 `API_ALLOW_REMOTE=true` 才允许远程访问；本地和远程的任务及 API 均需要私密会话令牌。这个远程开关不能替代防火墙、带认证的反向代理和 HTTPS。工具路径、远程 AI 请求限额及 MCP 认证请见 [SECURITY.md](SECURITY.md)。如果通过反向代理访问本机服务，请把对外访问的域名加入 `API_ALLOWED_ORIGINS`，供 Host 检查使用。参与开发前请先阅读 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 隐私与使用边界

- 视频、任务文件和服务商 API Key 默认都保存在你的电脑上。
- 只有在你使用外部 AI 功能时，才会把必要的内容和凭据直接发给你选择的服务商。
- 本项目不运营中转服务器，也没有远程自动更新服务。
- 手动发布包不会登录你的账号，也不会自动上传。修改剪辑后，请先重新生成成片，再创建发布包、平台分段或发布草稿；由旧版视频生成的文件会留在任务文件夹里，并在「下载产物」中单独列出。
- 请自行确认你对所处理和发布的视频拥有合法权利。

发现安全漏洞请按照 [SECURITY.md](SECURITY.md) 私下报告。

## 开源协议

Video Automation 使用 [MIT License](LICENSE) 开源。涉及的第三方工具、模型、字体和 API 各自遵循其对应协议，详见 [NOTICE](NOTICE)。
