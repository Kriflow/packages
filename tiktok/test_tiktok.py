"""The TikTok connector: both tools against a fake TikTok Social MCP server on a local port, and
the package installed through the real install path, refreshing a sign-in that has no client
secret. It never calls TikTok."""

import json
import threading
from collections.abc import Iterator
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
import tiktok as tt
from mcp.server.mcpserver.exceptions import ToolError

from kriflow_connectors import (
    MIGRATIONS,
    ConnectorError,
    Connectors,
    Credentials,
    McpTransport,
    SqliteStorage,
    read_manifest,
)
from kriflow_connectors import oauth as core_oauth
from kriflow_connectors.fake_oauth import FakeProvider
from kriflow_kernel import MIGRATIONS as KERNEL_MIGRATIONS
from kriflow_kernel.sqlite import connect, migrate

HERE = Path(__file__).parent
VERSION = read_manifest(HERE)["version"]


class FakeTikTok:
    """Answers each `tools/call` with the next of `bodies`, as JSON or as one SSE event."""

    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []
        self.sse = False
        self.calls: list[dict[str, Any]] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_POST(self) -> None:
                asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.headers["Authorization"] != "Bearer tok":
                    return self.send(401, "application/json", "{}")
                assert asked["method"] == "tools/call"
                fake.calls.append(asked["params"])
                content = [{"type": "text", "text": json.dumps(fake.bodies.pop(0))}]
                answer = {"jsonrpc": "2.0", "id": asked["id"], "result": {"content": content}}
                if fake.sse:
                    event = f"event: message\r\ndata: {json.dumps(answer)}\r\n\r\n"
                    return self.send(200, "text/event-stream", event)
                self.send(200, "application/json", json.dumps(answer))

            def send(self, status: int, kind: str, text: str) -> None:
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(text.encode())))
                self.end_headers()
                self.wfile.write(text.encode())

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)


@pytest.fixture
def tiktok(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeTikTok]:
    fake = FakeTikTok()
    threading.Thread(target=fake.server.serve_forever, daemon=True).start()
    monkeypatch.setattr(tt, "URL", f"http://127.0.0.1:{fake.server.server_address[1]}/mcp")
    monkeypatch.setenv("TIKTOK_ACCESS_TOKEN", "tok")
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


def ok(**data: Any) -> dict[str, Any]:
    return {"code": 0, "message": "OK", "data": data}


@pytest.mark.parametrize("sse", [False, True])
def test_the_account_is_read_from_a_json_or_an_sse_answer(tiktok: FakeTikTok, sse: bool) -> None:
    tiktok.sse = sse
    tiktok.bodies = [ok(username="owl.facts", display_name="Owl facts", followers_count=12)]
    assert tt.account() == {"handle": "@owl.facts", "name": "Owl facts", "followers": 12}
    assert tiktok.calls[0]["name"] == "account_user_get"


def test_videos_follow_the_cursor_and_leave_out_a_reach_not_in_yet(tiktok: FakeTikTok) -> None:
    first = {"item_id": "3", "video_views": 40, "reach": 0}
    second = {"item_id": "2", "video_views": 0, "reach": 0}
    third = {"item_id": "1", "video_views": 90, "reach": 70}
    pages = [
        ok(videos=[first, second], has_more=True, cursor=1700),
        ok(videos=[third], has_more=False, cursor=1600),
    ]
    tiktok.bodies = list(pages)
    assert tt.videos() == {"videos": [{"item_id": "3", "video_views": 40}, second, third]}
    assert [c["arguments"].get("cursor") for c in tiktok.calls] == [None, 1700]
    tiktok.bodies = list(pages)
    assert len(tt.videos(limit=1)["videos"]) == 1
    assert len(tiktok.calls) == 3  # enough on the first page, so the second is not asked for


def test_a_cursor_that_does_not_move_ends_the_list(tiktok: FakeTikTok) -> None:
    tiktok.bodies = [ok(videos=[], has_more=True, cursor=5)] * 3
    assert tt.videos() == {"videos": []}
    assert len(tiktok.calls) == 2


def test_a_code_other_than_0_fails_with_its_message(tiktok: FakeTikTok) -> None:
    tiktok.bodies = [{"code": 40002, "message": "Invalid field", "data": {}}]
    with pytest.raises(ToolError, match=r"Invalid field \(code 40002\)"):
        tt.account()


def test_a_refused_or_missing_token_is_an_auth_failure(
    tiktok: FakeTikTok, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TIKTOK_ACCESS_TOKEN", "old")
    with pytest.raises(ToolError, match="auth_failed") as refused:
        tt.account()
    assert core_oauth.is_auth_failure(str(refused.value))
    monkeypatch.delenv("TIKTOK_ACCESS_TOKEN")
    with pytest.raises(ToolError, match="auth_failed"):
        tt.videos()


def test_the_installed_package_refreshes_without_a_client_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "kriflow.db"
    with closing(connect(db)) as conn:
        migrate(conn, KERNEL_MIGRATIONS, MIGRATIONS)
    connectors = Connectors(SqliteStorage(db), McpTransport(), Credentials(tmp_path / ".env"), 0.05)
    connectors.packages.repo = HERE.parents[1]  # the core checkout the tests run in
    assert "tiktok" not in connectors.install_defaults()  # installed, off until a world enables it
    connectors.enable("w", "tiktok", VERSION)
    connectors.setups.put_value("tiktok", None, "tiktok_client_id", "app")
    signed_in = {"access_token": "old", "refresh_token": "rt", "expires_at": 0}
    connectors.setups.put_value("tiktok", "w", "tiktok", signed_in)
    package = connectors.find("w", "tiktok")
    assert package is not None

    post = httpx.post
    with FakeProvider() as provider:
        provider.client = ("app", None)  # type: ignore[assignment]  # no secret is sent
        provider.refresh_tokens.add("rt")

        def to_fake(url: str, **kwargs: Any) -> httpx.Response:
            assert url == f"{tt.URL}/oauth/tiktok/token"
            return post(f"{provider.url}/token", **kwargs)

        monkeypatch.setattr(core_oauth.httpx, "post", to_fake)
        env = connectors._env(package)
        assert env == {"TIKTOK_ACCESS_TOKEN": next(iter(provider.access_tokens))}

    # the real process starts and answers; a bad limit stops before TikTok is asked
    with pytest.raises(ConnectorError, match="greater than or equal to 1"):
        connectors.ask(package, "videos", {"limit": 0})


def test_the_sign_in_names_the_server_the_token_is_for() -> None:
    (field,) = read_manifest(HERE)["config"]
    url = httpx.URL(core_oauth.authorize_url(field, "id", "https://box.test/cb", "st", "v" * 43))
    assert url.params["resource"] == tt.URL
    assert url.params["code_challenge_method"] == "S256" and "scope" not in url.params
