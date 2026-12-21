"""The github connector: a stdio MCP server giving stages the GitHub CLI, plus the one write gh
lacks without a clone.

`gh` runs the bundled gh with `args` (no shell) in a folder of the stage, with a minimal
environment, a fresh HOME and the token as GH_TOKEN; commands that reach the token, the host's
setup or keys are refused, and the token is redacted from what it answers. The token's own
permissions are the real limit.

`open_pr` (also `github`, the default tool of a connector stage calling this package) commits
the stage's `input_paths`, each as `<folder>/<its file name>` (a .zip unpacked there with its
subfolders), in one commit on a new `branch` on
top of `base` (git data API: blobs, a tree, a commit, a ref), then opens a pull request. A retry
is safe: an open pull request from the branch is returned as it is, and a branch whose only
commit holds the same files gets its pull request. A branch with other commits, a folder already
on base and a folder outside the repository are refused. With `update`, a branch with an open
pull request instead gets one more commit whose <folder>/ holds exactly the inputs. `check_token`
is its Setup test. The token arrives as `GITHUB_TOKEN` and is never logged or answered.
"""

import base64
import json
import os
import posixpath
import re
import shutil
import stat
import subprocess
import tempfile
import zipfile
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


FILE_MAX = 100 * 1024 * 1024
"""Bytes in one file: GitHub's own limit."""
TOTAL_MAX = 200 * 1024 * 1024
"""Bytes in all the files of one commit."""
EXEC = "100755"
FILE = "100644"


def _unzip(src: Path, root: str, out: dict[str, tuple[bytes, str]], total: int) -> int:
    """Each regular file of the zip as <root>/<its path in the zip>, folders kept."""
    with zipfile.ZipFile(src) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            name = info.filename
            unix = info.external_attr >> 16
            if stat.S_IFMT(unix) not in (0, stat.S_IFREG):
                raise ToolError(f"github refuses {name!r} in {src.name}: not a regular file")
            parts = PurePosixPath(name).parts
            if name.startswith("/") or "\\" in name or ".." in parts or not parts:
                raise ToolError(f"github refuses {name!r} in {src.name}: it escapes {root}/")
            total = _add(out, str(PurePosixPath(root, *parts)), info.file_size, total, name)
            data = z.read(info)
            if len(data) != info.file_size:
                raise ToolError(f"github: {name!r} in {src.name} is not the size it claims")
            mode = EXEC if name.endswith(".sh") or unix & 0o111 else FILE
            out[str(PurePosixPath(root, *parts))] = (data, mode)
    return total


def _add(out: dict[str, Any], target: str, size: int, total: int, name: str) -> int:
    if target in out:
        raise ToolError(f"github: two inputs both give {target}")
    if size > FILE_MAX:
        raise ToolError(f"github: {name} is over {FILE_MAX // 2**20} MB, GitHub's file limit")
    if total + size > TOTAL_MAX:
        raise ToolError(f"github: the files are over {TOTAL_MAX // 2**20} MB in all")
    return total + size


def files_of(folder: str, input_paths: list[str]) -> dict[str, tuple[bytes, str]]:
    """Repository path to (content, mode): each input as <folder>/<its file name>, a .zip
    unpacked under <folder> with its subfolders."""
    root = _folder(folder)
    out: dict[str, tuple[bytes, str]] = {}
    total = 0
    for path in input_paths:
        src = Path(path)
        if not src.is_file():
            raise ToolError(f"github: input {path!r} is no file")
        if src.suffix.lower() == ".zip":
            total = _unzip(src, root, out, total)
            continue
        target = str(PurePosixPath(root) / src.name)
        if not target.startswith(root + "/") or ".." in PurePosixPath(target).parts:
            raise ToolError(f"github refuses {target!r}: it is outside {root}/")
        total = _add(out, target, src.stat().st_size, total, src.name)
        out[target] = (src.read_bytes(), EXEC if src.name.endswith(".sh") else FILE)
    if not out:
        raise ToolError("github needs inputs: the files to commit")
    return out


