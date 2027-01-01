"""Offline contract tests of the exact inline CI publication gates.

No GitHub requests, package installs, real EXEs, tags, or releases are made.
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import io
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
RELEASE = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
SCRIPTS = [re.sub(r"^ {10}", "", block, flags=re.M)
           for block in re.findall(r"<<'PYTHON'\n(.*?)\n {10}PYTHON", RELEASE, re.S)]
SHA = "a" * 40
VERSION = "0.2.46"
TAG = "v" + VERSION
REPO = "synthetic-owner/synthetic-repo"
BASELINE_HASH = "1fdd55f15dfd60905150a3696479a9516e07bcad50a23a54e03493fd2427603f"


def invoke(index):
    exec(compile(SCRIPTS[index], f"release-workflow-{index}", "exec"), {})


def digest(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def identity(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key, value in {
        "GITHUB_REPOSITORY": REPO, "GITHUB_SHA": SHA, "GITHUB_REF": "refs/heads/main",
        "RELEASE_TAG": TAG, "GH_TOKEN": "synthetic-not-a-real-secret", "GITHUB_OUTPUT": str(tmp_path / "output"),
        "SOURCE_SHA": SHA, "VERSION": VERSION, "PACKAGE_RUN": "12", "PACKAGE_ATTEMPT": "1",
    }.items():
        monkeypatch.setenv(key, value)


class FakeGitHub:
    def __init__(self, monkeypatch):
        self.calls = []
        self.tag = None
        self.main = SHA
        self.latest_conclusion = "success"
        self.release_present = False
        self.draft_present = False
        self.assets = []
        self.bad_digest = False
        self.published = False
        monkeypatch.setattr(urllib.request, "build_opener", lambda *a: self)
        monkeypatch.setattr(http.client, "HTTPSConnection", lambda *a, **k: self)

    def _reply(self, data):
        return io.BytesIO(json.dumps(data).encode())

    def open(self, request, **kwargs):
        path = urllib.parse.urlsplit(request.full_url).path.split(f"/repos/{REPO}/", 1)[1]
        method = request.get_method()
        self.calls.append((method, path))
        body = json.loads(request.data) if request.data else None
        if path == "git/ref/heads/main":
            return self._reply({"object": {"sha": self.main, "type": "commit"}})
        if path == f"git/ref/tags/{TAG}" and self.tag:
            return self._reply({"object": {"sha": self.tag, "type": "commit"}})
        if path == f"releases/tags/{TAG}" and self.release_present:
            return self._reply({"tag_name": TAG})
        if path == "releases" and method == "GET":
            return self._reply([{"tag_name": TAG, "draft": True}] if self.draft_present else [])
        if path == "contents/video_automation/__init__.py":
            return self._reply({"content": base64.b64encode(f'__version__ = "{VERSION}"'.encode()).decode()})
        if path.startswith("actions/workflows/"):
            run = {
                "head_sha": SHA, "head_branch": "main", "event": "push", "head_repository": {"full_name": REPO},
                "id": 12, "status": "completed", "conclusion": self.latest_conclusion, "run_attempt": 1,
            }
            return self._reply({"workflow_runs": [run]})
        if path == "actions/runs/12/artifacts":
            return self._reply({"artifacts": [{"name": f"desktop-standard-{SHA}", "expired": False}]})
        if path == "git/refs" and method == "POST":
            assert body == {"ref": f"refs/tags/{TAG}", "sha": SHA}
            self.tag = SHA
            return self._reply({"ref": body["ref"]})
        if path == "releases" and method == "POST":
            assert body["draft"] and body["tag_name"] == TAG and body["target_commitish"] == SHA
            self.draft_present = True
            return self._reply({"id": 42, "draft": True, "tag_name": TAG})
        if path == "releases/42":
            if method == "PATCH":
                assert body == {"draft": False}
                self.published = True
            return self._reply({"id": 42, "draft": not self.published, "tag_name": TAG, "assets": self.assets})
        raise urllib.error.HTTPError(request.full_url, 404, "synthetic missing", None, None)

    # Fake streaming HTTPS upload protocol; never a real external connection.
    def request(self, method, path, body, headers):
        self.calls.append((method, path))
        name = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)["name"][0]
        data = body.read()
        asset = {"name": name, "digest": "sha256:" + digest(data), "size": len(data)}
        if self.bad_digest:
            asset["digest"] = "sha256:" + "0" * 64
        self.assets.append(asset)
        self.response = SimpleReply(asset)

    def getresponse(self):
        return self.response

    def close(self):
        pass


class SimpleReply(io.BytesIO):
    status = 201

    def __init__(self, asset):
        super().__init__(json.dumps(asset).encode())


def make_inputs(root, provenance=True):
    root.mkdir()
    files = {f"VideoAutomationStandard-{VERSION}.zip": b"synthetic ZIP",
             f"VideoAutomationStandard-Setup-{VERSION}.exe": b"synthetic EXE"}
    for name, data in files.items():
        (root / name).write_bytes(data)
    manifest = "\n".join(f"{digest(data)}  {name}" for name, data in files.items()) + "\n"
    (root / "SHA256SUMS.txt").write_text(manifest, encoding="ascii", newline="\n")
    if provenance:
        acceptance = {
            "status": "passed", "portable_zip_checked": True, "installer_upgrade_checked": True,
            "legacy_files_removed": True, "shortcut_checked": True, "baseline_version": "0.2.26",
            "baseline_sha256": BASELINE_HASH, "synthetic_markers_preserved": 4, "bundle_executable_sha256": SHA + "a" * 24,
            "source_sha": SHA, "version": VERSION,
        }
        (root / "BUILD-ACCEPTANCE.json").write_text(json.dumps(acceptance), encoding="utf-8")
        (root / "BUILD-DEPENDENCIES.txt").write_text("synthetic==1", encoding="utf-8")
        info = {"source_sha": SHA, "version": VERSION, "event": "push", "repository": REPO, "run_id": "12",
                "run_attempt": "1", **{
                    name: digest((root / file).read_bytes()) for name, file in (
                        ("manifest_sha256", "SHA256SUMS.txt"), ("acceptance_sha256", "BUILD-ACCEPTANCE.json"),
                        ("dependency_inventory_sha256", "BUILD-DEPENDENCIES.txt"))
                }}
        (root / "BUILD-PROVENANCE.json").write_text(json.dumps(info), encoding="utf-8")


def test_no_automatic_version_or_publication_workflow():
    assert not (WORKFLOWS / "auto-version.yml").exists()
    assert len(SCRIPTS) == 3
    assert "workflow_dispatch:" in RELEASE and "workflow_run:" not in RELEASE and "  push:" not in RELEASE
    assert "if: inputs.publish == true" in RELEASE
    build = (WORKFLOWS / "windows-package.yml").read_text()
    assert "pull_request:" in build and "contents: read" in build and "contents: write" not in build
    assert "persist-credentials: false" in build and "installer_upgrade_checked" in build
    assert "workflow_run:" not in build
    assert "pull_request:" in (WORKFLOWS / "test.yml").read_text()


def test_metadata_accepts_exact_main_with_successful_ci_without_any_write(identity, monkeypatch, tmp_path):
    api = FakeGitHub(monkeypatch)
    invoke(0)
    assert "package_run=12" in (tmp_path / "output").read_text()
    assert all(method == "GET" for method, _ in api.calls)


@pytest.mark.parametrize("condition", ["main_advanced", "failed_ci", "existing_draft", "wrong_tag"])
def test_metadata_refuses_failed_or_mismatched_gates(identity, monkeypatch, condition):
    api = FakeGitHub(monkeypatch)
    if condition == "main_advanced":
        api.main = "b" * 40
    elif condition == "failed_ci":
        api.latest_conclusion = "failure"
    elif condition == "existing_draft":
        api.draft_present = True
    else:
        api.tag = "b" * 40
    with pytest.raises(SystemExit):
        invoke(0)
    assert all(method == "GET" for method, _ in api.calls)


def test_artifact_verification_rejects_tampered_file_and_accepts_exact_manifest(identity, tmp_path):
    root = tmp_path / "main-ci-artifact"
    make_inputs(root)
    package = root / f"VideoAutomationStandard-{VERSION}.zip"
    original = package.read_bytes()
    package.write_bytes(b"tampered")
    with pytest.raises(SystemExit, match="manifest mismatch"):
        invoke(1)
    assert not (tmp_path / "verified-release").exists()
    package.write_bytes(original)
    invoke(1)
    assert len(list((tmp_path / "verified-release").iterdir())) == 3


def test_publication_creates_only_exact_missing_tag_and_publishes_verified_assets(identity, monkeypatch, tmp_path):
    api = FakeGitHub(monkeypatch)
    make_inputs(tmp_path / "verified-release", provenance=False)
    invoke(2)
    assert api.tag == SHA and api.published and len(api.assets) == 3
    assert api.calls.count(("POST", "git/refs")) == 1


@pytest.mark.parametrize("condition", ["existing_draft", "wrong_tag", "bad_manifest", "bad_upload_digest"])
def test_publication_refuses_overwrite_wrong_source_or_hash(identity, monkeypatch, tmp_path, condition):
    api = FakeGitHub(monkeypatch)
    make_inputs(tmp_path / "verified-release", provenance=False)
    if condition == "existing_draft":
        api.draft_present = True
    elif condition == "wrong_tag":
        api.tag = "b" * 40
    elif condition == "bad_manifest":
        (tmp_path / "verified-release" / "SHA256SUMS.txt").write_text("invalid")
    else:
        api.bad_digest = True
    with pytest.raises(SystemExit):
        invoke(2)
    assert not api.published and ("PATCH", "releases/42") not in api.calls
    if condition != "bad_upload_digest":
        assert not any(method == "POST" for method, _ in api.calls)
