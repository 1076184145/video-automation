# Video Automation Standard for Windows

This is the Windows desktop bundle of Video Automation Standard.

## Start

Double-click:

```text
VideoAutomationStandard.exe
```

Releases up to v0.2.26 named this file `VideoAutomationLite.exe`. When the installer upgrades an existing installation, it removes the old file and points the shortcuts at the new one.

The app starts a local API server and opens the Web control panel in a desktop WebView window.

## First-run tool check

If the Health page reports missing `ffmpeg` or `ffprobe`, click **Auto-fix Dependencies** in the Health page. The app will run the bundled installer script in the background and show progress in the UI.

You can also check tool resolution manually:

```powershell
.\tools\check_desktop_tools.ps1
```

To download the common Windows tools into the portable `tools\bin` folder, run:

```powershell
.\tools\install_desktop_tools.ps1
```

This installs:

- `ffmpeg.exe`
- `ffprobe.exe`

The optional `audiowaveform.exe` tool can also be placed in `tools\bin`.

## Configuration

Use the in-app Settings page for common paths and API keys. You can also edit `.env` next to the executable.

Secrets are not bundled by default. If you share this folder or zip, check `.env` first.

## Notes

This slim bundle intentionally excludes heavy optional ML libraries such as torch, FunASR, SciPy, and ModelScope. Use the source checkout or the full desktop build if you need those local ML backends bundled.
