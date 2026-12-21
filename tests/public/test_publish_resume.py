"""A Bilibili upload that stopped part way goes on from where it stopped only with the video it began with.

A publish attempt remembers how many bytes it sent and the upload it sent them to. When the job's video was rendered
again in between, going on used to send the new file's bytes after the old file's ones, to the same upload, and publish
the result. Now such an attempt fails with a message to start a new one, and nothing more is sent. An attempt that sent
nothing yet still uploads the video as it is now. Offline: the real attempt store, a stub transport.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

import pytest

from video_automation.provider_errors import ProviderRequestError
from video_automation.providers.bilibili import BilibiliProvider
from video_automation.publish_center import PublishRepository, PublishService


class Credentials:
    def get(self, reference):
        return json.dumps({"access_token": "token", "client_id": "client"})


class Transport:
    """Records each upload it is asked to make or go on with and each chunk; drops the connection once at ``fail_at``."""

    def __init__(self, fail_at: int | None = None) -> None:
        self.fail_at = fail_at
        self.uploads: list[str | None] = []
        self.chunks: list[tuple[str, int, bytes]] = []
        self.published = 0

    def validate(self, token, client_id):
        return {"can_publish": True}

    def create_upload(self, token, metadata, total_bytes, previous_url=None):
        self.uploads.append(previous_url)
        return {"upload_url": previous_url or f"stub://upload/{len(self.uploads)}"}

    def upload_chunk(self, token, session, chunk, offset, total_bytes):
        if self.fail_at is not None and offset >= self.fail_at:
            self.fail_at = None
            raise ProviderRequestError("Bilibili", "upload", "network_error", "connection dropped")
        self.chunks.append((session["upload_url"], offset, bytes(chunk)))
        return offset + len(chunk)

    def complete_upload(self, token, session):
        return {"video_id": "video"}

    def publish(self, token, video_id, metadata):
        self.published += 1
        return {"remote_id": "remote", "status": "processing"}

    def query(self, token, remote_id):
        return {"remote_id": remote_id, "status": "processing"}


def start(tmp_path: Path, fail_at: int | None = 8):
    video = tmp_path / "final.mp4"
    video.write_bytes(b"A" * 12)
    repository = PublishRepository(tmp_path / "publish.sqlite3")
    transport = Transport(fail_at)
    service = PublishService(repository, {"bilibili": BilibiliProvider(Credentials(), transport, chunk_size=4)})
    attempt = repository.create_attempt("job", "bilibili", credential_ref="bilibili:one",
                                        payload={"video_path": str(video), "title": "t"}, total_bytes=12)
    created = datetime.fromisoformat(attempt["created_at"]).timestamp()
    os.utime(video, (created, created))
    return video, repository, transport, service, attempt, created


def sent(transport: Transport) -> bytes:
    return b"".join(chunk for _url, _offset, chunk in sorted(transport.chunks, key=lambda item: item[1]))


def test_an_upload_of_the_same_video_goes_on_from_where_it_stopped(tmp_path):
    video, repository, transport, service, attempt, _created = start(tmp_path)
    first = service.run_attempt(attempt["id"])
    assert (first["status"], first["uploaded_bytes"], first["retryable"]) == ("failed", 8, True)
    second = service.run_attempt(attempt["id"])
    assert (second["status"], second["uploaded_bytes"]) == ("processing", 12)
    assert transport.uploads == [None, "stub://upload/1"], "the same upload is used again"
    assert [offset for _url, offset, _chunk in transport.chunks] == [0, 4, 8]
    assert sent(transport) == b"A" * 12


@pytest.mark.parametrize("new", [b"B" * 12, b"C" * 16, b"D" * 8], ids=["same size", "longer", "shorter"])
def test_an_upload_is_not_continued_with_a_video_rendered_again(tmp_path, new):
    video, repository, transport, service, attempt, created = start(tmp_path)
    service.run_attempt(attempt["id"])
    video.write_bytes(new)
    os.utime(video, (created + 60, created + 60))
    second = service.run_attempt(attempt["id"])
    assert second["status"] == "failed" and not second["retryable"]
    assert second["error"] == ("final.mp4 changed after this publish attempt was created, so its partial upload cannot be "
                               "resumed. Start a new publish attempt.")
    assert second["action"] == "open_publish_settings"
    assert transport.uploads == [None], "no upload is made or gone on with"
    assert sent(transport) == b"A" * 8 and transport.published == 0
    assert repository.get(attempt["id"])["uploaded_bytes"] == 8


def test_a_video_written_in_the_second_the_attempt_was_made_is_the_one_it_was_made_for(tmp_path):
    video, repository, transport, service, attempt, created = start(tmp_path)
    service.run_attempt(attempt["id"])
    os.utime(video, (created + 0.9, created + 0.9))
    assert service.run_attempt(attempt["id"])["status"] == "processing"
    assert sent(transport) == b"A" * 12


def test_an_attempt_that_sent_nothing_uploads_the_video_as_it_is_now(tmp_path):
    video, repository, transport, service, attempt, created = start(tmp_path, fail_at=0)
    first = service.run_attempt(attempt["id"])
    assert (first["status"], first["uploaded_bytes"]) == ("failed", 0)
    video.write_bytes(b"B" * 12)
    os.utime(video, (created + 60, created + 60))
    assert service.run_attempt(attempt["id"])["status"] == "processing"
    assert sent(transport) == b"B" * 12 and transport.published == 1
