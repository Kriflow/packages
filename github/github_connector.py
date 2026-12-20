"""The github connector: a stdio MCP server that writes to GitHub from connector stages, over
its REST API only. No git binary. Every tool takes `repo` (owner/name, any repository the token
reaches) and writes its output file's frontmatter.

`open_pr` (also `github`, the default tool of a stage calling this package) commits the stage's
`input_paths`, each as `<folder>/<its file name>`, in one commit on a new `branch` on top of
`base` (git data API: blobs, a tree, a commit, a ref), then opens a pull request. A retry is
safe: an open pull request from the branch is returned as it is, and a branch whose only commit
holds the same files gets its pull request. A branch with other commits, a folder already on
base and a folder outside the repository are refused. `create_issue` opens an issue, `comment`
comments on an issue or pull request. `check_token` is its Setup test. The token arrives as
`GITHUB_TOKEN` and is never logged or answered.
"""

import base64
import os
import re
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

API = "https://api.github.com"
_REPO = re.compile(r"^(?!\.{1,2}/)[\w.-]+/(?!\.{1,2}$)[\w.-]+$")

mcp = MCPServer("github")


def _token() -> str:
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        raise ToolError("github needs its token: set it up on the Connectors page")
    return token


def _client() -> httpx.Client:
    return httpx.Client(
        base_url=API,
        headers={
            "Authorization": f"Bearer {_token()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout=httpx.Timeout(60, connect=10),
    )


def _call(http: httpx.Client, method: str, path: str, **kw: Any) -> Any:
    """The JSON of a 2xx answer, None for a 404 GET; else a ToolError saying what GitHub said."""
    r = http.request(method, path, **kw)
    if r.status_code == 404 and method == "GET":
        return None
    if r.is_success:
        return r.json() if r.content else {}
    try:
        said = r.json().get("message") or r.text
    except ValueError:
        said = r.text
    hint = {
        401: "the token was refused; set a valid one on the Connectors page",
        403: "the token may not do this; it needs Contents and Pull requests: read and write",
        404: "the repository is not there or the token cannot see it",
    }.get(r.status_code, "")
    message = f"GitHub answered {r.status_code} to {method} {path}: {said}"
    if hint:
        message += f" ({hint})"
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        message = message.replace(token, "***")
    raise ToolError(message[:500])


def _folder(folder: str) -> str:
    p = PurePosixPath(folder.strip().strip("/"))
    if not str(p) or str(p) == "." or ".." in p.parts or folder.strip().startswith("/"):
        raise ToolError(f"folder {folder!r} must be a relative path inside the repository")
    return str(p)


def files_of(folder: str, input_paths: list[str]) -> dict[str, bytes]:
    """Repository path to content: each input as <folder>/<its file name>."""
    root = _folder(folder)
    out: dict[str, bytes] = {}
    for path in input_paths:
        src = Path(path)
        if not src.is_file():
            raise ToolError(f"github: input {path!r} is no file")
        target = str(PurePosixPath(root) / src.name)
        if not target.startswith(root + "/") or ".." in PurePosixPath(target).parts:
            raise ToolError(f"github refuses {target!r}: it is outside {root}/")
        if target in out:
            raise ToolError(f"github: two inputs are both named {src.name}")
        out[target] = src.read_bytes()
    if not out:
        raise ToolError("github needs inputs: the files to commit")
    return out


def _tree(http: httpx.Client, repo: str, base_tree: str, files: dict[str, bytes]) -> str:
    entries = []
    for path, content in sorted(files.items()):
        blob = _call(
            http,
            "POST",
            f"/repos/{repo}/git/blobs",
            json={"content": base64.b64encode(content).decode(), "encoding": "base64"},
        )
        entries.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
    made = _call(
        http, "POST", f"/repos/{repo}/git/trees", json={"base_tree": base_tree, "tree": entries}
    )
    return made["sha"]


def _open_pr(http: httpx.Client, repo: str, branch: str) -> dict[str, Any] | None:
    owner = repo.split("/")[0]
    found = _call(
        http, "GET", f"/repos/{repo}/pulls", params={"head": f"{owner}:{branch}", "state": "open"}
    )
    return found[0] if found else None


def open_pr(
    http: httpx.Client,
    repo: str,
    base: str,
    branch: str,
    folder: str,
    title: str,
    body: str,
    input_paths: list[str],
) -> dict[str, Any]:
    """The pull request's number, url and branch, made or found."""
    _repo(repo)
    if not branch or branch.startswith("-") or ".." in branch or branch == base:
        raise ToolError(f"github needs a new branch name, got {branch!r}")
    if not title.strip():
        raise ToolError("github needs params.title")
    files = files_of(folder, input_paths)
    root = _folder(folder)
    ref = quote(branch, safe="/")

    existing = _call(http, "GET", f"/repos/{repo}/git/ref/heads/{ref}")
    if existing:  # a retry, or someone else's branch
        if pr := _open_pr(http, repo, branch):
            return {"number": pr["number"], "url": pr["html_url"], "branch": branch}
        head = _call(http, "GET", f"/repos/{repo}/git/commits/{existing['object']['sha']}")
        parents = head.get("parents") or []
        same = False
        if len(parents) == 1:
            parent = _call(http, "GET", f"/repos/{repo}/git/commits/{parents[0]['sha']}")
            same = _tree(http, repo, parent["tree"]["sha"], files) == head["tree"]["sha"]
        if not same:
            raise ToolError(
                f"branch {branch} already exists on {repo} with other commits; delete it or"
                " name another branch"
            )
    else:
        base_ref = _call(http, "GET", f"/repos/{repo}/git/ref/heads/{quote(base, safe='/')}")
        if not base_ref:
            raise ToolError(f"base branch {base} is not on {repo}")
        base_sha = base_ref["object"]["sha"]
        if (
            _call(http, "GET", f"/repos/{repo}/contents/{quote(root)}", params={"ref": base})
            is not None
        ):
            raise ToolError(f"{root}/ already exists on {base} of {repo}; refusing to add to it")
        base_commit = _call(http, "GET", f"/repos/{repo}/git/commits/{base_sha}")
        tree = _tree(http, repo, base_commit["tree"]["sha"], files)
        commit = _call(
            http,
            "POST",
            f"/repos/{repo}/git/commits",
            json={"message": title, "tree": tree, "parents": [base_sha]},
        )
        _call(
            http,
            "POST",
            f"/repos/{repo}/git/refs",
            json={"ref": f"refs/heads/{branch}", "sha": commit["sha"]},
        )
    pr = _call(
        http,
        "POST",
        f"/repos/{repo}/pulls",
        json={"title": title, "head": branch, "base": base, "body": body},
    )
    return {"number": pr["number"], "url": pr["html_url"], "branch": branch}


def _repo(repo: str) -> str:
    if not _REPO.match(repo or ""):
        raise ToolError(f"github needs params.repo as owner/name, got {repo!r}")
    return repo


def write_output(output_path: str, fields: dict[str, Any], line: str) -> None:
    if output_path:
        front = "".join(f"{k}: {v}\n" for k, v in fields.items())
        Path(output_path).write_text(f"---\n{front}---\n\n{line}\n")


def create_issue_with(
    http: httpx.Client, repo: str, title: str, body: str, labels: list[str]
) -> dict[str, Any]:
    if not title.strip():
        raise ToolError("create_issue needs params.title")
    made = _call(
        http,
        "POST",
        f"/repos/{_repo(repo)}/issues",
        json={"title": title, "body": body, "labels": labels},
    )
    return {"number": made["number"], "url": made["html_url"]}


def comment_with(http: httpx.Client, repo: str, number: int, body: str) -> dict[str, Any]:
    if not number or not body.strip():
        raise ToolError("comment needs params.number and params.body")
    made = _call(
        http, "POST", f"/repos/{_repo(repo)}/issues/{int(number)}/comments", json={"body": body}
    )
    return {"id": made["id"], "url": made["html_url"]}


def token_check_with(http: httpx.Client) -> dict[str, Any]:
    try:
        user = _call(http, "GET", "/user") or {}
        repos = _call(http, "GET", "/user/repos", params={"per_page": 100}) or []
    except ToolError as e:
        return {"ok": False, "message": str(e)}
    names = [r["full_name"] for r in repos]
    who = f"Signed in as {user.get('login')}. " if user.get("login") else ""
    reach = ", ".join(names[:20]) + (f" and {len(names) - 20} more" if len(names) > 20 else "")
    return {"ok": True, "message": f"{who}Reaches {len(names)} repositories: {reach or 'none'}."}


_OPEN_PR = (
    "Commit the stage's input files under params.folder on a new params.branch and open a pull"
    " request into params.base; writes pr.md with its number, url and branch."
)


def open_pr_tool(
    idempotency_key: str = "",
    output_path: str = "",
    input_path: str = "",
    input_paths: list[str] | None = None,
    assets_path: str = "",
    frontmatter: dict[str, Any] | None = None,
    repo: str = "",
    base: str = "main",
    branch: str = "",
    folder: str = "",
    title: str = "",
    body: str = "",
) -> dict[str, Any]:
    del idempotency_key, assets_path, frontmatter
    paths = input_paths or ([input_path] if input_path else [])
    with _client() as http:
        pr = open_pr(http, repo, base, branch, folder, title, body, paths)
    write_output(output_path, pr, f"Pull request #{pr['number']} on {repo}: {title}")
    return {"output": output_path, **pr}


mcp.add_tool(open_pr_tool, name="open_pr", description=_OPEN_PR)
mcp.add_tool(open_pr_tool, name="github", description="The default tool: open_pr. " + _OPEN_PR)


@mcp.tool(description="Open an issue in params.repo; writes issue.md with its number and url.")
def create_issue(
    idempotency_key: str = "",
    output_path: str = "",
    input_path: str = "",
    input_paths: list[str] | None = None,
    assets_path: str = "",
    frontmatter: dict[str, Any] | None = None,
    repo: str = "",
    title: str = "",
    body: str = "",
    labels: list[str] | None = None,
) -> dict[str, Any]:
    del idempotency_key, input_path, input_paths, assets_path, frontmatter
    with _client() as http:
        issue = create_issue_with(http, repo, title, body, labels or [])
    write_output(output_path, issue, f"Issue #{issue['number']} on {repo}: {title}")
    return {"output": output_path, **issue}


@mcp.tool(description="Comment on issue or pull request params.number of params.repo.")
def comment(
    idempotency_key: str = "",
    output_path: str = "",
    input_path: str = "",
    input_paths: list[str] | None = None,
    assets_path: str = "",
    frontmatter: dict[str, Any] | None = None,
    repo: str = "",
    number: int = 0,
    body: str = "",
) -> dict[str, Any]:
    del idempotency_key, input_path, input_paths, assets_path, frontmatter
    with _client() as http:
        made = comment_with(http, repo, number, body)
    write_output(output_path, made, f"Commented on #{number} of {repo}.")
    return {"output": output_path, **made}


@mcp.tool(description="Check the token works and list the repositories it reaches.")
def check_token() -> dict[str, Any]:
    with _client() as http:
        return token_check_with(http)


if __name__ == "__main__":
    mcp.run("stdio")
