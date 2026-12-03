from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
AUTO_VERSION_WORKFLOW_PATH = ROOT / ".github" / "workflows" / "auto-version.yml"
RELEASE_WORKFLOW_PATH = ROOT / ".github" / "workflows" / "release.yml"
SELECT_STEP = "Select packaging convention for the checked-out tag"

# Parameter declarations of tools/build_desktop.ps1 and tools/package_desktop.ps1 at v0.2.26,
# the last tag that builds the Standard edition with -Lite and VideoAutomationLite-* names.
V0226_BUILD_PARAMS = "param(\n    [switch]$InstallDeps,\n    [switch]$Clean,\n    [switch]$Lite\n)\n"
V0226_PACKAGE_PARAMS = (
    "param(\n    [switch]$Lite,\n    [switch]$Clean,\n    [switch]$InstallDeps,\n"
    '    [switch]$SkipBuild,\n    [string]$Version = (Get-Date -Format "yyyyMMdd-HHmm")\n)\n'
)
# Appended to a param() block: records what the workflow step actually bound.
RECORDER = (
    '"bound=" + ((@($PSBoundParameters.Keys) | Sort-Object) -join ",") | '
    "Out-File -FilePath $env:RECORD_FILE -Encoding utf8 -Append\n"
    '"args=" + ($args -join ",") | Out-File -FilePath $env:RECORD_FILE -Encoding utf8 -Append\n'
)


def _step_script(workflow: str, step_name: str) -> str:
    lines = workflow.splitlines()
    start = lines.index(f"      - name: {step_name}")
    run = next(index for index in range(start + 1, len(lines)) if lines[index].strip().startswith("run:"))
    if lines[run].strip() != "run: |":
        return lines[run].strip()[len("run:"):].strip() + "\n"
    body = []
    for line in lines[run + 1:]:
        if line.strip() and not line.startswith(" " * 10):
            break
        body.append(line[10:])
    return "\n".join(body).strip() + "\n"


def _param_block(script: str) -> str:
    match = re.search(r"(?s)^param\(.*?\n\)\n", script.replace("\r\n", "\n"))
    if match is None:
        raise AssertionError("missing param() block")
    return match.group(0)


def _powershell() -> str | None:
    return shutil.which("pwsh") or shutil.which("powershell")


class AutoVersionWorkflowTests(unittest.TestCase):
    def test_package_version_command_returns_one_semver_line(self) -> None:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "from video_automation import __version__; print(__version__)",
            ],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        )

        self.assertRegex(result.stdout, r"^\d+\.\d+\.\d+\n$")

    def test_workflow_does_not_grep_every_version_reference(self) -> None:
        workflow = AUTO_VERSION_WORKFLOW_PATH.read_text(encoding="utf-8")

        self.assertNotIn("grep '__version__'", workflow)
        self.assertIn("from video_automation import __version__", workflow)
        self.assertIn("Invalid package version", workflow)
        self.assertIsNotNone(re.search(r"current_version=%s\\n", workflow))

    def test_auto_version_explicitly_dispatches_desktop_release(self) -> None:
        workflow = AUTO_VERSION_WORKFLOW_PATH.read_text(encoding="utf-8")

        self.assertRegex(workflow, r"(?m)^  actions: write$")
        self.assertIn("id: release_tag", workflow)
        self.assertIn("created=true", workflow)
        self.assertIn("steps.release_tag.outputs.created == 'true'", workflow)
        self.assertIn("GH_TOKEN: ${{ github.token }}", workflow)
        self.assertIn(
            'gh workflow run release.yml --ref main -f tag="$RELEASE_TAG"',
            workflow,
        )

    def test_release_workflow_accepts_and_builds_an_explicit_tag(self) -> None:
        workflow = RELEASE_WORKFLOW_PATH.read_text(encoding="utf-8-sig")

        self.assertIn("workflow_dispatch:", workflow)
        self.assertRegex(
            workflow,
            r'(?m)^      RELEASE_TAG: \$\{\{ inputs\.tag \|\| github\.ref_name \}\}$',
        )
        self.assertIn("Invalid release tag", workflow)
        self.assertIn("ref: ${{ env.RELEASE_TAG }}", workflow)
        self.assertIn("tag_name: ${{ env.RELEASE_TAG }}", workflow)
        # The two upload paths come from the convention of the checked-out tag.
        self.assertIn("fail_on_unmatched_files: true", workflow)
        self.assertRegex(
            workflow,
            r"(?m)^          files: \|\n            \$\{\{ env\.RELEASE_ZIP \}\}\n"
            r"            \$\{\{ env\.RELEASE_SETUP \}\}$",
        )

    def test_release_workflow_selects_the_convention_before_building(self) -> None:
        workflow = RELEASE_WORKFLOW_PATH.read_text(encoding="utf-8-sig")
        order = [
            workflow.index("      - name: Checkout release tag"),
            workflow.index(f"      - name: {SELECT_STEP}"),
            workflow.index("      - name: Build slim desktop bundle"),
            workflow.index("      - name: Package slim zip"),
            workflow.index("      - name: Build Windows installer"),
            workflow.index("      - name: Show release assets"),
        ]
        self.assertEqual(order, sorted(order))
        for step in ("Build slim desktop bundle", "Package slim zip"):
            with self.subTest(step=step):
                script = _step_script(workflow, step)
                self.assertIn("$slim[$env:PACKAGE_SWITCH] = $true", script)
                self.assertNotRegex(script, r"\s-(Slim|Lite)\b")
        assets = _step_script(workflow, "Show release assets")
        for name in ("PACKAGE_BUNDLE_EXE", "RELEASE_ZIP", "RELEASE_SETUP"):
            self.assertIn(f"$env:{name}", assets)


