"""What Bilibili is told about a video says nothing about the computer it was made on.

A publish attempt keeps the full path of its video, to read it and to go on with an interrupted upload. The whole attempt,
with that path and the user name in it, used to be sent when an upload was created and again when it was published. Now
both requests carry metadata of their own: the publishing details as they were given, and of a local path only the name of
the file. Offline: the real API route, attempt store, provider and HTTP transport, with a stand-in for what sends.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from video_automation.library_api import dispatch_library_request, publish_repository_for
from video_automation.provider_errors import ProviderRequestError
from video_automation.providers.bilibili import BilibiliHttpTransport, BilibiliProvider
from video_automation.publish_center import PublishService

from mp4_files import mp4

ENDPOINTS = {name: name for name in ("validate", "create_upload", "complete_upload", "publish", "query")}


class Credentials:
    def get(self, _reference: str) -> str:
        return json.dumps({"access_token": "token", "client_id": "client"})


class Platform:
    """Answers the requests of the transport and keeps them; drops the connection once, at the chunk ``fail_at``."""

    def __init__(self, fail_at: int | None = None) -> None:
        self.fail_at = fail_at
        self.asked: dict[str, list[dict[str, Any]]] = {}
        self.everything = ""  # all addresses, headers and JSON bodies
        self.chunks = 0

    def request(self, method: str, url: str, headers: dict[str, str], body: bytes | None) -> dict[str, Any]:
        name = url.rsplit("/", 1)[-1]
        self.everything += json.dumps([url, headers])
        if name == "put":
            if self.chunks == self.fail_at:
                self.fail_at = None
                raise ProviderRequestError("Bilibili", "upload", "network_error", "connection dropped")
            self.chunks += 1
            return {}
        text = (body or b"{}").decode("utf-8")
        self.everything += text
        self.asked.setdefault(name, []).append(json.loads(text))
        return {
            "validate": {"can_publish": True},
            "create_upload": {"upload_url": "https://gate.example/put", "upload_id": "up-1"},
            "complete_upload": {"video_id": "BV1"},
            "publish": {"remote_id": "BV1", "status": "processing"},
        }[name]

    def told(self) -> dict[str, Any]:
        """The metadata of the request that creates the upload, which is also that of the one that publishes it."""
        assert [len(self.asked[name]) for name in ("create_upload", "publish")] == [1, 1]
        metadata = self.asked["create_upload"][0]["metadata"]
        assert self.asked["publish"][0] == {"video_id": "BV1", "metadata": metadata}
        return metadata


@pytest.fixture
def publish(settings, make_job):
    """Create an attempt as the page does and run it; returns the platform, the stored attempt and the video."""
    job = make_job(status="done", name="20261221-talk")
    video = job.job_dir / "final.mp4"
    video.write_bytes(mp4(6.0))

    def run(details: dict[str, Any], platform: Platform | None = None, runs: int = 1):
        status, attempt = dispatch_library_request(settings, "POST", "/api/v1/publish-attempts", {
            "job_id": job.job_dir.name, "provider": "bilibili", "credential_ref": "bilibili:one", **details,
        })
        assert status == 201, attempt
        platform = platform or Platform()
        transport = BilibiliHttpTransport("https://gate.example", ENDPOINTS, request=platform.request)
        repository = publish_repository_for(settings)
        service = PublishService(repository, {"bilibili": BilibiliProvider(Credentials(), transport, chunk_size=1024)})
        for _ in range(runs):
            attempt = service.run_attempt(attempt["id"])
        assert attempt["status"] == "processing", attempt["error"]
        return platform, repository.get(attempt["id"]), video

    return run


def test_the_details_of_the_page_go_out_and_the_path_stays(publish):
    platform, attempt, video = publish({"title": "My talk", "description": "First line\nsecond line"})
    assert platform.told() == {"title": "My talk", "description": "First line\nsecond line", "video_path": "final.mp4"}
    assert platform.asked["create_upload"][0]["total_bytes"] == video.stat().st_size
    for private in (str(video.parent), video.parent.as_posix(), json.dumps(str(video.parent))[1:-1], video.parent.name):
        assert private not in platform.everything
    assert attempt["payload"]["video_path"] == str(video), "the attempt keeps it, to read the video and to resume"
    assert attempt["payload"]["job_id"] == video.parent.name


def test_no_local_path_goes_out_at_any_depth(publish, make_job):
    folder = make_job(name="other").job_dir
    platform, attempt, _video = publish({
        "title": "t",
        "cover": {"file": str(folder / "cover_vertical.jpg"), "sizes": [{"from": (folder / "a" / "b.png").as_posix()}]},
        "files": [
            r"C:\Users\someone\Videos of me\talk one.mp4", "D:/recordings/talk.mp4", r"\\nas\private\talk.mp4", r"\\?\D:\very\long.mp4",
            r"D:/private\private/mixed.mp4", "/home/someone/talk.mp4", "/Users/someone/Movies/a b.mov", "file:///C:/Users/someone/x.mp4", "file:///home/someone/y.mp4",
        ],
        r"E:\by\path.mp4": {"/tmp/someone/key.txt": 1},
        "description": "Cut from D:\\private\\raw\\talk.mkv, see 视频/home/someone/notes.txt",
    })
    metadata = platform.told()
    assert metadata["cover"] == {"file": "cover_vertical.jpg", "sizes": [{"from": "b.png"}]}
    assert metadata["files"] == ["talk one.mp4", "talk.mp4", "talk.mp4", "long.mp4", "mixed.mp4", "talk.mp4", "a b.mov", "x.mp4", "y.mp4"]
    assert metadata["path.mp4"] == {"key.txt": 1}
    assert metadata["description"] == "Cut from talk.mkv, see 视频notes.txt"
    for private in ("someone", "private", "recordings"):
        assert private not in platform.everything
    assert attempt["payload"]["files"][0] == r"C:\Users\someone\Videos of me\talk one.mp4", "the attempt keeps what it was given"


def test_everything_that_is_no_local_path_goes_out_as_it_was_given(publish):
    details = {
        "title": "Q&A: 10/12, and/or 50% off",
        "description": "https://example.com/home/page and //i0.example.com/bfs/cover.jpg\n16:9 / 4:3",
        "cover_url": "//i0.example.com/bfs/archive/a.jpg", "cover_path": "/covers/a.jpg", "tags": ["/r/videos", "教程", "C++", ""],
        "tid": 171, "copyright": 1, "no_reprint": True, "source": None, "score": 1.5, "subtitle": {"open": 0, "lan": "zh-CN"},
        "upload_id": "given",
    }
    platform, _attempt, _video = publish(details)
    assert platform.told() == {**details, "video_path": "final.mp4"}


def test_an_interrupted_upload_goes_on_and_is_published_with_the_same_details(publish):
    platform, attempt, video = publish({"title": "t"}, Platform(fail_at=2), runs=2)
    assert attempt["uploaded_bytes"] == video.stat().st_size
    assert platform.chunks == -(-video.stat().st_size // 1024), "no chunk is sent twice"
    assert platform.told() == {"title": "t", "video_path": "final.mp4"}, "one upload is created and gone on with"
    assert str(video.parent) not in platform.everything
