"""The Meta connector: a stdio MCP server over Meta's Graph API (ADR 0015), posting Reels to
Instagram and a Facebook Page as a Connector Package (ADR 0019).

The account is the Manifest's world-scoped `meta` oauth field, finished by this package (ADR
0029): Kriflow sends the operator to Facebook Login for Business, exchanges the code, then calls
`signed_in` with the short-lived user token and the Meta app's client ID and secret. `signed_in`
swaps it for a long-lived user token (`fb_exchange_token`), lists the person's Pages
(`me/accounts`) and answers the token of the one Page with a linked Instagram account. A Page
token made from a long-lived user token never expires, so it is kept with no expiry and never
refreshed. With several such Pages the `page` Setting (META_PAGE) names one by name or ID.

Every later call starts with that Page token as META_ACCESS_TOKEN and reads the Page ID and its
Instagram account ID with it (`account`). An answer that the token is invalid (code 190) fails
the tool with `auth_failed`, which marks the field for sign-in again.

`preview` answers the fields a publish stage will post and every problem that would stop it,
each Platform's named; the core shows them at the gate and sends back what was confirmed. The
caption is the description (or the title without one), a blank line, then the hashtags on one
line; the metadata file's `title`, `description` and `hashtags` win over the params, the gate's
edits of `caption` and `hashtags` over all, and the connector adds no text of its own.

`publish` posts exactly the confirmed fields to each Platform and answers each one's link
(`links`) and failure (`failed`); it fails only when no Platform posted. On Instagram: a REELS
container with the caption, `share_to_feed`, `thumb_offset` (`cover_at` in ms) and, for a Trial
Reel, `trial_params`, uploaded resumably (the file itself to rupload.facebook.com, no public URL),
polled until its `status_code` is FINISHED, then `media_publish`, then its `permalink`. On the
Facebook Page: the Page's Reels upload, `video_reels` with `upload_phase=start`, the file to
rupload.facebook.com, then `upload_phase=finish` with the description and a `video_state` of
PUBLISHED, DRAFT or SCHEDULED (with `scheduled_publish_time`).

With a `comment` (a param, the metadata's, or the gate's edit) each Platform's post then gets it
as a comment (`<post>/comments`), answered as each comment's id (`comments`) or failure
(`comment_failed`), which never fails the post; a missing comment permission says to sign in
again. The comment id is kept in the record below, so a retry never comments twice.

Meta has no idempotency key, so a retried stage (the same `idempotency_key`) reads a record the
first try left in the stage's folder of the run, `meta-<key>.json`: each Platform's container or
video ID, kept once its file is uploaded, and its post once finished. A finished post is answered
as recorded. A recorded Instagram container is published (FINISHED), or found among the account's
newest posts by its caption (PUBLISHED, its media ID being lost), or made again (EXPIRED). A
recorded Facebook video is answered when its `publishing_phase` is complete, else uploaded to
again when its upload never completed, then finished. A new key (a stage visited again) starts a
new record.

That record is the call's Publish Record, and the publish resumes safely (`safe_resume`): it
begins with the file's fingerprint (its hash, the run and the key) and the time, before the first
byte, and is written whole, then renamed into place. A record that cannot be read, a file that
differs from its fingerprint, or a failure while finishing what a Platform recorded answers
`unsure:` (by Platform, under `failed`, when another Platform posted) instead of posting blind.
The caption match is a hint: only a post made since the record began counts. An answer whose
every post an earlier try made carries `already_posted`.

`outcomes` (the Capability) answers each post's `instagram_views` (the media insights metric
`views`, which replaced Reels `plays`), for a Reel also `instagram_reach` and
`instagram_avg_watch_seconds` (`ig_reels_avg_watch_time`), `facebook_views` (the Reel's
`fb_reels_total_plays`) and their sum `views`, for every post with an Instagram or Facebook link,
whichever connector posted it. An Instagram link names a shortcode, not a media ID, so the
account's latest media are listed to find it. A Platform whose insights the sign-in may not read
(Meta's permission error codes 10 and 200 to 299) is skipped, and the answer's `_notice` names
the missing permission (`instagram_manage_insights`, `read_insights`) instead of failing.

`comments` reads the comments of one of the account's Instagram media (its ID or its link):
`<media>/comments`, top-level comments only, newest first, up to 50 a page, followed by cursor
for up to COMMENT_PAGES pages; `after` is the cursor to go on from when more remain. With
`replies`, each comment's replies follow it (its `replies` field, then `<comment>/replies` past
the first page). Meta leaves out comments of users the account restricted. `reply` posts a
public reply to one comment (`<comment>/replies` with `message`) and answers its id.
`delete_comment` deletes one comment the account wrote, or one on its own media (`DELETE
<comment>`); a comment Meta says does not exist answers `deleted: false`, so a retry is safe.
All three need `instagram_manage_comments` (with `instagram_basic` and `pages_read_engagement`);
a sign-in without it fails saying to add it and sign in again.

`recent` lists what was posted since a time on both Platforms, so a workflow can pick up Reels
the operator posted by hand: `<instagram>/media` and the Page's `video_reels`, newest first, by
cursor. A Reel shared from the Instagram app to the Page has the caption as its description and
is made seconds (once 1 h 44 min) later, so each Instagram post is paired with the Facebook Reel
of the same caption, else the nearest one within PAIR_WINDOW; one Facebook Reel pairs once. A
Platform Meta fails is named under `failed` while the other still answers."""

import hashlib
import json
import os
import re
import struct
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

GRAPH = "https://graph.facebook.com/v26.0"
TOKEN = "META_ACCESS_TOKEN"
PAGE = "META_PAGE"
PAGE_FIELDS = "id,name,access_token,instagram_business_account"
RUPLOAD = "https://rupload.facebook.com"

