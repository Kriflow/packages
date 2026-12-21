# github

The GitHub CLI for stages: agents in swarm stages and connector stages run `gh` with the
package's token, as far as that token allows. Plus `open_pr`, the one write gh cannot do without
a clone: a stage's files committed under one folder on a new branch, as a pull request, over
GitHub's REST API. It is a Connector Package, off until a world enables it.

## Setup

**GitHub token** (`token`, reaching the connector as `GITHUB_TOKEN`), a Credential, required.
Saving runs the Setup test (`check_token`): it signs in and lists the repositories the token
reaches, writing nothing. The token is never shown again, logged or put in an answer.

### What the token should allow

The token is the real limit on what stages can do, so give it only what the world needs. Use a
fine-grained personal access token (github.com, Settings, Developer settings, Fine-grained
tokens) on only the repositories stages should touch, with:

- **Contents**: read and write (`open_pr`, `gh release`, `gh repo clone`);
- **Pull requests**: read and write (`open_pr`, `gh pr`);
- **Issues**: read and write, if stages open or comment on issues (`gh issue`);
- **Metadata**: read (always given).

Leave out **Administration** (deleting or renaming repositories, changing settings), and
anything else no stage needs (Actions, Secrets, Workflows, Webhooks). A classic token is broader
than any of this; don't use one.

## Tools

The package is a tool connector for swarm stages and connector stages. A connector stage picks a
tool with `params.tool`; without it the stage calls `github`, which is `open_pr`. The package
cannot limit a tool to one stage type, so agents in a swarm stage see `open_pr` too.

### gh

Runs the bundled gh with `args`, a list of strings (no shell: gh is executed directly), and
answers `exit_code`, `stdout` and `stderr` (each cut at 100,000 characters). `cwd` is a folder
inside the stage folder (`KRIFLOW_STAGE_DIR`) to run in; one outside it is refused. In a
connector stage, stdout is written to the stage's output and a non-zero exit fails the stage.

```yaml
- connector: issue
  calls: github
  output: issue.txt
  params:
    tool: gh
    args: [issue, create, --repo, owner/name, --title, "Render failed", --body, "See the run."]
```

Guards, as a backstop to the token's own permissions:

- Refused commands: `auth`, `extension`/`ext`, `alias`, `config`, `codespace`/`cs`, `secret`,
  `variable`/`var`, `attestation`, `ssh-key`, `gpg-key`; `--show-token` anywhere; `gh api` on
  `/user/keys`, `/authorizations` and `/applications`.
- gh runs with only `GH_TOKEN`, a fresh temporary `HOME` and gh config folder (no gh config of
  the host), `GH_NO_UPDATE_NOTIFIER=1`, `GH_PROMPT_DISABLED=1`, `NO_COLOR=1`, and a `PATH` of
  gh's folder then `/usr/bin:/bin` (for git, which `gh repo clone` and `gh pr checkout` need).
  Of the process's environment it keeps only the proxy variables (`HTTPS_PROXY`, `NO_PROXY` and
  the like, either case) and `SSL_CERT_FILE`/`SSL_CERT_DIR`: the connector sandbox lets the
  network out only through its proxy, so without them every gh call fails to connect.
- The token is replaced by `***` in stdout and stderr.

The install step downloads gh 2.108.0 for Linux x64 from GitHub's releases, checks its pinned
SHA-256 and unpacks it to `vendor/gh/` (`fetch.py`). Elsewhere it downloads nothing and the tool
runs a `gh` found on PATH.

### open_pr

Commits the stage's `inputs`, each as `<folder>/<its file name>` (files ending `.sh` as
executable), in one commit, with the title as its message, on a new `branch` on top of `base`
(main), then opens a pull request. Params `repo` (`owner/name`, any repository the token
reaches), `branch`, `folder`, `title`, `body`, `base`, `vars`, `update`. Output `pr.md`:
frontmatter `number`, `url`, `branch`. The body gets a last line naming the Kriflow run (and its world).

`branch`, `folder`, `title` and `body` may hold `{name}` placeholders, filled from the
frontmatter of the input whose file name `vars` gives (flat `key: value` lines). Without such an
input, `vars` names an entry of a `.zip` input (its path in the zip, `SOURCE.md` at its top), so a
zip that already holds the file need not be given it again, which would commit it twice and be
refused. A name that frontmatter lacks fails the stage before anything is written.

It refuses, writing nothing, a `folder` that is absolute or climbs out with `..`, two inputs
with the same file name, a `folder` that already exists on `base`, and a `branch` that exists
with other commits. A retry is safe: an open pull request from the branch is returned as it is,
and a branch whose only commit holds the same files gets its pull request opened. Only the named
input files are committed, not folders beside them.

**A `.zip` input** is unpacked under `folder`, keeping its subfolders (`episode.zip` holding
`beats/b1.json` becomes `<folder>/beats/b1.json`); entries ending `.sh` or with an executable bit
are executable. Refused, writing nothing: an entry that is absolute or climbs out with `..`, a
link or any other non-regular file, a file over 100 MB (GitHub's limit) and over 200 MB in all
(flat inputs count too). Binary files (a `.wav`) go up as base64 blobs like any other.

**`update: true`** adds one commit, with the title as its message, to a `branch` that already
has an open pull request (one open_pr made, or any other): afterwards `<folder>/` holds exactly
the inputs, so files under it that are not among them are deleted in that commit; files outside
the folder are untouched. Nothing is commented; `pr.md` names the same pull request. A retry whose
files the branch already holds commits nothing. A branch without an open pull request is refused;
a branch that does not exist yet is made as without `update`. Without `update` everything above
holds as it was.

```yaml
- connector: handoff
  calls: github
  inputs: [SOURCE.md, script.rpy, breakdown.md, episode.json, build.sh]
  output: pr.md
  params:
    tool: open_pr
    repo: owner/episodes
    vars: SOURCE.md            # its frontmatter has slug, title, url
    branch: "reel/{slug}"
    folder: "episodes/{slug}"
    title: "{title} (reel)"
    body: "From {url}"

- connector: episode-to-pr       # later: the built episode folder, on the same pull request
  calls: github
  inputs: [episode.zip]           # holds SOURCE.md at its top
  output: pr-build.md
  params:
    tool: open_pr
    repo: owner/episodes
    vars: SOURCE.md              # read from inside episode.zip
    branch: "reel/{slug}"
    folder: "episodes/{slug}"
    title: "{title}: built episode"
    update: true
```

## Tests

`test_github.py`: `open_pr` against a fake GitHub (httpx's MockTransport over an in-memory
repository): the happy path, a retry, a conflicting branch, a path escape, an existing folder, a
bad token, placeholders filled (from an input or from an entry of a zip input) and an unknown one, the `.sh` mode and the run line. `gh` against
a fake gh binary: a run in the stage folder, the minimal environment, token redaction, every
refused command and a cwd outside the stage folder. Then the package is installed through the
core's install path and started over stdio. No real GitHub calls. Run them as the repository's
README says (Tests).
