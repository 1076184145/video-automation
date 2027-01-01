"""What Bilibili is told about a video says nothing about the computer it was made on.

A publish attempt keeps the full path of its video, to read it and to go on with an interrupted upload. The whole attempt,
with that path and the user name in it, used to be sent when an upload was created and again when it was published. Now
both requests carry metadata of their own: the publishing details as they were given, and of a local path only the name of
the file. Web addresses and texts with slashes are no local paths. Offline: the real API route, attempt store, provider and HTTP transport, with a stand-in for what sends.
"""

from __future__ import annotations

import json
from pathlib import PurePosixPath
from typing import Any

import pytest

from video_automation.library_api import dispatch_library_request, publish_repository_for
from video_automation.provider_errors import ProviderRequestError
from video_automation.providers.bilibili import BilibiliHttpTransport, BilibiliProvider, _outbound_metadata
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


def test_a_field_for_a_file_tells_only_its_name_wherever_the_file_is(publish):
    platform, attempt, _video = publish({
        "files": [
            "/data/client/video.mp4", {"path": "/data/client/part.mp4", "url": "/covers/a.jpg", "title": "/r/videos", "note": "/r/videos"},
            "//nas/client/c.mp4", "~/client/d.mp4", "/data/client/raw/", "https://example.org/D:/client/e.mp4",
        ],
        "videoFile": "/data/client/video.mp4", "subtitle_path": "/data/client/a.srt", "file": "", "path": "/data/client/b.mp4",
        "cover": {"file": "/data/client/cover.jpg", "path": "/covers/a.jpg"},
    })
    metadata = platform.told()
    assert metadata["files"] == [
        "video.mp4", {"path": "part.mp4", "url": "/covers/a.jpg", "title": "/r/videos", "note": "/r/videos"},
        "c.mp4", "d.mp4", "raw", "https://example.org/D:/client/e.mp4",
    ]
    assert (metadata["videoFile"], metadata["subtitle_path"], metadata["file"], metadata["path"]) == ("video.mp4", "a.srt", "", "b.mp4")
    assert metadata["cover"] == {"file": "cover.jpg", "path": "/covers/a.jpg"}
    assert attempt["payload"]["files"][0] == "/data/client/video.mp4"


def test_files_of_the_same_name_are_all_told(publish):
    sizes = {"D:/client/one/x.mp4": 1, "/home/someone/two/x.mp4": 2, "x.mp4": 3, "A:/B": 4, "/r/videos": 5}
    assert publish({"sizes": sizes})[0].told()["sizes"] == {"x.mp4 (2)": 1, "x.mp4 (3)": 2, "x.mp4": 3, "A:/B": 4, "/r/videos": 5}


ORDINARY_TEXTS = [
    "https://example.org/D:/projects/sample/page", "Notes: https://example.org/D:/projects/sample/page, page 2",
    "https://example.org/?file=C:/Users/someone/a.mp4&back=/home/someone/b/c", "example.org/D:/projects/sample/page",
    "//i0.example.com/D:/a/b/c.jpg", "A:/B", "A:/B/C see example.com", "A:\\B", "S:/A/B/C/D", "D:/ why", "C:/D vs E:/F", "1:/2",
    "/covers/2024/a.jpg", "/media/2024/a.jpg", "/home/page", "/tmp/x", "/run/club", "a/home/b/c/d", "km/h, n/a, 1/2/3", "/r/视频",
]


def test_a_web_address_or_a_text_with_slashes_is_not_shortened(publish):
    details = {"title": ORDINARY_TEXTS[0], "tags": ORDINARY_TEXTS, "description": "\n".join(ORDINARY_TEXTS), "extra": {text: {"text": text} for text in ORDINARY_TEXTS}}
    platform, _attempt, _video = publish(details)
    assert platform.told() == {**details, "video_path": "final.mp4"}


PRIVATE_TEXTS = {
    "D:\\private\\raw\\talk.mkv，见/home/someone/notes.txt。": "talk.mkv，见notes.txt。",
    "C:\\Users\\some one\\Videos of me\\talk one.mp4 and/or more": "talk one.mp4 and/or more",
    "C:/Users/some one/Videos of me/talk one.mp4 and/or more": "talk one.mp4 and/or more",
    "C:/Users/someone/notes, D:/private/raw/talk": "notes, talk",
    "https://example.org/a,D:\\private\\raw\\x.mp4": "https://example.org/a,x.mp4",
    "\\\\nas\\private\\x.mp4 \\\\?\\UNC\\nas\\private\\y.mp4 file://nas/private/z.mp4": "x.mp4 y.mp4 z.mp4",
    "/Users/some one/Movies/a b.mov, /media/someone/disk/c.mov": "a b.mov, c.mov",
}


def test_a_text_keeps_everything_but_the_folders_of_a_private_path(publish):
    platform, _attempt, _video = publish({"tags": list(PRIVATE_TEXTS)})
    assert platform.told()["tags"] == list(PRIVATE_TEXTS.values())


def test_the_folder_of_the_video_is_private_wherever_it_is():
    """A server can keep its jobs anywhere. A web address that happens to contain the folder stays whole."""
    video = PurePosixPath("/data/client/jobs/talk/final.mp4")
    told = _outbound_metadata({
        "video_path": str(video),
        "description": f"{video} is on https://example.org{video.parent}/page and /data/other/page",
    }, video)
    assert told == {"video_path": "final.mp4", "description": f"final.mp4 is on https://example.org{video.parent}/page and /data/other/page"}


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


def test_sibling_job_path_under_custom_root_does_not_leave_machine():
    video = PurePosixPath("/workspace/private-area/jobs/self/final.mp4")
    described = "/workspace/private-area/jobs/sibling/a/b.png"
    ordinary_url = "https://example.org/workspace/private-area/jobs/sibling/a/b.png"
    payload = {"cover":{"sizes":[{"from":described}]},"description":ordinary_url+" /unrelated/a/b"}
    sent = _outbound_metadata(payload, video)
    assert sent == {"cover":{"sizes":[{"from":"b.png"}]},"description":ordinary_url+" /unrelated/a/b"}
