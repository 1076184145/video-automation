# Security Policy

## Supported Versions

Security fixes are provided for the latest code on the default branch and the
latest published release. Older releases may not receive backported fixes.

## Reporting a Vulnerability

If you believe you found a security issue, please report it privately before
opening a public issue.

Preferred reporting options:

- Use GitHub private vulnerability reporting if it is enabled for this
  repository.
- Otherwise, contact the repository owner through GitHub and include
  "Video Automation security report" in the message title.

Please include:

- The affected version, release, or commit.
- Clear steps to reproduce the issue.
- The expected impact.
- Whether the local API was exposed beyond `127.0.0.1`.
- Relevant logs or screenshots with secrets removed.

Do not include API keys, cookies, platform credentials, private videos, job
outputs, or `.env` files in a public issue.

## Security Expectations

Video Automation is a local-first tool. By default, the Web API binds to
`127.0.0.1`, which is intended for local use on your own machine.

Non-loopback binding is rejected unless `API_ALLOW_REMOTE=true` is configured
explicitly. This switch is a safety acknowledgement, not authentication. If you
expose the API on a LAN or behind a public domain, you are responsible for adding
appropriate protection such as:

- Firewall rules.
- Reverse-proxy authentication.
- Network access controls.
- HTTPS termination when exposed outside the local machine. The built-in server speaks HTTP only.
  Do not send credentials over an unprotected LAN or expose the backend port publicly. Browser authentication requires HTTPS outside loopback. Configure the reverse proxy to omit query strings and Authorization headers from access/error logs (file/event credentials can appear in read-only URLs).

The installed WebUI automatically opens a private randomly generated session. Requests for job data, changes and
provider operations require the private session bearer even on loopback. The ordinary browser can use the session
link printed in an interactive `run_worker.py --serve` terminal or enter the token manually. A headless or MCP client
must set `VIDEO_AUTOMATION_API_TOKEN` in the application and client's process environments to the same securely
generated, URL-safe token (at least 43 characters; e.g. the output of `python -c "import secrets; print(secrets.token_urlsafe(32))"`).
Do not commit, log, paste into support requests, or share this token. Prefer a fresh random token at each startup.
Each read-only file preview/download uses a capability bound to the exact job and file name; the event stream uses a distinct scope. These 30-minute credentials are refreshed
while the WebUI is active; they cannot authorize settings changes. The session does not protect against malicious
processes already running under the same OS account or an administrator who controls the application files.

For safety the WebUI cannot change tool executable paths by default. Existing custom FFmpeg, FFprobe,
AUDIOWAVEFORM, Whisper CLI, Demucs and local LLM server paths remain usable. Edit the corresponding
`.env` settings manually under your own OS account, then restart. A trusted operator who explicitly wants web-based
tool-path editing can launch the app with `VIDEO_AUTOMATION_ALLOW_WEB_TOOL_PATHS=1` in the **process environment**
(not .env or web settings); doing this permits authenticated web clients to select executable paths.

Browser uploads are bounded by `RECORDING_UPLOAD_MAX_BYTES` (default 20 GiB; 0 removes only the per-request
size limit), two concurrent uploads, a disk-space reserve, read deadlines, and separate recording preparation space.
Use direct local file paths for larger/slow inputs. On non-Windows filesystems the atomic no-overwrite publication
requires hard-link support; if unavailable, the upload fails safely rather than replacing an existing recording.
Remote text/image provider requests are limited by default to 500 attempts per UTC day and 4 concurrent attempts,
configurable through `AI_REMOTE_MAX_REQUESTS_PER_DAY` and `AI_REMOTE_MAX_CONCURRENT` in .env followed by a restart.
Failures and retries count; the limits do not count FFmpeg, local ASR or loopback inference and do not guarantee
a specific token or currency bill. Each serialized remote text request is limited to 2 MiB, image request 30 MiB. OpenAI Responses and Google Gemini use a configurable 16,384 output-token default; a custom compatible endpoint needs explicit `AI_COMPATIBLE_OUTPUT_TOKEN_PARAM=max_tokens` or `max_completion_tokens` for that output limit. Enable the provider's own account-level quotas and billing alerts if needed.
Remote API endpoints require HTTPS; plain HTTP is allowed only for loopback local providers.

## Sensitive Data

Keep the following files and data private:

- `.env` and any local configuration files containing keys.
- OpenAI, Google, OpenRouter, platform, or model-provider credentials.
- Cookies, OAuth tokens, and browser session data.
- Downloaded media, private recordings, generated job outputs, and publish
  packages.

The repository `.gitignore` excludes common local runtime directories such as
`input/`, `processing/`, `logs/`, `dist/`, and `.env`.

AI keys entered through the Settings page are stored in the operating-system
credential store. Existing plaintext `.env` keys remain compatible and can be
migrated from the Settings warning without exposing their values to the browser.

## Updates

Video Automation has no remote self-update mechanism. Obtain updates from the
GitHub Releases page or build them from source, and verify that you are using
the intended repository and release before installing. New release builds include a `SHA256SUMS.txt`
manifest for the ZIP and installer; compare against the file fetched from the official GitHub release
(e.g. `Get-FileHash -Algorithm SHA256 <installer>` in PowerShell). GitHub may also report an asset digest.
A checksum is an integrity check, not an Authenticode signature or proof that an untrusted publisher is safe.
Manual rebuilds produce CI validation artifacts by default; explicitly publishing a new version is a separate
workflow job that verifies those artifacts and refuses to overwrite an existing release.

The optional Windows FFmpeg bootstrap downloads the version-pinned Gyan 9.1 essentials ZIP and verifies
its publisher SHA256 before extraction. A custom downloader URL must be HTTPS and must specify an
independently verified SHA256 via `-FfmpegZipSha256`. Already-installed user-provided tools are not replaced
automatically.