def _tree(
    http: httpx.Client,
    repo: str,
    base_tree: str,
    files: dict[str, tuple[bytes, str]],
    gone: list[str] | tuple[str, ...] = (),
) -> str:
    entries: list[dict[str, Any]] = []
    for path, (content, mode) in sorted(files.items()):
        blob = _call(
            http,
            "POST",
            f"/repos/{repo}/git/blobs",
            json={"content": base64.b64encode(content).decode(), "encoding": "base64"},
        )
        entries.append({"path": path, "mode": mode, "type": "blob", "sha": blob["sha"]})
    entries += [{"path": p, "mode": FILE, "type": "blob", "sha": None} for p in sorted(gone)]
    made = _call(
        http, "POST", f"/repos/{repo}/git/trees", json={"base_tree": base_tree, "tree": entries}
    )
    return made["sha"]


def _update(
    http: httpx.Client, repo: str, ref: str, head_sha: str, root: str, files: dict, title: str
) -> None:
    """One commit on the branch whose <root>/ holds exactly `files`; none if it already does."""
    head = _call(http, "GET", f"/repos/{repo}/git/commits/{head_sha}")
    listed = _call(
        http, "GET", f"/repos/{repo}/git/trees/{head['tree']['sha']}", params={"recursive": "1"}
    )
    if listed.get("truncated"):
        raise ToolError(f"github: the tree of {repo} is too large to list; cannot update")
    gone = [
        e["path"]
        for e in listed["tree"]
        if e["type"] == "blob" and e["path"].startswith(root + "/") and e["path"] not in files
    ]
    tree = _tree(http, repo, head["tree"]["sha"], files, gone)
    if tree == head["tree"]["sha"]:
        return  # a retry: the branch already holds these files
    commit = _call(
        http,
        "POST",
        f"/repos/{repo}/git/commits",
        json={"message": title, "tree": tree, "parents": [head_sha]},
    )
    _call(http, "PATCH", f"/repos/{repo}/git/refs/heads/{ref}", json={"sha": commit["sha"]})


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
    update: bool = False,
) -> dict[str, Any]:
    """The pull request's number, url and branch, made or found. With `update`, an existing
    branch with an open pull request gets one commit replacing <folder>/ with the inputs."""
    _repo(repo)
    if not branch or branch.startswith("-") or ".." in branch or branch == base:
        raise ToolError(f"github needs a new branch name, got {branch!r}")
    if not title.strip():
        raise ToolError("github needs params.title")
    files = files_of(folder, input_paths)
    root = _folder(folder)
    ref = quote(branch, safe="/")

    existing = _call(http, "GET", f"/repos/{repo}/git/ref/heads/{ref}")
    if existing and update:
        pr = _open_pr(http, repo, branch)
        if not pr:
            raise ToolError(f"update needs an open pull request from {branch} on {repo}")
        _update(http, repo, ref, existing["object"]["sha"], root, files, title)
        return {"number": pr["number"], "url": pr["html_url"], "branch": branch}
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


_FRONT = re.compile(r"^---\n(.*?)\n---", re.S)
_PLACEHOLDER = re.compile(r"\{([A-Za-z_]\w*)\}")


def frontmatter_of(paths: list[str], name: str) -> dict[str, str]:
    """The flat `key: value` frontmatter of the input named `name`, else of the entry `name`
    in a .zip input (read from there, it is committed once, with the zip)."""
    found = [p for p in paths if Path(p).name == name]
    text = Path(found[0]).read_text() if found else None
    for p in [] if found else paths:
        if Path(p).suffix.lower() == ".zip":
            with zipfile.ZipFile(p) as z:
                if name in z.namelist():
                    text = z.read(name).decode()
                    break
    if text is None:
        raise ToolError(f"vars names {name!r}, which is not one of the stage's inputs")
    head = _FRONT.match(text)
    out = {}
    # ponytail: flat scalars only, no YAML lists or nesting; use a YAML parser if a var needs them
    for line in head.group(1).splitlines() if head else []:
        key, sep, value = line.partition(":")
        if sep and key.strip() and not key.startswith((" ", "#")):
            value = value.strip()
            if len(value) > 1 and value[0] == value[-1] == '"':
                try:  # Kriflow writes JSON strings ("\u0928..."), which YAML reads the same
                    value = json.loads(value)
                except ValueError:
                    value = value[1:-1]
            elif len(value) > 1 and value[0] == value[-1] == "'":
                value = value[1:-1]
            out[key.strip()] = value
    return out