PLATFORMS = ("instagram", "facebook")
COMMENT_PERMISSION_FAILED = (
    "the comment was not posted: the sign-in lacks the permission to comment"
    " (instagram_manage_comments on Instagram, pages_manage_engagement on Facebook); add it to"
    " the Meta app's login configuration, then sign in to Meta again on the Connectors page"
)
NOTICE = "_notice"
"""The outcomes answer's key for what could not be read and how to fix it."""
INSIGHTS_PERMISSION = {
    "instagram": "Instagram insights are not read: the sign-in lacks instagram_manage_insights",
    "facebook": "Facebook Reel plays are not read: the sign-in lacks read_insights",
}
COMMENTS_FIX = (
    "; reading, replying to and deleting comments needs instagram_manage_comments (with"
    " instagram_basic and pages_read_engagement): add it to the Meta app's login configuration,"
    " then sign in to Meta again on the Connectors page"
)
INSIGHTS_FIX = (
    "; add it to the Meta app's login configuration, then sign in to Meta again on the"
    " Connectors page."
)
VISIBILITIES = ("public", "draft")
EDITABLE = ("caption", "hashtags", "comment")
CAPTION_MAX = 2_200  # Instagram's limits for a caption, its hashtags and @mentions
HASHTAGS_MAX = 30
MENTIONS_MAX = 20
_HASHTAG = re.compile(r"^\w+$")
_TAGGED = re.compile(r"(?<!\w)#\w+")
_MENTION = re.compile(r"(?<!\w)@[\w.]+")
REEL_SECONDS = 90  # Facebook's limits for a Page Reel and how far ahead it may be scheduled
SCHEDULE_MIN = timedelta(minutes=10)
SCHEDULE_MAX = timedelta(days=29)
# Meta suggests polling a container about once a minute for up to 5 minutes; every 10 seconds
# answers a short Reel sooner, and 10 minutes leaves room for a long one.
POLL_SECONDS = 10
POLL_TRIES = 60

mcp = MCPServer("meta")


# The Graph API


class Unpermitted(ToolError):
    """Meta refused a call for a permission the sign-in lacks (code 10 or 200 to 299)."""


def _permission(code: Any) -> bool:
    return code == 10 or (isinstance(code, int) and 200 <= code <= 299)


def _error(response: httpx.Response, what: str) -> ToolError:
    try:
        detail = response.json().get("error", {})
    except ValueError:
        detail = {}
    if not isinstance(detail, dict):
        detail = {"message": str(detail)}
    message = detail.get("message") or response.text[:300]
    if _permission(detail.get("code")):
        # same message as before, so publish still says to sign in again; outcomes notice it
        kind = Unpermitted
    else:
        kind = ToolError
    if detail.get("code") == 190:
        # only 190 is a dead token: Meta types nearly every error OAuthException (a missing
        # field, a permission, a rate limit), and the core marks the account for sign-in again
        return kind(f"auth_failed: {what} failed, Meta refused the sign-in: {message}")
    return kind(f"{what} failed ({response.status_code}): {message}")


def _call(
    http: httpx.Client,
    method: str,
    path: str,
    what: str,
    token: str = "",
    params: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """A Graph call, its JSON answer: a GET's `params` go in the query, a POST's as a form.
    Tokens go in a header or the query, never in an error."""
    headers = {"Authorization": f"OAuth {token}"} if token else {}
    query, form = (params, None) if method == "GET" else (None, params)
    try:
        response = http.request(method, f"{GRAPH}/{path}", params=query, data=form, headers=headers)
    except httpx.HTTPError as exc:
        raise ToolError(f"{what} failed: Meta could not be reached") from exc
    if response.status_code != 200:
        raise _error(response, what)
    return response.json()


def _get(
    http: httpx.Client, path: str, what: str, token: str = "", **params: str
) -> dict[str, Any]:
    return _call(http, "GET", path, what, token, params)


def _named(page: Mapping[str, Any]) -> str:
    return f"{page.get('name')} ({page.get('id')})"


def page_token(
    http: httpx.Client,
    env: Mapping[str, str],
    access_token: str,
    client_id: str,
    client_secret: str,
) -> str:
    """The token of the Page to post as: the one with a linked Instagram account, or the one
    META_PAGE names."""
    if not access_token:
        raise ToolError("auth_failed: Meta answered the sign-in with no access token")
    long_lived = _get(
        http,
        "oauth/access_token",
        "exchanging for a long-lived token",
        grant_type="fb_exchange_token",
        client_id=client_id,
        client_secret=client_secret,
        fb_exchange_token=access_token,
    )["access_token"]
    # ponytail: the first 100 Pages; follow paging.next for an account that manages more.
    pages = _get(
        http, "me/accounts", "listing your Pages", long_lived, fields=PAGE_FIELDS, limit="100"
    ).get("data", [])
    if not pages:
        raise ToolError("this Facebook account manages no Page; sign in with one that does")
    wanted = env.get(PAGE, "").strip()
    if wanted:
        chosen = [p for p in pages if wanted in (p.get("id"), p.get("name"))]
        if not chosen:
            raise ToolError(
                f"no Page {wanted!r} among this account's Pages: "
                f"{', '.join(_named(p) for p in pages)}"
            )
        if not chosen[0].get("instagram_business_account"):
            raise ToolError(
                f"the Page {_named(chosen[0])} has no linked Instagram account; link one in"
                " the Page's settings, then sign in again"
            )
        return str(chosen[0]["access_token"])
    linked = [p for p in pages if p.get("instagram_business_account")]
    if not linked:
        raise ToolError(
            f"none of this account's Pages has a linked Instagram account: "
            f"{', '.join(_named(p) for p in pages)}; link one in the Page's settings, then sign"
            " in again"
        )
    if len(linked) > 1:
        raise ToolError(
            f"{len(linked)} Pages have a linked Instagram account: "
            f"{', '.join(_named(p) for p in linked)}; set the Facebook Page Setting to the name"
            " or ID of the one to post to, then sign in again"
        )
    return str(linked[0]["access_token"])


@mcp.tool(
    description="Finish the Meta Sign-in: keep the token of the Page to post as, which never"
    " expires (ADR 0029)."
)
def signed_in(access_token: str, client_id: str = "", client_secret: str = "") -> dict[str, Any]:
    with httpx.Client(timeout=30.0) as http:
        token = page_token(http, os.environ, access_token, client_id, client_secret)
    return {"access_token": token, "expires_at": None}


def token_of(env: Mapping[str, str]) -> str:
    if not env.get(TOKEN):
        raise ToolError("auth_failed: sign in to Meta on the Connectors page")
    return env[TOKEN]


def account_of(http: httpx.Client, env: Mapping[str, str]) -> dict[str, str | None]:
    """The Page the token is for and its linked Instagram account (None without one)."""
    me = _get(http, "me", "reading the Page", token_of(env), fields="id,instagram_business_account")
    instagram = (me.get("instagram_business_account") or {}).get("id")
    return {"page": str(me["id"]), "instagram": str(instagram) if instagram else None}


@mcp.tool(description="The Facebook Page the connector posts as and its Instagram account.")
def account() -> dict[str, Any]:
    with httpx.Client(timeout=30.0) as http:
        return account_of(http, os.environ)


# What goes out: the preview a gate shows


def _words(value: Any) -> list[str]:
    """A list, or one string split on spaces and commas, without empties."""
    raw = value if isinstance(value, list) else re.split(r"[\s,]+", str(value or ""))
    return [w for w in (str(v).strip() for v in raw) if w]


def hashtags(value: Any) -> list[str]:
    """Each hashtag without its `#`."""
    return [w.lstrip("#") for w in _words(value) if w.lstrip("#")]


def hashtag_line(names: list[str]) -> str:
    return " ".join(f"#{h}" for h in names)


def full_caption(text: str, tagged: list[str]) -> str:
    """The caption as it goes out: the text, a blank line, then the hashtags. Nothing else."""
    line = hashtag_line(tagged)
    return f"{text.strip()}\n\n{line}" if text.strip() and line else text.strip() or line


_RELATIVE = re.compile(r"^(?:\+(\d+)d\s+)?([01]?\d|2[0-3]):([0-5]\d)(?:\s+(\S+))?$")


def _schedule(value: Any, now: datetime) -> tuple[str | None, str | None]:
    """(UTC ISO time, problem), in the YouTube connector's syntax: ISO 8601 with a timezone, or
    `HH:MM` (the next such time) or `+Nd HH:MM`, either with an optional IANA timezone."""
    if value in (None, ""):
        return None, None
    if relative := _RELATIVE.match(str(value).strip()):
        days, hour, minute, zone = relative.groups()
        try:
            local = now.astimezone(ZoneInfo(zone) if zone else UTC)
        except (ZoneInfoNotFoundError, ValueError):
            return None, f"schedule {value!r} names an unknown timezone {zone!r}"
        when = (local + timedelta(days=int(days or 0))).replace(
            hour=int(hour), minute=int(minute), second=0, microsecond=0
        )
        if days is None and when <= local:
            when += timedelta(days=1)
        return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), None
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None, (
            f"schedule {value!r} is not an ISO 8601 time like 2026-11-03T09:00:00Z"
            " or a time of day like 09:00 or +1d 09:00"
        )
    if when.tzinfo is None:
        return None, f"schedule {value!r} needs a timezone, like 2026-11-03T09:00:00Z"
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), None


