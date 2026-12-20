"""What counts as reliably recognised speech: one rule for the cut checks and for the captions."""

from __future__ import annotations

import math
import re
from typing import Any

CONFIDENT_PROBABILITY = 0.5

# "[Music]", "(laughs)", "【掌声】", "*applause*" and "♪ la la ♪" describe a sound; nobody said them.
_SOUND_MARKER = re.compile(r"[\[(（【〔<][^\])）】〕>]*[\])）】〕>]?|\*[^*]*\*?|[♩♪♫♬][^♩♪♫♬]*[♩♪♫♬]?")


def probability_of(value: Any) -> float | None:
    """A usable recognition probability, or None when there is none."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def is_confident_speech(text: str, probability: Any) -> bool:
    """Words, not punctuation or a sound marker, that the recogniser was reasonably sure of. Without a probability
    nothing is known about them, so that is not evidence."""
    known = probability_of(probability)
    return known is not None and known >= CONFIDENT_PROBABILITY and any(char.isalnum() for char in _SOUND_MARKER.sub("", text))
