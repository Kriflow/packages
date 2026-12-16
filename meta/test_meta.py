"""The Meta connector: its Sign-in finish (`signed_in`) and per-call account lookup against a fake
Graph API (httpx's MockTransport, no network), then the package installed through the real
install path, given to a world as a default and answering over stdio MCP in its sandbox."""

import json
import struct
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import httpx
import meta
import pytest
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
from kriflow_kernel import MIGRATIONS as KERNEL_MIGRATIONS
from kriflow_kernel.sqlite import connect, migrate
from kriflow_workflows import ConnectorRef
from kriflow_workflows.parse import parse_workflow
from kriflow_workflows.validate import validate

HERE = Path(__file__).parent
VERSION = read_manifest(HERE)["version"]
"""The version this folder releases, so a release never reddens its own tests."""


def page(n: int, instagram: bool = True) -> dict[str, Any]:
    linked = {"instagram_business_account": {"id": f"ig{n}"}} if instagram else {}
    return {"id": f"p{n}", "name": f"Page {n}", "access_token": f"page-tok-{n}", **linked}


class Killed(BaseException):
    """The connector process dying mid-call (a deploy): nothing in it catches this."""


class FakeMeta:
    """The Graph API: the long-lived exchange, `me/accounts` answering `pages`, `me` as the
    Page a Page token is for, an Instagram Reels container and the Page's Reels upload.
    `refused` answers every call with Meta's invalid-token error; `down` fails the Page's.
    `cut` kills the call at the first request to that path (`method path`), before Meta sees
    it or, with `cut_after`, after Meta answered it."""

    def __init__(
        self,
        pages: list[dict[str, Any]],
        refused: bool = False,
        statuses: list[dict[str, str]] | None = None,
        down: bool = False,
    ) -> None:
        self.pages = pages
        self.down = down
        self.broken: set[str] = set()  # paths that answer a server error
        self.video_status: dict[str, Any] = {"uploading_phase": {"status": "complete"}}
        self.refused = refused
        self.statuses = statuses or [{"status_code": "FINISHED"}]
        self.requests: list[httpx.Request] = []
        self.comment_error: dict[str, Any] | None = None  # Meta's error a comment answers
        self.cut, self.cut_after = "", False
        self.posted = "2099-01-01T00:00:00+0000"  # when the Reel captioned Owls was posted

    def __call__(self, request: httpx.Request) -> httpx.Response:
        cut = self.cut == f"{request.method} {request.url.path}"
        self.cut = "" if cut else self.cut
        if cut and not self.cut_after:
            raise Killed
        answer = self.answer(request)
        if cut:
            raise Killed
        return answer

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.endswith("/comments") and request.method == "POST":
            if self.comment_error:
                return httpx.Response(400, json={"error": self.comment_error})
            on = request.url.path.split("/")[-2]
            return httpx.Response(200, json={"id": f"{on}_cmt"})
        if self.refused:
            error = {"message": "Error validating access token", "type": "OAuthException"}
            return httpx.Response(400, json={"error": {**error, "code": 190}})
        path = request.url.path
        if path in self.broken:
            return httpx.Response(500, json={"error": {"message": "try later", "code": 2}})
        if path == "/v26.0/oauth/access_token":
            return httpx.Response(200, json={"access_token": "long-tok", "expires_in": 5183944})
        if path == "/v26.0/me/accounts":
            return httpx.Response(200, json={"data": self.pages})
        if path == "/v26.0/me":
            return httpx.Response(
                200, json={"id": "p1", "instagram_business_account": {"id": "ig1"}}
            )
        if path == "/v26.0/ig1/media" and request.method == "GET":  # the newest posts
            caption = "Owls\n\n#owls"
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "m0", "caption": "older", "timestamp": "2000-01-01T00:00:00+0000"},
                        {"id": "m1", "caption": caption, "timestamp": self.posted},
                    ]
                },
            )
        if path == "/v26.0/ig1/media":  # an Instagram Reels container, uploaded resumably
            uri = "https://rupload.facebook.com/ig-api-upload/v26.0/c1"
            return httpx.Response(200, json={"id": "c1", "uri": uri})
        if request.url.host == "rupload.facebook.com":
            return httpx.Response(200, json={"success": True, "message": "Upload successful."})
        if path == "/v26.0/c1":  # each status read answers the next status, the last one stays
            status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
            return httpx.Response(200, json={**status, "id": "c1"})
        if path == "/v26.0/ig1/media_publish":
            return httpx.Response(200, json={"id": "m1"})
        if path == "/v26.0/m1":
            return httpx.Response(200, json={"permalink": "https://www.instagram.com/reel/AbC/"})
        if path == "/v26.0/v1":
            return httpx.Response(200, json={"status": self.video_status, "id": "v1"})
        if path == "/v26.0/p1/video_reels":
            if self.down:
                return httpx.Response(500, json={"error": {"message": "try later", "code": 2}})
            if dict(parse_qsl(request.content.decode()))["upload_phase"] == "start":
                url = "https://rupload.facebook.com/video-upload/v26.0/v1"
                return httpx.Response(200, json={"video_id": "v1", "upload_url": url})
            return httpx.Response(200, json={"success": True})
        return httpx.Response(404, json={"error": {"message": "unknown path", "code": 803}})

    def http(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))


def sign_in(fake: FakeMeta, env: dict[str, str] | None = None) -> str:
    with fake.http() as http:
        return meta.page_token(http, env or {}, "short-tok", "app-id", "app-secret")


# signed_in: the long-lived exchange, then the Page to keep


def test_the_one_page_with_instagram_is_kept_after_the_long_lived_exchange() -> None:
    fake = FakeMeta([page(1, instagram=False), page(2)])
    assert sign_in(fake) == "page-tok-2"
    exchange, accounts = fake.requests
    assert exchange.method == "GET" and exchange.url.path == "/v26.0/oauth/access_token"
    assert dict(exchange.url.params) == {
        "grant_type": "fb_exchange_token",
        "client_id": "app-id",
        "client_secret": "app-secret",
        "fb_exchange_token": "short-tok",
    }
    assert accounts.url.params["fields"] == "id,name,access_token,instagram_business_account"
    assert accounts.headers["authorization"] == "OAuth long-tok"  # the long-lived token


@pytest.mark.parametrize("named", ["Page 3", "p3"])
def test_with_several_pages_the_page_setting_picks_one_by_name_or_id(named: str) -> None:
    assert sign_in(FakeMeta([page(1), page(2), page(3)]), {"META_PAGE": named}) == "page-tok-3"


def test_with_several_pages_and_no_setting_it_fails_naming_them() -> None:
    with pytest.raises(ToolError) as several:
        sign_in(FakeMeta([page(1), page(2), page(3, instagram=False)]))
    message = str(several.value)
    assert "2 Pages have a linked Instagram account: Page 1 (p1), Page 2 (p2)" in message
    assert "set the Facebook Page Setting" in message and "Page 3" not in message
    with pytest.raises(ToolError, match=r"no Page 'Page 9' among .*Page 1 \(p1\), Page 2 \(p2\)"):
        sign_in(FakeMeta([page(1), page(2)]), {"META_PAGE": "Page 9"})


def test_a_page_without_a_linked_instagram_account_is_refused() -> None:
    lonely = FakeMeta([page(1), page(2, instagram=False)])
    with pytest.raises(ToolError, match=r"the Page Page 2 \(p2\) has no linked Instagram account"):
        sign_in(lonely, {"META_PAGE": "p2"})
    with pytest.raises(ToolError, match=r"none of this account's Pages .*: Page 1 \(p1\)"):
        sign_in(FakeMeta([page(1, instagram=False)]))
    with pytest.raises(ToolError, match="manages no Page"):
        sign_in(FakeMeta([]))


def test_meta_refusing_the_token_is_an_auth_failure_that_never_shows_a_token() -> None:
    """The word the core reads to mark the account for sign-in again (oauth.is_auth_failure)."""
    with pytest.raises(ToolError) as refused:
        sign_in(FakeMeta([page(1)], refused=True))
    assert core_oauth.is_auth_failure(str(refused.value))
    assert "Error validating access token" in str(refused.value)
    assert "tok" not in str(refused.value).replace("token", "")
    with FakeMeta([page(1)], refused=True).http() as http:
        with pytest.raises(ToolError) as later:
            meta.account_of(http, {"META_ACCESS_TOKEN": "page-tok-1"})
    assert core_oauth.is_auth_failure(str(later.value))
    with FakeMeta([]).http() as http:
        with pytest.raises(ToolError) as unsigned:
            meta.account_of(http, {})
    assert core_oauth.is_auth_failure(str(unsigned.value))