def _field(key: str, label: str, value: Any, hint: str = "") -> dict[str, Any]:
    return {"key": key, "label": label, "value": value, "editable": key in EDITABLE, "hint": hint}


def _instagram_problems(caption: str, tagged: list[str], params: Mapping[str, Any]) -> list[str]:
    problems = []
    if len(caption) > CAPTION_MAX:
        problems.append(f"the caption is {len(caption)} characters, the limit is {CAPTION_MAX}")
    if (count := len(_TAGGED.findall(caption))) > HASHTAGS_MAX:
        problems.append(f"{count} hashtags, at most {HASHTAGS_MAX}")
    if bad := [h for h in tagged if not _HASHTAG.match(h)]:
        problems.append(
            f"a hashtag is one word of letters, digits or _, not {', '.join('#' + b for b in bad)}"
        )
    if (count := len(_MENTION.findall(caption))) > MENTIONS_MAX:
        problems.append(f"{count} @mentions, at most {MENTIONS_MAX}")
    if params.get("schedule"):
        problems.append("Instagram cannot schedule a post; remove the schedule")
    if params.get("visibility") == "draft":
        problems.append("Instagram has no drafts; a draft is Facebook's only")
    return problems


def seconds_of(video: Path) -> float | None:
    """An MP4's length from its `moov/mvhd` box, None when it has none."""
    with video.open("rb") as f:
        end, inside = video.stat().st_size, False
        while f.tell() + 8 <= end:
            start = f.tell()
            size, kind = struct.unpack(">I4s", f.read(8))
            if size == 1:
                size = struct.unpack(">Q", f.read(8))[0]
            elif size == 0:
                size = end - start
            if kind == b"moov" and not inside:
                end, inside = start + size, True  # read the boxes inside it
                continue
            if kind == b"mvhd" and inside:
                version = f.read(4)[0]
                layout = ">16xIQ" if version == 1 else ">8xII"
                scale, length = struct.unpack(layout, f.read(struct.calcsize(layout)))
                return length / scale if scale else None
            if size < 8:
                return None
            f.seek(start + size)
    return None


def _too_long(video: Path) -> str | None:
    seconds = seconds_of(video)
    if seconds is not None and seconds > REEL_SECONDS:
        return f"the video is {seconds:.0f} seconds, a Facebook Reel is at most {REEL_SECONDS}"
    return None


def _facebook_problems(
    schedule: str | None, params: Mapping[str, Any], inputs: list[str], now: datetime
) -> list[str]:
    problems = []
    if schedule:
        when = datetime.fromisoformat(schedule.replace("Z", "+00:00"))
        if when <= now:
            problems.append(f"the schedule {schedule} has already passed")
        elif not now + SCHEDULE_MIN <= when <= now + SCHEDULE_MAX:
            problems.append(f"the schedule {schedule} is not 10 minutes to 29 days ahead")
        if params.get("visibility") == "draft":
            problems.append("a draft cannot be scheduled; remove the schedule or the draft")
    # The core names the input by its file name, so it is measured here only when it can be
    # read; publish measures it again before posting to Facebook.
    if inputs and Path(inputs[0]).is_file() and (long := _too_long(Path(inputs[0]))):
        problems.append(long)
    return problems


