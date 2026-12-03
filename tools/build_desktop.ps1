param(
    [switch]$InstallDeps,
    [switch]$Clean,
    # Slim build without heavy optional ML libraries. -Lite is kept as a compatibility alias.
    [Alias("Lite")]
    [switch]$Slim
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$Python = Join-Path $Root "venv\Scripts\python.exe"
$PyInstaller = Join-Path $Root "venv\Scripts\pyinstaller.exe"
$Spec = Join-Path $Root $(if ($Slim) { "desktop_app_slim.spec" } else { "desktop_app.spec" })
$BundleName = if ($Slim) { "VideoAutomationStandard" } else { "VideoAutomation" }

if (-not (Test-Path $Python)) {
    throw "Python venv not found: $Python"
}

Set-Location $Root

if ($InstallDeps) {
    # The desktop cover generator needs Pillow, including in the slim build.
    & $Python -m pip install -r (Join-Path $Root "requirements-core.txt") pywebview pyinstaller "Pillow>=10.0.0"
    if ($LASTEXITCODE -ne 0) {
        throw "Desktop dependency installation failed."
    }
}

if (-not (Test-Path $PyInstaller)) {
    throw "PyInstaller is not installed. Run: .\tools\build_desktop.ps1 -InstallDeps"
}

$CertificateCheck = Join-Path $Root "tools\verify_desktop_certificates.py"
& $Python $CertificateCheck
if ($LASTEXITCODE -ne 0) {
    throw "Desktop build certificate check failed. Run with -InstallDeps to update dependencies."
}

if ($Clean) {
    Remove-Item -LiteralPath (Join-Path $Root "build") -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath (Join-Path $Root "dist\$BundleName") -Recurse -Force -ErrorAction SilentlyContinue
}

& $PyInstaller $Spec
if ($LASTEXITCODE -ne 0) {
    throw "Desktop build failed."
}

& $Python $CertificateCheck --bundle (Join-Path $Root "dist\$BundleName")
if ($LASTEXITCODE -ne 0) {
    throw "Packaged certificate verification failed."
}

& (Join-Path $Root "tools\write_desktop_guide.ps1") -BundleDir (Join-Path $Root "dist\$BundleName") -ExeName "$BundleName.exe" -Slim:$Slim

Write-Host ""
Write-Host "Desktop bundle created:" -ForegroundColor Green
Write-Host "  $(Join-Path $Root "dist\$BundleName\$BundleName.exe")"
Write-Host ""
if ($Slim) {
    Write-Host "Slim build excludes heavy optional ML libraries such as torch/funasr/scipy."
}
Write-Host "Put ffmpeg.exe/ffprobe.exe in tools\bin, or configure paths in the app Settings page/.env."
