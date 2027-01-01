# Project Structure

This document describes the current file layout. It is a maintenance map only; the Python package and Web static files intentionally remain in their existing paths.

## Root

```text
video-automation/
├── .github/workflows/      Cross-platform tests, gated versioning, release builds
├── .github/ISSUE_TEMPLATE/ Bug report form; its `diagnostics` field takes the copied report
├── pyproject.toml          Python requirement and Ruff configuration
├── video_automation/       Python workflow package
├── web/                    Local Web dashboard served by --serve
├── docs/                   Project documentation
├── examples/               Example input files for CLI/API workflows
├── native/                 Optional Rust (PyO3) extension, built by requirements-native.txt
├── tests/public/           Self-contained behavior tests (fakes, no keys or media), run by CI
├── input/                  Runtime input folders
├── processing/             Runtime job outputs
├── logs/                   Runtime logs
├── subtitles/              Reserved subtitle/template workspace
├── config/                 Reserved local config workspace
├── venv/                   Local Python virtual environment
├── run_worker.py           CLI/API entrypoint
├── README.md               English manual
├── README.zh-CN.md         Chinese manual
├── requirements.txt        Required Python dependencies
├── requirements-core.txt   Minimal Web/API runtime dependencies
├── requirements-transcription-faster.txt Lean Faster-Whisper runtime
├── requirements-transcription-funasr.txt FunASR plus Faster-Whisper fallback
├── requirements-local-ai.txt Optional configurable local Hugging Face runtime
├── requirements-native.txt Optional native extension, built from source (needs Rust)
├── requirements-optional.txt Optional Python dependencies
└── .env.example            Configuration template
```

Do not move `input/`, `processing/`, `logs/`, `models/`, `venv/`, or `.env` as part of source cleanup. They are local runtime state.

`native/video_automation_native` is an optional PyO3 extension for cut planning and the WAV waveform fallback (called from `native_cuts.py` and `native_waveform.py`). `python -m pip install -r requirements-native.txt` builds it from source with maturin. This needs a Rust toolchain; on Windows, rustup's default MSVC toolchain also needs the Visual Studio C++ build tools. The Tests workflow builds it on both runners and checks that its results equal the pure-Python code (`tests/public/test_native_parity.py`; known divergences are pinned there as strict xfails). Without it, `cuts.py` and `media.py` use their pure-Python code. When it is installed, `NATIVE_CUTS_ENABLED=false` and `NATIVE_WAVEFORM_ENABLED=false` turn it off.

## Python Package

`video_automation/` is kept flat to avoid import churn. Modules are grouped by responsibility:

| Area | Modules | Responsibility |
|---|---|---|
| Configuration and state | `config.py`, `credentials.py`, `jobs.py`, `job_options.py`, `io_utils.py` | Settings, OS credential references, job lifecycle, the processing options a job keeps for its reruns, atomic file helpers |
| Media processing | `media.py`, `crop.py`, `render.py`, `progress.py`, `covers.py`, `segments.py`, `render_timeline_map.py`, `current_video.py`, `video_check.py` | ffprobe/ffmpeg operations, vertical framing, rendering, progress parsing, AI cover candidates, platform video segments, the record of which pieces of the recording a video plays, the check that it still shows the clips of the cut plan, and the check that a video file is complete |
| Transcription and subtitles | `transcribe.py`, `transcribe_runtime.py`, `transcribe_runner.py`, `transcribe_worker.py`, `subtitles.py`, `clipped_captions.py`, `caption_text.py`, `kept_text.py`, `transcript_edits.py`, `profanity.py` | Backend selection, supervised subprocess runtime, persistent worker protocol, transcript files, ASS subtitles, captions of short words at a cut, the words a caption keeps after an edit, the text that may be handed over with an edited video, the word times a transcript keeps when its text is corrected, text cleanup |
| Cut planning and refinement | `cuts.py`, `profiles.py`, `clip_state.py`, `clip_evaluator.py`, `agent_policy.py`, `clip_operations.py`, `clip_refinement.py`, `speech_evidence.py` | Invalid segment logic, clip scoring, typed refinement state, pure evaluation/policy, isolated side effects, bounded orchestration, and the rule for confidently recognised speech |
| Unattended highlights | `llm_evaluator.py`, `highlight_graph.py`, `highlight_checker.py`, `highlight_edits.py`, `unattended_highlights.py` | Opt-in sentence-ID multi-angle selection, bounded/durable analysis and full-text review, final NMS, directional RMS/EDL planning, shared subtitle mapping, independent rendering; offline comparison via `tools/compare_highlight_runs.py` |
| Optional integrations | `plans.py`, `hooks.py`, `cleanup.py`, `llm_tools.py`, `local_ai.py`, `publish.py` | BGM/platform/webhook/UVR plan contracts, external or local LLM metadata/highlights, local Hugging Face covers, publish package, old job cleanup |
| HTTP routing | `api.py`, `api_context.py`, `routing.py`, `api_routes_base.py`, `api_routes_system.py`, `api_routes_jobs.py`, `api_routes_enhancements.py` | Thin server composition root, thread-safe runtime context, declarative route registry, and domain route handlers |
| API support and diagnostics | `api_http_utils.py`, `api_job_utils.py`, `api_system.py`, `api_security.py`, `url_security.py`, `api_settings.py`, `health.py`, `diagnostics.py`, `build_info.py` | HTTP helpers, job response/edit services, tool-install state, bind and Host safety, provider URL validation, secure settings updates, health reporting, the redacted issue report (Settings → Report an Issue), and build identity (version, commit, channel `source`/`standard`/`full`, written by both PyInstaller specs) |
| Pipeline execution | `pipeline_context.py`, `pipeline_spec.py`, `pipeline_scheduler.py`, `pipeline_executor.py`, `stage_runs.py` | Typed run context, stage contracts and dependencies, generic dependency scheduler, job-specific stage construction, and durable run state |
| Entrypoints | `worker.py` | CLI argument handling, batch execution, resume, and file watching |

## Web Dashboard

`web/` is served directly by `run_worker.py --serve`; there is no bundler or frontend build step.

```text
web/
├── index.html
├── css/
│   ├── fonts.css
│   └── style.css
└── js/
    ├── activity-bar.js
    ├── ai-disclosure.js
    ├── api.js
    ├── app.js
    ├── approval.js
    ├── automation.js
    ├── clip-editor.js
    ├── clip-time.js
    ├── confirm-dialog.js
    ├── cover-panel.js
    ├── damaged-range.js
    ├── dashboard.js
    ├── detail-layout.js
    ├── detail-tabs.js
    ├── diagnostics.js
    ├── director.js
    ├── download-section.js
    ├── enhancement-panel.js
    ├── error-hints.js
    ├── event-hub.js
    ├── flow.js
    ├── health.js
    ├── i18n-en.js
    ├── i18n-zh.js
    ├── i18n.js
    ├── icons.js
    ├── job-actions.js
    ├── job-card.js
    ├── job-detail-data.js
    ├── job-detail-view.js
    ├── job-detail.js
    ├── job-status.js
    ├── kept-transcript.js
    ├── library.js
    ├── motion.js
    ├── new-job-view.js
    ├── new-job.js
    ├── notifications.js
    ├── offline-banner.js
    ├── preview-player.js
    ├── projects.js
    ├── provider-errors.js
    ├── publish-center.js
    ├── review-drafts.js
    ├── revision-history.js
    ├── router.js
    ├── settings-schema.js
    ├── settings.js
    ├── shortcut-help.js
    ├── stage-path.js
    ├── theme.js
    ├── timeline.js
    ├── toast.js
    ├── transcript-editor.js
    ├── ui-states.js
    └── utils.js
```

