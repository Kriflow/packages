# github

Writes to GitHub from connector stages, over its REST API only (no git binary): opens a pull
request with a stage's files, opens an issue, or comments on an issue or pull request. Its
`stage_types` are connector only, so agents in swarm stages never hold its write access. It is a
Connector Package, off until a world enables it.

## Setup

**GitHub token** (`token`, reaching the connector as `GITHUB_TOKEN`), a Credential, required.
Make a fine-grained personal access token on github.com (Settings, Developer settings,
Fine-grained tokens) for the repositories stages may write to, with **Contents**, **Pull
requests** and **Issues**: read and write (only what the tools you use need). It is never shown
again, logged or put in an answer.

Saving runs the Setup test (`check_token`): it signs in and lists the repositories the token
reaches, writing nothing.

## Tools

A stage picks one with `params.tool`; without it the stage calls `github`, which is `open_pr`.
Every tool takes `params.repo` (`owner/name`, any repository the token reaches) and writes its
`output` with frontmatter and one line of text.

- **`open_pr`**: commits the stage's `inputs`, each as `<folder>/<its file name>`, in one commit
  (its message the title) on a new `branch` on top of `base` (main), then opens a pull request.
  Params `branch`, `folder`, `title`, `body`, `base`. Output `pr.md`: `number`, `url`, `branch`.
  It refuses, writing nothing, a `folder` that is absolute or climbs out with `..`, two inputs
  with the same file name, a `folder` that already exists on `base`, and a `branch` that exists
  with other commits. A retry is safe: an open pull request from the branch is returned as it
  is, and a branch whose only commit holds the same files gets its pull request. Only the named
  input files are committed, not folders beside them.
- **`create_issue`**: params `title`, `body`, `labels` (each must exist in the repository).
  Output `issue.md`: `number`, `url`. A retried call opens a second issue.
- **`comment`**: params `number` (an issue or pull request) and `body`. Output `comment.md`:
  `id`, `url`.

## Example

A workflow handing an episode folder to a repository for review:

```yaml
- connector: handoff
  calls: github
  inputs: [script.rpy, breakdown.md, episode.json, SOURCE.md]
  output: pr.md
  params:
    tool: open_pr
    repo: owner/episodes
    branch: reel/cat-sleep
    folder: episodes/cat-sleep
    title: "Cat sleep (reel)"
    body: "From https://example.com/reel"
```

## Tests

`test_github.py` runs against a fake GitHub (httpx's MockTransport over an in-memory
repository): for `open_pr` the happy path, a retry, a conflicting branch, a path escape, an
existing folder and a bad token; a happy path and an error for `create_issue` and `comment`;
then the package installed through the core's install path and started over stdio. No real
GitHub calls. Run them as the repository's README says (Tests).
