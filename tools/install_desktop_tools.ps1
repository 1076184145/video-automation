param(
    [string]$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path,
    [switch]$Force,
    [switch]$SkipFfmpeg,
    [string]$FfmpegZipUrl = "https://github.com/GyanD/codexffmpeg/releases/download/9.1/ffmpeg-9.1-essentials_build.zip",
    [string]$FfmpegZipSha256 = ""
)

$ErrorActionPreference = "Stop"

$Root = [System.IO.Path]::GetFullPath($Root)
$Bin = [System.IO.Path]::GetFullPath((Join-Path $Root "tools\bin"))
$Temp = [System.IO.Path]::GetFullPath((Join-Path $Root "tools\.tmp\desktop-tools"))

$RootPrefix = $Root.TrimEnd([char[]]@([System.IO.Path]::DirectorySeparatorChar, [System.IO.Path]::AltDirectorySeparatorChar)) + [System.IO.Path]::DirectorySeparatorChar
if (-not $Bin.StartsWith($RootPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Invalid tools\bin path: $Bin"
}
if (-not $Temp.StartsWith($RootPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Invalid temp path: $Temp"
}

function Assert-NoReparsePoint {
    param([string]$Path)
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if ($null -ne $item -and ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
        throw "Refusing to use a redirected tool installation path: $Path"
    }
}

foreach ($path in @($Root, (Join-Path $Root "tools"), $Bin, (Join-Path $Root "tools\.tmp"), $Temp)) {
    Assert-NoReparsePoint -Path $path
}
New-Item -ItemType Directory -Force -Path $Bin | Out-Null
New-Item -ItemType Directory -Force -Path $Temp | Out-Null

function Download-File {
    param(
        [Parameter(Mandatory = $true)][string]$Url,
        [Parameter(Mandatory = $true)][string]$Output
    )
    Write-Host "Downloading $Url"
    Invoke-WebRequest `
        -Uri $Url `
        -OutFile $Output `
        -UseBasicParsing `
        -Headers @{ "User-Agent" = "VideoAutomation-DesktopBootstrap" }
}

function Install-Ffmpeg {
    $ffmpegTarget = Join-Path $Bin "ffmpeg.exe"
    $ffprobeTarget = Join-Path $Bin "ffprobe.exe"
    if (-not $Force -and (Test-Path -LiteralPath $ffmpegTarget) -and (Test-Path -LiteralPath $ffprobeTarget)) {
        Write-Host "ffmpeg/ffprobe already exist in tools\bin. Use -Force to replace them." -ForegroundColor Yellow
        return
    }

    # Publisher's versioned asset and verified SHA256 from GitHub release 9.1 metadata and gyan.dev's
    # official checksum file (both matched on 2027-01-01). Changing the URL requires a separate trusted hash.
    $pinnedUrl = "https://github.com/GyanD/codexffmpeg/releases/download/9.1/ffmpeg-9.1-essentials_build.zip"
    $pinnedHash = "b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd"
    $expectedHash = $FfmpegZipSha256
    if ($FfmpegZipUrl -ceq $pinnedUrl) {
        if ($expectedHash -and $expectedHash -ine $pinnedHash) { throw "Checksum does not match the pinned FFmpeg asset" }
        $expectedHash = $pinnedHash
    }
    $uri = [Uri]$FfmpegZipUrl
    if (-not $uri.IsAbsoluteUri -or $uri.Scheme -ne "https" -or $uri.UserInfo -or $expectedHash -notmatch '^[0-9a-fA-F]{64}$') {
        throw "FFmpeg download requires an HTTPS URL and an independently verified 64-digit SHA256"
    }
    # A unique stage avoids deleting/sharing an earlier installation's work.
    $stage = [System.IO.Path]::GetFullPath((Join-Path $Temp ([Guid]::NewGuid().ToString("N"))))
    $tempPrefix = $Temp.TrimEnd([char[]]@([System.IO.Path]::DirectorySeparatorChar)) + [System.IO.Path]::DirectorySeparatorChar
    if (-not $stage.StartsWith($tempPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Invalid private installation stage"
    }
    New-Item -ItemType Directory -Path $stage | Out-Null
    try {
        $zipPath = Join-Path $stage "ffmpeg.zip"
        Download-File -Url $FfmpegZipUrl -Output $zipPath
        $actualHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $zipPath).Hash
        if ($actualHash -ine $expectedHash) { throw "FFmpeg ZIP SHA256 mismatch; no tools were installed" }

        # Preflight the entire directory table. Never expand archive paths into
        # our filesystem; extract only the two executable entries to fixed names.
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        $archive = [System.IO.Compression.ZipFile]::OpenRead($zipPath)
        try {
            if ($archive.Entries.Count -gt 20000) { throw "FFmpeg ZIP contains too many entries" }
            [long]$totalBytes = 0
            $seenPaths = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
            foreach ($entry in $archive.Entries) {
                $name = $entry.FullName
                $normalized = $name.TrimEnd('/')
                $parts = $normalized.Split('/')
                $unixType = ($entry.ExternalAttributes -shr 16) -band 0xf000
                $unsafePath = (-not $normalized -or $name.StartsWith('/') -or $name.Contains('\') -or $name.Contains(':') -or $parts -contains '.' -or $parts -contains '..' -or $parts -contains '')
                $unsafeType = (($unixType -ne 0 -and $unixType -ne 0x8000 -and $unixType -ne 0x4000) -or ($entry.ExternalAttributes -band 0x400))
                if ($unsafePath -or $unsafeType -or -not $seenPaths.Add($normalized)) {
                    throw "FFmpeg ZIP contains an unsafe or ambiguous entry"
                }
                $totalBytes += $entry.Length
                if ($entry.Length -gt 1073741824 -or $totalBytes -gt 4294967296) {
                    throw "FFmpeg ZIP exceeds extraction size limits"
                }
            }
            $ffmpeg = @($archive.Entries | Where-Object { $_.FullName -match '(^|/)bin/ffmpeg[.]exe$' })
            $ffprobe = @($archive.Entries | Where-Object { $_.FullName -match '(^|/)bin/ffprobe[.]exe$' })
            if ($ffmpeg.Count -ne 1 -or $ffprobe.Count -ne 1) {
                throw "FFmpeg ZIP does not contain a unique executable pair"
            }
            $ffmpegParent = $ffmpeg[0].FullName.Substring(0, $ffmpeg[0].FullName.LastIndexOf('/'))
            $ffprobeParent = $ffprobe[0].FullName.Substring(0, $ffprobe[0].FullName.LastIndexOf('/'))
            if ($ffmpegParent -cne $ffprobeParent -or $ffmpeg[0].Length -le 0 -or $ffprobe[0].Length -le 0) {
                throw "FFmpeg ZIP does not contain a unique executable pair"
            }

            $stagedFfmpeg = Join-Path $stage "ffmpeg.exe"
            $stagedFfprobe = Join-Path $stage "ffprobe.exe"
            [System.IO.Compression.ZipFileExtensions]::ExtractToFile($ffmpeg[0], $stagedFfmpeg, $false)
            [System.IO.Compression.ZipFileExtensions]::ExtractToFile($ffprobe[0], $stagedFfprobe, $false)
        } finally {
            $archive.Dispose()
        }
        foreach ($pair in @(@{ Source = $stagedFfmpeg; Target = $ffmpegTarget }, @{ Source = $stagedFfprobe; Target = $ffprobeTarget })) {
            $source = $pair.Source
            $target = $pair.Target
            Assert-NoReparsePoint -Path $target
            if (Test-Path -LiteralPath $target) {
                if ($Force) {
                    # Force is available only for the explicitly launched local
                    # installer, never for the browser-triggered endpoint.
                    [System.IO.File]::Replace($source, $target, $null)
                }
            } else {
                # File.Move without an overwrite argument is atomic/no-replace.
                [System.IO.File]::Move($source, $target)
            }
        }
        Write-Host "Installed missing or explicitly selected FFmpeg tools into tools\bin." -ForegroundColor Green
    } finally {
        # This is a newly created UUID child of the checked temporary directory.
        Assert-NoReparsePoint -Path $stage
        Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
    }
}

if (-not $SkipFfmpeg) {
    Install-Ffmpeg
}

Write-Host ""
Write-Host "Current desktop tool resolution:" -ForegroundColor Cyan
& (Join-Path $Root "tools\check_desktop_tools.ps1") -Root $Root
