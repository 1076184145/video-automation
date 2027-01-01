# Video Automation MCP

## 中文

MCP 提供两个只读工具。`list_video_jobs` 返回任务 ID 和状态。`get_video_job_cuts` 返回按剪辑顺序排列的原片时间、保留标记和 `cuts_version`。录屏、保存、预览 AI 草稿及应用修改都在 Video Automation 界面完成。

先在本机启动 Video Automation。需要将同一个安全随机令牌（至少 43 字符）通过进程环境变量 `VIDEO_AUTOMATION_API_TOKEN` 提供给 Video Automation 和 MCP 客户端；不要提交或分享令牌。可在终端用 Python secrets.token_urlsafe(32) 生成。默认地址为 `http://127.0.0.1:8765`。试用版用了独立端口时，把下面的 `8765` 换成试用端口。推荐在单独的 Python 虚拟环境中安装可选依赖。只有在明确需要把字幕片段提供给当前助手时才使用 `include_text: true`。

## English

The optional stdio server provides read-only `list_video_jobs` and `get_video_job_cuts` tools. Cut times are in source seconds, and repeated occurrences retain separate zero-based clip indices. Use `next_offset` to continue a page. Request `include_text: true` only when you want to share short transcript excerpts and cut notes with the connected assistant. Keep recording, edits and approval in the Video Automation interface.

Start Video Automation on the same computer. Set the same securely random URL-safe token (43+ characters) in the application and MCP host process environment as `VIDEO_AUTOMATION_API_TOKEN`; do not commit, log or share it. Generate it with Python secrets.token_urlsafe(32). Set the port in the following examples to its local API port, usually `8765`. Run these commands from the checkout and substitute the full paths to your checkout and virtual-environment Python executable.

```text
python -m venv .venv-mcp
<venv-python> -m pip install -r requirements-mcp.txt
<venv-python> -m video_automation.mcp_server --port 8765
```

The last command starts a stdio server. Let Codex or Claude Code launch it through one of these registrations. The absolute script path works independently of the host's working directory.

```text
codex mcp add video-automation -- "<venv-python>" "<checkout>/video_automation/mcp_server.py" --port 8765
claude mcp add --transport stdio --scope local video-automation -- "<venv-python>" "<checkout>/video_automation/mcp_server.py" --port 8765
```

Run `codex mcp list` or `claude mcp list` to check the registration, then ask the assistant to list jobs and inspect a cut plan. [Codex setup](https://learn.chatgpt.com/docs/extend/mcp?surface=cli) · [Claude Code setup](https://code.claude.com/docs/en/mcp) · [Python SDK 1.x](https://github.com/modelcontextprotocol/python-sdk/tree/v1.x)
