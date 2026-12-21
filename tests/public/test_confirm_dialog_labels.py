"""Every confirmation names its own Cancel button.

confirm-dialog.js falls back to the English word "Cancel", so a dialog that left the label out showed English in the
Chinese interface: "Load latest cuts" in the clip editor did.
"""

from __future__ import annotations

import re
from pathlib import Path

WEB = Path(__file__).resolve().parents[2] / "web" / "js"


def calls(text: str, name: str):
    """The argument text of each call of ``name``, up to its closing parenthesis."""
    for match in re.finditer(rf"(?<!function )\b{name}\(", text):
        depth, end = 0, match.end() - 1
        for end in range(match.end() - 1, len(text)):
            depth += {"(": 1, ")": -1}.get(text[end], 0)
            if depth == 0:
                break
        yield text.count("\n", 0, match.start()) + 1, text[match.end():end]


def test_every_confirmation_names_its_cancel_button():
    found, missing = 0, []
    for path in sorted(WEB.glob("*.js")):
        for line, arguments in calls(path.read_text(encoding="utf-8"), "confirmAction"):
            found += 1
            if "cancelLabel" not in arguments:
                missing.append(f"{path.name}:{line}")
    assert found >= 20
    assert missing == []
