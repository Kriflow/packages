# tiktok

The TikTok connector: reads a world's own TikTok account through TikTok's official
[Social MCP server](https://business-api.tiktok.com/portal/docs/how-to-connect-a-custom-agent-to-tiktok-social-mcp-server-as-a-developer/v1.3).
It is read-only: it has no tool that posts, replies, hides or deletes.

It is a Connector Package (ADR 0019) of kind `tool`, called by a swarm stage's agents. No world is
given it: enable it on the Connectors page of each world that wants it.

| Tool | Answers |
|---|---|
| `account` | `handle`, `name` and `followers` of the connected account |
| `videos` | `videos`: the newest posts (`limit`, 50 by default, at most 500) with TikTok's own field names: `item_id`, `create_time`, `caption`, `share_url`, `video_duration`, `video_views`, `likes`, `comments`, `shares`, `favorites`, `new_followers`, `reach`, `average_time_watched`, `full_video_watched_rate` |

TikTok brings reach and watch time 1 to 2 days late. It answers a reach of 0 until then, which
`videos` leaves out for a video that has views.

## Setup

One field, **TikTok account** (`tiktok`), a TikTok sign-in (Kriflow's docs, OAuth sign-in): Kriflow
keeps the token set and starts the connector with a current access token as `TIKTOK_ACCESS_TOKEN`.
An access token lasts a day and is refreshed by Kriflow; the refresh token lasts a year.

1. Once per Kriflow install, register it with TikTok. Put the
   address you open Kriflow at in place of `<Kriflow address>`:

   ```sh
   curl 'https://business-api.tiktok.com/open_mcp/tt-ads-mcp-organic-social/oauth/tiktok/register' \
     --header 'Content-Type: application/json' \
     --data '{"client_name": "Kriflow", "redirect_uris": ["<Kriflow address>/api/setup/oauth/callback"], "token_endpoint_auth_method": "none", "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]}'
   ```

   TikTok takes plain `http://` only for `localhost`; any other address must be `https://`. Up to
   5 redirect URIs fit in the list.
2. On the Connectors page enable **TikTok** and save the answer's `client_id` as **TikTok account
   client ID**. Leave **TikTok account client secret** empty: TikTok issues none. The client ID is
   shared by every world.
3. In each world choose **Sign in** and allow access with that world's TikTok account.

TikTok's consent covers everything its server can do, posting and comments included. This package
calls only the two tools that read, `account_user_get` and `account_user_post_list_get`.

## Tests

`test_tiktok.py` runs both tools against a fake TikTok on a local port, and installs the package
through the real install path with a fake sign-in. It never calls TikTok.