def fill(text: str, values: dict[str, str]) -> str:
    """`text` with each {name} replaced from `values`; an unknown name fails."""

    def one(m: re.Match[str]) -> str:
        if m.group(1) not in values:
            known = ", ".join(sorted(values)) or "none, give params.vars"
            raise ToolError(f"{{{m.group(1)}}} is not in the vars frontmatter (it has {known})")
        return values[m.group(1)]

    return _PLACEHOLDER.sub(one, text)


def run_line(frontmatter: dict[str, Any] | None) -> str:
    fm = frontmatter or {}
    if not fm.get("run"):
        return ""
    world = f" in world {fm['world']}" if fm.get("world") else ""
    return f"\n\nOpened by Kriflow run {fm['run']}{world}."


def _repo(repo: str) -> str:
    if not _REPO.match(repo or ""):
        raise ToolError(f"github needs params.repo as owner/name, got {repo!r}")
    return repo


def write_output(output_path: str, fields: dict[str, Any], line: str) -> None:
    if output_path:
        front = "".join(f"{k}: {v}\n" for k, v in fields.items())
        Path(output_path).write_text(f"---\n{front}---\n\n{line}\n")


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
    " request into params.base (a .zip input is unpacked there with its subfolders; update: true"
    " adds a commit to the branch's open pull request instead); writes pr.md with its number, url"
    " and branch."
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
    vars: str = "",
    update: bool = False,
) -> dict[str, Any]:
    del idempotency_key, assets_path
    paths = input_paths or ([input_path] if input_path else [])
    values = frontmatter_of(paths, vars) if vars else {}
    branch, folder, title, body = (fill(v, values) for v in (branch, folder, title, body))
    body += run_line(frontmatter)
    with _client() as http:
        pr = open_pr(http, repo, base, branch, folder, title, body, paths, update)
    write_output(output_path, pr, f"Pull request #{pr['number']} on {repo}: {title}")
    return {"output": output_path, **pr}


mcp.add_tool(open_pr_tool, name="open_pr", description=_OPEN_PR)
mcp.add_tool(open_pr_tool, name="github", description="The default tool: open_pr. " + _OPEN_PR)


DENIED = {
    "auth", "extension", "ext", "alias", "config", "codespace", "cs", "secret", "variable", "var",
    "attestation", "ssh-key", "gpg-key",
}  # fmt: skip
"""Top-level gh commands refused: they reach the token, the host's setup or keys."""
DENIED_API = ("user/keys", "authorizations", "applications")
PROXY_VARS = ("https_proxy", "http_proxy", "all_proxy", "no_proxy", "ssl_cert_file", "ssl_cert_dir")
"""Variables gh keeps, either case: the way out of the sandbox and the certificates to trust."""
OUT_MAX = 100_000
"""Characters kept of each of stdout and stderr."""
TIMEOUT = 600


def gh_path() -> str:
    """The gh the install step unpacked beside this file, else one on PATH."""
    vendored = Path(__file__).parent / "vendor" / "gh" / "bin" / "gh"
    found = str(vendored) if vendored.is_file() else shutil.which("gh")
    if not found:
        raise ToolError("github: no gh binary; reinstall the package")
    return found


