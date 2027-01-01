"""Execute the public Node behavior checks from the existing pytest CI entry."""
from pathlib import Path
import shutil
import subprocess


def test_review_marker_behavior_under_node():
    node = shutil.which("node")
    assert node is not None, "Node is required by the public CI workflow"
    script = Path(__file__).with_name("test_review_marker_behavior.mjs")
    result = subprocess.run([node, "--test", str(script)], capture_output=True,
                            text=True, encoding="utf-8", timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr