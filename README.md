# Video Automation

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue.svg)](https://www.python.org/)
[![FFmpeg](https://img.shields.io/badge/FFmpeg-required-orange.svg)](https://ffmpeg.org/)

**中文说明：[README.zh-CN.md](README.zh-CN.md)** · **Website: [video-automation.net](https://www.video-automation.net)**

Turn a long local recording into a reviewed short video with transcript, subtitles, cover images, and export files. Everything runs on your computer unless you choose an external AI service.

![Video Automation dashboard](docs/assets/dashboard.png)

> Video Automation accepts local video files. URL downloading and livestream recording are not included. Original files are never modified, and platform login or automatic publishing is disabled by default. For confirmed damage, use the clip editor's **Exclude damaged time range**, enter source start/end times, then save cuts to rebuild the preview. Undo is available; regenerate existing final outputs separately. Timestamp warnings alone are not proof of damaged frames. **Kept clip text** follows edits immediately; expand the source transcript to edit the full text. Partially retained sentences without word timing are labeled for review.

## Start in 5 Minutes

### Windows app (recommended)

1. Download the latest Windows Standard package (`VideoAutomationStandard-*`) from [GitHub Releases](https://github.com/1076184145/video-automation/releases).
2. Install or unzip it, then run `VideoAutomationStandard.exe` (named `VideoAutomationLite.exe` in v0.2.26 and earlier).
3. Open **Health**. If FFmpeg or FFprobe is missing, click **Auto-fix Dependencies**.
4. Open **New Job** and add one local video, or use **Add all to batch** in the recordings list (up to 30 files; duplicates are skipped). Delete individually with ×, or check/select all files and use **Delete selected**. After confirmation, unreferenced files move to `.deleted_recordings`; failures are kept and reported. Restore `payload.deleted` manually to the path in `restore.json`. This does not free disk space.
5. Choose a profile such as **Fast**, **Douyin**, or **Bilibili**, then start processing.
6. Open the finished job, review it, and download `final.mp4`.

The basic workflow does not require an API key. The responsive workspace supports light/dark themes, compact review filters, and separate batch-add and deletion controls in New Job.

CPU transcription can take longer than the video, and the first use of a model may download its weights. Open **Health** before your first job and check the GPU settings for transcription and encoding. [Windows GPU setup guide](docs/DESKTOP_README.md#check-processing-speed)

### Run from source

Requirements:

- Python 3.11 or newer
- FFmpeg and FFprobe available on `PATH`
- Git
- Optional: an NVIDIA GPU for faster transcription and rendering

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

The recommended command installs the leaner Faster-Whisper runtime used by the default configuration. `requirements.txt` keeps the compatible OpenAI Whisper CLI fallback. FunASR with Faster-Whisper fallback uses `requirements-transcription-funasr.txt`; desktop packaging, Pillow, Demucs, and other extras remain in `requirements-optional.txt`.

Create a separate Linux virtual environment inside WSL. A Windows virtual
environment cannot be reused by WSL Python.

Open [http://127.0.0.1:8765/#/](http://127.0.0.1:8765/#/) in your browser. Keep the terminal window open while using the app.

### Optional local Hugging Face AI

Choose models from available VRAM rather than copying one machine's configuration. These are conservative starting points for one active model at a time with 1–2 GB of VRAM left free:

| Free VRAM | Local text model | Local reference-image model | System RAM |
|---|---|---|---|
| CPU or under 6 GB | 1B–3B GGUF, Q4 | CPU offload or external service; 512–768 px | 16 GB+ |
| 8 GB | 7B–8B GGUF, Q4 | 2B–4B, 4-bit; up to 768 px | 24–32 GB |
| 12–16 GB | 12B–14B GGUF, Q4/Q5 | 4B–8B, 4-bit; 768–1024 px | 32 GB+ |
| 24 GB+ | 20B–32B GGUF, Q4/Q5 | 8B–12B, 4/8-bit; up to 1024 px | 64 GB+ |

Browse [text-generation models](https://huggingface.co/models?pipeline_tag=text-generation&sort=trending) and [image-to-image models](https://huggingface.co/models?pipeline_tag=image-to-image&sort=trending), verify each model's license and runtime compatibility, then install `requirements-local-ai.txt` and [llama.cpp](https://github.com/ggml-org/llama.cpp/releases). Keep the selected IDs, paths, weights, manifests, caches, logs, and benchmarks in the ignored local `.env`, `models/`, `config/`, and runtime folders; only generic guidance belongs in Git.

## Daily Workflow

**3 steps (recommended).** Each video gets a page with a ①②③ stepper:
1. **Rough cut:** pick a recording on **New Job**. The app removes pauses (no transcription yet) and renders a horizontal MP4; then export the **Jianying / CapCut asset pack**: the rough-cut video, its cut list, and optional per-segment clips for manual import. It is not an editable draft or timeline.
2. **Your edit:** import those files into Jianying / CapCut by hand, edit, export an MP4, and bring it back on step ②.
3. **Vertical finish:** the app transcribes your edit, fits it into 9:16, burns in subtitles, and renders the vertical video. If your edit already has captions, turn off **Burn subtitles into the picture** when you bring it back; the transcript and SRT are still made. Subtitle look and pause tuning are global defaults that change only through **Save as default for future videos**; **Rerun this stage** reruns one stage, then returns the video to review.

**Full Auto** runs the whole pipeline in one pass with a profile below, and the profile decides whether it stops for review: **Fast**, **Douyin**, **Bilibili** and **YouTube Shorts** render the final video directly; **Analysis**, or a run with **Render Final Video** off, stops for review without one. A very short clip stops the job for review only when no speech was confirmed in it; **Approve** then asks about that clip and keeps the video as it is. If a new plan keeps no clips, packages, segments, project exports and translated renders are refused until you change the cuts; files from the earlier plan stay under Downloads → **From an earlier cut plan**. The activity bar at the bottom shows the queue and any video's log. In both paths, **New Job** takes a dragged-in local video or one from `input/recordings`, and every video's page keeps the review tools: preview clips, edit cuts or transcript text, and download the final video, subtitles, cover, or manual publish package.

Profiles are starting points; a switch you turn on or off under **New Job** keeps your choice:

| Profile | Use it for |
|---|---|
| **Fast** | A quick final video with less optional analysis |
| **Analysis** | Transcript and detection results without a full export |
| **Douyin** | Vertical short-video output |
| **Bilibili** | Standard Bilibili-oriented output |
| **YouTube Shorts** | Vertical Shorts output |

## Features

Included in the local workflow:

- Single and batch video import
- Job progress, restart recovery, and a persistent task queue
- Stage-aware progress, durable retries, and cooperative cancel/delete controls
- Speech transcription with Whisper-compatible local backends
- Silence, freeze, scene, and damaged-frame checks. Freeze results only narrow the cuts to pauses with a still picture; if none are found (FFmpeg 8 gives none the app can read), cuts follow the sound alone
- Suggested cuts, transcript editing (correcting a word keeps the timing of all the others), line-bounded subtitles, and a horizontally scrollable clip editor
- Bounded local clip-boundary refinement that avoids partial words without increasing invalid-media coverage
- Browser preview plus full-quality `final.mp4`
- Vertical `1080x1920` output and subtitle burn-in. New vertical videos show the whole picture over a blurred copy of it (`VERTICAL_MODE=blur`), also in an installation without that setting, which used to crop. The subject is smaller and rendering takes longer than with `crop`, which fills the frame but cuts off the sides; `pad` adds black bars. Choose the framing of one video under **New Job** (Full Auto) or when you bring your edit back; set `VERTICAL_MODE` in `.env`, for example to `crop`, for all new ones. Videos that were already framed stay as they are
- Projects, reusable recipes, creator settings, and review revisions
- Purposeful enter/exit motion for routes, dialogs, lists, and disclosures, with reduced-motion support
- Premiere Pro XML and a Jianying/CapCut asset pack (media for manual import, not an editable draft); after the clips, transcript or video change, the old files are no longer offered as current and the next export updates them
- Manual upload packages for supported platforms

Optional features:

- AI covers, translation, titles, descriptions, and semantic highlights. If both the cover API key and local cover model are absent, **Generate frame covers** uses the existing fallback on your machine when it is enabled and Pillow is installed. OpenRouter covers (selected by provider or by `COVER_BASE_URL`) use only `COVER_API_KEY` or the **Cover API key** in Settings and never send `OPENAI_API_KEY`; [`.env.example`](.env.example) explains how to move an OpenRouter key out of `OPENAI_API_KEY`. With `COVER_PROVIDER=openrouter`, set `COVER_BASE_URL` to `https://openrouter.ai/api/v1` or your compatible endpoint; the default OpenAI address is refused before any request. Metadata can also fall back to local rules. A translated video shows the saved translation; after you correct the transcript, translate the subtitles again before you render it. A translation has no word times, so a translated line stays whole where you cut some of its words, and a line the translation left out stays in the spoken language: check the translated video before you publish it.
- NVIDIA CUDA/NVENC acceleration, serialized across processes by a kernel file lock
- Opt-in per-platform aspect variants and segment-parallel final rendering (`PLATFORM_VARIANTS_ENABLED`, `RENDER_SEGMENT_PARALLEL_ENABLED`)
- Faster-Whisper local transcription (`medium` primary, `small` fallback by default); legacy FunASR configurations remain supported
- Demucs audio separation
- A separately configured publishing connector; manual packages remain the fallback

External AI features require a provider key; local Hugging Face mode does not. Keys entered in
**Settings** use the OS credential store, while `.env` contains only a reference. Plaintext
migration deletes the source only after verified readback and preserves it on failure. **Health**
shows resolved paths; editable directory and tool values are in **Settings**. See [`.env.example`](.env.example).

Semantic highlight analysis samples the full transcript and returns precise intervals; those intervals drive the highlight cut and cover context instead of expanding back to whole structural clips. With OpenRouter image models that support references, cover generation locally extracts one frame from the top-ranked semantic intervals, preferring a clear centered subject over repeated or split-screen layouts, and sends it with the cover prompt only when you explicitly run the external cover feature. Once speech has been cut out, a new cover uses only what the edited video keeps: its pictures, transcript and highlights. Titles and descriptions saved for the job are then not used, and the title field starts empty: enter a title, or the cover shows the file name.
Failed semantic-provider attempts preserve the last good `highlights.json` and write only provider, model, status, and a stable error code to
`highlights_attempt.json`; prompts, transcripts, and API keys are not stored there. Structured output is schema-validated with repair retries and an optional fallback provider (`LLM_FALLBACK_PROVIDER`).

Transcription runs in an isolated process with phase heartbeats, a no-progress
timeout, process-tree cleanup, and a temporary backend circuit breaker. A failed
model attempt therefore advances to the configured fallback instead of blocking
the queue for the full duration-derived timeout. A retry that finds no speech never replaces an earlier transcript; to remove that text on purpose, clear its lines in the transcript editor, save, and retry.

Transcription language defaults to automatic detection. Choose a fixed language
only when every recording in the job or batch uses that language; forcing the
wrong language can produce plausible-looking but incorrect subtitles. Before subtitle
generation, invalid Unicode markers, decoder loops, and repeated-phrase degeneration
are removed from ASR output, and segments emitted over probable silence with poor
decoder confidence are dropped.

## Important Outputs

Each job is stored under `processing/jobs/<job-name>/`.

| File | What it is |
|---|---|
| `final.mp4` | Full-quality finished video (plus `variants/<platform>.mp4` when aspect variants are enabled) |
| `web_preview.mp4` | Smaller browser preview |
| `transcript.txt` / `.srt` | Transcript and subtitles |
| `cuts.json` | Suggested or edited clip ranges |
| `highlights.json` / `highlight_cut.json` | Semantic highlight decisions and the duration-bounded render cut |
| `highlights_attempt.json` | Last semantic-provider attempt status and privacy-safe error code |
| `clip_refinement.json` | Deterministic boundary-check attempts, scores, and recovery state |
| `highlight_thumbnail.jpg` | Local reference frame selected for grounded cover generation |
| `cover_*.jpg` | Generated or selected covers |
| `publish_packages/` | Files and text for manual upload |
| `project_exports/` | Premiere Pro XML or the Jianying/CapCut asset pack (manual import) |

## Troubleshooting

Open **Settings → Report an Issue** on the Python server. Review the redacted preview, omit logs or edit a saved text file before sharing. **Report on GitHub** copies the report and opens an empty form; paste it there and submit. Filling in the form for you is optional, because it puts the report in the page address.

**The app says FFmpeg or FFprobe is missing**

Open **Health** and use **Auto-fix Dependencies**. Source users can run:

```powershell
.\venv\Scripts\python.exe .\run_worker.py --health
```

Missing Python AI runtimes show copyable install commands and safe fallback actions in **Health**; they are not installed silently.

**The first job is slow**

Speech models may download and initialize on first use. Later jobs reuse local model files and can start faster.

**A running job does not stop immediately after I click Cancel**

Cancellation is cooperative: the job first changes to **Canceling** while the active transcription or render subprocess is terminated and its resources are released. The last finished video stays in place until a new render is complete. If the app was interrupted, restart it and use the recovery or delete action shown for the stale job.

**CUDA or GPU processing fails**

Choose a smaller speech model or switch transcription/rendering to CPU in **Settings**. For one failed render, **Use libx264 (CPU) and retry** on the video's page reruns that stage on the CPU for that video only.

**An AI button reports a missing key**

The local editing workflow still works. Configure a provider key only if you want that AI feature.

**Where are my jobs?**

Open `processing/jobs/`. Do not commit this folder, `.env`, logs, private videos, or generated exports to Git.

## Developer Commands

```powershell
# Show every CLI option
.\venv\Scripts\python.exe .\run_worker.py --help

# Machine-readable health check
.\venv\Scripts\python.exe .\run_worker.py --health --json

# Process one local file
.\venv\Scripts\python.exe .\run_worker.py --once "D:\path\video.mp4" --profile douyin --progress

# Preview old completed-job cleanup without deleting anything
.\venv\Scripts\python.exe .\run_worker.py --cleanup-days 30 --cleanup-mode intermediates --dry-run

# Reclaim only audio caches and temporary files from completed jobs
.\venv\Scripts\python.exe .\run_worker.py --cleanup-days 30 --cleanup-mode intermediates

# Run the repository smoke checks (module imports, CLI help, local API)
.\venv\Scripts\python.exe .\tools\ci_smoke.py
```

The local Web server binds to `127.0.0.1:8765` by default. Non-loopback bindings
are rejected unless `API_ALLOW_REMOTE=true` is set explicitly. That flag is not
authentication: remote use still requires a firewall, authenticated reverse
proxy, and HTTPS. For a reverse proxy to a loopback server, add its public origin to `API_ALLOWED_ORIGINS` so the Host check accepts it. Contribution guidance is in [CONTRIBUTING.md](CONTRIBUTING.md). Opt-in [unattended highlights](docs/UNATTENDED_HIGHLIGHTS.md) (`--unattended-highlights`) produce separate 30–75s MP4s. Optional `HIGHLIGHT_GRAPH_ENABLED=true` adds multi-angle candidates; `HIGHLIGHT_LLM_CHECKER_ENABLED=true` adds full-text review before final deduplication. Both default off; failures remain visible.

## Privacy and Boundaries

- Videos, jobs, and provider keys stay on your computer by default.
- External AI features send only the required request and credential directly to the provider you choose.
- The project does not operate an intermediary server or a remote self-update service.
- Manual publish packages do not log in or upload automatically. After the cuts change, render the video again before you make a package, segments or a publish draft; files made from the earlier video stay in the job folder and are listed separately under Downloads.
- You are responsible for the rights to process and publish your media.

Report security issues privately as described in [SECURITY.md](SECURITY.md).

## License

Video Automation is available under the [MIT License](LICENSE). Third-party tools, models, fonts, and APIs may have separate terms; see [NOTICE](NOTICE).
