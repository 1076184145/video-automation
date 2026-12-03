from __future__ import annotations

import re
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
        self.assertIn('"docs" / "DESKTOP_README.md"', spec)

    def test_shipped_desktop_guide_uses_the_standard_name(self) -> None:
        self.assertIn('"docs\\DESKTOP_README.md"', _read("tools", "package_desktop.ps1"))
        guide = _read("docs", "DESKTOP_README.md")
        self.assertTrue(guide.startswith("# Video Automation Standard"))
        self.assertIn("VideoAutomationStandard.exe", guide)
        self.assertFalse((ROOT / "docs" / "DESKTOP_LITE_README.md").exists())

    def test_installer_upgrades_lite_named_installs_in_place(self) -> None:
        text = _read("installer", "VideoAutomationStandard.iss")
        self.assertFalse((ROOT / "installer" / "VideoAutomationLite.iss").exists())
        self.assertIn("AppId=" + ORIGINAL_APP_ID + "\n", text)
        self.assertIn('#define MyAppExeName "VideoAutomationStandard.exe"', text)
        self.assertIn('#define MySourceDir "..\\dist\\VideoAutomationStandard"', text)
        self.assertIn("OutputBaseFilename=VideoAutomationStandard-Setup-{#MyAppVersion}", text)
        self.assertIn('#define MyAppName "Video Automation"', text)

        install_delete = _section(text, "InstallDelete")
        self.assertIn('Type: files; Name: "{app}\\VideoAutomationLite.exe"', install_delete)
        self.assertIn('Type: files; Name: "{app}\\DESKTOP_LITE_README.md"', install_delete)

        icons = _section(text, "Icons")
        self.assertIn('Name: "{group}\\Video Automation"; Filename: "{app}\\{#MyAppExeName}"', icons)
        self.assertIn('Name: "{autodesktop}\\Video Automation"; Filename: "{app}\\{#MyAppExeName}"', icons)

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

    def test_packaging_files_do_not_produce_lite_named_artifacts(self) -> None:
        for parts in (
            ("tools", "build_desktop.ps1"),
            ("tools", "package_desktop.ps1"),
            ("tools", "build_installer.ps1"),
            ("desktop_app_slim.spec",),
            (".github", "workflows", "release.yml"),
        ):
            with self.subTest(path="/".join(parts)):
                self.assertNotIn("VideoAutomationLite", _read(*parts))


if __name__ == "__main__":
    unittest.main()
