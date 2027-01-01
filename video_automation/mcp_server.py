from __future__ import annotations

import argparse
import http.client
import json
import os
import re
from typing import Any
from urllib.parse import quote


DEFAULT_PORT = 8765
RESPONSE_LIMIT_BYTES = 8 * 1024 * 1024
PAGE_LIMIT = 50
_CUTS_VERSION = re.compile(r"[0-9a-f]{64}")
_LOCAL_PATH = re.compile(r"(?<!\w)(?:[A-Za-z]:[\\/]|\\\\|(?<![:/])/(?!/))[^\s<>\"']+")


def _get_json(port: int, route: str) -> Any:
    token = os.environ.get("VIDEO_AUTOMATION_API_TOKEN", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", token):
        raise ValueError("Set VIDEO_AUTOMATION_API_TOKEN to the private local API session token.")
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
    try:
        connection.request("GET", route, headers={"Accept": "application/json", "Authorization": f"Bearer {token}"})
        response = connection.getresponse()
        if response.status == 404:
            raise ValueError("Video job not found.")
        if response.status != 200:
            raise ValueError(f"Video Automation returned HTTP {response.status}.")
        if response.headers.get_content_type() != "application/json":
            raise ValueError("The selected port did not return Video Automation JSON.")
        if response.length is not None and response.length > RESPONSE_LIMIT_BYTES:
            raise ValueError("The local API response exceeds the MCP bridge limit.")
        raw = response.read(RESPONSE_LIMIT_BYTES + 1)
    except (OSError, http.client.HTTPException) as exc:
        raise ValueError(f"Cannot read Video Automation at 127.0.0.1:{port}.") from exc
    finally:
        connection.close()
    if len(raw) > RESPONSE_LIMIT_BYTES:
        raise ValueError("The local API response exceeds the MCP bridge limit.")
    try:
        return json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ValueError("Video Automation returned invalid JSON.") from exc


def _valid_job_id(value: Any) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= 160 and all(
        char.isalnum() or char in "-_" for char in value
    )


def _page_end(limit: int, offset: int) -> int:
    if not 1 <= limit <= PAGE_LIMIT or offset < 0:
        raise ValueError(f"limit must be 1–{PAGE_LIMIT} and offset must be nonnegative.")
    return offset + limit


def _seconds(value: Any) -> float | None:
    if type(value) not in (int, float) or not 0 <= value <= 1e12:
        return None
    return float(value)


def _clip_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = _LOCAL_PATH.sub("[local path]", value)
    return " ".join(text.split())[:limit]


def _list_jobs(port: int, limit: int, offset: int) -> dict[str, Any]:
    end = _page_end(limit, offset)
    payload = _get_json(port, "/jobs")
    if not isinstance(payload, list):
        raise ValueError("Expected the Video Automation job list.")
    jobs = []
    for job in payload[offset:end]:
        if not isinstance(job, dict) or not _valid_job_id(job.get("id")):
            continue
        jobs.append({
            "job_id": job["id"],
            "status": _clip_text(job.get("status"), 40),
            "updated_at": _clip_text(job.get("updated_at"), 40),
        })
    return {"jobs": jobs, "next_offset": end if end < len(payload) else None}


def _get_cuts(port: int, job_id: str, limit: int, offset: int, include_text: bool) -> dict[str, Any]:
    if not _valid_job_id(job_id):
        raise ValueError("Use a job_id returned by list_video_jobs.")
    end = _page_end(limit, offset)
    payload = _get_json(port, f"/jobs/{quote(job_id, safe='')}/cuts")
    if not isinstance(payload, dict):
        raise ValueError("Expected a Video Automation cuts snapshot.")
    version = payload.get("cuts_version")
    if not isinstance(version, str) or not _CUTS_VERSION.fullmatch(version):
        raise ValueError("Video Automation did not return a cuts version.")
    cuts = payload.get("cuts")
    if cuts is not None and not isinstance(cuts, dict):
        raise ValueError("Expected a Video Automation cuts snapshot.")
    raw_clips = (cuts or {}).get("clips", [])
    if not isinstance(raw_clips, list):
        raise ValueError("Expected a list of source clips.")
    clips = []
    for index, clip in enumerate(raw_clips[offset:end], start=offset):
        if not isinstance(clip, dict):
            continue
        start, stop = _seconds(clip.get("start")), _seconds(clip.get("end"))
        if start is None or stop is None or stop <= start:
            continue
        summary = {"clip_index": index, "start": start, "end": stop, "keep": bool(clip.get("keep", True))}
        if include_text:
            summary["reason"] = _clip_text(clip.get("reason"), 160)
            summary["transcript_text"] = _clip_text(clip.get("transcript_text"), 240)
        clips.append(summary)
    return {
        "job_id": job_id,
        "cuts_version": version,
        "has_cuts": cuts is not None,
        "source_duration_seconds": _seconds((cuts or {}).get("duration_seconds")),
        "clips": clips,
        "next_offset": end if end < len(raw_clips) else None,
    }


def _create_server(port: int) -> Any:
    from mcp.server.fastmcp import FastMCP
    from mcp.types import ToolAnnotations

    server = FastMCP("Video Automation")
    read_only = ToolAnnotations(readOnlyHint=True, openWorldHint=False)

    @server.tool(annotations=read_only)
    def list_video_jobs(limit: int = 20, offset: int = 0) -> dict[str, Any]:
        """List local video jobs, newest first. Use next_offset to see more."""
        return _list_jobs(port, limit, offset)

    @server.tool(annotations=read_only)
    def get_video_job_cuts(
        job_id: str, limit: int = 20, offset: int = 0, include_text: bool = False
    ) -> dict[str, Any]:
        """Read current ordered cuts in source seconds. Set include_text to read short clip excerpts."""
        return _get_cuts(port, job_id, limit, offset, include_text)

    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="Expose local Video Automation job and cut summaries over MCP stdio.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Video Automation API port on 127.0.0.1")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    try:
        server = _create_server(args.port)
    except ModuleNotFoundError as exc:
        if exc.name == "mcp":
            parser.error("Install the optional MCP dependencies from requirements-mcp.txt.")
        raise
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