| Area | Files | Responsibility |
|---|---|---|
| App shell and navigation | `app.js`, `router.js`, `activity-bar.js`, `shortcut-help.js`, `notifications.js`, `offline-banner.js`, `theme.js`, `motion.js` | Routes, Home / New / Library / Settings navigation with section tabs, the bottom Queue / Log activity bar, shortcuts, notifications, the offline banner, themes, and motion |
| Shared support and UI | `api.js`, `i18n.js`, `i18n-zh.js`, `i18n-en.js`, `utils.js`, `event-hub.js`, `error-hints.js`, `provider-errors.js`, `icons.js`, `ui-states.js`, `toast.js`, `confirm-dialog.js`, `ai-disclosure.js` | API/events, localization, formatting, error messages, shared controls, and AI disclosures |
| Workflow pages | `dashboard.js`, `job-card.js`, `new-job.js`, `new-job-view.js`, `automation.js`, `projects.js`, `publish-center.js`, `library.js`, `director.js` | Home (list / board) and Library › Videos, job creation (3-step or Full Auto), the queue panel, projects, publish packages, Library › Capture and AI, and the Recording Director placeholder |
| 3-step video flow | `flow.js`, `stage-path.js` | Flow links between a rough-cut job and its vertical-finish job (`flow_id`, `flow_stage`, `parent_job`), step payloads, video phases, and the ①②③ stage cards on the job page; jobs without flow fields keep the single-step page |
| Review and editing | `job-detail.js`, `job-detail-data.js`, `job-detail-view.js`, `detail-layout.js`, `detail-tabs.js`, `job-actions.js`, `approval.js`, `job-status.js`, `transcript-editor.js`, `kept-transcript.js`, `review-drafts.js`, `revision-history.js`, `enhancement-panel.js`, `download-section.js`, `cover-panel.js`, `preview-player.js` | Job detail data and markup, actions, approval, transcript review, revisions, enhancements, downloads, covers, and playback |
| Settings and diagnostics | `settings.js`, `settings-schema.js`, `health.js`, `diagnostics.js` | Settings forms and schema, credentials, dependency health, and the Report an Issue card (preview, copy, save, GitHub form) |
| Timeline and clips | `timeline.js`, `clip-editor.js`, `clip-time.js`, `damaged-range.js` | Canvas timeline, waveform, clip controls, time conversion, and invalid ranges |
| Styling | `css/fonts.css`, `css/style.css` | Local font declarations, design tokens, layout, responsive behavior, and dark theme |

## CI Workflows

- `.github/workflows/test.yml` (workflow "Tests") checks Ubuntu and Windows with Python 3.11 and Node 24. On each OS the native and fallback suites run independently. Each suite uses one job on Ubuntu and four test shards on Windows. Each job runs its share of `tests/public` with one pytest process and `VA_TESTS_FORBID_SKIPS=1`. Native jobs build and import the extension and include native/Python parity tests. Fallback jobs verify that the extension is absent and run `-m "not native"`. The first shard on each OS also smoke-tests the modules, CLI and local API (native) or runs pinned Ruff, byte compilation and frontend syntax checks (fallback). Only `tests/public` is tracked and the rest of `tests/` stays local.
- Merging pull requests does not bump the version, create tags, or publish desktop packages. The Windows package verification workflow builds and retains artifacts for reviewed PRs and main commits without release permissions.
- `.github/workflows/release.yml`: a maintainer manually publishes a separately selected, verified release tag. The release consumes the successful build artifact for the exact tested main commit and refuses to overwrite existing releases. See [Release policy](RELEASE_POLICY.md).

## Examples

- `examples/batch.example.json`: sample batch-processing payload.

## Runtime Directories

- `input/recordings`: videos selected by the Web UI, dragged into the browser, or watched by `--watch`.
- `processing/jobs`: generated job folders and all media outputs.
- `logs`: worker-level logs.
- `venv`: local dependency environment.

These directories are intentionally outside the source organization scheme because their contents are machine- and job-specific.