def preview_of(args: Mapping[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """What the stage will post, plus every problem that would stop it, each Platform's named."""
    metadata = args.get("metadata") or {}
    edits = {k: v for k, v in (args.get("edits") or {}).items() if k in EDITABLE}
    params = {
        **(args.get("params") or {}),
        **{
            k: metadata[k]
            for k in ("title", "description", "hashtags", "comment")
            if metadata.get(k)
        },
    }
    raw = params.get("platforms") or list(PLATFORMS)
    platforms = [str(p) for p in (raw if isinstance(raw, list) else [raw])]
    visibility = str(params.get("visibility") or "public")
    text = str(params.get("description") or params.get("title") or "").strip()
    text = str(edits.get("caption", text)).strip()
    tagged = hashtags(edits.get("hashtags", params.get("hashtags")))
    comment = str(edits.get("comment", params.get("comment")) or "").strip()
    caption = full_caption(text, tagged)
    now = now or datetime.now(UTC)
    schedule, bad_schedule = _schedule(params.get("schedule"), now)
    trial, share, cover = params.get("trial", False), params.get("share_to_feed", True), None
    problems = [bad_schedule] if bad_schedule else []
    if unknown := [p for p in platforms if p not in PLATFORMS]:
        problems.append(f"platforms are {' and '.join(PLATFORMS)}, got {', '.join(unknown)}")
    if visibility not in VISIBILITIES:
        problems.append(f"visibility is one of {', '.join(VISIBILITIES)}, got {visibility!r}")
    for key, value in (("trial", trial), ("share_to_feed", share)):
        if not isinstance(value, bool):
            problems.append(f"{key} is true or false, got {value!r}")
    if params.get("cover_at") is not None:
        cover = params["cover_at"]
        if isinstance(cover, bool) or not isinstance(cover, int | float) or cover < 0:
            problems.append(f"cover_at is a number of seconds, got {cover!r}")
    if "instagram" in platforms:
        problems += [f"Instagram: {p}" for p in _instagram_problems(caption, tagged, params)]
    inputs = [str(i) for i in args.get("inputs") or []]
    if "facebook" in platforms:
        problems += [f"Facebook: {p}" for p in _facebook_problems(schedule, params, inputs, now)]
    if not inputs:
        problems.append("a publish stage needs an input: the video to post")
    fields = [
        _field("platforms", "Platforms", platforms),
        _field("caption", "Caption", text, "The description, or the title without one."),
        _field("hashtags", "Hashtags", hashtag_line(tagged), "After a blank line."),
        _field("comment", "Comment", comment, "Posted on each post once it is up."),
        _field("visibility", "Visibility", visibility),
        _field("schedule", "When", schedule, "" if schedule else "Right after confirming."),
        _field("trial", "Trial Reel", trial is True, "Shown to non-followers first."),
        _field("share_to_feed", "Share to feed", share is not False),
        _field("cover_at", "Cover at (seconds)", cover),
        _field("video", "Video", inputs[0] if inputs else None),
    ]
    return {"fields": fields, "problems": problems}


@mcp.tool(
    description="The fields a publish stage will post to Meta and every problem that would stop"
    " it, by Platform, with the gate's edits applied."
)
def preview(
    inputs: list[str] | None = None,
    params: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
    edits: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return preview_of({"inputs": inputs, "params": params, "metadata": metadata, "edits": edits})


# Instagram: a Reels container, the file through Meta's resumable upload, then media_publish


def upload(http: httpx.Client, token: str, uri: str, video: Path) -> None:
    """The file itself, in one piece, to the rupload.facebook.com URI Meta gave."""
    size = video.stat().st_size
    with video.open("rb") as body:
        try:
            sent = http.post(
                uri,
                content=body,
                headers={"Authorization": f"OAuth {token}", "offset": "0", "file_size": str(size)},
            )
        except httpx.HTTPError as exc:
            raise ToolError("uploading the video failed: Meta could not be reached") from exc
    if sent.status_code != 200:
        raise _error(sent, "uploading the video")


Keep = Callable[..., None]  # records what a Platform has so far, by name: container, id, url


def _status(http: httpx.Client, token: str, container: str) -> dict[str, Any]:
    return _call(http, "GET", container, "waiting for the Reel", token, {"fields": "status_code"})


def _processed(http: httpx.Client, token: str, container: str) -> str:
    """Wait for the container: FINISHED, or PUBLISHED when an earlier try published it."""
    for attempt in range(POLL_TRIES):
        status = _status(http, token, container)
        state = status.get("status_code")
        if state in ("FINISHED", "PUBLISHED"):
            return str(state)
        if state in ("ERROR", "EXPIRED"):
            detail = f": {status['status']}" if status.get("status") else ""
            raise ToolError(f"Instagram could not process the video ({state}){detail}")
        if attempt < POLL_TRIES - 1:
            time.sleep(POLL_SECONDS)
    raise ToolError(
        f"Instagram was still processing the video after {POLL_TRIES * POLL_SECONDS} seconds"
    )


def _published_from(
    http: httpx.Client, token: str, instagram: str, caption: str, since: str = ""
) -> str:
    """The media an earlier try published from its recorded container, Meta having kept no link
    from container to media: the newest post with this caption made `since` the record began.
    A hint only, so a miss is unsure, never a reason to post again."""
    # ponytail: the newest 25 posts; a retry comes minutes after, well within them.
    newest = _call(
        http,
        "GET",
        f"{instagram}/media",
        "finding the published Reel",
        token,
        {"fields": "id,caption,timestamp", "limit": "25"},
    ).get("data", [])
    for media in newest:
        made = str(media.get("timestamp") or "")
        if media.get("caption") == caption and (not since or not made or _at(made) >= _at(since)):
            return str(media["id"])
    raise ToolError(
        "unsure: Instagram published the Reel, but no post made since the first try has its caption"
    )


def _at(when: str) -> datetime:
    """A Graph timestamp (2026-11-22T10:00:00+0000) or an ISO time, to the second."""
    return datetime.fromisoformat(re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", when)).replace(
        microsecond=0
    )


def post_to_instagram(
    http: httpx.Client,
    token: str,
    instagram: str,
    video: Path,
    fields: Mapping[str, Any],
    kept: Mapping[str, str],
    keep: Keep,
    since: str = "",
) -> dict[str, str]:
    """Post `video` as a Reel to the Instagram account, or finish what `kept` recorded of an
    earlier try (begun `since`); answers its media `id` and `url`, and `found` when the earlier
    try had published it."""
    caption = full_caption(str(fields.get("caption") or ""), hashtags(fields.get("hashtags")))
    found = ""
    if media := kept.get("id"):
        found = "yes"
        if kept.get("url"):
            return {"id": media, "url": kept["url"], "found": found}
    else:
        created = kept.get("container")
        if created and _status(http, token, created).get("status_code") == "EXPIRED":
            created = None  # unpublished for 24 hours: made again
        if not created:
            form = {
                "media_type": "REELS",
                "upload_type": "resumable",
                "caption": caption,
                "share_to_feed": "false" if fields.get("share_to_feed") is False else "true",
            }
            if fields.get("cover_at") is not None:
                form["thumb_offset"] = str(round(float(fields["cover_at"]) * 1000))  # in ms
            if fields.get("trial") is True:
                # MANUAL: it stays a Trial Reel until someone shares it to followers in the app
                form["trial_params"] = json.dumps({"graduation_strategy": "MANUAL"})
            container = _call(http, "POST", f"{instagram}/media", "creating the Reel", token, form)
            created = str(container["id"])
            uri = container.get("uri") or f"{RUPLOAD}/ig-api-upload/v26.0/{created}"
            upload(http, token, uri, video)
            keep(container=created)
        if _processed(http, token, created) == "PUBLISHED":
            media, found = _published_from(http, token, instagram, caption, since), "yes"
        else:
            media = str(
                _call(
                    http,
                    "POST",
                    f"{instagram}/media_publish",
                    "publishing the Reel",
                    token,
                    {"creation_id": created},
                )["id"]
            )
        keep(id=media)
    link = _call(http, "GET", media, "reading the Reel's link", token, {"fields": "permalink"})
    url = str(link.get("permalink") or "")
    keep(url=url)
    return {"id": media, "url": url, "found": found}


# The Facebook Page: the Page's Reels upload, start, the file, then finish


def post_to_facebook(
    http: httpx.Client,
    token: str,
    page: str,
    video: Path,
    fields: Mapping[str, Any],
    kept: Mapping[str, str],
    keep: Keep,
) -> dict[str, str]:
    """Post `video` as a Reel to the Page, published, as a draft or scheduled, or finish what
    `kept` recorded of an earlier try; answers its video `id` and `url`."""
    if kept.get("url"):
        return {"id": kept["video"], "url": kept["url"], "found": "yes"}
    if long := _too_long(video):
        raise ToolError(long)
    path, what = f"{page}/video_reels", "posting the Reel to the Page"
    reel, uri, status = kept.get("video"), None, {}
    if reel:
        status = _call(http, "GET", reel, "reading the Reel", token, {"fields": "status"})
        status = status.get("status") or {}
        if (status.get("publishing_phase") or {}).get("status") == "complete":
            url = f"https://www.facebook.com/reel/{reel}"
            keep(url=url)
            return {"id": reel, "url": url, "found": "yes"}
    else:
        started = _call(http, "POST", path, what, token, {"upload_phase": "start"})
        reel, uri = str(started["video_id"]), started.get("upload_url")
        keep(video=reel)
    if (status.get("uploading_phase") or {}).get("status") != "complete":
        upload(http, token, uri or f"{RUPLOAD}/video-upload/v26.0/{reel}", video)
    form = {
        "upload_phase": "finish",
        "video_id": reel,
        "video_state": "DRAFT" if fields.get("visibility") == "draft" else "PUBLISHED",
        "description": full_caption(
            str(fields.get("caption") or ""), hashtags(fields.get("hashtags"))
        ),
    }
    if fields.get("schedule"):
        when = datetime.fromisoformat(str(fields["schedule"]).replace("Z", "+00:00"))
        form["video_state"], form["scheduled_publish_time"] = (
            "SCHEDULED",
            str(int(when.timestamp())),
        )
    if _call(http, "POST", path, what, token, form).get("success") is False:
        raise ToolError("Facebook did not accept the Reel")
    url = f"https://www.facebook.com/reel/{reel}"
    keep(url=url)
    return {"id": reel, "url": url}


def comment_on(http: httpx.Client, token: str, post: str, text: str) -> str:
    """Post `text` as a comment on an Instagram media or a Facebook video, its id."""
    try:
        sent = http.post(
            f"{GRAPH}/{post}/comments",
            data={"message": text},
            headers={"Authorization": f"OAuth {token}"},
        )
    except httpx.HTTPError as exc:
        raise ToolError("posting the comment failed: Meta could not be reached") from exc
    if sent.status_code == 200:
        return str(sent.json()["id"])
    try:
        code = (sent.json().get("error") or {}).get("code")
    except (ValueError, AttributeError):
        code = None
    if _permission(code):
        raise ToolError(COMMENT_PERMISSION_FAILED)
    raise ToolError(str(_error(sent, "posting the comment")).removeprefix("auth_failed: "))


def record_of(input_path: Path, idempotency_key: str) -> Path | None:
    """Where a stage keeps what it posted, its Publish Record: `meta-<key>.json` in its folder of
    the run its input is in (`<world>/runs/<run>/<stage>`, the one folder it may write). The key
    is the stage id, then `.<visit>` for a stage visited again or `.again<n>` for Post it now.
    None outside a run."""
    run = next((p for p in input_path.parents if p.parent.name == "runs"), None)
    folder = run / idempotency_key.split(".")[0] if run and idempotency_key else None
    return folder / f"meta-{idempotency_key}.json" if folder and folder.is_dir() else None


def _read(record: Path | None) -> dict[str, Any]:
    """What the record holds; {} when there is none. One that cannot be read is unsure."""
    if record is None or not record.exists():
        return {}
    try:
        kept = json.loads(record.read_text())
        assert isinstance(kept, dict)
        return kept
    except (OSError, ValueError, AssertionError) as exc:
        raise ToolError(f"unsure: the Publish Record {record.name} could not be read") from exc


def _write(record: Path | None, kept: Mapping[str, Any]) -> None:
    """Written whole beside it, then renamed over it: a cut leaves the old or the new record."""
    if record is not None:
        part = record.with_name(record.name + ".part")
        part.write_text(json.dumps(kept))
        os.replace(part, record)


def fingerprint(video: Path, record: Path | None, idempotency_key: str) -> str:
    """The file's hash with the run and the key (the stage and its visit) it is posted under."""
    with video.open("rb") as body:
        digest = hashlib.file_digest(body, "sha256").hexdigest()
    run = record.parents[1].name if record else ""
    return f"{digest}:{run}:{idempotency_key}"


def publish_fields(
    http: httpx.Client,
    env: Mapping[str, str],
    fields: Mapping[str, Any],
    input_path: str,
    idempotency_key: str = "",
) -> dict[str, Any]:
    """Post exactly the confirmed `fields` to each Platform, finishing what an earlier try under
    `idempotency_key` recorded. One Platform failing leaves the other's post standing: the answer
    lists it under `failed`. When none posted, it fails."""
    video = Path(input_path)
    if not video.is_file():
        raise ToolError(f"the video {video} does not exist")
    path = record_of(video, idempotency_key)
    record = _read(path)
    marked = fingerprint(video, path, idempotency_key)
    if record and record.get("fingerprint") != marked:
        raise ToolError("unsure: the video is not the one an earlier try began posting")
    who = account_of(http, env)
    if not record:  # the intent, before the first byte
        record.update(fingerprint=marked, at=datetime.now(UTC).isoformat(timespec="seconds"))
        _write(path, record)
    links: dict[str, str] = {}
    found: list[str] = []
    failed: dict[str, str] = {}
    text = str(fields.get("comment") or "").strip()
    comments: dict[str, str] = {}
    comment_failed: dict[str, str] = {}
    post_id = None
    for platform in fields.get("platforms") or PLATFORMS:
        kept = record.setdefault(platform, {})
        resuming = bool(kept)  # an earlier try began here: what fails now is unsure

        def keep(kept: dict[str, str] = kept, **values: str) -> None:
            kept.update(values)
            _write(path, record)

        try:
            if platform == "facebook":
                page = str(who["page"])
                posted = post_to_facebook(http, env[TOKEN], page, video, fields, kept, keep)
            elif not who["instagram"]:
                raise ToolError("the Page has no linked Instagram account")
            else:
                instagram, since = who["instagram"], str(record.get("at") or "")
                posted = post_to_instagram(
                    http, env[TOKEN], instagram, video, fields, kept, keep, since
                )
            links[platform], post_id = posted["url"], post_id or posted["id"]
            found += [platform] if posted.get("found") else []
        except ToolError as exc:
            unsure = resuming and not str(exc).startswith("unsure:")
            failed[platform] = f"unsure: {exc}" if unsure else str(exc)
            continue
        if text:  # the post stands whatever happens to its comment
            try:
                if not kept.get("comment"):  # a retry never comments twice
                    keep(comment=comment_on(http, env[TOKEN], posted["id"], text))
                comments[platform] = kept["comment"]
            except ToolError as exc:
                comment_failed[platform] = str(exc)
    if not links:
        raise ToolError("; ".join(f"{p}: {e}" for p, e in failed.items()))
    when = fields.get("schedule")
    return {
        "status": "scheduled" if when else "published",
        "links": links,
        "id": post_id,
        "failed": failed,
        "public": fields.get("visibility") != "draft",  # a draft only the Page's admins see
        **({"already_posted": True} if found == list(links) else {}),
        **({"scheduled_for": str(when)} if when else {}),
        **({"comments": comments, "comment_failed": comment_failed} if text else {}),
    }


@mcp.tool(
    description="Post the video at `input_path` as a Reel to each of the confirmed `fields`'"
    " Platforms, answering each one's link and any failures."
)
def publish(fields: dict[str, Any], input_path: str, idempotency_key: str = "") -> dict[str, Any]:
    with httpx.Client(timeout=httpx.Timeout(60.0, write=None)) as http:
        return publish_fields(http, os.environ, fields, input_path, idempotency_key)


# Outcomes: views on each Platform, for every post with an Instagram or Facebook link


_INSTAGRAM = re.compile(r"^https?://(?:www\.)?instagram\.com/(?:[\w.]+/)?(?:p|reels?|tv)/([\w-]+)")
_FACEBOOK = re.compile(
    r"^https?://(?:www\.|m\.)?facebook\.com/(?:reel/|[^?#]*/videos/|watch/?\?v=)(\w+)"
)
REEL_METRICS = ("views", "reach", "ig_reels_avg_watch_time")
"""A Reel's retention. Graph v22 folded Reels `plays` into `views`."""
MEDIA_PAGES = 10  # how far back the Instagram account's media are searched for a post's link


def claimed(posts: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
    """Each post's Instagram shortcode and Facebook video ID, by post id: from its links,
    whichever connector posted it."""
    out = {}
    for post in posts:
        links = post.get("links")
        found: dict[str, str] = {}
        for url in links.values() if isinstance(links, dict) else []:
            if m := _INSTAGRAM.match(str(url)):
                found.setdefault("instagram", m[1])
            elif m := _FACEBOOK.match(str(url)):
                found.setdefault("facebook", m[1])
        if found and post.get("id"):
            out[str(post["id"])] = found
    return out


def _value(answer: Mapping[str, Any]) -> int:
    """A lifetime metric's value; Meta answers an empty set while it has none yet."""
    for metric in answer.get("data") or []:
        total = metric.get("total_value") or (metric.get("values") or [{}])[-1]
        return int(total.get("value") or 0)
    return 0


def _values(answer: Mapping[str, Any]) -> dict[str, int]:
    """Each lifetime metric's value by name."""
    out = {}
    for metric in answer.get("data") or []:
        total = metric.get("total_value") or (metric.get("values") or [{}])[-1]
        out[str(metric.get("name"))] = int(total.get("value") or 0)
    return out


def _quietly[T](read: Callable[[], T], unpermitted: Callable[[], None] = lambda: None) -> T | None:
    """A read's value, None when Meta fails it; a missing permission calls `unpermitted`, a
    refused sign-in still fails the tool."""
    try:
        return read()
    except Unpermitted:
        unpermitted()
        return None
    except ToolError as exc:
        if str(exc).startswith("auth_failed"):
            raise
        return None


def media_ids(http: httpx.Client, token: str, instagram: str, codes: set[str]) -> dict[str, str]:
    """The media ID of each shortcode among the Instagram account's latest media."""
    found: dict[str, str] = {}
    after = ""
    # ponytail: the latest MEDIA_PAGES * 100 media; older posts' Outcomes are left out
    for _ in range(MEDIA_PAGES):
        params = {"fields": "id,permalink", "limit": "100", **({"after": after} if after else {})}
        listed = _call(http, "GET", f"{instagram}/media", "listing the Reels", token, params)
        for media in listed.get("data", []):
            if (m := _INSTAGRAM.match(str(media.get("permalink")))) and m[1] in codes:
                found[m[1]] = str(media["id"])
        paging = listed.get("paging") or {}
        after = (paging.get("cursors") or {}).get("after", "")
        if codes <= found.keys() or not paging.get("next") or not after:
            return found
    return found


def outcomes_of(http: httpx.Client, env: Mapping[str, str], posts: list[dict[str, Any]]) -> dict:
    """`instagram_views`, `facebook_views` and their sum `views` of every post with an Instagram
    or Facebook link, by post id. Meta failing for one post leaves it out, not the others. A
    Platform whose insights the sign-in may not read is skipped with one NOTICE saying so."""
    wanted = claimed(posts)
    if not wanted:
        return {}
    who, token = account_of(http, env), env[TOKEN]
    refused: set[str] = set()

    def unpermitted(platform: str) -> Callable[[], None]:
        return lambda: refused.add(platform)

    codes = {w["instagram"] for w in wanted.values() if "instagram" in w}
    media = {}
    if codes and who["instagram"]:
        listed = _quietly(
            lambda: media_ids(http, token, str(who["instagram"]), codes), unpermitted("instagram")
        )
        media = listed or {}

    def views(platform: str, thing: str) -> int | None:
        if platform in refused:
            return None
        if platform == "instagram":
            if thing not in media:
                return None
            path, metric = f"{media[thing]}/insights", "views"
        else:
            path, metric = f"{thing}/video_insights", "fb_reels_total_plays"
        what = f"reading the {platform.title()} views"
        return _quietly(
            lambda: _value(_get(http, path, what, token, metric=metric)), unpermitted(platform)
        )

    def reel(code: str) -> dict[str, float] | None:
        """An Instagram Reel's views, reach and average watch time in one read; None when Meta
        refuses the Reels-only metrics, as for a photo post."""
        if code not in media or "instagram" in refused:
            return None
        path, metric = f"{media[code]}/insights", ",".join(REEL_METRICS)
        what = "reading the Instagram Reel's insights"
        got = _quietly(
            lambda: _values(_get(http, path, what, token, metric=metric)), unpermitted("instagram")
        )
        if got is None or "views" not in got:
            return None
        out: dict[str, float] = {"instagram_views": got["views"]}
        if "reach" in got:
            out["instagram_reach"] = got["reach"]
        if "ig_reels_avg_watch_time" in got:  # milliseconds
            out["instagram_avg_watch_seconds"] = round(got["ig_reels_avg_watch_time"] / 1000, 2)
        return out

    out = {}
    for post, things in wanted.items():
        found: dict[str, float] = {}
        for p, thing in things.items():
            if p == "instagram" and (measured := reel(thing)) is not None:
                found |= measured
            elif (n := views(p, thing)) is not None:
                found[f"{p}_views"] = n
        if found:
            total = sum(n for k, n in found.items() if k.endswith("_views"))
            out[post] = {"views": total, **found}
    if refused:
        notes = [INSIGHTS_PERMISSION[p] for p in PLATFORMS if p in refused]
        out[NOTICE] = ". ".join(notes) + INSIGHTS_FIX
    return out


@mcp.tool(
    description="The Outcomes Capability: views on Instagram and Facebook of every post with a"
    " link to either, whoever posted it, by post id; an Instagram Reel's reach and average watch"
    " seconds too, and `_notice` naming a missing insights permission."
)
def outcomes(posts: list[dict[str, Any]]) -> dict[str, Any]:
    with httpx.Client(timeout=60.0) as http:
        return outcomes_of(http, os.environ, posts)


# Comments: read one Instagram media's comments, reply to one


COMMENT_FIELDS = "id,from,username,text,timestamp,like_count,parent_id"
COMMENTS_PAGE = 50  # Meta's most comments a page
COMMENT_PAGES = 20  # pages a call reads before answering `after` to go on from


def _edge(
    http: httpx.Client, token: str, path: str, what: str, fields: str, after: str = ""
) -> tuple[list[dict[str, Any]], str | None]:
    """Up to COMMENT_PAGES pages of a list from the cursor `after`, and the cursor to go on
    from (None when Meta has no more)."""
    found: list[dict[str, Any]] = []
    for _ in range(COMMENT_PAGES):
        params = {"fields": fields, "limit": str(COMMENTS_PAGE)}
        if after:
            params["after"] = after
        listed = _call(http, "GET", path, what, token, params)
        found += listed.get("data") or []
        paging = listed.get("paging") or {}
        after = (paging.get("cursors") or {}).get("after", "")
        if not paging.get("next") or not after:
            return found, None
    return found, after


def _comment(c: Mapping[str, Any], parent: str | None = None) -> dict[str, Any]:
    who = c.get("from") or {}
    return {
        "id": str(c["id"]),
        "account": who.get("id"),
        "username": who.get("username") or c.get("username"),
        "text": c.get("text") or "",
        "timestamp": c.get("timestamp"),
        "like_count": int(c.get("like_count") or 0),
        "parent_id": c.get("parent_id") or parent,
    }


def _media_id(http: httpx.Client, env: Mapping[str, str], media: str) -> str:
    """A media ID as given, or the ID of the account's media an Instagram link names."""
    if not (m := _INSTAGRAM.match(media)):
        return media
    instagram = account_of(http, env)["instagram"]
    found = media_ids(http, token_of(env), str(instagram), {m[1]}) if instagram else {}
    if m[1] not in found:
        raise ToolError(f"no post {media} among the Instagram account's latest media")
    return found[m[1]]


def comments_of(
    http: httpx.Client, env: Mapping[str, str], media: str, replies: bool = False, after: str = ""
) -> dict[str, Any]:
    """A media's comments newest first, each with its replies after it when asked, and the
    cursor to go on from when more remain."""
    token, what = token_of(env), "reading the comments"
    fields = COMMENT_FIELDS
    if replies:
        fields += f",replies.limit({COMMENTS_PAGE}){{{COMMENT_FIELDS}}}"
    try:
        path = f"{_media_id(http, env, media)}/comments"
        top, more = _edge(http, token, path, what, fields, after)
        out = []
        for c in top:
            out.append(_comment(c))
            if not replies:
                continue
            nested = c.get("replies") or {}
            under = list(nested.get("data") or [])
            paging = nested.get("paging") or {}
            if paging.get("next") and (cursor := (paging.get("cursors") or {}).get("after")):
                # ponytail: COMMENT_PAGES more pages of one comment's replies, the rest cut
                rest, _ = _edge(http, token, f"{c['id']}/replies", what, COMMENT_FIELDS, cursor)
                under += rest
            out += [_comment(r, str(c["id"])) for r in under]
    except Unpermitted as exc:
        raise Unpermitted(f"{exc}{COMMENTS_FIX}") from exc
    return {"comments": out, "after": more}


def reply_to(http: httpx.Client, env: Mapping[str, str], comment: str, text: str) -> dict[str, str]:
    """Post `text` as a public reply to an Instagram comment, the reply's id."""
    if not text.strip():
        raise ToolError("a reply needs text")
    token = token_of(env)
    try:
        sent = _call(
            http, "POST", f"{comment}/replies", "replying to the comment", token, {"message": text}
        )
    except Unpermitted as exc:
        raise Unpermitted(f"{exc}{COMMENTS_FIX}") from exc
    return {"id": str(sent["id"])}


def delete_comment_of(http: httpx.Client, env: Mapping[str, str], comment: str) -> dict[str, bool]:
    """Delete one of the account's Instagram comments (or one on its media); `deleted` is False
    when Meta says it no longer exists."""
    if not comment.strip():
        raise ToolError("deleting a comment needs its id")
    token = token_of(env)
    try:
        _call(http, "DELETE", comment, "deleting the comment", token)
    except Unpermitted as exc:
        raise Unpermitted(f"{exc}{COMMENTS_FIX}") from exc
    except ToolError as exc:
        # ponytail: Meta's wording is the only sign it is gone (code 100 is also a bad request)
        if "does not exist" in str(exc) and not str(exc).startswith("auth_failed"):
            return {"deleted": False}
        raise
    return {"deleted": True}


@mcp.tool(
    description="The comments of one of the account's Instagram media (its ID or link), newest"
    " first: id, account (the commenter's id), username, text, timestamp, like_count, parent_id;"
    " with replies, each comment's replies after it. `after` names where to go on from when more"
    " remain. Comments of restricted users are not shown."
)
def comments(media: str, replies: bool = False, after: str = "") -> dict[str, Any]:
    with httpx.Client(timeout=60.0) as http:
        return comments_of(http, os.environ, media, replies, after)


@mcp.tool(description="Reply publicly to an Instagram comment; answers the reply's id.")
def reply(comment: str, text: str) -> dict[str, str]:
    with httpx.Client(timeout=30.0) as http:
        return reply_to(http, os.environ, comment, text)


@mcp.tool(
    description="Delete one Instagram comment the account wrote (or one on its own media) by id;"
    " answers deleted, false when the comment no longer exists."
)
def delete_comment(comment: str) -> dict[str, bool]:
    with httpx.Client(timeout=30.0) as http:
        return delete_comment_of(http, os.environ, comment)


# Recent: posts made in the apps by hand, each Instagram Reel beside its Facebook copy


IG_RECENT_FIELDS = "id,timestamp,media_product_type,permalink,caption"
FB_RECENT_FIELDS = "id,created_time,description,permalink_url"
# A Reel shared from the Instagram app lands on the Page seconds later, once 1 h 44 min later.
PAIR_WINDOW = timedelta(hours=3)


def _utc(when: str) -> datetime:
    at = _at(when)
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _listed(
    http: httpx.Client, token: str, path: str, what: str, fields: str, since: str, limit: int
) -> list[dict[str, Any]]:
    """Up to `limit` items of a newest-first list made at or after `since` (both Graph lists
    take `since` in unix seconds), following the cursor."""
    params = {"fields": fields, "limit": str(min(limit, 100))}
    if since:
        params["since"] = str(int(_utc(since).timestamp()))
    found: list[dict[str, Any]] = []
    while len(found) < limit:
        listed = _call(http, "GET", path, what, token, params)
        page = listed.get("data") or []
        found += page
        paging = listed.get("paging") or {}
        after = (paging.get("cursors") or {}).get("after")
        if not page or not paging.get("next") or not after:
            break
        params["after"] = after
    return found[:limit]


def _text(caption: Any) -> str:
    return " ".join(str(caption or "").split())


def pair(
    instagram: list[dict[str, Any]], facebook: list[dict[str, Any]]
) -> list[dict[str, Any] | None]:
    """The Facebook copy of each Instagram Reel, by index (None without one): the same caption
    first, else the nearest in time within PAIR_WINDOW. A Facebook Reel pairs at most once."""
    copies: list[dict[str, Any] | None] = [None] * len(instagram)
    free = list(facebook)

    def apart(ig: Mapping[str, Any], fb: Mapping[str, Any]) -> timedelta:
        return abs(_utc(str(fb["created_time"])) - _utc(str(ig["timestamp"])))

    def take(i: int, fits: Callable[[Mapping[str, Any]], bool]) -> None:
        if fitting := [fb for fb in free if fits(fb)]:
            copies[i] = min(fitting, key=lambda fb: apart(instagram[i], fb))
            free.remove(copies[i])

    for i, ig in enumerate(instagram):
        if caption := _text(ig.get("caption")):
            take(i, lambda fb, c=caption: _text(fb.get("description")) == c)
    for i, ig in enumerate(instagram):
        if copies[i] is None:
            take(i, lambda fb, ig=ig: apart(ig, fb) <= PAIR_WINDOW)
    return copies


def recent_of(
    http: httpx.Client, env: Mapping[str, str], since: str = "", limit: int = 25
) -> dict[str, Any]:
    """The posts made since `since` on Instagram and the Page, newest first, each Instagram Reel
    with its Facebook copy; a Platform Meta fails is named under `failed`, the other still
    answers. `newest` is the latest time seen, to pass back as `since`."""
    if since:
        try:
            _utc(since)
        except ValueError as exc:
            raise ToolError(f"since {since!r} is not an ISO time") from exc
    who, token = account_of(http, env), token_of(env)
    found: dict[str, list[dict[str, Any]]] = {"instagram": [], "facebook": []}
    failed: dict[str, str] = {}
    lists = {
        "instagram": (f"{who['instagram']}/media", "listing the Instagram posts", IG_RECENT_FIELDS),
        "facebook": (f"{who['page']}/video_reels", "listing the Page's Reels", FB_RECENT_FIELDS),
    }
    for platform, (path, what, fields) in lists.items():
        if platform == "instagram" and not who["instagram"]:
            failed[platform] = "the Page has no linked Instagram account"
            continue
        try:
            found[platform] = _listed(http, token, path, what, fields, since, limit)
        except ToolError as exc:
            if str(exc).startswith("auth_failed"):
                raise
            failed[platform] = str(exc)
    if len(failed) == len(PLATFORMS):
        raise ToolError("; ".join(f"{p}: {failed[p]}" for p in PLATFORMS))

    instagram, facebook = found["instagram"], found["facebook"]
    copies = pair(instagram, facebook)
    paired = {id(fb) for fb in copies if fb}
    posts = [
        {"instagram": _ig_post(ig), "facebook": _fb_post(fb) if fb else None, "at": ig["timestamp"]}
        for ig, fb in zip(instagram, copies, strict=True)
    ] + [
        {"instagram": None, "facebook": _fb_post(fb), "at": fb["created_time"]}
        for fb in facebook
        if id(fb) not in paired
    ]
    posts.sort(key=lambda p: _utc(str(p["at"])), reverse=True)
    newest = _utc(str(posts[0]["at"])).isoformat() if posts else since
    out = {"posts": [{k: v for k, v in p.items() if k != "at"} for p in posts], "newest": newest}
    return out | ({"failed": failed} if failed else {})


def _ig_post(ig: Mapping[str, Any]) -> dict[str, Any]:
    keys = ("permalink", "timestamp", "caption", "media_product_type")
    return {"id": str(ig["id"]), **{k: ig.get(k) for k in keys}}


def _fb_post(fb: Mapping[str, Any]) -> dict[str, Any]:
    link = str(fb.get("permalink_url") or f"https://www.facebook.com/reel/{fb['id']}")
    if link.startswith("/"):  # Meta answers the Page's own path for some Reels
        link = f"https://www.facebook.com{link}"
    return {
        "id": str(fb["id"]),
        "permalink": link,
        "created_time": fb.get("created_time"),
        "description": fb.get("description"),
    }


@mcp.tool(
    description="The posts made on the Instagram account and the Facebook Page since `since` (ISO"
    " time; empty: the newest `limit`), newest first, as {instagram, facebook} pairs: a Reel"
    " shared from the Instagram app to the Page is one pair, matched by caption, else by time."
    " Either side may be null. `newest` is the latest time seen, to pass as the next `since`;"
    " `failed` names a Platform Meta failed while the other still answers."
)
def recent(since: str = "", limit: int = 25) -> dict[str, Any]:
    with httpx.Client(timeout=60.0) as http:
        return recent_of(http, os.environ, since, limit)


if __name__ == "__main__":  # pragma: no cover - started as a subprocess
    mcp.run("stdio")
