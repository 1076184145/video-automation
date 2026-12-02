# Video Automation

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue.svg)](https://www.python.org/)
[![FFmpeg](https://img.shields.io/badge/FFmpeg-required-orange.svg)](https://ffmpeg.org/)

[简体中文](README.zh-CN.md) · [Website](https://www.video-automation.net) · [Windows downloads](https://github.com/1076184145/video-automation/releases) · [Project structure](docs/PROJECT_STRUCTURE.md)

**Turn a long local recording into a short video. Review suggested cuts alongside the transcript, adjust what stays, and export the finished video.**

Video Automation works with talking-head videos, interviews, lectures, and recorded streams. It can flag silence, frozen frames, and scene changes, and generate subtitles with a local speech model. Editing preserves the source file. The basic workflow runs without an external AI key.

![Video Automation dashboard](docs/assets/dashboard.png)

## Windows quick start

1. **Open the desktop app.** Download the installer or portable ZIP from [GitHub Releases](https://github.com/1076184145/video-automation/releases). Install or unzip it, then run `VideoAutomationLite.exe`.
2. **Check your tools.** Open **Health**. If FFmpeg or FFprobe is missing, click **Auto-fix Dependencies**. Automatic subtitles also need a local speech runtime and model. Follow the guidance in Health if either is missing. First-time downloads require a connection. [Desktop setup guide](docs/DESKTOP_LITE_README.md)
3. **Try one recording.** In **New Job**, drag in a video, choose **Fast Mode**, and click **Start Processing**. When rendering finishes, open the job, check the cut, and download `final.mp4`.

## Daily workflow

1. **Import.** Drag in local files or choose existing recordings from the list. **Add all to batch** skips duplicates. The dashboard accepts up to 30 files per batch.
2. **Choose a profile.** Use **Analysis Only** to read the transcript and inspect cuts, or choose **Douyin One-click** or **YouTube Shorts** for a vertical video. The table below shows what each preset produces.
3. **Check the cut.** The app transcribes speech, suggests cuts, and renders the outputs selected in your profile. Compare the clips with **Kept clip text**. When clip-boundary refinement is enabled, it uses available word timings to reduce mid-word cuts.
4. **Adjust and save.** Edit the retained clips in **Edit Review**. For damaged footage, check the source, then enter its original start and end times under **Exclude damaged time range**. Choose **Save Clips** to rebuild the preview. To update the final video as well, select **Render Final** under **Rerun Stage** and click **Rerun**.
5. **Review and export.** If a job is awaiting review, check the preview and resolve any blocking quality checks. Choose **Approve** to mark the review complete. Download the finished video, export editing assets, or create a manual upload package.

### Which profile should I choose?

| Dashboard preset | Use it for | Default result |
|---|---|---|
| Fast Mode | A quick rough cut | Detects silence and scene changes, skips freeze detection, and keeps the source aspect ratio |
| Analysis Only | Reading the transcript and finding cut points | Transcript and detection results, with final rendering off |
| Douyin One-click | Vertical clips for Douyin | 1080 × 1920 video with burned-in subtitles |
| Bilibili Landscape | Standard Bilibili uploads | Keeps the source aspect ratio and burns in subtitles |
| YouTube Shorts | Vertical Shorts | 1080 × 1920 video with burned-in subtitles |

## Where to find videos, subtitles, and editing files

The default job folder is `processing/jobs/<job-name>/`. Its contents depend on which steps you run.

| Purpose | File or folder | How to use it |
|---|---|---|
| Review and delivery | `review.mp4`, `final.mp4` | For a review copy, enable **Render Review Video**. For a finished video, enable **Render Final Video**. Lightweight browser previews use `web_preview.mp4` when enabled |
| Platform formats | `variants/<platform>.mp4` | When aspect variants are enabled, choose the version for your platform |
| Transcript and subtitles | `transcript.txt`, `transcript.srt` | Read the TXT or use the SRT with the original recording. For the edited video, use the subtitle file in its editing package |
| Covers and publishing | `cover_*.jpg`, `publish_packages/` | Choose a cover and create a package for manual upload with the video and its copy |
| Premiere Pro | `project_exports/premiere/` | Import `premiere_timeline.xml` in Premiere. Import the adjacent `premiere_subtitles.srt` separately if needed |
| Jianying / CapCut | `project_exports/jianying_package/` | Import the video and `subtitles.srt` manually. The package includes `README_IMPORT.txt` with the import steps |

To inspect an edit, open `cuts.json` for retained clips, `clip_refinement.json` for boundary adjustments, or `highlights.json` for results from semantic highlight analysis. Cover generation uses `highlight_thumbnail.jpg` as a reference frame.

## Privacy and network access

- The dashboard listens on `127.0.0.1:8765` by default. It accepts local video files. Web video downloading and livestream capture are outside the import workflow. Platform login and automatic publishing are disabled by default.
- Once the local models and tools are installed, transcription, editing, and rendering can run offline. When you enable cloud highlights, the selected text provider receives transcript text. When you request an OpenRouter cover, the image provider can receive a selected video frame with the prompt.
- Keys entered in **Settings** are stored in the operating system's credential store, with references in `.env`. You can migrate existing plaintext keys from Settings. For remote access configuration and private security reporting, see the [security policy](SECURITY.md).

## Optional features

- **Titles and translation.** Text features support OpenAI, Gemini, compatible APIs such as DeepSeek, and local Ollama or `llama-server` endpoints. Local rules can also generate basic metadata.
- **Unattended highlights.** With `--unattended-highlights`, the CLI sends the transcript to your selected text model and saves separate 30–75 second vertical clips. Choose a local endpoint to keep the transcript on your machine. [Unattended highlights guide](docs/UNATTENDED_HIGHLIGHTS.md)
- **Covers.** Choose an image provider for AI covers. If no cover key or local image model is configured, enable frame fallback and install Pillow to use **Generate frame covers** on your machine.
- **Rendering and audio.** Enable NVIDIA CUDA for transcription, NVENC for encoding, segment-parallel rendering, per-platform aspect variants, or Demucs vocal separation as needed. [Configuration reference](.env.example)

### Hardware for optional local AI models

Use these estimates when choosing a local GGUF text model or a reference-image model. They assume one active model at a time with 1–2 GB of VRAM left free. Basic editing requires neither model.

| Available VRAM | Text model | Reference-image model | Suggested system RAM |
|---|---|---|---|
| CPU only or under 6 GB | 1B–3B, Q4 | CPU offload, 512–768 px | 16 GB+ |
| 8 GB | 7B–8B, Q4 | 2B–4B, 4-bit, up to 768 px | 24–32 GB |
| 12–16 GB | 12B–14B, Q4/Q5 | 4B–8B, 4-bit, 768–1024 px | 32 GB+ |
| 24 GB or more | 20B–32B, Q4/Q5 | 8B–12B, 4/8-bit, up to 1024 px | 64 GB+ |

See the [local AI dependencies](requirements-local-ai.txt). GGUF text models also require [llama-server from llama.cpp](https://github.com/ggml-org/llama.cpp/releases).

## Run from source

Install Python 3.11+ and Git, and make FFmpeg and FFprobe available on `PATH`. These commands clone the repository, install the Faster-Whisper transcription environment, and start the dashboard.

**Windows PowerShell**

```powershell
git clone https://github.com/1076184145/video-automation.git
cd video-automation
py -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements-transcription-faster.txt
.\venv\Scripts\python.exe .\run_worker.py --serve
```

**macOS, Linux, or WSL** (create a separate Linux virtual environment inside WSL)

```bash
git clone https://github.com/1076184145/video-automation.git
cd video-automation
python3 -m venv venv
./venv/bin/python -m pip install -r requirements-transcription-faster.txt
./venv/bin/python run_worker.py --serve
```

Keep the terminal open and visit the [local dashboard](http://127.0.0.1:8765/#/). For FunASR with Faster-Whisper fallback, install `requirements-transcription-funasr.txt`. To check dependencies, replace `--serve` in the launch command above with `--health --json`. Use `--help` to list all CLI options.

## Troubleshooting

- **The first transcription is slow or runs out of GPU memory.** The first run may download and load a speech model. Later runs reuse the local files. Select a smaller model or switch to CPU in **Settings**.
- **A job was interrupted.** The queue and stage progress are saved locally. After restarting, open the job page and use the recovery or retry action it offers.
- **A recording was deleted from the list by mistake.** Find the entry in `.deleted_recordings`. Use the original path and filename from `restore.json` to move and rename `payload.deleted`.

Video Automation is distributed under the [MIT License](LICENSE). See [NOTICE](NOTICE) for third-party tools, models, and fonts, and the [contribution guide](CONTRIBUTING.md) for development guidelines.
