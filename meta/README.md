# meta

The Meta connector: it posts Reels to a world's Instagram account and the Facebook Page it is
linked to through Meta's Graph API (v26.0). It is our own small MCP server (ADR 0015) and a
Connector Package (ADR 0019), one of Kriflow's default packages: on startup Kriflow installs it
from its release tag here into `<data dir>/packages/meta/<version>/` and enables it for every world that
has not decided otherwise. Everything Kriflow knows of it is `kriflow-connector.toml`.

It posts Reels to Instagram and the Facebook Page, a retry never posts twice, and it reads
back their views as Outcomes. It also reads the comments of an Instagram post and replies to one
(`comments`, `reply`) and deletes a comment of its own (`delete_comment`), for whoever calls its
tools. `recent` lists what was posted lately on both Platforms, so a workflow can pick up Reels
posted by hand in the Instagram app.

## The stage

```yaml
  - gate: review
    ask: Watch it. Approve or send back with a note.
  - connector: post
    calls: meta
    input: short.mp4
    params:
      platforms: [instagram, facebook]   # the default; either one alone works too
      metadata: script.md   # its frontmatter's title, description and hashtags win
      share_to_feed: true   # the default: in the profile grid too, not only Reels
      cover_at: 2.5         # the second the cover shows
      trial: false          # true: a Trial Reel, shown to non-followers first
      visibility: public    # draft: a Facebook draft only the Page's admins see
      schedule: +1d 09:00   # Facebook only, 10 minutes to 29 days ahead
      comment: Name it. Wrong answers only   # optional: commented on each post once it is up
```

The caption is the description, or the title when there is none, then a blank line and the
hashtags as one `#a #b` line. The metadata file's frontmatter wins over the params; `tags` are
ignored. The gate shows the caption, hashtags and comment to edit, and the Platforms, visibility, schedule,
Trial Reel, share to feed, cover and video as they will go. The connector never adds text of its
own.

The preview lists each problem with its Platform. `Instagram: ...`: a caption over 2,200
characters (hashtags included), more than 30 hashtags, a hashtag that is not one word, more than
20 @mentions, any `schedule` (Instagram cannot schedule; schedule the workflow instead) and
`visibility: draft` (Instagram has no drafts). `Facebook: ...`: a video over 90 seconds, a
schedule that has passed or is not 10 minutes to 29 days ahead, and a scheduled draft. With no
input, an unreadable schedule, or a param of the wrong kind, the stage cannot run either.

The core names the input to the preview by its file name, so the preview measures the video only
when it can read it. `publish` measures it again (from the MP4's `mvhd` header) before posting to
Facebook: a video over 90 seconds fails on Facebook and still posts to Instagram.

On Instagram, `publish` creates a Reels container (`upload_type=resumable`, with the caption,
`share_to_feed`, `thumb_offset` from `cover_at` and, for a Trial Reel, `trial_params` with
graduation `MANUAL`, so it stays a trial until you share it to followers in the app), uploads the
file itself to `rupload.facebook.com` (no public URL), checks the container's `status_code` every
10 seconds for up to 10 minutes until it is `FINISHED` (`ERROR` or `EXPIRED` fails with Meta's
reason), then publishes it with `media_publish`. It answers the post's media ID as `id` and its
permalink under `links.instagram`.

On the Facebook Page, `publish` starts the Page's Reels upload (`video_reels` with
`upload_phase=start`), uploads the file itself to `rupload.facebook.com`, then finishes it with
the caption as `description` and a `video_state` of `PUBLISHED`, `DRAFT` (`visibility: draft`)
or `SCHEDULED` (with `scheduled_publish_time` from `schedule`, and `status: scheduled` and
`scheduled_for`). Its link is `https://www.facebook.com/reel/<video id>` under `links.facebook`.
Every answer says `public`: false for a draft, which only the Page's admins see, else true.

One publish record holds each Platform's link under `links` and each failure under `failed`; `id`
is Instagram's media ID, or Facebook's video ID when Instagram did not post. The stage fails only
when no Platform posted.

With a `comment` (a param, the metadata file's `comment`, or the gate's edit), each Platform's
post gets it as a comment right after it is up: `POST <media id>/comments` on Instagram,
`POST <video id>/comments` on Facebook, with the text as `message`. The answer records each
comment's ID under `comments` (by Platform) and each failure under `comment_failed`; a failed
comment never fails the post. The comment ID is kept in the stage's record too, so a retry never
comments twice. A sign-in without the permission to comment answers "sign in to Meta again" in
`comment_failed`. Pinning it stays manual: neither platform pins by API.

