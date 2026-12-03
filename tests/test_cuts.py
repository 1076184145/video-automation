from __future__ import annotations

import random
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from video_automation.cuts import (
    _attach_transcript_to_clips,
    _clips_from_invalid_segments,
    _summarize_segments,
    _validate_editor_clips,
    build_invalid_segments,
    update_cuts_from_editor,
)
from video_automation import cuts
from video_automation.io_utils import read_json_file, write_json_atomic


class CutPlanningTests(unittest.TestCase):
    def test_build_invalid_segments_prefers_silence_freeze_overlap(self) -> None:
        payload = build_invalid_segments(
            20.0,
            {"silences": [{"start": 2, "end": 8}, {"start": 12, "end": 15}]},
            {"freezes": [{"start": 5, "end": 10}, {"start": 14, "end": 18}]},
        )
        self.assertEqual(
            payload,
            [
                {"start": 5.0, "end": 8.0, "duration": 3.0, "drop": True, "reason": "silence+freeze"},
                {"start": 14.0, "end": 15.0, "duration": 1.0, "drop": True, "reason": "silence+freeze"},
            ],
        )

    def test_clips_from_invalid_segments_absorbs_fragmented_clips(self) -> None:
        clips = _clips_from_invalid_segments(
            12.0,
            [
                {"start": 3.0, "end": 3.4, "reason": "silence"},
                {"start": 6.0, "end": 6.4, "reason": "silence"},
            ],
            0.0,
            min_clip_seconds=2.0,
            merge_gap_seconds=1.0,
        )
        self.assertEqual(len(clips), 1)
        self.assertEqual(clips[0]["start"], 0.0)
        self.assertEqual(clips[0]["end"], 12.0)
        self.assertGreaterEqual(clips[0]["duration"], 2.0)

    def test_attach_transcript_prefers_word_timestamps_within_clip(self) -> None:
        clips = [{"start": 1.0, "end": 3.0, "duration": 2.0, "keep": True, "reason": "test"}]
        segments = [{
            "start": 0.0,
            "end": 4.0,
            "text": "fallback text",
            "words": [
                {"start": 0.2, "end": 0.8, "word": "before"},
                {"start": 1.2, "end": 1.6, "word": "inside"},
                {"start": 3.2, "end": 3.6, "word": "after"},
            ],
        }]
        enriched = _attach_transcript_to_clips(clips, segments)
        self.assertEqual(enriched[0]["transcript_text"], "inside")

    def test_transcript_summary_bounds_text_and_word_payloads(self) -> None:
        payload = _summarize_segments({"segments": [{
            "start": 0,
            "end": 1,
            "text": "x" * 5000,
            "words": [{"start": 0, "end": 1, "word": "y" * 200} for _ in range(300)],
        }]})

        self.assertLessEqual(len(payload[0]["text"]), 4096)
        self.assertEqual(len(payload[0]["words"]), 200)
        self.assertLessEqual(len(payload[0]["words"][0]["word"]), 128)

    def test_validate_editor_clips_clamps_and_sorts(self) -> None:
        clips = _validate_editor_clips(
            [
                {"start": "4", "end": "9", "reason": "later"},
                {"start": "-1", "end": "2", "reason": "first"},
            ],
            duration=5.0,
        )
        self.assertEqual([(clip["start"], clip["end"]) for clip in clips], [(0.0, 2.0), (4.0, 5.0)])

    def test_manual_cut_edit_invalidates_automated_refinement_state(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            job_dir = Path(temp_dir)
            write_json_atomic(
                job_dir / "cuts.json",
                {
                    "source": "source.mp4",
                    "duration_seconds": 5.0,
                    "invalid_segments": [],
                    "highlight_signals": {"scene_count": 0, "scenes": []},
                    "transcript_segments": [],
                    "clips": [
                        {
                            "start": 0.0,
                            "end": 5.0,
                            "duration": 5.0,
                            "keep": True,
                            "reason": "tail",
                        }
                    ],
                    "notes": [],
                    "refinement": {"status": "accepted"},
                },
            )
            (job_dir / "clip_refinement.json").write_text("{}", encoding="utf-8")

            settings_stub = type(
                "SettingsStub",
                (),
                {"native_cuts_enabled": False},
            )()
            with patch.object(cuts.Settings, "load", return_value=settings_stub):
                payload = update_cuts_from_editor(
                    job_dir,
                    [{"start": 0.0, "end": 4.0, "keep": True, "reason": "manual"}],
                )

            self.assertFalse((job_dir / "clip_refinement.json").exists())
            self.assertNotIn("refinement", payload)


class NativeCutsTests(unittest.TestCase):
    def test_build_invalid_segments_uses_native_when_enabled(self) -> None:
        silence_payload = {"silences": [{"start": 2, "end": 8}]}
        freeze_payload = {"freezes": [{"start": 5, "end": 10}]}
        with patch.object(cuts.native_cuts, "merge_invalid_ranges", return_value=[{"fake": "data"}]) as native:
            payload = cuts.build_invalid_segments(20.0, silence_payload, freeze_payload, native_enabled=True)
            native.assert_called_once_with(20.0, silence_payload["silences"], freeze_payload["freezes"])
            self.assertEqual(payload, [{"fake": "data"}])

    def test_build_invalid_segments_skips_native_when_disabled(self) -> None:
        silence_payload = {"silences": [{"start": 2, "end": 8}]}
        freeze_payload = {"freezes": [{"start": 5, "end": 10}]}
        with patch.object(cuts.native_cuts, "merge_invalid_ranges") as native:
            payload = cuts.build_invalid_segments(20.0, silence_payload, freeze_payload, native_enabled=False)
            native.assert_not_called()
            self.assertEqual(len(payload), 1)

    def test_native_cuts_matches_python_fallback(self) -> None:
        try:
            import video_automation_native  # noqa: F401
        except ImportError:
            self.skipTest("optional video_automation_native extension is not installed")

        silence_payload = {"silences": [{"start": 2, "end": 8}, {"start": 12, "end": 15}]}
        freeze_payload = {"freezes": [{"start": 5, "end": 10}, {"start": 14, "end": 18}]}

        python_res = cuts.build_invalid_segments(20.0, silence_payload, freeze_payload, native_enabled=False)
        native_res = cuts.build_invalid_segments(20.0, silence_payload, freeze_payload, native_enabled=True)

        self.assertEqual(python_res, native_res)

    def test_native_clip_generation_preserves_python_reason_metadata(self) -> None:
        try:
            import video_automation_native  # noqa: F401
        except ImportError:
            self.skipTest("optional video_automation_native extension is not installed")

        invalid_segments = [
            {"start": 122.028, "end": 122.938, "duration": 0.91, "drop": True, "reason": "silence+freeze"},
            {"start": 149.628, "end": 167.958, "duration": 18.33, "drop": True, "reason": "silence+freeze"},
        ]

        python_clips = cuts._clips_from_invalid_segments(
            170.0,
            invalid_segments,
            0.35,
            min_clip_seconds=2.0,
            merge_gap_seconds=1.5,
        )
        native_clips = cuts.native_cuts.generate_and_stabilize_clips(
            170.0,
            invalid_segments,
            0.35,
            2.0,
            1.5,
        )

        self.assertEqual(native_clips, python_clips)


# A 23-second, 161-character clip: Python scores it 160 characters / 69.7 / review, while the v0.2.25
# Rust scorer gave 162 characters / 70.0 / strong_keep.
REVIEW_FIXTURE_TEXT = ("This is a normal transcript line. " * 6)[:161].replace(" ", "a")
CJK = "字"
ASTRAL = "\U0001F600"


class _ScoringParityCases:
    """Scoring cases run with native scoring disabled (the Python reference) and enabled (Rust)."""

    native: bool

    def setUp(self) -> None:
        if self.native and cuts.native_cuts.cuts is None:
            self.skipTest("optional video_automation_native extension is not installed")

    def _score(self, duration: float, segments: list[dict], *, subtitle_override: str | None = None) -> dict:
        """Score a fresh job with generate_cuts, then save its clips through update_cuts_from_editor."""
        with tempfile.TemporaryDirectory() as temp_dir, ExitStack() as stack:
            job_dir = Path(temp_dir)
            write_json_atomic(job_dir / "transcript.json", {"segments": segments})
            settings = SimpleNamespace(native_cuts_enabled=self.native)
            stack.enter_context(patch.object(cuts.Settings, "load", return_value=settings))
            if self.native:
                # Both entry points fall back to Python after a native exception; fail instead.
                for name in ("_attach_transcript_to_clips", "_score_content_value"):
                    stack.enter_context(
                        patch.object(cuts, name, side_effect=AssertionError(f"{name} ran instead of the native scorer"))
                    )
            else:
                native_scorer = stack.enter_context(patch.object(cuts.native_cuts, "attach_transcript_and_score"))

            generated = cuts.generate_cuts(job_dir, duration, force=True)
            editor_clips = [
                {"start": clip["start"], "end": clip["end"], "keep": clip["keep"], "reason": clip["reason"]}
                for clip in generated["clips"]
            ]
            if subtitle_override is not None:
                for clip in editor_clips:
                    clip.update(subtitle_override=True, subtitle_text=subtitle_override)
            update_cuts_from_editor(job_dir, editor_clips)
            saved = read_json_file(job_dir / "cuts.json")

            if not self.native:
                native_scorer.assert_not_called()
        return {"generate_cuts": generated["clips"], "update_cuts_from_editor": saved["clips"]}

    def test_review_fixture_scores_160_characters_69_7_review(self) -> None:
        results = self._score(23.0, [{"start": 0.0, "end": 23.0, "text": REVIEW_FIXTURE_TEXT}])

        for entry_point, clips in results.items():
            with self.subTest(entry_point=entry_point):
                (clip,) = clips
                self.assertEqual(clip["transcript_text"], REVIEW_FIXTURE_TEXT[:157] + "...")
                self.assertEqual(len(clip["transcript_text"]), 160)
                self.assertEqual(clip["content_score"], 69.7)
                self.assertEqual(clip["final_score"], 69.7)
                self.assertEqual(clip["recommendation"], "review")

    def test_transcript_truncation_matches_python_at_the_160_code_point_limit(self) -> None:
        cases = {
            "ascii 159": (REVIEW_FIXTURE_TEXT[:159], REVIEW_FIXTURE_TEXT[:159]),
            "ascii 160": (REVIEW_FIXTURE_TEXT[:160], REVIEW_FIXTURE_TEXT[:160]),
            "ascii 161": (REVIEW_FIXTURE_TEXT, REVIEW_FIXTURE_TEXT[:157] + "..."),
            "cjk 159": (CJK * 159, CJK * 159),
            "cjk 160": (CJK * 160, CJK * 160),
            "cjk 161": (CJK * 161, CJK * 157 + "..."),
            "astral 159": (ASTRAL * 159, ASTRAL * 159),
            "astral 160": (ASTRAL * 160, ASTRAL * 160),
            "astral 161": (ASTRAL * 161, ASTRAL * 157 + "..."),
            "spaces at the cut": ("a" * 154 + "   " + "bbbb", "a" * 154 + "..."),
            "unicode spaces at the cut": (CJK * 155 + "　 " + "bbbb", CJK * 155 + "..."),
            "spaces after the cut": ("a" * 157 + "  bb", "a" * 157 + "..."),
        }
        for label, (text, expected) in cases.items():
            results = self._score(23.0, [{"start": 0.0, "end": 23.0, "text": text}])
            for entry_point, clips in results.items():
                with self.subTest(label, entry_point=entry_point):
                    self.assertEqual(clips[0]["transcript_text"], expected)

    def test_editor_save_keeps_the_full_manual_subtitle_override(self) -> None:
        override = CJK * 155 + " 　 " + ASTRAL * 100

        results = self._score(
            23.0,
            [{"start": 0.0, "end": 23.0, "text": REVIEW_FIXTURE_TEXT}],
            subtitle_override=override,
        )

        (clip,) = results["update_cuts_from_editor"]
        self.assertIs(clip["subtitle_override"], True)
        self.assertEqual(clip["subtitle_text"], override)
        self.assertEqual(clip["transcript_text"], CJK * 155 + "...")

    def test_short_empty_clip_score_rounds_half_to_even(self) -> None:
        # The unrounded score is exactly 8.25; Python's round() keeps the even digit.
        results = self._score(4.0, [])

        for entry_point, clips in results.items():
            with self.subTest(entry_point=entry_point):
                (clip,) = clips
                self.assertEqual(clip["transcript_text"], "")
                self.assertEqual(clip["scene_count"], 0)
                self.assertEqual(clip["content_score"], 8.2)
                self.assertEqual(clip["final_score"], 8.2)
                self.assertEqual(clip["recommendation"], "trim_candidate")

    def test_speech_density_signal_rounds_half_to_even(self) -> None:
        # 7 characters over max(28, 16 * 7) is exactly 0.0625; Python's round() gives 0.062.
        results = self._score(16.0, [{"start": 0.0, "end": 16.0, "text": "abcdefg"}])

        for entry_point, clips in results.items():
            with self.subTest(entry_point=entry_point):
                (clip,) = clips
                self.assertEqual(clip["content_signals"]["speech_density"], 0.062)
                self.assertEqual(clip["content_score"], 18.4)


class PythonScoringReferenceTests(_ScoringParityCases, unittest.TestCase):
    native = False


class NativeScoringParityTests(_ScoringParityCases, unittest.TestCase):
    native = True

    @staticmethod
    def _override_clip(duration: float, text: str, scene_count: int = 0) -> dict:
        return {
            "start": 0.0,
            "end": duration,
            "duration": duration,
            "keep": True,
            "reason": "parity",
            "scene_count": scene_count,
            "scene_times": [],
            "subtitle_override": True,
            "subtitle_text": text,
        }

    def test_native_scores_match_python_across_durations_lengths_and_scene_counts(self) -> None:
        rng = random.Random(20261201)
        durations = [step / 8 for step in range(1, 1601)] + [rng.uniform(0.001, 200.0) for _ in range(2000)]
        clips = [
            self._override_clip(duration, "x" * chars, scene_count)
            for duration in durations
            for chars in (0, 7, rng.randrange(1, 240))
            for scene_count in (0, 1, 3)
        ]

        python = cuts._score_content_value(cuts._attach_transcript_to_clips(clips, []))
        native = cuts.native_cuts.attach_transcript_and_score(clips, [])

        mismatches = [
            (clip["duration"], len(clip["subtitle_text"]), clip["scene_count"],
             ours.get("content_score"), theirs.get("content_score"),
             ours.get("content_signals"), theirs.get("content_signals"))
            for clip, ours, theirs in zip(clips, native, python, strict=True)
            if ours != theirs
        ]
        self.assertEqual(mismatches[:5], [], f"{len(mismatches)} of {len(clips)} clips differ")

    def test_native_truncation_strips_the_whitespace_python_strips(self) -> None:
        whitespace = [chr(code) for code in range(sys.maxunicode + 1) if chr(code).isspace()]
        other = ["\x00", "­", "᠎", "​", "﻿"]
        texts = ["a" * 156 + char + "bbbb" for char in whitespace + other]

        native = cuts.native_cuts.attach_transcript_and_score([self._override_clip(23.0, text) for text in texts], [])

        for char, text, clip in zip(whitespace + other, texts, native, strict=True):
            with self.subTest(code_point=f"U+{ord(char):04X}"):
                self.assertEqual(clip["transcript_text"], cuts._truncate_text(text, 160))
                self.assertEqual(clip["subtitle_text"], text)


if __name__ == "__main__":
    unittest.main()
