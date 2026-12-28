"""The TikTok connector: a read-only stdio MCP server over TikTok's official Social MCP server.

`account` answers the connected account; `videos` its newest posts with their numbers. Each is a
`tools/call` POSTed to TikTok, which answers JSON or one SSE event holding the same JSON.

The account is the Manifest's `tiktok` oauth field: Kriflow signs in, keeps the token set and
starts this process with a current access token as TIKTOK_ACCESS_TOKEN. A token TikTok refuses
fails the tool with `auth_failed`, which marks the field for sign-in again.
"""

import json
import os
from typing import Annotated, Any

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

URL = "https://business-api.tiktok.com/open_mcp/tt-ads-mcp-organic-social"
PAGE = 20
"""Posts in one page: TikTok's maximum."""
FIELDS = [
    "item_id",
    "create_time",
    "caption",
    "share_url",
    "video_duration",
    "video_views",
    "likes",
    "comments",
    "shares",
    "favorites",
    "new_followers",
    "reach",
    "average_time_watched",
    "full_video_watched_rate",
]

mcp = MCPServer("tiktok")


def call(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """The `data` one of TikTok's tools answers, else a ToolError saying what TikTok said."""
    token = os.environ.get("TIKTOK_ACCESS_TOKEN")
    if not token:
        raise ToolError("auth_failed: sign in to TikTok on the Connectors page")
    params = {"name": tool, "arguments": arguments}
    try:
        r = httpx.post(
            URL,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
            },
            timeout=60,
        )
    except httpx.HTTPError as exc:
        raise ToolError(f"TikTok could not be reached: {type(exc).__name__}") from exc
    if r.status_code == 401:
        raise ToolError("auth_failed: TikTok refused the sign-in")
    if r.status_code != 200:
        raise ToolError(f"TikTok answered {r.status_code} to {tool}")
    text = r.text
    if r.headers.get("content-type", "").startswith("text/event-stream"):
        # split, not splitlines: a caption may hold a line separator splitlines would cut at
        text = "\n".join(x[5:] for x in text.split("\n") if x.startswith("data:"))
    try:
        answer = json.loads(text)
        if "error" in answer:
            raise ToolError(f"TikTok: {answer['error']['message']}")
        said = answer["result"]["content"][0]["text"]
        if answer["result"].get("isError"):
            raise ToolError(f"TikTok: {said[:500]}")
        body = json.loads(said)
        if body["code"] != 0:
            raise ToolError(f"TikTok: {body['message']} (code {body['code']})")
        return body["data"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise ToolError(f"TikTok answered {tool} with something unreadable") from exc


@mcp.tool(description="The connected TikTok account: its handle, name and followers now.")
def account() -> dict[str, Any]:
    data = call("account_user_get", {"fields": ["username", "display_name", "followers_count"]})
    return {
        "handle": f"@{data['username']}" if data.get("username") else None,
        "name": data.get("display_name"),
        "followers": data.get("followers_count"),
    }


@mcp.tool(
    description="The account's newest posts with their lifetime numbers, newest first."
    " create_time is Unix seconds, video_duration and average_time_watched are seconds,"
    " full_video_watched_rate is a share from 0 to 1. A number TikTok does not have yet is left"
    " out; reach and watch time come 1 to 2 days late."
)
def videos(limit: Annotated[int, Field(ge=1, le=500)] = 50) -> dict[str, Any]:
    found: list[dict[str, Any]] = []
    arguments: dict[str, Any] = {"fields": FIELDS, "max_count": PAGE}
    while len(found) < limit:
        data = call("account_user_post_list_get", arguments)
        found += data.get("videos") or []
        # A cursor that does not move would ask for the same page forever.
        if not data.get("has_more") or data.get("cursor") in (None, arguments.get("cursor")):
            break
        arguments["cursor"] = data["cursor"]
    for v in found:
        if v.get("video_views") and v.get("reach") == 0:  # seen, so 0 is "not in yet"
            del v["reach"]
    return {"videos": found[:limit]}


if __name__ == "__main__":
    mcp.run("stdio")