Meta has no idempotency key, so a stage keeps what it posted in `meta-<key>.json` in its folder of
the run (`<world>/runs/<run>/<stage>/`), named after the stage's Idempotency Key: each Platform's
container or video ID once its file is uploaded (Facebook's from the start), then its post once
finished. A retry of the stage reads it and redoes only Platforms without a finished post, which
it answers as recorded. A recorded Instagram container is published (`FINISHED`), found among
the account's newest 25 posts by its caption when Meta published it but its answer was lost
(`PUBLISHED`), or made again after 24 hours (`EXPIRED`); its file is never uploaded again. A
recorded Facebook video is answered when its `publishing_phase` is complete, uploaded to again
when its upload never completed, then finished. A stage visited again gets a new key, so a new
record.

This record is the call's Publish Record, and the package declares that its publish resumes
safely (`safe_resume`), so a publish cut off by a deploy is called again with the same key. The
record starts with a fingerprint (the file's hash, the run and the key) and the time, before the
first byte goes out, and is written whole beside itself, then renamed into place, so a cut never
leaves it half written. A Platform that finds its post from an earlier try is answered as found,
and when every Platform's was, the answer carries `already_posted`. It answers `unsure:` instead
of posting blind when the record cannot be read, the file differs from the fingerprint's, or a
check of a recorded container or video fails; Kriflow then asks "Did this post go out?". The
caption is only a hint: a `PUBLISHED` container is matched to a post with its caption made since
the record began, and none is unsure. With two Platforms, an unsure one beside one that posted
is listed under `failed` with its `unsure:` reason, so the one that posted is never posted again.
## Setup

Two fields per world, so each world posts as its own brand's Page and Instagram account, and one
shared:

- **Login configuration ID** (`meta_config_id`), shared by every world: the ID of the app's
  login configuration, in the Meta app under Facebook Login for Business, Configurations.
  Sign-in sends it as the authorize URL's `config_id` (`authorize_settings`, Kriflow's README,
  OAuth sign-in) and refuses to start without it.
- **Meta account** (`meta`), a Facebook sign-in (Kriflow's README, OAuth sign-in) that this
  package finishes (ADR 0029). After Kriflow exchanges the code, the package's `signed_in` tool
  swaps the token for a long-lived one, lists the account's Pages and keeps the token of the one
  Page with a linked Instagram account. A Page token made this way never expires, so it is never
  refreshed. The connector gets it as `META_ACCESS_TOKEN`.
- **Facebook Page** (`page`), optional: only when the account manages several Pages with a linked
  Instagram account, the name or ID of the one to post to, as `META_PAGE`. Sign in again after
  changing it. Without it, such a sign-in fails naming the Pages it found.

Once: create a Meta app of type Business with Facebook Login for Business, add a login
configuration for a user access token with `pages_show_list`, `pages_read_engagement`,
`pages_manage_posts`, `instagram_basic`, `instagram_content_publish`, `read_insights`,
`instagram_manage_insights`, `instagram_manage_comments` and `pages_manage_engagement` (the last two for the `comment`; plus
`business_management` when the app belongs to a business portfolio), and add the redirect URI the
Connectors page shows, `<the address you open Kriflow at>/api/setup/oauth/callback`, to Valid
OAuth Redirect URIs. While the app is in Development mode, everyone with a role on it can grant
every permission, so the operator's own Pages need no App Review. Link the Instagram account
(Professional, Business or Creator) to the Facebook Page.

Then on the Connectors page save the configuration's ID as **Login configuration ID** and the
app's ID and secret as **Meta account client ID** and **client secret** (all shared by every
world), and **Sign in** in each world.

A token Meta refuses (error code 190, or an `OAuthException`) fails the call with `auth_failed`
and marks the account **Needs sign-in**; sign in again from the Connectors page. Before 1.1.0
the login configuration needed no comment permissions: add `instagram_manage_comments` and
`pages_manage_engagement` to it and sign in again once, or the `comment` is recorded as failed.
Before 1.2.0 it needed no `instagram_manage_insights`: add it and sign in again, or Instagram's
Outcomes are left out with a notice. From 1.4.0 `comments` and `reply` (and from 1.5.0 `delete_comment`) need `instagram_manage_comments` too
(with `instagram_basic` and `pages_read_engagement`, already listed): a login configuration made
before 1.1.0 lacks it, so add it and sign in again once, or both fail saying so.

## What it answers

- `signed_in` (called by the core after the code exchange, never by a stage) takes
  `access_token`, `client_id` and `client_secret` and answers `{"access_token": <the Page
  token>, "expires_at": null}`. It fails, naming the Pages, when none or several have a linked
  Instagram account, or when the `page` Setting names no Page or one without Instagram.
- `account` answers the Page the token is for and its Instagram account ID (`page`,
  `instagram`), read with `me?fields=id,instagram_business_account`, as each call will start.
- `outcomes` (the Outcomes Capability, ranked by `views`) answers, for every post with an
  Instagram or Facebook link (its own, or one Upload-Post made), `instagram_views` (the media
  insights metric `views`), `facebook_views` (the Reel's `video_insights` metric
  `fb_reels_total_plays`) and their sum `views`. For an Instagram Reel it reads `views` (which
  replaced Reels `plays` in Graph v22), `reach` and `ig_reels_avg_watch_time` in one call and adds
  `instagram_reach` and `instagram_avg_watch_seconds`; a post Meta refuses those for (a photo)
  falls back to its views. A single-Platform post answers its Platform's
  metric and `views`. An Instagram link names a shortcode, not a media ID, so the account's latest
  1,000 media are listed to find it; a post that is not among them, or not the world's account's,
  is left out. Meta failing for one post leaves out only that post's Platform; a refused token
  fails the call with `auth_failed`. A sign-in without the insights permission of a Platform
  (`instagram_manage_insights` for Instagram, `read_insights` for Facebook; Meta's error codes
  10 and 200 to 299) is no failure: that Platform is skipped for the pass and the answer's
  `_notice` names the permission to add and says to sign in again, while the other Platform's
  numbers still count.

- `comments` takes `media` (an Instagram media ID, or the post's link, found among the
  account's latest 1,000 media), `replies` (default false) and `after`, and answers `comments`,
  newest first as Meta orders them, each with `id`, `account` (the commenter's Instagram-scoped
  id, Meta's `from.id`), `username`, `text`, `timestamp`, `like_count` and `parent_id` (null for
  a top-level comment). It reads `GET <media>/comments`, which lists top-level comments only, 50
  a page, and follows the cursor for up to 20 pages (1,000 comments); when more remain, `after`
  is the cursor to call again with, else null. With `replies: true` each comment's replies come
  right after it, with `parent_id` set: the first 50 through the comment's `replies` field, the
  rest through `GET <comment>/replies`. Meta leaves out comments of users the account
  restricted, so they never appear. It is polling: call it again to see new comments.
- `reply` takes `comment` (a comment's `id`) and `text` and posts one public reply as the
  account (`POST <comment>/replies` with `message`), answering the reply's `id`. Empty text is
  refused before Meta is called. Meta's error is answered as it is (`replying to the comment
  failed (<status>): <Meta's message>`); a refused token fails with `auth_failed`, and a missing
  permission adds what to add and to sign in again. A failed reply is never retried by the
  connector, so a caller retrying it may reply twice.
- `delete_comment` takes `comment` (a comment's `id`) and deletes it (`DELETE <comment>`): a
  comment the account wrote, such as one of its replies, or any comment on its own media. It
  answers `deleted: true`, or `deleted: false` when Meta says the comment does not exist (already
  deleted), so a caller may retry it. Any other error is answered as it is (`deleting the comment
  failed (<status>): <Meta's message>`), with `auth_failed` and the permission hint as for `reply`.

- `recent` takes `since` (an ISO time; empty for just the newest) and `limit` (default 25) and
  answers `posts`, newest first, each `{"instagram": {id, permalink, timestamp, caption,
  media_product_type} | null, "facebook": {id, permalink, created_time, description} | null}`,
  and `newest`, the latest time seen (or `since` when nothing is new), to pass as the next
  `since`. It reads `GET <instagram>/media` and the Page's `GET <page>/video_reels`, both with
  `since` in unix seconds, following the cursor until `limit` items or no more. A Reel shared
  from the Instagram app to the Page has the caption as its description and is made seconds
  (once 1 h 44 min) later, so each Instagram post is paired with the Facebook Reel of the same
  caption (whitespace aside), else the nearest one made within 3 hours; one Facebook Reel pairs
  once, and unpaired posts on either side come alone. A Platform Meta fails (a missing
  permission, an error, a Page without Instagram) is named under `failed` while the other still
  answers; both failing, or a refused token (`auth_failed`), fails the call. Everything posted
  is listed, whoever posted it, so a caller keys what it keeps by the Instagram media id.

A stage that posts only a Facebook draft (`platforms: [facebook]`, `visibility: draft`) posts
privately and needs no gate (`private_when`); every stage with Instagram is gated.

## Tests

`test_meta.py` covers `signed_in` and the account lookup against a fake Graph API (httpx's
MockTransport): the long-lived exchange, the Page kept with one or several Pages, the `page`
Setting, Pages without Instagram and `auth_failed`. Then the preview (the caption, metadata and
edits, every problem) and the Instagram publish in order (container, upload, wait, publish), its
params and a container that fails processing. Then the Facebook Page: the MP4 length, the Facebook
problems, start, upload and finish, draft and scheduled states, a long video that still posts to
Instagram and one Platform failing while the other posts. Then retries: the same container
published or found after Instagram's upload, the same video finished or answered after
Facebook's start, only Facebook redone after Instagram posted, and a new key never reading another
stage's record. Then `outcomes`: views per Platform and their sum, another connector's Instagram
link, posts left out, one post's error, and a missing insights permission answered as a
notice per Platform. Then `comments` and `reply` against a fake comment thread: every page
of top-level comments and their fields, replies after their comment across their own pages,
stopping after the pages with the cursor to go on from, a post's link, a missing permission,
Meta's error, empty text and a refused token; `delete_comment` deleting, a comment already
gone, Meta's other errors and a refused token. Then `recent`: pairing by caption, the nearest
Reel in time when captions differ and each Reel paired once, one Platform failing while the
other answers, both failing, and `since` with cursor paging up to `limit`. Then the package installed through the
real install path, answering over stdio MCP in its sandbox, and a workflow with an Instagram stage
and no gate refused when saved. Run it with `tools/test_packages.sh <core checkout> meta` from the repository
root.
