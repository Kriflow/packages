# github_pr

Commits a connector stage's input files under one folder of a GitHub repository, in one commit
on a new branch, and opens a pull request into a base branch. It uses GitHub's REST API only
(the git data API for the blobs, tree, commit and branch, then pulls), no git binary. It is a
Connector Package, off until a world enables it.

## Setup

**GitHub token** (`token`, reaching the connector as `GITHUB_PR_TOKEN`), a Credential,
required. Make a fine-grained personal access token on github.com (Settings, Developer settings,
Fine-grained tokens) for the one repository, with **Contents** and **Pull requests**: read and
write. It is never shown again, logged or put in an answer.

**Repository** (`repo`, reaching the connector as `GITHUB_PR_REPO`), required: `owner/name`, the
repository the token is for. A stage's `params.repo` may name another.

Saving runs the Setup test (`check_token`): it reads the repository and its pull requests with
the token and writes nothing, so it cannot prove write access; the first stage does.

## The stage

```yaml
- connector: handoff
  calls: github_pr
  inputs: [script.rpy, breakdown.md, episode.json, SOURCE.md]
  output: pr.md
  params:
    repo: owner/name          # optional, else the Setup's repository
    base: main                # optional
    branch: reel/cat-sleep
    folder: episodes/cat-sleep
    title: "Cat sleep (reel)"
    body: "From https://example.com/reel, run ..."
```

Each input is committed as `<folder>/<its file name>`, in one commit whose message is the title,
on top of `base`. The output `pr.md` has frontmatter `number`, `url` and `branch`, and one line
of text. The tool answers the same three.

It refuses, writing nothing:

- a `folder` that is absolute or climbs out with `..`, or two inputs with the same file name;
- a `folder` that already exists on `base`;
- a `branch` that exists with other commits.

A retry is safe: an open pull request from the branch is returned as it is, and a branch whose
only commit holds the same files gets its pull request opened. Folders of files beside an input
are not committed in this version.

## Tests

`test_github_pr.py` runs against a fake GitHub (httpx's MockTransport over an in-memory
repository): the happy path, a retry, a conflicting branch, a path escape, an existing folder, a
bad token. Then the package is installed through the core's install path and started over stdio.
No real GitHub calls. Run them as the repository's README says (Tests).