@unittest.skipUnless(sys.platform == "win32", "the release workflow runs on windows-latest")
@unittest.skipIf(_powershell() is None, "PowerShell is not installed")
class ReleaseWorkflowConventionTests(unittest.TestCase):
    """Run the release workflow's PowerShell steps against v0.2.26-style and current trees."""

    def setUp(self) -> None:
        self.workflow = RELEASE_WORKFLOW_PATH.read_text(encoding="utf-8-sig")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)

    def _tree(self, name: str, build_params: str, package_params: str, installer: str | None) -> Path:
        tree = self.temp / name
        (tree / "tools").mkdir(parents=True)
        (tree / "installer").mkdir()
        (tree / "tools" / "build_desktop.ps1").write_text(build_params + RECORDER, encoding="utf-8")
        (tree / "tools" / "package_desktop.ps1").write_text(package_params + RECORDER, encoding="utf-8")
        if installer:
            (tree / "installer" / installer).write_text("; fixture\n", encoding="utf-8")
        return tree

    def _run(self, tree: Path, step: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        script = tree / f"step-{len(list(tree.glob('step-*.ps1')))}.ps1"
        script.write_text(_step_script(self.workflow, step), encoding="utf-8")
        return subprocess.run(
            [_powershell() or "", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
            cwd=tree,
            env={**os.environ, **env},
            capture_output=True,
            text=True,
            timeout=120,
        )

    def _select(self, tree: Path) -> dict[str, str]:
        github_env = tree / "github_env.txt"
        result = self._run(
            tree,
            SELECT_STEP,
            {"RELEASE_TAG": "v0.2.26", "RELEASE_VERSION": "0.2.26", "GITHUB_ENV": str(github_env)},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        pairs = github_env.read_text(encoding="utf-8-sig").splitlines()
        return dict(line.split("=", 1) for line in pairs if line)

    def _bound(self, tree: Path, step: str, selected: dict[str, str]) -> list[str]:
        record = tree / f"record-{step.replace(' ', '-')}.txt"
        result = self._run(tree, step, {**selected, "RECORD_FILE": str(record)})
        self.assertEqual(result.returncode, 0, result.stderr)
        return record.read_text(encoding="utf-8-sig").splitlines()

    def test_v0226_tree_builds_with_lite_and_uploads_lite_named_files(self) -> None:
        tree = self._tree("v0226", V0226_BUILD_PARAMS, V0226_PACKAGE_PARAMS, "VideoAutomationLite.iss")

        selected = self._select(tree)

        self.assertEqual(
            selected,
            {
                "PACKAGE_SWITCH": "Lite",
                "PACKAGE_BUNDLE_EXE": "dist/VideoAutomationLite/VideoAutomationLite.exe",
                "RELEASE_ZIP": "dist/releases/VideoAutomationLite-0.2.26.zip",
                "RELEASE_SETUP": "dist/installers/VideoAutomationLite-Setup-0.2.26.exe",
            },
        )
        self.assertEqual(self._bound(tree, "Build slim desktop bundle", selected), ["bound=Clean,InstallDeps,Lite", "args="])
        self.assertEqual(self._bound(tree, "Package slim zip", selected), ["bound=Lite,SkipBuild,Version", "args="])

    def test_current_tree_builds_with_slim_and_uploads_standard_named_files(self) -> None:
        build_params = _param_block((ROOT / "tools" / "build_desktop.ps1").read_text(encoding="utf-8"))
        package_params = _param_block((ROOT / "tools" / "package_desktop.ps1").read_text(encoding="utf-8"))
        tree = self._tree("current", build_params, package_params, "VideoAutomationStandard.iss")

        selected = self._select(tree)

        self.assertEqual(selected["PACKAGE_SWITCH"], "Slim")
        self.assertEqual(selected["PACKAGE_BUNDLE_EXE"], "dist/VideoAutomationStandard/VideoAutomationStandard.exe")
        self.assertEqual(selected["RELEASE_ZIP"], "dist/releases/VideoAutomationStandard-0.2.26.zip")
        self.assertEqual(selected["RELEASE_SETUP"], "dist/installers/VideoAutomationStandard-Setup-0.2.26.exe")
        self.assertEqual(self._bound(tree, "Build slim desktop bundle", selected), ["bound=Clean,InstallDeps,Slim", "args="])
        self.assertEqual(self._bound(tree, "Package slim zip", selected), ["bound=SkipBuild,Slim,Version", "args="])

    def test_unknown_tree_fails_instead_of_guessing(self) -> None:
        tree = self._tree("unknown", "param([switch]$Clean)\n", "param([switch]$SkipBuild)\n", None)

        result = self._run(
            tree,
            SELECT_STEP,
            {"RELEASE_TAG": "v0.0.1", "RELEASE_VERSION": "0.0.1", "GITHUB_ENV": str(tree / "github_env.txt")},
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Cannot determine how v0.0.1 builds the slim desktop bundle", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
