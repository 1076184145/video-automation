param(
    [Parameter(Mandatory = $true)]
    [string]$BundleDir,
    [Parameter(Mandatory = $true)]
    [string]$ExeName,
    # Render the slim (Standard download) guide; without it the full-build guide is written.
    [switch]$Slim
)

# Writes README_DESKTOP.md into a desktop bundle from docs\DESKTOP_README.md, so every build
# (slim zip/installer or full zip) ships a guide that names its own executable.
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$Template = Join-Path $Root "docs\DESKTOP_README.md"
$Target = Join-Path $BundleDir "README_DESKTOP.md"

if (-not (Test-Path -LiteralPath $BundleDir -PathType Container)) {
    throw "Desktop bundle not found: $BundleDir"
}
if (-not (Test-Path -LiteralPath (Join-Path $BundleDir $ExeName) -PathType Leaf)) {
    throw "Executable not found in bundle: $(Join-Path $BundleDir $ExeName)"
}

$keep = if ($Slim) { "slim" } else { "full" }
$drop = if ($Slim) { "full" } else { "slim" }
$text = [System.IO.File]::ReadAllText($Template)
$newline = if ($text.Contains("`r`n")) { "`r`n" } else { "`n" }

$text = [regex]::Replace($text, "(?m)^<!-- Template:.*-->\r?\n", "")
$text = [regex]::Replace($text, ("(?s)<!-- {0}:start -->.*?<!-- {0}:end -->\r?\n?" -f $drop), "")
$text = [regex]::Replace($text, ("(?m)^<!-- {0}:(start|end) -->\r?\n" -f $keep), "")
$text = $text.Replace("{{APP_EXE}}", $ExeName)
$text = [regex]::Replace($text, "(\r?\n){3,}", $newline + $newline)

if ($text.Contains("{{") -or $text.Contains("<!--")) {
    throw "Unrendered template markers remain in the desktop guide."
}

[System.IO.File]::WriteAllText($Target, $text, (New-Object System.Text.UTF8Encoding $false))
Write-Host "Desktop guide written ($keep build, $ExeName): $Target"