def refusal(args: list[str]) -> str | None:
    """Why `args` are refused, or None."""
    if any(a == "--show-token" or a.startswith("--show-token=") for a in args):
        return "--show-token is refused"
    words = [a for a in args if not a.startswith("-")]
    if words and words[0].lower() in DENIED:
        return f"gh {words[0]} is refused: it reaches the token, the host or keys"
    if words and words[0].lower() == "api":
        for w in words[1:]:
            endpoint = re.sub(r"^https?://[^/]+", "", w.split("?")[0]).lower()
            endpoint = posixpath.normpath("/" + endpoint).lstrip("/")
            if endpoint.startswith(DENIED_API):
                return f"gh api {w} is refused"
    return None


def _cut(text: str, token: str) -> str:
    if token:
        text = text.replace(token, "***")
    return text if len(text) <= OUT_MAX else text[:OUT_MAX] + "\n... (cut)"


def run_gh(args: list[str], cwd: str, token: str, stage_dir: str, gh: str) -> dict[str, Any]:
    """gh run with `args` (no shell) in `cwd` inside the stage folder, a minimal environment and
    a fresh HOME; its exit code and output, the token redacted."""
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise ToolError("gh needs args as a list of strings")
    if why := refusal(args):
        raise ToolError(why)
    where = None
    if stage_dir:
        root = Path(stage_dir).resolve()
        where = (root / cwd).resolve()
        if where != root and root not in where.parents:
            raise ToolError(f"cwd {cwd!r} is outside the stage folder")
        if not where.is_dir():
            raise ToolError(f"cwd {cwd!r} is no folder")
    elif cwd:
        raise ToolError("cwd needs a stage folder; this process was given none")
    with tempfile.TemporaryDirectory() as home:
        env = {
            "GH_TOKEN": token,
            "HOME": home,
            "GH_CONFIG_DIR": str(Path(home) / "gh"),
            "XDG_CONFIG_HOME": home,
            "GH_NO_UPDATE_NOTIFIER": "1",
            "GH_PROMPT_DISABLED": "1",
            "NO_COLOR": "1",
            # gh's own folder, then the system's for git (gh repo clone, gh pr checkout).
            "PATH": f"{Path(gh).parent}:/usr/bin:/bin",
            # the connector sandbox's network is its proxy, named here; without them gh dials
            # api.github.com itself and is refused
            **{k: v for k, v in os.environ.items() if k.lower() in PROXY_VARS},
        }
        try:
            done = subprocess.run(
                [gh, *args],
                cwd=where or home,
                env=env,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            raise ToolError(f"gh took over {TIMEOUT} s and was stopped") from None
    return {
        "exit_code": done.returncode,
        "stdout": _cut(done.stdout, token),
        "stderr": _cut(done.stderr, token),
    }


@mcp.tool(
    description="Run the GitHub CLI: args is gh's arguments as a list (no shell), as"
    " ['pr', 'list', '--repo', 'owner/name', '--json', 'number,title']. cwd is a folder inside the"
    " stage folder. Answers exit_code, stdout and stderr. auth, config, extension, alias,"
    " codespace, secret, variable, attestation, ssh-key and gpg-key are refused."
)
def gh(
    args: list[str],
    cwd: str = "",
    idempotency_key: str = "",
    output_path: str = "",
    input_path: str = "",
    input_paths: list[str] | None = None,
    assets_path: str = "",
    frontmatter: dict[str, Any] | None = None,
) -> dict[str, Any]:
    del idempotency_key, input_path, input_paths, assets_path, frontmatter
    stage_dir = os.environ.get("KRIFLOW_STAGE_DIR") or os.environ.get("SWARMIFY_STAGE_DIR", "")
    out = run_gh(args, cwd, _token(), stage_dir, gh_path())
    if output_path:  # a connector stage: a failure fails it, stdout is its output
        if out["exit_code"]:
            raise ToolError(f"gh exited {out['exit_code']}: {out['stderr'][-2000:]}")
        Path(output_path).write_text(out["stdout"])
        return {"output": output_path, **out}
    return out


@mcp.tool(description="Check the token works and list the repositories it reaches.")
def check_token() -> dict[str, Any]:
    with _client() as http:
        return token_check_with(http)


if __name__ == "__main__":
    mcp.run("stdio")
