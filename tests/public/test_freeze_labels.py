"""A cut plan names freeze detection only where it had a part in the cuts, and the cuts themselves stay as they are.

Freeze detection can run and find nothing; then all pauses are cut by sound alone. The plan used to say otherwise as soon
as there was a freeze.json. The page is tested in the .mjs file.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from video_automation.cuts import generate_cuts, update_cuts_from_editor

ROOT = Path(__file__).resolve().parents[2]
EARLIER = "When silence.json and freeze.json both exist, only overlapping silent and static spans are treated as invalid."
SOUND_ALONE = "Silent spans are treated as invalid. There were no static spans from freeze detection to compare them with."
BOTH = "Freeze detection found static spans, so only silent spans that are also static are treated as invalid."
NOTHING = "The silence and freeze results give no span to treat as invalid."
BY_SOUND = [(0.0, 4.175), (7.825, 12.0)]


@pytest.fixture(params=[False, pytest.param(True, marks=pytest.mark.native)], ids=["python", "native"])
def plan(request, tmp_path, monkeypatch):
    monkeypatch.setenv("NATIVE_CUTS_ENABLED", str(request.param).lower())

    def make(silences: list[tuple[float, float]], freezes: list[tuple[float, float]] | None) -> tuple[Path, dict[str, Any]]:
        folder = tmp_path / "talk"
        folder.mkdir()
        files = {"silence.json": {"silences": [{"start": a, "end": b} for a, b in silences], "min_gap_seconds": 0.35}}
        if freezes is not None:
            files["freeze.json"] = {"freezes": [{"start": a, "end": b} for a, b in freezes]}
        for name, value in files.items():
            (folder / name).write_text(json.dumps(value), encoding="utf-8")
        return folder, generate_cuts(folder, 12.0, force=True)

    return make


def detection_notes(plan: dict[str, Any]) -> list[str]:
    return [note for note in plan["notes"] if note in (EARLIER, SOUND_ALONE, BOTH, NOTHING)]


@pytest.mark.parametrize("silences, freezes, source, note, clips", [
    ([(4.0, 8.0)], [], "silence.json", SOUND_ALONE, BY_SOUND),
    ([(4.0, 8.0)], None, "silence.json", SOUND_ALONE, BY_SOUND),
    ([(4.0, 8.0)], [(3.0, 9.0)], "silence+freeze", BOTH, BY_SOUND),
    ([(4.0, 8.0)], [(6.0, 9.0)], "silence+freeze", BOTH, [(0.0, 6.175), (7.825, 12.0)]),
    ([(4.0, 8.0)], [(9.0, 11.0)], "full_media", NOTHING, [(0.0, 12.0)]),
    ([], [(3.0, 9.0)], "full_media", NOTHING, [(0.0, 12.0)]),
    ([], None, "full_media", NOTHING, [(0.0, 12.0)]),
], ids=["ran, found nothing", "did not run", "still during the pause", "still for a part of it", "still elsewhere", "no pause", "nothing"])
def test_the_plan_says_what_it_was_made_from(plan, silences, freezes, source, note, clips):
    folder, made = plan(silences, freezes)
    assert made["source"] == source
    assert detection_notes(made) == [note]
    assert [(clip["start"], clip["end"]) for clip in made["clips"]] == clips, "the cuts are the same as before"
    summary = (folder / "cuts.md").read_text(encoding="utf-8")
    assert f"- Source: {source}\n" in summary and f"- {note}\n" in summary


@pytest.mark.parametrize("freezes, note", [([], SOUND_ALONE), ([(3.0, 9.0)], BOTH)], ids=["found nothing", "found something"])
def test_editing_a_plan_of_an_earlier_version_corrects_its_note(plan, freezes, note):
    folder, made = plan([(4.0, 8.0)], freezes)
    made["notes"] = ["Mine", EARLIER, "Last"]
    (folder / "cuts.json").write_text(json.dumps(made), encoding="utf-8")
    edited = update_cuts_from_editor(folder, [{"start": 0.0, "end": 3.0}])
    assert edited["source"] == "manual_edit"
    assert edited["notes"] == ["Mine", note, "Last", "Clips were edited in the Web UI."]


def test_an_earlier_plan_is_not_touched_before_it_is_edited(plan):
    folder, made = plan([(4.0, 8.0)], [])
    (folder / "cuts.json").write_text(json.dumps({**made, "source": "silence+freeze", "notes": [EARLIER]}), encoding="utf-8")
    before = (folder / "cuts.json").read_bytes()
    assert generate_cuts(folder, 12.0)["notes"] == [EARLIER]
    assert (folder / "cuts.json").read_bytes() == before


def test_the_pages_under_node():
    """What the pages say about freeze detection, in both languages (web/js/stage-path.js, web/js/new-job-view.js)."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed")
    result = subprocess.run([node, "--test", str(Path(__file__).with_name("test_freeze_labels.mjs"))],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
