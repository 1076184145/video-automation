from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
# Upgrades from the VideoAutomationLite-named Standard installers (v0.2.26 and earlier) depend on this value.
ORIGINAL_APP_ID = "{{B342CFB7-DC9D-4E3C-9D40-5B4E13DB1197}"


def _read(*parts: str) -> str:
    return ROOT.joinpath(*parts).read_text(encoding="utf-8-sig")


def _section(text: str, name: str) -> str:
    match = re.search(rf"(?ms)^\[{re.escape(name)}\]\n(.*?)(?=^\[|\Z)", text)
    if match is None:
        raise AssertionError(f"missing [{name}] section")
    return match.group(1)


def _powershell() -> str | None:
    return shutil.which("pwsh") or shutil.which("powershell")


class StandardDesktopPackagingTests(unittest.TestCase):
    def test_slim_switch_keeps_lite_as_a_compatibility_alias(self) -> None:
        for script in ("build_desktop.ps1", "package_desktop.ps1"):
            with self.subTest(script=script):
                text = _read("tools", script)
                self.assertRegex(text, r'\[Alias\("Lite"\)\]\s*\[switch\]\$Slim\b')
                self.assertNotRegex(text, r"\[switch\]\$Lite\b")
                self.assertIn(
                    '$BundleName = if ($Slim) { "VideoAutomationStandard" } else { "VideoAutomation" }',
                    text,
                )

    def test_slim_build_produces_the_standard_executable(self) -> None:
        self.assertIn('"desktop_app_slim.spec"', _read("tools", "build_desktop.ps1"))
        self.assertFalse((ROOT / "desktop_app_lite.spec").exists())
        spec = _read("desktop_app_slim.spec")
        self.assertEqual(
            re.findall(r'(?m)^    name="([^"]+)",$', spec),
            ["VideoAutomationStandard", "VideoAutomationStandard"],
        )
        # The guide is rendered per build as README_DESKTOP.md, not bundled as the raw template.
        self.assertNotIn("DESKTOP_README.md", spec)

    def test_every_build_path_renders_the_guide_for_its_own_executable(self) -> None:
        writer = 'tools\\write_desktop_guide.ps1'
        self.assertIn(
            f'& (Join-Path $Root "{writer}") -BundleDir (Join-Path $Root "dist\\$BundleName") '
            '-ExeName "$BundleName.exe" -Slim:$Slim',
            _read("tools", "build_desktop.ps1"),
        )
        package = _read("tools", "package_desktop.ps1")
        self.assertIn(f'& (Join-Path $Root "{writer}") -BundleDir $BundleDir -ExeName "$BundleName.exe" -Slim:$Slim', package)
        self.assertNotIn("Copy-Item -LiteralPath $ReadmeSource", package)
        installer_build = _read("tools", "build_installer.ps1")
        render = installer_build.index(f'& (Join-Path $Root "{writer}") -BundleDir $BundleDir -ExeName (Split-Path -Leaf $BundleExe) -Slim')
        self.assertLess(render, installer_build.index("& $Compiler $Script"))

        template = _read("docs", "DESKTOP_README.md")
        self.assertIn("```text\n{{APP_EXE}}\n```", template)
        for block in ("slim", "full"):
            self.assertIn(f"<!-- {block}:start -->", template)
            self.assertIn(f"<!-- {block}:end -->", template)
        self.assertFalse((ROOT / "docs" / "DESKTOP_LITE_README.md").exists())

    def test_installer_upgrades_lite_named_installs_in_place(self) -> None:
        text = _read("installer", "VideoAutomationStandard.iss")
        self.assertFalse((ROOT / "installer" / "VideoAutomationLite.iss").exists())
        self.assertIn("AppId=" + ORIGINAL_APP_ID + "\n", text)
        self.assertIn('#define MyAppExeName "VideoAutomationStandard.exe"', text)
        self.assertIn('#define MySourceDir "..\\dist\\VideoAutomationStandard"', text)
        self.assertIn("OutputBaseFilename=VideoAutomationStandard-Setup-{#MyAppVersion}", text)
        self.assertIn('#define MyAppName "Video Automation"', text)
        self.assertIn('#if !FileExists(AddBackslash(SourcePath) + MySourceDir + "\\README_DESKTOP.md")', text)

        files = [line for line in _section(text, "Files").splitlines() if line.startswith("Source:")]
        self.assertIn(",\\README_DESKTOP.md\"", files[0])
        self.assertEqual(files[-1], 'Source: "{#MySourceDir}\\README_DESKTOP.md"; DestDir: "{app}"; Flags: ignoreversion')

        icons = _section(text, "Icons")
        self.assertIn('Name: "{group}\\Video Automation"; Filename: "{app}\\{#MyAppExeName}"', icons)
        self.assertIn('Name: "{autodesktop}\\Video Automation"; Filename: "{app}\\{#MyAppExeName}"', icons)

    def test_old_executable_is_removed_only_after_a_successful_upgrade(self) -> None:
        text = _read("installer", "VideoAutomationStandard.iss")
        # [InstallDelete] runs before files are copied; an interrupted upgrade would strand the shortcuts.
        self.assertNotIn("[InstallDelete]", text)
        code = _section(text, "Code")
        post_install = re.search(r"(?s)if CurStep = ssPostInstall then\s*begin(.*?)end;", code)
        self.assertIsNotNone(post_install)
        body = post_install.group(1) if post_install else ""
        self.assertIn("RemoveObsoleteFile('VideoAutomationLite.exe');", body)
        self.assertIn("RemoveObsoleteFile('DESKTOP_LITE_README.md');", body)
        self.assertIn("ExpandConstant('{app}\\' + FileName)", code)

    def test_installer_build_script_uses_standard_names(self) -> None:
        text = _read("tools", "build_installer.ps1")
        self.assertIn('"dist\\VideoAutomationStandard"', text)
        self.assertIn('"VideoAutomationStandard.exe"', text)
        self.assertIn('"installer\\VideoAutomationStandard.iss"', text)
        self.assertIn("$desktopArgs = @{ Slim = $true }", text)
        self.assertIn('"dist\\installers\\VideoAutomationStandard-Setup-$Version.exe"', text)

    def test_slim_switch_is_forwarded_as_a_named_parameter(self) -> None:
        # Array splatting (@("-Slim")) passes the string to $args and silently builds the full bundle.
        package = _read("tools", "package_desktop.ps1")
        self.assertIn("$buildArgs = @{}", package)
        self.assertIn("$buildArgs.Slim = $true", package)
        for name in ("package_desktop.ps1", "build_installer.ps1"):
            with self.subTest(script=name):
                self.assertNotRegex(_read("tools", name), r'\+= "-(Slim|Lite|Clean|InstallDeps)"|@\("-')

    def test_packaging_scripts_do_not_produce_lite_named_artifacts(self) -> None:
        for parts in (
            ("tools", "build_desktop.ps1"),
            ("tools", "package_desktop.ps1"),
            ("tools", "build_installer.ps1"),
            ("desktop_app_slim.spec",),
        ):
            with self.subTest(path="/".join(parts)):
                self.assertNotIn("VideoAutomationLite", _read(*parts))