def test_other_meta_errors_are_plain_tool_errors() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": {"message": "try later", "code": 2}})

    with httpx.Client(transport=httpx.MockTransport(down)) as http:
        with pytest.raises(ToolError, match=r"long-lived token failed \(500\): try later") as e:
            meta.page_token(http, {}, "short-tok", "app-id", "app-secret")
    assert not core_oauth.is_auth_failure(str(e.value))


# At each call: the Page and its Instagram account, read with the Page token


def test_each_call_reads_the_page_and_its_instagram_account_with_the_page_token() -> None:
    fake = FakeMeta([])
    with fake.http() as http:
        assert meta.account_of(http, {"META_ACCESS_TOKEN": "page-tok-1"}) == {
            "page": "p1",
            "instagram": "ig1",
        }
    (me,) = fake.requests
    assert me.url.path == "/v26.0/me" and me.url.params["fields"] == "id,instagram_business_account"
    assert me.headers["authorization"] == "OAuth page-tok-1"


# What goes out: the preview a gate shows

NOW = datetime(2026, 11, 3, 12, tzinfo=UTC)


def stage(**params: Any) -> dict[str, Any]:
    return {"calls": "meta", "input": "short.mp4", "params": {"platforms": ["instagram"], **params}}


def preview(
    config: dict[str, Any],
    metadata: dict[str, Any] | None = None,
    edits: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The preview of the stage, as the core asks for it."""
    inputs = [config["input"]] if config.get("input") else []
    args = {"inputs": inputs, "params": config["params"], "metadata": metadata, "edits": edits}
    return meta.preview_of(args, NOW)


def values(shown: dict[str, Any]) -> dict[str, Any]:
    return {f["key"]: f["value"] for f in shown["fields"]}


def test_the_preview_is_what_will_go_out() -> None:
    shown = preview(stage(title="Why owls turn", hashtags="#owls birds", cover_at=1.5))
    assert shown["problems"] == []
    assert [(f["key"], f["editable"]) for f in shown["fields"]] == [
        ("platforms", False),
        ("caption", True),
        ("hashtags", True),
        ("comment", True),
        ("visibility", False),
        ("schedule", False),
        ("trial", False),
        ("share_to_feed", False),
        ("cover_at", False),
        ("video", False),
    ]
    assert values(shown) == {
        "platforms": ["instagram"],
        "caption": "Why owls turn",  # the title, as there is no description
        "hashtags": "#owls #birds",
        "comment": "",
        "visibility": "public",
        "schedule": None,
        "trial": False,
        "share_to_feed": True,
        "cover_at": 1.5,
        "video": "short.mp4",
    }


def test_the_metadata_wins_over_params_and_the_gate_edits_the_caption_and_hashtags() -> None:
    metadata = {"title": "T", "description": "Its words", "hashtags": ["#a"], "tags": "x, y"}
    shown = values(preview(stage(description="d", hashtags="#b"), metadata=metadata))
    assert (shown["caption"], shown["hashtags"]) == ("Its words", "#a")
    assert "tags" not in shown  # Instagram has none
    edits = {"caption": "Edited", "hashtags": "#c #d", "visibility": "draft"}
    shown = values(preview(stage(), metadata=metadata, edits=edits))
    assert (shown["caption"], shown["hashtags"], shown["visibility"]) == (
        "Edited",
        "#c #d",
        "public",  # only editable fields take an edit
    )


@pytest.mark.parametrize(
    ("config", "problem"),
    [
        (stage(description="x" * 2_196, hashtags="#ab"), "the caption is 2201 characters"),
        (stage(hashtags=[f"t{n}" for n in range(31)]), "31 hashtags, at most 30"),
        (stage(description="#a " * 20, hashtags=[f"t{n}" for n in range(11)]), "31 hashtags"),
        (stage(hashtags=["two words"]), "not #two words"),
        (stage(hashtags="#owls! #fine"), "not #owls!"),
        (stage(description=" ".join(f"@u{n}" for n in range(21))), "21 @mentions, at most 20"),
        (stage(schedule="2026-11-04T09:00:00Z"), "Instagram cannot schedule a post"),
        (stage(visibility="draft"), "Instagram has no drafts"),
    ],
)
def test_the_preview_names_every_instagram_problem(config: dict[str, Any], problem: str) -> None:
    problems = preview(config)["problems"]
    assert any(p.startswith("Instagram: ") and problem in p for p in problems), problems


@pytest.mark.parametrize(
    ("config", "problem"),
    [
        ({**stage(), "input": None}, "needs an input"),
        (stage(platforms=["tiktok"]), "platforms are instagram and facebook, got tiktok"),
        (stage(visibility="unlisted"), "visibility is one of public, draft"),
        (stage(trial="yes"), "trial is true or false"),
        (stage(cover_at=-1), "cover_at is a number of seconds"),
        (stage(schedule="next tuesday"), "not an ISO 8601 time"),
    ],
)
def test_the_preview_names_every_other_problem(config: dict[str, Any], problem: str) -> None:
    assert any(problem in p for p in preview(config)["problems"])


def test_twenty_mentions_and_thirty_hashtags_pass() -> None:
    mentions = " ".join(f"@u{n}" for n in range(20)) + " mail@example.com"
    config = stage(description=mentions, hashtags=[f"t{n}" for n in range(30)])
    assert preview(config)["problems"] == []


# Instagram publish: container, upload, wait, publish


@pytest.fixture
def video(tmp_path: Path) -> Path:
    path = tmp_path / "short.mp4"
    path.write_bytes(b"\x00video")
    return path


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(meta, "POLL_SECONDS", 0)


def post(fake: FakeMeta, video: Path, **params: Any) -> dict[str, Any]:
    """Publish the values a gate confirmed for `stage(**params)`."""
    fields = values(preview(stage(**params)))
    with fake.http() as http:
        return meta.publish_fields(http, {"META_ACCESS_TOKEN": "page-tok-1"}, fields, str(video))


def test_a_reel_is_created_uploaded_waited_for_and_published_in_order(video: Path) -> None:
    fake = FakeMeta([], statuses=[{"status_code": "IN_PROGRESS"}, {"status_code": "FINISHED"}])
    out = post(fake, video, description="Why owls turn.", hashtags="#owls")
    assert out == {
        "status": "published",
        "links": {"instagram": "https://www.instagram.com/reel/AbC/"},
        "id": "m1",
        "failed": {},
        "public": True,
    }
    assert [(r.method, r.url.host, r.url.path) for r in fake.requests] == [
        ("GET", "graph.facebook.com", "/v26.0/me"),
        ("POST", "graph.facebook.com", "/v26.0/ig1/media"),
        ("POST", "rupload.facebook.com", "/ig-api-upload/v26.0/c1"),
        ("GET", "graph.facebook.com", "/v26.0/c1"),
        ("GET", "graph.facebook.com", "/v26.0/c1"),
        ("POST", "graph.facebook.com", "/v26.0/ig1/media_publish"),
        ("GET", "graph.facebook.com", "/v26.0/m1"),
    ]
    assert all(r.headers["authorization"] == "OAuth page-tok-1" for r in fake.requests)
    _, container, upload, status, _, published, link = fake.requests
    assert dict(parse_qsl(container.content.decode())) == {
        "media_type": "REELS",
        "upload_type": "resumable",
        "caption": "Why owls turn.\n\n#owls",
        "share_to_feed": "true",
    }
    assert (upload.headers["offset"], upload.headers["file_size"]) == ("0", "6")
    assert upload.content == b"\x00video"  # the file itself, no public URL
    assert status.url.params["fields"] == "status_code"
    assert dict(parse_qsl(published.content.decode())) == {"creation_id": "c1"}
    assert link.url.params["fields"] == "permalink"


def test_trial_share_to_feed_and_the_cover_go_to_the_container_as_given(video: Path) -> None:
    fake = FakeMeta([])
    post(fake, video, title="T", trial=True, share_to_feed=False, cover_at=2.5)
    form = dict(parse_qsl(fake.requests[1].content.decode()))
    assert (form["caption"], form["share_to_feed"], form["thumb_offset"]) == ("T", "false", "2500")
    assert json.loads(form["trial_params"]) == {"graduation_strategy": "MANUAL"}


@pytest.mark.parametrize("state", ["ERROR", "EXPIRED"])
def test_a_container_that_fails_processing_reports_a_clear_error(video: Path, state: str) -> None:
    fake = FakeMeta([], statuses=[{"status_code": state, "status": "Error: unsupported codec"}])
    with pytest.raises(ToolError) as failed:
        post(fake, video, title="T")
    assert str(failed.value) == (
        f"instagram: Instagram could not process the video ({state}): Error: unsupported codec"
    )
    assert not any(r.url.path.endswith("/media_publish") for r in fake.requests)


def test_a_container_still_processing_gives_up_after_its_tries(
    video: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(meta, "POLL_TRIES", 3)
    fake = FakeMeta([], statuses=[{"status_code": "IN_PROGRESS"}])
    with pytest.raises(ToolError, match="still processing the video"):
        post(fake, video, title="T")
    assert sum(r.url.path == "/v26.0/c1" for r in fake.requests) == 3


def test_publish_errors_are_tool_errors_and_a_refused_token_an_auth_failure(
    video: Path, tmp_path: Path
) -> None:
    with pytest.raises(ToolError, match="gone.mp4 does not exist"):
        post(FakeMeta([]), tmp_path / "gone.mp4", title="T")
    with pytest.raises(ToolError) as refused:
        post(FakeMeta([], refused=True), video, title="T")
    assert core_oauth.is_auth_failure(str(refused.value))


# The Facebook Page: preview problems, then start, upload, finish


def mp4(path: Path, seconds: float, version: int = 0) -> Path:
    """A file with just the boxes that hold an MP4's length: ftyp, then moov/mvhd."""
    if version == 1:
        mvhd = struct.pack(">B3xQQIQ", 1, 0, 0, 1000, round(seconds * 1000))
    else:
        mvhd = struct.pack(">B3xIIII", 0, 0, 0, 1000, round(seconds * 1000))
    mvhd = struct.pack(">I4s", 8 + len(mvhd) + 80, b"mvhd") + mvhd + bytes(80)
    moov = struct.pack(">I4s", 8 + len(mvhd), b"moov") + mvhd
    path.write_bytes(struct.pack(">I4s8x", 16, b"ftyp") + moov)
    return path


@pytest.mark.parametrize("version", [0, 1])
def test_the_length_of_an_mp4_is_read_from_its_header(tmp_path: Path, version: int) -> None:
    assert meta.seconds_of(mp4(tmp_path / "a.mp4", 91.5, version)) == 91.5
    (tmp_path / "raw.bin").write_bytes(b"\x00video")
    assert meta.seconds_of(tmp_path / "raw.bin") is None


def test_platforms_default_to_both() -> None:
    config = {"calls": "meta", "input": "short.mp4", "params": {"title": "T"}}
    shown = preview(config)
    assert (shown["problems"], values(shown)["platforms"]) == ([], ["instagram", "facebook"])


SOON = (NOW + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
LATER = (NOW + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.mark.parametrize(
    ("params", "problem"),
    [
        ({"schedule": "2026-11-02T09:00:00Z"}, "the schedule 2026-11-02T09:00:00Z has already"),
        ({"schedule": SOON}, f"the schedule {SOON} is not 10 minutes to 29 days ahead"),
        ({"schedule": LATER}, "is not 10 minutes to 29 days ahead"),
        ({"schedule": "+1d 09:00", "visibility": "draft"}, "a draft cannot be scheduled"),
    ],
)
def test_the_preview_names_every_facebook_problem(params: dict[str, Any], problem: str) -> None:
    problems = preview(stage(platforms=["facebook"], **params))["problems"]
    assert any(p.startswith("Facebook: ") and problem in p for p in problems), problems


def test_a_facebook_draft_or_schedule_in_its_window_is_no_problem() -> None:
    for params in ({"visibility": "draft"}, {"schedule": "+1d 09:00"}, {"schedule": "13:00"}):
        assert preview(stage(platforms=["facebook"], **params))["problems"] == []
    both = preview(stage(platforms=["instagram", "facebook"], schedule="+1d 09:00"))["problems"]
    assert both == ["Instagram: Instagram cannot schedule a post; remove the schedule"]


def test_a_video_over_90_seconds_is_a_problem_for_facebook_only(tmp_path: Path) -> None:
    long = str(mp4(tmp_path / "long.mp4", 91))
    both = {**stage(platforms=["instagram", "facebook"]), "input": long}
    assert preview(both)["problems"] == [
        "Facebook: the video is 91 seconds, a Facebook Reel is at most 90"
    ]
    assert preview({**stage(), "input": long})["problems"] == []
    short = str(mp4(tmp_path / "short.mp4", 90))
    assert preview({**both, "input": short})["problems"] == []


def test_publish_to_both_posts_on_each_platform_and_answers_both_links(video: Path) -> None:
    fake = FakeMeta([])
    out = post(fake, video, platforms=["instagram", "facebook"], title="Owls", hashtags="#owls")
    assert out == {
        "status": "published",
        "links": {
            "instagram": "https://www.instagram.com/reel/AbC/",
            "facebook": "https://www.facebook.com/reel/v1",
        },
        "id": "m1",
        "failed": {},
        "public": True,
    }
    facebook = [r for r in fake.requests if "video" in r.url.path]
    assert [(r.method, r.url.host, r.url.path) for r in facebook] == [
        ("POST", "graph.facebook.com", "/v26.0/p1/video_reels"),
        ("POST", "rupload.facebook.com", "/video-upload/v26.0/v1"),
        ("POST", "graph.facebook.com", "/v26.0/p1/video_reels"),
    ]
    start, upload, finish = facebook
    assert all(r.headers["authorization"] == "OAuth page-tok-1" for r in facebook)
    assert dict(parse_qsl(start.content.decode())) == {"upload_phase": "start"}
    assert (upload.headers["offset"], upload.headers["file_size"]) == ("0", "6")
    assert upload.content == b"\x00video"
    assert dict(parse_qsl(finish.content.decode())) == {
        "upload_phase": "finish",
        "video_id": "v1",
        "video_state": "PUBLISHED",
        "description": "Owls\n\n#owls",
    }


def test_draft_and_scheduled_states_reach_facebook_as_asked(video: Path) -> None:
    fake = FakeMeta([])
    out = post(fake, video, platforms=["facebook"], title="T", visibility="draft")
    assert (out["status"], out["links"], out["id"]) == (
        "published",
        {"facebook": "https://www.facebook.com/reel/v1"},
        "v1",
    )
    assert out["public"] is False and "scheduled_for" not in out  # a draft only admins see
    assert dict(parse_qsl(fake.requests[-1].content.decode()))["video_state"] == "DRAFT"
    fake = FakeMeta([])
    out = post(fake, video, platforms=["facebook"], title="T", schedule="+1d 09:00")
    finish = dict(parse_qsl(fake.requests[-1].content.decode()))
    assert (out["status"], out["public"]) == ("scheduled", True)
    assert out["scheduled_for"] == "2026-11-04T09:00:00Z"
    assert finish["video_state"] == "SCHEDULED"
    assert finish["scheduled_publish_time"] == str(
        int(datetime(2026, 11, 4, 9, tzinfo=UTC).timestamp())
    )


def test_a_long_video_still_posts_to_instagram_and_fails_on_facebook(tmp_path: Path) -> None:
    long = mp4(tmp_path / "long.mp4", 91)
    out = post(FakeMeta([]), long, platforms=["instagram", "facebook"], title="T")
    assert out["links"] == {"instagram": "https://www.instagram.com/reel/AbC/"}
    assert out["failed"] == {"facebook": "the video is 91 seconds, a Facebook Reel is at most 90"}
    fake = FakeMeta([])
    assert post(fake, long, title="T")["links"] == {
        "instagram": "https://www.instagram.com/reel/AbC/"
    }


def test_one_platform_failing_still_answers_the_others_link(video: Path) -> None:
    out = post(FakeMeta([], down=True), video, platforms=["instagram", "facebook"], title="T")
    assert out["links"] == {"instagram": "https://www.instagram.com/reel/AbC/"}
    assert out["failed"] == {"facebook": "posting the Reel to the Page failed (500): try later"}
    broken = FakeMeta([], statuses=[{"status_code": "ERROR"}])
    out = post(broken, video, platforms=["instagram", "facebook"], title="T")
    assert out["links"] == {"facebook": "https://www.facebook.com/reel/v1"}
    assert out["failed"] == {"instagram": "Instagram could not process the video (ERROR)"}
    assert out["id"] == "v1"
    with pytest.raises(ToolError, match="^facebook: posting the Reel"):
        post(FakeMeta([], down=True), video, platforms=["facebook"], title="T")


# The comment posted after publish


def comments_sent(fake: FakeMeta) -> list[tuple[str, dict[str, str]]]:
    return [
        (r.url.path, dict(parse_qsl(r.content.decode())))
        for r in fake.requests
        if r.url.path.endswith("/comments")
    ]


def test_the_comment_comes_from_params_metadata_or_the_gate() -> None:
    assert values(preview(stage(comment="Name it")))["comment"] == "Name it"
    shown = values(preview(stage(comment="p"), metadata={"comment": "From the script"}))
    assert shown["comment"] == "From the script"
    assert values(preview(stage(), edits={"comment": "Edited"}))["comment"] == "Edited"


def test_a_comment_is_posted_on_each_platforms_post(video: Path) -> None:
    fake = FakeMeta([])
    both = ["instagram", "facebook"]
    out = post(fake, video, platforms=both, title="Owls", comment="Wrong answers only")
    assert out["comments"] == {"instagram": "m1_cmt", "facebook": "v1_cmt"}
    assert out["comment_failed"] == {}
    assert comments_sent(fake) == [
        ("/v26.0/m1/comments", {"message": "Wrong answers only"}),
        ("/v26.0/v1/comments", {"message": "Wrong answers only"}),
    ]
    sent = [r for r in fake.requests if r.url.path.endswith("/comments")]
    assert all(r.headers["authorization"] == "OAuth page-tok-1" for r in sent)


def test_without_a_comment_nothing_is_commented(video: Path) -> None:
    fake = FakeMeta([])
    out = post(fake, video, title="Owls", comment=" ")
    assert "comments" not in out and "comment_failed" not in out
    assert comments_sent(fake) == []


def test_a_sign_in_without_the_comment_permission_says_to_sign_in_again(video: Path) -> None:
    fake = FakeMeta([])
    fake.comment_error = {
        "message": "(#10) Application does not have permission for this action",
        "type": "OAuthException",
        "code": 10,
    }
    out = post(fake, video, title="Owls", comment="Hi")
    assert out["links"] == {"instagram": "https://www.instagram.com/reel/AbC/"}  # the post stands
    failed = out["comment_failed"]["instagram"]
    assert "sign in to Meta again" in failed and "instagram_manage_comments" in failed
    assert not core_oauth.is_auth_failure(failed)
    assert out["comments"] == {}


def test_any_other_comment_failure_is_recorded_beside_the_post(video: Path) -> None:
    fake = FakeMeta([])
    fake.comment_error = {"message": "try later", "code": 2}
    out = post(fake, video, platforms=["facebook"], title="Owls", comment="Hi")
    assert out["links"] == {"facebook": "https://www.facebook.com/reel/v1"}
    assert out["comment_failed"] == {"facebook": "posting the comment failed (400): try later"}


# Retries: the record in the stage's folder, named after the Idempotency Key


def retried(fake: FakeMeta, video: Path, key: str, **params: Any) -> dict[str, Any]:
    """Publish as the stage `post` of run `r` does, its input another stage's file."""
    fields = values(preview(stage(title="Owls", hashtags="#owls", **params)))
    with fake.http() as http:
        env = {"META_ACCESS_TOKEN": "page-tok-1"}
        return meta.publish_fields(http, env, fields, str(video), key)


@pytest.fixture
def run_video(tmp_path: Path) -> Path:
    (tmp_path / "runs" / "r" / "post").mkdir(parents=True)  # the core makes the stage's folder
    path = tmp_path / "runs" / "r" / "render" / "artifacts" / "short.mp4"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\x00video")
    return path


def calls(fake: FakeMeta) -> list[tuple[str, str]]:
    return [(r.method, r.url.path) for r in fake.requests]


@pytest.mark.parametrize("state", ["FINISHED", "PUBLISHED"])
def test_a_retry_after_instagrams_upload_publishes_the_same_container(
    run_video: Path, state: str
) -> None:
    fake = FakeMeta([])
    fake.broken = {"/v26.0/ig1/media_publish"}
    with pytest.raises(ToolError, match="publishing the Reel failed"):
        retried(fake, run_video, "post")
    record = run_video.parents[2] / "post" / "meta-post.json"
    assert json.loads(record.read_text())["instagram"] == {"container": "c1"}
    fake.broken, fake.requests, fake.statuses = set(), [], [{"status_code": state}]
    out = retried(fake, run_video, "post")
    assert out["links"] == {"instagram": "https://www.instagram.com/reel/AbC/"}
    assert not any(r.url.host == "rupload.facebook.com" for r in fake.requests)  # nothing uploaded
    assert ("POST", "/v26.0/ig1/media") not in calls(fake)
    if state == "FINISHED":  # the same container, published now
        (published,) = [r for r in fake.requests if r.url.path.endswith("/media_publish")]
        assert dict(parse_qsl(published.content.decode())) == {"creation_id": "c1"}
    else:  # Meta published it before failing: found by its caption, not published again
        assert ("POST", "/v26.0/ig1/media_publish") not in calls(fake)
    fake.requests = []
    assert retried(fake, run_video, "post")["links"] == out["links"]
    assert calls(fake) == [("GET", "/v26.0/me")]  # a finished post is answered as recorded


def test_a_retry_after_facebooks_start_finishes_or_returns_the_same_video(
    run_video: Path,
) -> None:
    fake = FakeMeta([])
    fake.broken = {"/video-upload/v26.0/v1"}
    with pytest.raises(ToolError, match="uploading the video failed"):
        retried(fake, run_video, "post", platforms=["facebook"])
    fake.broken, fake.requests = set(), []
    fake.video_status = {"uploading_phase": {"status": "not_started"}}
    out = retried(fake, run_video, "post", platforms=["facebook"])
    assert out["links"] == {"facebook": "https://www.facebook.com/reel/v1"}
    assert calls(fake) == [
        ("GET", "/v26.0/me"),
        ("GET", "/v26.0/v1"),  # its status: the upload never completed
        ("POST", "/video-upload/v26.0/v1"),
        ("POST", "/v26.0/p1/video_reels"),
    ]
    assert dict(parse_qsl(fake.requests[-1].content.decode()))["upload_phase"] == "finish"
    # Meta finished it but the answer was lost: the same video is answered, nothing posted
    record = run_video.parents[2] / "post" / "meta-post.json"
    record.write_text(json.dumps({**json.loads(record.read_text()), "facebook": {"video": "v1"}}))
    fake.requests = []
    fake.video_status = {"publishing_phase": {"status": "complete"}}
    assert retried(fake, run_video, "post", platforms=["facebook"])["links"] == out["links"]
    assert calls(fake) == [("GET", "/v26.0/me"), ("GET", "/v26.0/v1")]


def test_a_retry_after_instagram_posted_and_facebook_failed_redoes_only_facebook(
    run_video: Path,
) -> None:
    fake = FakeMeta([], down=True)
    both = ["instagram", "facebook"]
    out = retried(fake, run_video, "post", platforms=both)
    assert list(out["failed"]) == ["facebook"]
    fake.down, fake.requests = False, []
    out = retried(fake, run_video, "post", platforms=both)
    assert (out["links"], out["failed"], out["id"]) == (
        {
            "instagram": "https://www.instagram.com/reel/AbC/",
            "facebook": "https://www.facebook.com/reel/v1",
        },
        {},
        "m1",
    )
    assert not any("ig1" in r.url.path or "c1" in r.url.path for r in fake.requests)
    assert calls(fake).count(("POST", "/v26.0/p1/video_reels")) == 2  # start and finish


def test_a_retry_does_not_comment_twice(run_video: Path) -> None:
    fake = FakeMeta([], down=True)
    both = ["instagram", "facebook"]
    out = retried(fake, run_video, "post", platforms=both, comment="Hi")
    assert (out["comments"], list(out["failed"])) == ({"instagram": "m1_cmt"}, ["facebook"])
    fake.down, fake.requests = False, []
    out = retried(fake, run_video, "post", platforms=both, comment="Hi")
    assert out["comments"] == {"instagram": "m1_cmt", "facebook": "v1_cmt"}
    assert comments_sent(fake) == [("/v26.0/v1/comments", {"message": "Hi"})]


def test_a_fresh_stage_never_reads_another_stages_record(run_video: Path) -> None:
    retried(FakeMeta([]), run_video, "post")
    fake = FakeMeta([])
    retried(fake, run_video, "post.1")  # the stage visited again: a new key
    assert ("POST", "/v26.0/ig1/media") in calls(fake)
    folder = run_video.parents[2] / "post"
    assert sorted(p.name for p in folder.iterdir()) == ["meta-post.1.json", "meta-post.json"]


def cut_then_resumed(fake: FakeMeta, video: Path, **params: Any) -> dict[str, Any]:
    """Publish under the stage's key until the cut kills the call, then call again."""
    with pytest.raises(Killed):
        retried(fake, video, "post", **params)
    return retried(fake, video, "post", **params)


def posts(fake: FakeMeta) -> dict[str, int]:
    """How many Reels each Platform was asked to publish."""
    finishes = [
        r
        for r in fake.requests
        if r.url.path == "/v26.0/p1/video_reels"
        and dict(parse_qsl(r.content.decode()))["upload_phase"] == "finish"
    ]
    published = [r for r in fake.requests if r.url.path.endswith("/media_publish")]
    return {"instagram": len(published), "facebook": len(finishes)}


def test_a_reel_published_just_before_the_cut_is_found_not_posted_again(run_video: Path) -> None:
    fake = FakeMeta([])
    fake.cut, fake.cut_after = "POST /v26.0/ig1/media_publish", True  # its answer never came
    fake.statuses = [{"status_code": "FINISHED"}, {"status_code": "PUBLISHED"}]
    out = cut_then_resumed(fake, run_video)
    assert (out["links"], out["already_posted"]) == (
        {"instagram": "https://www.instagram.com/reel/AbC/"},
        True,
    )
    assert posts(fake)["instagram"] == 1


def test_the_caption_is_only_a_hint_an_older_post_with_it_is_not_the_one(run_video: Path) -> None:
    fake = FakeMeta([])
    fake.cut, fake.cut_after = "POST /v26.0/ig1/media_publish", True
    fake.statuses = [{"status_code": "FINISHED"}, {"status_code": "PUBLISHED"}]
    fake.posted = "2000-01-02T00:00:00+0000"  # before the first try began
    with pytest.raises(ToolError, match="unsure: Instagram published the Reel, but no post"):
        cut_then_resumed(fake, run_video)
    assert posts(fake)["instagram"] == 1


def test_a_facebook_reel_cut_between_upload_and_finish_is_finished_on_the_same_video(
    run_video: Path,
) -> None:
    fake = FakeMeta([])
    fake.cut, fake.cut_after = "POST /video-upload/v26.0/v1", True  # the file arrived
    out = cut_then_resumed(fake, run_video, platforms=["facebook"])
    assert out["links"] == {"facebook": "https://www.facebook.com/reel/v1"}
    assert "already_posted" not in out and posts(fake) == {"instagram": 0, "facebook": 1}
    starts = [r for r in fake.requests if r.url.path == "/v26.0/p1/video_reels"]
    assert len(starts) == 2  # one start, one finish: never a second video


def test_a_cut_between_the_two_platforms_posts_each_once(run_video: Path) -> None:
    fake = FakeMeta([])
    fake.cut = "POST /v26.0/p1/video_reels"  # Instagram is out; Facebook never started
    out = cut_then_resumed(fake, run_video, platforms=["instagram", "facebook"])
    assert set(out["links"]) == {"instagram", "facebook"} and "already_posted" not in out
    assert posts(fake) == {"instagram": 1, "facebook": 1}


def test_a_check_meta_refuses_during_a_resume_is_unsure_never_posted_blind(run_video: Path) -> None:
    fake = FakeMeta([])
    fake.cut = "POST /v26.0/ig1/media_publish"
    with pytest.raises(Killed):
        retried(fake, run_video, "post")
    fake.broken = {"/v26.0/c1"}  # the recorded container cannot be read
    with pytest.raises(ToolError, match="^instagram: unsure: waiting for the Reel failed"):
        retried(fake, run_video, "post")
    assert posts(fake)["instagram"] == 0


def test_a_changed_file_or_a_broken_record_is_unsure(run_video: Path) -> None:
    fake = FakeMeta([])
    fake.cut = "POST /v26.0/ig1/media_publish"
    with pytest.raises(Killed):
        retried(fake, run_video, "post")
    record = run_video.parents[2] / "post" / "meta-post.json"
    kept = record.read_text()
    assert json.loads(kept)["fingerprint"].endswith(":r:post")  # written before the upload
    run_video.write_bytes(b"another cut")
    with pytest.raises(ToolError, match="^unsure: the video is not the one"):
        retried(fake, run_video, "post")
    record.write_text(kept[: len(kept) // 2])  # cut mid-write by an older writer
    with pytest.raises(ToolError, match="^unsure: the Publish Record meta-post.json"):
        retried(fake, run_video, "post")
    assert posts(fake)["instagram"] == 0


def test_without_a_run_folder_nothing_is_recorded(video: Path, tmp_path: Path) -> None:
    retried(FakeMeta([]), video, "post")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["short.mp4"]


# The Manifest, and the package installed as Kriflow does at startup


# outcomes: views per Platform, for every post with an Instagram or Facebook link


IG_METRICS = "views,reach,ig_reels_avg_watch_time"
REEL = {"instagram_reach": 6, "instagram_avg_watch_seconds": 8.25}


UNPERMITTED = {
    "message": "(#10) Application does not have permission for this action",
    "type": "OAuthException",
    "code": 10,
}


def insights(gone: tuple[str, ...] = (), unpermitted: tuple[str, ...] = ()) -> Any:
    """The Graph API's reads for Outcomes: `me`, the Instagram account's media in pages of two,
    and views of each media and Reel; `gone` answers Meta's error for that media or Reel, and
    each Platform in `unpermitted` its permission error for every insights read."""
    media = [
        {"id": "m1", "permalink": "https://www.instagram.com/reel/AbC/"},
        {"id": "m2", "permalink": "https://www.instagram.com/p/Xy_z/"},
        {"id": "m3", "permalink": "https://www.instagram.com/reel/Old/"},
    ]
    seen: list[httpx.Request] = []

    def graph(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path, q = request.url.path.removeprefix("/v26.0/"), request.url.params
        if path == "me":
            return httpx.Response(
                200, json={"id": "p1", "instagram_business_account": {"id": "ig1"}}
            )
        if path == "ig1/media":
            start = int(q.get("after") or 0)
            more = {"cursors": {"after": str(start + 2)}, "next": "x"} if start + 2 < 3 else {}
            return httpx.Response(200, json={"data": media[start : start + 2], "paging": more})
        thing = path.split("/")[0]
        platform = "facebook" if path.endswith("/video_insights") else "instagram"
        if path.endswith("insights") and platform in unpermitted:
            return httpx.Response(403, json={"error": UNPERMITTED})
        if thing in gone:
            # Meta types nearly every error OAuthException, a missing field included
            gone_error = {"message": "(#100) Tried accessing nonexisting field (video_insights)"}
            error = {**gone_error, "type": "OAuthException", "code": 100}
            return httpx.Response(400, json={"error": error})
        if path.endswith("/insights") and q["metric"] == IG_METRICS:
            if thing == "m2":  # a photo post: Meta refuses the Reels-only metrics
                bad = {"message": "bad metric", "type": "OAuthException", "code": 100}
                return httpx.Response(400, json={"error": bad})
            views = {"name": "views", "values": [{"value": {"m1": 7, "m3": 1}[thing]}]}
            reach = {"name": "reach", "values": [{"value": 6}]}
            watch = {"name": "ig_reels_avg_watch_time", "values": [{"value": 8250}]}
            return httpx.Response(200, json={"data": [views, reach, watch]})
        if path.endswith("/insights") and q["metric"] == "views":
            views = {"name": "views", "values": [{"value": {"m1": 7, "m2": 5, "m3": 1}[thing]}]}
            return httpx.Response(200, json={"data": [views]})
        if path.endswith("/video_insights") and q["metric"] == "fb_reels_total_plays":
            plays = {"name": "fb_reels_total_plays", "values": [{"value": 4}]}
            return httpx.Response(200, json={"data": [plays]})
        return httpx.Response(404, json={"error": {"message": "unknown path", "code": 803}})

    graph.seen = seen  # type: ignore[attr-defined]
    return graph


BOTH = {
    "connector": "meta",
    "id": "m1",
    "links": {
        "instagram": "https://www.instagram.com/reel/AbC/",
        "facebook": "https://www.facebook.com/reel/v1",
    },
}


def outcomes(
    posts: list[dict[str, Any]], gone: tuple[str, ...] = (), unpermitted: tuple[str, ...] = ()
) -> dict[str, Any]:
    with httpx.Client(transport=httpx.MockTransport(insights(gone, unpermitted))) as http:
        return meta.outcomes_of(http, {"META_ACCESS_TOKEN": "page-tok"}, posts)


def test_a_post_without_reels_retention_still_answers_its_views() -> None:
    photo = {**BOTH, "id": "m2", "links": {"instagram": "https://www.instagram.com/p/Xy_z/"}}
    assert outcomes([photo]) == {"m2": {"views": 5, "instagram_views": 5}}


def test_outcomes_answer_views_per_platform_and_their_sum() -> None:
    facebook_only = {
        "connector": "meta",
        "id": "v2",
        "links": {"facebook": "https://www.facebook.com/reel/v2"},
    }
    instagram_only = {**BOTH, "id": "m3", "links": {"instagram": "https://instagram.com/reel/Old"}}
    assert outcomes([BOTH, facebook_only, instagram_only]) == {
        "m1": {"views": 11, "instagram_views": 7, "facebook_views": 4, **REEL},
        "v2": {"views": 4, "facebook_views": 4},
        # found on the media list's second page
        "m3": {"views": 1, "instagram_views": 1, **REEL},
    }


def test_outcomes_claim_other_connectors_posts_with_instagram_or_facebook_links() -> None:
    posts = [
        {
            "connector": "upload_post",
            "id": "job_1",
            "links": {
                "instagram": "https://www.instagram.com/p/Xy_z/",
                "tiktok": "https://www.tiktok.com/@me/video/1",
            },
        },
        {"connector": "youtube", "id": "yt1", "links": {"youtube": "https://youtu.be/abc123"}},
        {"connector": "upload_post", "id": "job_2", "links": {}},
        {"connector": "clicks", "id": "p1", "links": "not a map"},
        {  # not the world's Instagram account: its media list has no such post
            "connector": "upload_post",
            "id": "job_3",
            "links": {"instagram": "https://www.instagram.com/reel/Unknown/"},
        },
    ]
    assert outcomes(posts) == {"job_1": {"views": 5, "instagram_views": 5}}
    graph = insights()
    with httpx.Client(transport=httpx.MockTransport(graph)) as http:
        assert meta.outcomes_of(http, {}, posts[1:4]) == {}  # nothing to ask Meta
    assert graph.seen == []


def test_meta_failing_for_one_post_leaves_the_others() -> None:
    other = {**BOTH, "id": "m2", "links": {"instagram": "https://www.instagram.com/p/Xy_z/"}}
    assert outcomes([BOTH, other], gone=("m1",)) == {
        "m1": {"views": 4, "facebook_views": 4},
        "m2": {"views": 5, "instagram_views": 5},
    }
    assert outcomes([BOTH, other], gone=("m1", "v1")) == {"m2": {"views": 5, "instagram_views": 5}}


def test_a_missing_insights_permission_is_a_notice_and_the_other_platform_still_counts() -> None:
    reel = {**BOTH, "id": "m3", "links": {"instagram": "https://instagram.com/reel/Old"}}
    graph = insights(unpermitted=("instagram",))
    with httpx.Client(transport=httpx.MockTransport(graph)) as http:
        answer = meta.outcomes_of(http, {"META_ACCESS_TOKEN": "page-tok"}, [BOTH, reel])
    notice = answer.pop(meta.NOTICE)
    assert "instagram_manage_insights" in notice and "sign in to Meta again" in notice
    assert "read_insights" not in notice
    assert answer == {"m1": {"views": 4, "facebook_views": 4}}
    # the first refusal skips Instagram's insights for the rest of the pass
    assert sum(r.url.path.endswith("/insights") for r in graph.seen) == 1

    answer = outcomes([BOTH], unpermitted=("facebook",))
    assert "read_insights" in answer.pop(meta.NOTICE)
    assert answer == {"m1": {"views": 7, "instagram_views": 7, **REEL}}

    answer = outcomes([BOTH], unpermitted=("instagram", "facebook"))
    assert answer.keys() == {meta.NOTICE}
    assert "instagram_manage_insights" in answer[meta.NOTICE]
    assert "read_insights" in answer[meta.NOTICE]


def test_outcomes_with_a_refused_token_are_an_auth_failure() -> None:
    with FakeMeta([page(1)], refused=True).http() as http, pytest.raises(ToolError) as refused:
        meta.outcomes_of(http, {"META_ACCESS_TOKEN": "page-tok"}, [BOTH])
    assert str(refused.value).startswith("auth_failed")


# comments: read one Instagram media's comments, reply to one


def said(n: int, parent: str | None = None) -> dict[str, Any]:
    """Comment `c<n>` as Meta answers it: its author under `from`, a reply with `parent_id`."""
    c = {
        "id": f"c{n}",
        "from": {"id": f"u{n}", "username": f"fan{n}"},
        "username": f"fan{n}",
        "text": f"comment {n}",
        "timestamp": f"2026-11-2{n}T10:00:00+0000",
        "like_count": n,
    }
    return c | ({"parent_id": parent} if parent else {})


def thread(refused: dict[str, Any] | None = None) -> Any:
    """The Graph API's comments of media m1, newest first, a page of two and one more; c3 has
    two replies, the second past its first page. `refused` is Meta's error every call answers."""
    seen: list[httpx.Request] = []

    def graph(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path, q = request.url.path.removeprefix("/v26.0/"), request.url.params
        if refused:
            return httpx.Response(403, json={"error": refused})
        if path == "me":
            return httpx.Response(
                200, json={"id": "p1", "instagram_business_account": {"id": "ig1"}}
            )
        if path == "ig1/media":
            media = [{"id": "m1", "permalink": "https://www.instagram.com/reel/AbC/"}]
            return httpx.Response(200, json={"data": media})
        if path == "m1/comments":
            c3 = said(3)
            if "replies" in q["fields"]:
                more = {"cursors": {"after": "r1"}, "next": "x"}
                c3["replies"] = {"data": [said(5, "c3")], "paging": more}
            if q.get("after") == "p2":
                return httpx.Response(200, json={"data": [said(1)], "paging": {}})
            more = {"cursors": {"after": "p2"}, "next": "x"}
            return httpx.Response(200, json={"data": [c3, said(2)], "paging": more})
        if path == "c3/replies" and request.method == "GET" and q["after"] == "r1":
            return httpx.Response(200, json={"data": [said(4, "c3")]})
        if path == "c3/replies" and request.method == "POST":
            if dict(parse_qsl(request.content.decode())) == {"message": "Thanks!"}:
                return httpx.Response(200, json={"id": "c9"})
        if path == "c9" and request.method == "DELETE":
            return httpx.Response(200, json={"success": True})
        if path == "c8" and request.method == "DELETE":  # already deleted
            message = "Unsupported delete request. Object with ID 'c8' does not exist"
            error = {"message": message, "type": "GraphMethodException", "code": 100}
            return httpx.Response(400, json={"error": {**error, "error_subcode": 33}})
        return httpx.Response(404, json={"error": {"message": "unknown path", "code": 803}})

    graph.seen = seen  # type: ignore[attr-defined]
    return graph


def comments(graph: Any, media: str = "m1", **kwargs: Any) -> dict[str, Any]:
    with httpx.Client(transport=httpx.MockTransport(graph)) as http:
        return meta.comments_of(http, {"META_ACCESS_TOKEN": "page-tok"}, media, **kwargs)


def test_comments_page_through_every_top_level_comment_with_their_fields() -> None:
    graph = thread()
    answer = comments(graph)
    assert answer["after"] is None
    assert [c["id"] for c in answer["comments"]] == ["c3", "c2", "c1"]  # as Meta orders them
    assert answer["comments"][0] == {
        "id": "c3",
        "account": "u3",
        "username": "fan3",
        "text": "comment 3",
        "timestamp": "2026-11-23T10:00:00+0000",
        "like_count": 3,
        "parent_id": None,
    }
    first, second = graph.seen
    assert first.headers["Authorization"] == "OAuth page-tok"
    assert first.url.params["limit"] == "50" and "after" not in first.url.params
    assert first.url.params["fields"] == meta.COMMENT_FIELDS  # no replies unless asked
    assert second.url.params["after"] == "p2"


def test_comments_with_replies_put_each_reply_after_its_comment() -> None:
    answer = comments(thread(), replies=True)
    assert [(c["id"], c["parent_id"]) for c in answer["comments"]] == [
        ("c3", None),
        ("c5", "c3"),
        ("c4", "c3"),  # past the first page of c3's replies
        ("c2", None),
        ("c1", None),
    ]


def test_comments_stop_after_their_pages_and_say_where_to_go_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(meta, "COMMENT_PAGES", 1)
    answer = comments(thread())
    assert ([c["id"] for c in answer["comments"]], answer["after"]) == (["c3", "c2"], "p2")
    answer = comments(thread(), after=answer["after"])
    assert ([c["id"] for c in answer["comments"]], answer["after"]) == (["c1"], None)


def test_comments_of_a_post_link_read_its_media() -> None:
    answer = comments(thread(), "https://www.instagram.com/reel/AbC/")
    assert len(answer["comments"]) == 3
    with pytest.raises(ToolError, match="no post .* among"):
        comments(thread(), "https://www.instagram.com/reel/Gone/")


def test_reading_or_replying_without_the_comments_permission_says_to_sign_in_again() -> None:
    for read in (
        lambda http: meta.comments_of(http, {"META_ACCESS_TOKEN": "t"}, "m1"),
        lambda http: meta.reply_to(http, {"META_ACCESS_TOKEN": "t"}, "c3", "Thanks!"),
        lambda http: meta.delete_comment_of(http, {"META_ACCESS_TOKEN": "t"}, "c9"),
    ):
        with httpx.Client(transport=httpx.MockTransport(thread(refused=UNPERMITTED))) as http:
            with pytest.raises(ToolError) as refused:
                read(http)
        assert "does not have permission" in str(refused.value)
        assert "instagram_manage_comments" in str(refused.value)
        assert "sign in to Meta again" in str(refused.value)


def test_a_reply_posts_once_and_answers_its_id() -> None:
    graph = thread()
    with httpx.Client(transport=httpx.MockTransport(graph)) as http:
        assert meta.reply_to(http, {"META_ACCESS_TOKEN": "page-tok"}, "c3", "Thanks!") == {
            "id": "c9"
        }
        with pytest.raises(ToolError, match="a reply needs text"):
            meta.reply_to(http, {"META_ACCESS_TOKEN": "page-tok"}, "c3", "  ")
        with pytest.raises(ToolError) as failed:  # Meta's error, plainly
            meta.reply_to(http, {"META_ACCESS_TOKEN": "page-tok"}, "gone", "Thanks!")
        with pytest.raises(ToolError, match="^auth_failed"):
            meta.reply_to(http, {}, "c3", "Thanks!")
    assert str(failed.value) == "replying to the comment failed (404): unknown path"
    assert [(r.method, r.url.path) for r in graph.seen] == [
        ("POST", "/v26.0/c3/replies"),
        ("POST", "/v26.0/gone/replies"),
    ]


def test_deleting_a_comment_answers_whether_it_was_there() -> None:
    graph = thread()
    env = {"META_ACCESS_TOKEN": "page-tok"}
    with httpx.Client(transport=httpx.MockTransport(graph)) as http:
        assert meta.delete_comment_of(http, env, "c9") == {"deleted": True}
        assert meta.delete_comment_of(http, env, "c8") == {"deleted": False}  # a retry is safe
        with pytest.raises(ToolError) as failed:  # any other error, plainly
            meta.delete_comment_of(http, env, "c3")
        with pytest.raises(ToolError, match="needs its id"):
            meta.delete_comment_of(http, env, " ")
        with pytest.raises(ToolError, match="^auth_failed"):
            meta.delete_comment_of(http, {}, "c9")
    assert str(failed.value) == "deleting the comment failed (404): unknown path"
    assert [(r.method, r.url.path) for r in graph.seen] == [
        ("DELETE", "/v26.0/c9"),
        ("DELETE", "/v26.0/c8"),
        ("DELETE", "/v26.0/c3"),
    ]
    assert graph.seen[0].headers["authorization"] == "OAuth page-tok"
    expired = {"message": "Error validating access token", "type": "OAuthException", "code": 190}
    with httpx.Client(transport=httpx.MockTransport(thread(refused=expired))) as http:
        with pytest.raises(ToolError, match="^auth_failed"):
            meta.delete_comment_of(http, env, "c9")


def test_a_refused_token_fails_reading_comments_as_an_auth_failure() -> None:
    expired = {"message": "Error validating access token", "type": "OAuthException", "code": 190}
    with pytest.raises(ToolError, match="^auth_failed"):
        comments(thread(refused=expired))


# recent: posts made by hand, each Instagram Reel beside its Facebook copy


def ig(n: int, at: str, caption: str) -> dict[str, Any]:
    link = f"https://www.instagram.com/reel/R{n}/"
    return {"id": f"m{n}", "timestamp": at, "caption": caption, "permalink": link}


def fb(n: int, at: str, description: str) -> dict[str, Any]:
    return {"id": f"v{n}", "created_time": at, "description": description}


def graph_of(
    media: list[dict[str, Any]], reels: list[dict[str, Any]], down: str = "", per_page: int = 100
) -> Any:
    """The Graph API listing `media` and the Page's `reels`, newest first, `per_page` a page by
    cursor, honouring `since`; `down` (a path) answers Meta's error."""
    seen: list[httpx.Request] = []

    def graph(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path, q = request.url.path.removeprefix("/v26.0/"), request.url.params
        if path == "me":
            return httpx.Response(
                200, json={"id": "p1", "instagram_business_account": {"id": "ig1"}}
            )
        if path == down:
            return httpx.Response(403, json={"error": {"message": "nope", "code": 10}})
        items, key = {"ig1/media": (media, "timestamp"), "p1/video_reels": (reels, "created_time")}[
            path
        ]
        since = int(q.get("since", 0))
        items = [i for i in items if meta._utc(i[key]).timestamp() >= since]
        start = int(q.get("after", 0))
        page = items[start : start + per_page]
        more = start + per_page < len(items)
        paging = {"cursors": {"after": str(start + per_page)}, "next": "x"} if more else {}
        return httpx.Response(200, json={"data": page, "paging": paging})

    graph.seen = seen  # type: ignore[attr-defined]
    return graph


def recent(graph: Any, **kwargs: Any) -> dict[str, Any]:
    with httpx.Client(transport=httpx.MockTransport(graph)) as http:
        return meta.recent_of(http, {"META_ACCESS_TOKEN": "page-tok"}, **kwargs)


def ids(answer: dict[str, Any]) -> list[tuple[str | None, str | None]]:
    return [
        ((p["instagram"] or {}).get("id"), (p["facebook"] or {}).get("id")) for p in answer["posts"]
    ]


def test_recent_pairs_each_reel_with_the_facebook_copy_of_its_caption() -> None:
    media = [
        ig(2, "2026-12-16T12:00:00+0000", "Cats  sleep\n\n#cats"),
        ig(1, "2026-12-16T10:00:00+0000", "Owls"),
    ]
    # the shared copy of m1 came 1 h 44 min later, after m2's; v3 is a Page-only Reel
    reels = [
        fb(3, "2026-12-16T13:00:00+0000", "Only on the Page"),
        fb(2, "2026-12-16T12:00:04+0000", "Cats sleep #cats"),
        fb(1, "2026-12-16T11:44:00+0000", "Owls"),
    ]
    answer = recent(graph_of(media, reels))
    assert ids(answer) == [(None, "v3"), ("m2", "v2"), ("m1", "v1")]
    first = answer["posts"][1]
    assert first["instagram"] == {
        "id": "m2",
        "permalink": "https://www.instagram.com/reel/R2/",
        "timestamp": "2026-12-16T12:00:00+0000",
        "caption": "Cats  sleep\n\n#cats",
        "media_product_type": None,
    }
    assert first["facebook"] == {
        "id": "v2",
        "permalink": "https://www.facebook.com/reel/v2",
        "created_time": "2026-12-16T12:00:04+0000",
        "description": "Cats sleep #cats",
    }
    assert answer["newest"] == "2026-12-16T13:00:00+00:00"
    assert "failed" not in answer


def test_recent_falls_back_to_the_nearest_reel_in_time_and_pairs_each_once() -> None:
    media = [
        ig(2, "2026-12-16T12:00:00+0000", "edited on Instagram"),
        ig(1, "2026-12-16T09:00:00+0000", "too far from any copy"),
    ]
    reels = [
        fb(2, "2026-12-16T12:00:03+0000", "first draft"),
        fb(1, "2026-12-16T15:00:00+0000", ""),
    ]
    # v1 is 3 h from m2 but m2 already has v2; m1 is 6 h from v1, past the window
    assert ids(recent(graph_of(media, reels))) == [(None, "v1"), ("m2", "v2"), ("m1", None)]
    # two Reels with the same caption take one copy each, the nearest first
    twins = [ig(2, "2026-12-16T12:00:00+0000", "Same"), ig(1, "2026-12-16T10:00:00+0000", "Same")]
    copies = [fb(2, "2026-12-16T12:00:02+0000", "Same"), fb(1, "2026-12-16T10:00:02+0000", "Same")]
    assert ids(recent(graph_of(twins, copies))) == [("m2", "v2"), ("m1", "v1")]


def test_recent_with_one_platform_failing_answers_the_other() -> None:
    media = [ig(1, "2026-12-16T10:00:00+0000", "Owls")]
    reels = [fb(1, "2026-12-16T10:00:02+0000", "Owls")]
    answer = recent(graph_of(media, reels, down="p1/video_reels"))
    assert ids(answer) == [("m1", None)]
    assert answer["failed"]["facebook"].startswith("listing the Page's Reels failed (403): nope")
    answer = recent(graph_of(media, reels, down="ig1/media"))
    assert ids(answer) == [(None, "v1")] and set(answer["failed"]) == {"instagram"}


def test_recent_fails_when_both_platforms_fail_or_the_token_is_refused() -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/me"):
            return httpx.Response(200, json={"id": "p1", "instagram_business_account": {"id": "i"}})
        return httpx.Response(500, json={"error": {"message": "try later", "code": 2}})

    with pytest.raises(ToolError, match="instagram: listing the Instagram posts failed"):
        recent(broken)
    expired = {"message": "Error validating access token", "type": "OAuthException", "code": 190}
    with pytest.raises(ToolError, match="^auth_failed"):
        recent(thread(refused=expired))


def test_recent_reads_since_a_time_page_by_page_up_to_its_limit() -> None:
    media = [ig(n, f"2026-12-16T{n:02}:00:00+0000", f"post {n}") for n in range(9, 0, -1)]
    graph = graph_of(media, [], per_page=2)
    answer = recent(graph, since="2026-12-16T05:00:00Z")
    assert ids(answer) == [(f"m{n}", None) for n in (9, 8, 7, 6, 5)]
    assert answer["newest"] == "2026-12-16T09:00:00+00:00"
    listed = [r for r in graph.seen if r.url.path.endswith("/media")]
    assert {r.url.params["since"] for r in listed} == {"1797397200"}  # 05:00 UTC
    assert len(listed) == 3  # pages of 2 until Meta has no more
    graph = graph_of(media, [], per_page=2)
    assert len(recent(graph, limit=3)["posts"]) == 3
    assert len([r for r in graph.seen if r.url.path.endswith("/media")]) == 2
    # nothing new keeps `since` as `newest`, so the next call asks from the same time
    assert recent(graph_of([], []), since="2026-12-17T00:00:00+00:00")["newest"] == (
        "2026-12-17T00:00:00+00:00"
    )
    with pytest.raises(ToolError, match="not an ISO time"):
        recent(graph_of([], []), since="yesterday")


def test_the_manifest_declares_a_world_sign_in_the_package_finishes() -> None:
    m = read_manifest(HERE)
    assert (m["name"], m["kind"], m["stage_types"]) == ("meta", "publish", ["connector"])
    assert m["capabilities"] == ["publish", "outcomes", "safe_resume"]  # resumes after a cut
    assert m["primary_metric"] == "views"
    login, account, chosen = m["config"]
    assert (login["key"], login["label"], login["type"]) == (
        "meta_config_id",
        "Login configuration ID",
        "string",
    )
    assert (login["scope"], login.get("secret"), bool(login["help"])) == ("shared", None, True)
    assert (account["key"], account["type"], account["env"]) == ("meta", "oauth", meta.TOKEN)
    assert (account["scope"], chosen["scope"]) == ("world", "world")
    assert (chosen["key"], chosen["type"], chosen["env"]) == ("page", "string", meta.PAGE)
    assert not chosen.get("required")
    o = account["oauth"]
    assert (o["authorize_url"], o["token_url"]) == (
        "https://www.facebook.com/v26.0/dialog/oauth",
        "https://graph.facebook.com/v26.0/oauth/access_token",
    )
    assert (o["pkce"], o["finish"], o.get("scopes")) == (False, True, None)
    assert (o["authorize_settings"], o.get("authorize_params")) == (
        {"config_id": "meta_config_id"},
        None,
    )
    url = core_oauth.authorize_url(
        account, "app-id", "https://box.ts.net/cb", "st", "v" * 43, {"config_id": "123"}
    )
    assert "config_id=123" in url and "code_challenge" not in url and "scope=" not in url
    assert m["permissions"] == {"network": ["graph.facebook.com", "rupload.facebook.com"]}


def registry(data: Path) -> Connectors:
    db = data / "swarmify.db"
    with closing(connect(db)) as conn:
        migrate(conn, KERNEL_MIGRATIONS, MIGRATIONS)
    connectors = Connectors(SqliteStorage(db), McpTransport(), Credentials(data / ".env"), 0.05)
    connectors.packages.repo = HERE.parents[1]  # this repository
    return connectors


def test_the_installed_package_answers_over_stdio_in_its_sandbox(tmp_path: Path) -> None:
    connectors = registry(tmp_path)
    assert connectors.install_defaults()["meta"] == VERSION
    connectors.offer_defaults("w")
    found = connectors.find("w", "meta")
    assert found is not None and found.version == VERSION
    assert sorted(t.name for t in connectors.transport.list_tools(found, {})) == [
        "account",
        "comments",
        "delete_comment",
        "outcomes",
        "preview",
        "publish",
        "recent",
        "reply",
        "signed_in",
    ]
    env = connectors._env(found, complete=False)
    # no token from Meta: refused before reaching it, as the core's Sign-in error
    with pytest.raises(ConnectorError) as refused:
        arguments = {"access_token": "", "client_id": "app-id", "client_secret": "s"}
        connectors._tool(found, "signed_in", arguments, env)
    assert core_oauth.is_auth_failure(str(refused.value))

    # the preview a gate shows comes over stdio too, and a saved stage is checked through it
    shown = connectors.publish_preview("w", stage(hashtags="#owls"), {"description": "Owls."})
    # its only problem the core's own since Kriflow/kriflow#674: no Setup in this test
    setup_gap = "meta needs its Setup on the Connectors page: meta"
    assert shown is not None and (shown["connector"], shown["problems"]) == ("meta", [setup_gap])
    assert (values(shown)["caption"], values(shown)["hashtags"]) == ("Owls.", "#owls")
    assert connectors.stage_problems("w", stage(visibility="draft")) == [
        "Instagram: Instagram has no drafts; a draft is Facebook's only"
    ]
    both = {"calls": "meta", "input": "short.mp4", "params": {"schedule": "+1d 09:00"}}
    assert connectors.stage_problems("w", both) == [
        "Instagram: Instagram cannot schedule a post; remove the schedule"
    ]

    # only a Facebook draft posts privately; a stage with Instagram is always gated
    assert connectors.posts_privately("w", stage(platforms=["facebook"], visibility="draft"))
    assert not connectors.posts_privately("w", {**stage(visibility="draft"), "params": {}})
    both = stage(platforms=["instagram", "facebook"], visibility="draft")
    assert not connectors.posts_privately("w", both)


def test_a_workflow_with_an_instagram_stage_and_no_gate_is_refused_when_saved() -> None:
    m = read_manifest(HERE)
    ref = ConnectorRef("meta", "publish", frozenset({"connector"}), private_when=m["private_when"])

    def refused(params: str, gated: bool = False) -> bool:
        gate = "  - gate: review\n    ask: Watch it.\n" if gated else ""
        post = f"  - connector: post\n    calls: meta\n    input: short.mp4\n    params: {params}\n"
        model, problems = parse_workflow(f"name: w\nstages:\n{gate}{post}")
        assert model is not None and problems == []
        found = validate(model, workflow_id=None, connectors={"meta": ref}, references={})
        return "publish_without_gate" in [v.rule for v in found]

    assert refused("{platforms: [instagram], visibility: draft}")
    assert refused("{platforms: [instagram, facebook]}")
    assert not refused("{platforms: [instagram]}", gated=True)
    assert not refused("{platforms: [facebook], visibility: draft}")
