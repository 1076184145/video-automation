# Video Automation

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue.svg)](https://www.python.org/)
[![FFmpeg](https://img.shields.io/badge/FFmpeg-required-orange.svg)](https://ffmpeg.org/)

**中文说明：[README.zh-CN.md](README.zh-CN.md)** · **Website: [video-automation.net](https://www.video-automation.net)**

Turn long local recordings into reviewable short videos—trim long pauses automatically and generate transcripts, subtitles, cover images, and editor exports. Everything runs on your computer unless you choose to connect an external AI service.

![Video Automation dashboard](docs/assets/dashboard.png)

> Video Automation works with local video files only. It does not download videos from URLs or record livestreams. Your original files are never modified, and platform login and automatic publishing are off by default.

## Start in 5 Minutes

### Windows app (recommended)

1. Download the latest Windows Standard installer or portable ZIP (`VideoAutomationStandard-*`) from [GitHub Releases](https://github.com/1076184145/video-automation/releases).
2. Install or unzip it, then run `VideoAutomationStandard.exe` (named `VideoAutomationLite.exe` in v0.2.26 and earlier).
3. Open **Health**. If FFmpeg or FFprobe is missing, click **Auto-fix Dependencies** to download them. If you also want automatic subtitles, follow the guidance in **Health** / **Settings** to connect a local Whisper installation (you can skip this if you only need rough cuts).
4. Open **New Job** and drag in a local video, or click **Add all to batch** in the recordings list (up to 30 files at a time; duplicates are skipped automatically).
5. Pick a profile such as **Fast**, **Douyin**, or **Bilibili**, then start processing.
6. When the job finishes, open it to review the result and download `final.mp4`.

The basic editing and local subtitle workflow requires no API key. The interface supports light and dark themes as well as narrow windows, with separate batch-add and delete buttons in **New Job** to prevent accidental clicks.

> **Speed and GPU note:** Transcribing on the CPU can take longer than the video itself, and the first run of a speech model downloads model files over the internet. Before your first job, open **Health** and check the GPU settings for transcription and video encoding. [Windows GPU setup guide](docs/DESKTOP_README.md#check-processing-speed)

### Run from source

Requirements:

- Python 3.11 or newer
- FFmpeg and FFprobe available on `PATH`
- Git
- Optional: an NVIDIA GPU for faster transcription and video export

Windows PowerShell:

```powershell
git clone https://github.com/1076184145/video-automation.git
cd video-automation
py -m venv venv
.\venv\Scripts\python.exe -m pip install --upgrade pip
.\venv\Scripts\python.exe -m pip install -r requirements-transcription-faster.txt
.\venv\Scripts\python.exe .\run_worker.py --serve
```

macOS or Linux:

```bash
git clone https://github.com/1076184145/video-automation.git
cd video-automation
python3 -m venv venv
./venv/bin/python -m pip install --upgrade pip
./venv/bin/python -m pip install -r requirements-transcription-faster.txt
./venv/bin/python run_worker.py --serve
```

- The commands above install the lightweight **Faster-Whisper** transcription setup used by default.
- Use `requirements.txt` for the OpenAI Whisper CLI fallback, `requirements-transcription-funasr.txt` for FunASR with Faster-Whisper fallback, and `requirements-optional.txt` for desktop packaging, Pillow (local covers), Demucs (vocal separation), and other extras.
- Inside WSL, create a separate Linux virtual environment—do not reuse a Windows virtual environment.

Open the private session link printed by the interactive terminal, and keep the terminal open while using the app. The installed desktop app authenticates its own window automatically. For direct access, [http://127.0.0.1:8765/#/](http://127.0.0.1:8765/#/) prompts for the session token. Keep the token private.

### Optional: local open-source AI models (Hugging Face)

Basic cutting and subtitles do **not** need these models. If you want fully offline AI titles, highlights, or cover images, choose models based on your GPU's available VRAM (conservative starting points for running one model at a time with 1–2 GB of VRAM left free):

| Free VRAM | Local text model (titles / highlights) | Local reference-image model (covers) | Suggested RAM |
|---|---|---|---|
| CPU only or under 6 GB | 1B–3B GGUF, Q4 | Run on CPU or use an external service; 512–768 px | 16 GB+ |
| 8 GB | 7B–8B GGUF, Q4 | 2B–4B, 4-bit; up to 768 px | 24–32 GB |
| 12–16 GB | 12B–14B GGUF, Q4/Q5 | 4B–8B, 4-bit; 768–1024 px | 32 GB+ |
| 24 GB+ | 20B–32B GGUF, Q4/Q5 | 8B–12B, 4/8-bit; up to 1024 px | 64 GB+ |

Browse [text-generation models](https://huggingface.co/models?pipeline_tag=text-generation&sort=trending) and [image-to-image models](https://huggingface.co/models?pipeline_tag=image-to-image&sort=trending), check each model's license and compatibility, and install `requirements-local-ai.txt` plus [llama.cpp](https://github.com/ggml-org/llama.cpp/releases). Actual model IDs, weights, caches, and logs stay in local git-ignored folders (`.env`, `models/`, `config/`, and runtime directories).

## Daily Workflow

### Option 1: 3-step workflow (recommended for hands-on editing)

Each video has a ①②③ stepper page:

1. **① Rough cut:** Choose a recording in **New Job**. The app detects silence and frozen frames, shortens long pauses, and renders a rough-cut MP4 in the original aspect ratio (no transcription yet). Export the **Jianying / CapCut asset pack**—a folder with the rough-cut video, cut list, and optional separate clips for manual import (not an editable draft or timeline).
2. **② Your edit:** Import those files manually into Jianying / CapCut (or export XML for Premiere Pro), edit the way you like, export an MP4, and bring it back in step ②.
3. **③ Vertical finish:** The app transcribes your edit, fits it into 9:16 vertical video, burns in subtitles, and renders the final video.
   - **Already have captions in the video?** Turn off **Burn subtitles into the picture** when bringing your edit back so captions are not doubled. The transcript and SRT file are still generated.
   - **Defaults and reruns:** Subtitle styling and pause settings apply globally only when you click **Save as default for future videos**. **Rerun this stage** reruns just the current step and then returns the video to review.

### Option 2: Full Auto (all in one pass)

Pick a profile below to run the whole pipeline automatically. Whether it pauses for your approval depends on the profile:

- **Fast**, **Douyin**, **Bilibili**, and **YouTube Shorts**: render the final video directly.
- **Analysis** (or turning off **Render Final Video**): runs transcription and cut detection, then stops for review without rendering a final video.

Profiles are starting points—any switch you change under **New Job** overrides the preset:

| Profile | Best for |
|---|---|
| **Fast** | Getting a final video quickly with less extra analysis |
| **Analysis** | Reading the transcript and inspecting cuts before exporting |
| **Douyin** | 9:16 vertical short videos |
| **Bilibili** | Standard Bilibili uploads |
| **YouTube Shorts** | 9:16 vertical Shorts |

### Reviewing and fine-tuning (available in both workflows)

In both workflows, **New Job** accepts dragged-in local files or recordings from `input/recordings`. The activity bar at the bottom shows the queue and live logs, and every video page lets you preview cuts, adjust clip boundaries, fix transcript text, and download outputs:
- **Review markers:** Open **Review markers** near a preview, or **Review final video** from the final-video or download area. Press `M` to pause and enter a point note, or mark a time range; `Ctrl+Enter` saves. Notes and frame captures are tied to the selected video version and its playback clock. New renders do not silently reuse older notes; copying or restoring a job can also require explicit archiving before starting a new review. Export the local Markdown/JSON revision list, including screenshot links and available subtitle/time-mapping context; this does not edit clips, render video, or call external AI.
- **Skip damaged footage:** If a section of your source video is visibly corrupted, open the clip editor's **Exclude damaged time range**, enter the original start and end times, and save cuts to rebuild the preview. Undo is supported and your original file is never changed (already-rendered final videos need to be rendered again). Note: timestamp warnings alone do not necessarily mean damaged frames—check the footage first.
- **Live transcript sync:** **Kept clip text** updates immediately as you edit cuts; expand the full source transcript whenever you want to edit the full text. If a sentence is partially cut and lacks word-level timing, it is labeled for review.
- **Short clips and empty cut plans:** Very short clips pause for your confirmation only when no speech was confirmed in them; clicking **Approve** lets you confirm them while keeping the video as is. If your cut plan removes every clip, you must keep at least one clip before exporting packages, platform segments, project files, or translated videos. Earlier exports stay available under Downloads → **From an earlier cut plan**.

## Features

### Included in the local workflow (free, no API key needed)

- **Batch import and crash recovery:** Import one video or batches of up to 30, track progress stage by stage, retry failed steps, cancel or delete jobs cleanly, and resume your queue after a restart.
- **Automatic pause removal without cutting mid-word:** Detects silence, frozen frames, scene changes, and damaged frames. Cut-boundary adjustments try not to slice words in half and avoid pulling in blank or damaged frames. *(Note: freeze detection only narrows cuts to pauses where the picture is still; if your FFmpeg build such as FFmpeg 8 does not report freeze data the app can read, cutting falls back to audio silence alone.)*
- **Local speech transcription and subtitle cleanup:** Works with local Whisper / Faster-Whisper backends and detects language automatically by default. Set a fixed language (`zh`, `en`, `ja`, or `ko`) only when every recording in the job or batch uses that language—forcing the wrong language can create plausible-looking but wrong subtitles. Before building subtitles, the app strips garbled characters, stops repeated-phrase loops, and drops low-confidence text hallucinated over silence. Fixing individual typos keeps the timing of all other words intact.
- **Stall protection and subtitle safety:** Transcription runs in its own isolated process, so if a model stalls or crashes, it shuts down cleanly and switches to your fallback model instead of blocking the whole queue. If a retry finds no speech (for example, completely silent audio), it never overwrites your previous subtitles. To clear old subtitles on purpose, delete the lines in the transcript editor, save, and retry.
- **Vertical `1080×1920` framing (three modes):** New vertical videos keep the full picture over a blurred background by default (`VERTICAL_MODE=blur`), including installations without that setting (older versions cropped by default). Compared with `crop` (fills the screen but trims the sides), `blur` makes the subject smaller and takes longer to render; `pad` adds plain black bars. Pick the framing per video in **New Job** (Full Auto) or when bringing your edit back, or set `VERTICAL_MODE` (such as `crop`) in `.env` for all new videos. Already-framed videos stay unchanged.
- **Editor exports and manual upload packages:** Export Premiere Pro XML, Jianying / CapCut asset packs (media files for manual import, not editable drafts), and manual upload packages for supported platforms. Whenever your clips, transcript, or video change, older exports are no longer offered as current—just export again to refresh them.
- **Projects and workspace tools:** Organize projects, save reusable settings recipes, keep review history, scroll through clips in a clip editor, preview in the browser, export full-quality `final.mp4`, and respect your system's reduced-motion setting.

### Optional AI and advanced features

- **AI covers, titles, descriptions, translation, and highlights:**
  - **Smart highlight selection and cover frames:** AI reviews the full transcript to find exact highlight time ranges and uses them directly for highlight cuts and cover context. With reference-capable OpenRouter image models, the app compares top-scoring segments locally to pick a clear, centered frame (avoiding split-screen or duplicate layouts) and sends that frame with your prompt only when you explicitly run the external cover feature. Once speech has been cut out, new covers draw only from the kept video, transcript, and highlights; old saved titles/descriptions are ignored and the title box starts empty (leave it blank to fall back to the file name).
  - **Local fallbacks without an API key:** If neither a cover API key nor a local cover model is set up, **Generate frame covers** can build covers locally when fallback is enabled and Pillow is installed. Titles and descriptions can also fall back to local rules.
  - **OpenRouter cover note:** When using OpenRouter for covers, the app uses only `COVER_API_KEY` (or **Cover API key** in Settings) and never sends `OPENAI_API_KEY` (see [`.env.example`](.env.example) if you need to move an OpenRouter key out of `OPENAI_API_KEY`). With `COVER_PROVIDER=openrouter`, set `COVER_BASE_URL` to `https://openrouter.ai/api/v1` or your compatible endpoint—keeping the default OpenAI URL is blocked before any request is sent.
  - **Translated videos note:** Translated renders use your saved translated subtitles, so translate again after editing the source transcript. Translations do not have word-level timing: trimming part of a sentence leaves the whole translated line visible, and untranslated lines stay in the original language—check translated videos before publishing.
  - **Failure safety:** If a semantic AI call fails, your last good `highlights.json` is kept and only non-sensitive status/error details are written to `highlights_attempt.json` (no prompts, transcripts, or API keys). Structured outputs support validation retries and an optional fallback provider (`LLM_FALLBACK_PROVIDER`).
- **NVIDIA GPU acceleration:** Use CUDA for faster transcription and NVENC for faster encoding. Concurrent jobs automatically take turns on the GPU so they do not collide or crash.
- **Additional options:** Per-platform aspect variants (`PLATFORM_VARIANTS_ENABLED`), segment-parallel rendering (`RENDER_SEGMENT_PARALLEL_ENABLED`), Faster-Whisper local transcription (`medium` primary and `small` fallback by default; legacy FunASR setups still work), Demucs vocal separation, and an optional publishing connector (manual packages always remain available).

### API keys and where settings live

External AI features require a key from your chosen provider; local Hugging Face mode does not. Keys entered in **Settings** are stored securely in your operating system's credential store, leaving only a reference in `.env`. Existing plaintext keys in `.env` can be migrated from Settings (the plaintext copy is deleted only after verified readback, and kept untouched if migration fails). **Health** shows the exact tool paths detected on your computer, while editable folders and tool paths live in **Settings**. See [`.env.example`](.env.example) for all options.

## Where Output Files Live

Each job is saved in `processing/jobs/<job-name>/`:

| File or folder | Purpose |
|---|---|
| `final.mp4` | Full-quality finished video (plus `variants/<platform>.mp4` if multi-aspect export is enabled) |
| `web_preview.mp4` | Smaller preview video for quick browser playback |
| `transcript.txt` / `.srt` | Transcript text and SRT subtitles |
| `cuts.json` | Suggested or edited clip ranges |
| `highlights.json` / `highlight_cut.json` | AI highlight results and the duration-bounded highlight edit |
| `highlights_attempt.json` | Status and privacy-safe error code from the last highlight AI attempt |
| `clip_refinement.json` | Log of cut-boundary adjustment checks |
| `highlight_thumbnail.jpg` | Reference frame picked locally for cover generation |
| `cover_*.jpg` | Generated or chosen cover images |
| `publish_packages/` | Video and copy ready for manual upload |
| `project_exports/` | Premiere Pro XML or Jianying / CapCut asset pack (manual import) |

## Troubleshooting

**The app says FFmpeg or FFprobe is missing**

Open **Health** and click **Auto-fix Dependencies**. Source users can also check with:

```powershell
.\venv\Scripts\python.exe .\run_worker.py --health
```

If Python AI packages are missing, **Health** shows copyable install commands and safe fallback options rather than silently installing heavy dependencies in the background.

**The first job is slow**

Speech models download and initialize the first time you use them. Later jobs reuse the local files and start much faster.

**A running job does not stop immediately after I click Cancel**

To avoid leaving corrupted files behind, the app changes the status to **Canceling** while it safely stops the active transcription or rendering process and frees resources. Your previously completed video stays intact until a new render finishes completely. If the app was force-closed, restart it and use the recovery or delete buttons on the job page to clean up stale jobs.

**CUDA or GPU processing fails**

Pick a smaller speech model or switch transcription and encoding to CPU in **Settings**. If just one video failed to render, click **Use libx264 (CPU) and retry** on that video's page to rerun that step on the CPU for that video only.

**An AI button says an API key is missing**

Your local editing and subtitle workflow still works normally. You only need an API key if you want to use that specific cloud AI feature.

**How do I recover a deleted recording from the list?**

Clicking × or **Delete selected** moves unreferenced files into the `.deleted_recordings` folder rather than freeing disk space right away (any files that fail to delete stay in place and are reported). To restore one, check the original path recorded in `restore.json`, move `payload.deleted` back to that path, and rename it to its original filename.

**Where are my jobs stored?**

Inside `processing/jobs/`. Do not commit this folder, `.env`, logs, private videos, or exports to Git.

**How do I report a bug?**

On the Python server, open **Settings → Report an Issue** to inspect a redacted preview first. You can uncheck recent logs or save and edit the text before sharing. **Report on GitHub** copies the report and opens an empty issue form for you to paste and submit; pre-filling the form automatically is optional because it places the report text in the URL.

## Developer Commands

The CLI also includes an optional unattended highlight clipper (`--unattended-highlights`) that exports separate 30–75 second vertical MP4 clips (see [docs/UNATTENDED_HIGHLIGHTS.md](docs/UNATTENDED_HIGHLIGHTS.md)). You can optionally enable `HIGHLIGHT_GRAPH_ENABLED=true` (multi-angle candidate selection) and `HIGHLIGHT_LLM_CHECKER_ENABLED=true` (full-text review before final deduplication); both are off by default and keep failure states visible.

```powershell
# Show all CLI options
.\venv\Scripts\python.exe .\run_worker.py --help

# Output health check results as JSON
.\venv\Scripts\python.exe .\run_worker.py --health --json

# Process a single local video
.\venv\Scripts\python.exe .\run_worker.py --once "D:\path\video.mp4" --profile douyin --progress

# Preview temporary files older than 30 days that can be cleaned up (no deletion)
.\venv\Scripts\python.exe .\run_worker.py --cleanup-days 30 --cleanup-mode intermediates --dry-run

# Clean up audio caches and temporary files from completed jobs
.\venv\Scripts\python.exe .\run_worker.py --cleanup-days 30 --cleanup-mode intermediates

# Run basic smoke tests (module imports, CLI help, local API)
.\venv\Scripts\python.exe .\tools\ci_smoke.py
```

By default, the local web server only accepts connections from your own computer (`127.0.0.1:8765`), and binding to external addresses is blocked unless `API_ALLOW_REMOTE=true` is set explicitly. All job/API requests require a private session credential even on loopback. The remote-binding flag is not a substitute for a firewall, authenticated reverse proxy, and HTTPS. See [SECURITY.md](SECURITY.md) for trusted local-tool configuration, request limits and MCP authentication. When using a reverse proxy in front of the local server, add its public origin to `API_ALLOWED_ORIGINS` so Host validation succeeds. Read [CONTRIBUTING.md](CONTRIBUTING.md) before contributing.

## Privacy and Boundaries

- Videos, jobs, and provider API keys stay on your computer by default.
- External AI features send only the necessary data and credentials directly to the provider you choose.
- This project does not run a relay server or a remote auto-updater.
- Manual publish packages never log in or upload automatically. After changing your cuts, render the video again before creating publish packages, platform segments, or drafts; files from an earlier render stay in the job folder and are listed separately under Downloads.
- You are responsible for ensuring you have the rights to process and publish your media.

Please report security vulnerabilities privately following [SECURITY.md](SECURITY.md).

## License

Video Automation is released under the [MIT License](LICENSE). Third-party tools, models, fonts, and APIs may have their own licenses—see [NOTICE](NOTICE).