@unittest.skipUnless(sys.platform == "win32", "desktop bundles are built on Windows")
@unittest.skipIf(_powershell() is None, "PowerShell is not installed")
class DesktopGuideRenderingTests(unittest.TestCase):
    def _render(self, exe_name: str, slim: bool) -> str:
        with tempfile.TemporaryDirectory() as temp:
            bundle = Path(temp)
            (bundle / exe_name).write_bytes(b"")
            command = [
                _powershell() or "", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-File", str(ROOT / "tools" / "write_desktop_guide.ps1"),
                "-BundleDir", str(bundle), "-ExeName", exe_name,
            ]
            if slim:
                command.append("-Slim")
            result = subprocess.run(command, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr)
            return (bundle / "README_DESKTOP.md").read_text(encoding="utf-8")

    def test_slim_guide_launches_the_standard_executable(self) -> None:
        guide = self._render("VideoAutomationStandard.exe", slim=True)

        self.assertIn("```text\nVideoAutomationStandard.exe\n```", guide.replace("\r\n", "\n"))
        self.assertIn("This slim bundle intentionally excludes", guide)
        self.assertIn("named this file `VideoAutomationLite.exe`", guide)
        self.assertNotIn("This full bundle", guide)
        self.assertNotIn("{{", guide)
        self.assertNotIn("<!--", guide)

    def test_full_guide_launches_the_full_executable(self) -> None:
        guide = self._render("VideoAutomation.exe", slim=False)

        self.assertIn("```text\nVideoAutomation.exe\n```", guide.replace("\r\n", "\n"))
        self.assertIn("This full bundle does not exclude optional ML libraries", guide)
        self.assertNotIn("VideoAutomationStandard.exe", guide)
        self.assertNotIn("VideoAutomationLite", guide)
        self.assertNotIn("slim bundle", guide)
        self.assertNotIn("<!--", guide)


if __name__ == "__main__":
    unittest.main()
