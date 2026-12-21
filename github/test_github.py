"""The github connector against a fake GitHub: httpx's MockTransport answers the git data and
pulls endpoints from an in-memory repository, so the commit, branch and pull request are asserted
without a network. Then the package installed through the real install path and started over
stdio MCP, as the core runs it."""

import base64
import hashlib
import json
import shutil
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

import github_connector as gp
import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from kriflow_connectors import (
    MIGRATIONS,
    Connector,
    Connectors,
    Credentials,
    FakeTransport,
    McpTransport,
    SqliteStorage,
    read_manifest,
)
from kriflow_kernel import MIGRATIONS as KERNEL_MIGRATIONS
from kriflow_kernel.sqlite import connect, migrate

HERE = Path(__file__).parent
VERSION = read_manifest(HERE)["version"]
REPO = "me/eps"
TOKEN = "github_pat_secret"


def sha(*parts: Any) -> str:
    return hashlib.sha1(json.dumps(parts, sort_keys=True).encode()).hexdigest()


class FakeGitHub:
    """One repository: refs, commits, trees as {path: blob sha}, pulls. `token` is the one
    accepted."""

    def __init__(self, token: str = TOKEN) -> None:
        self.token = token
        self.trees: dict[str, dict[str, str]] = {"t0": {"README.md": "b0"}}
        self.commits: dict[str, dict[str, Any]] = {"c0": {"tree": "t0", "parents": []}}
        self.refs = {"main": "c0"}
        self.pulls: list[dict[str, Any]] = []
        self.writes: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.headers["Authorization"] != f"Bearer {self.token}":
            return httpx.Response(401, json={"message": "Bad credentials"})
        if request.url.path == "/user":
            return httpx.Response(200, json={"login": "me"})
        if request.url.path == "/user/repos":
            return httpx.Response(200, json=[{"full_name": REPO}])
        if not request.url.path.startswith(f"/repos/{REPO}"):
            return httpx.Response(404, json={"message": "Not Found"})
        path = request.url.path.removeprefix(f"/repos/{REPO}")
        body = json.loads(request.content) if request.content else {}
        get = request.method == "GET"
        if not get:
            self.writes.append(path)
        if get and path == "":
            return httpx.Response(200, json={"full_name": REPO})
        if get and path.startswith("/git/ref/heads/"):
            name = path.removeprefix("/git/ref/heads/")
            if name not in self.refs:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"object": {"sha": self.refs[name]}})
        if get and path.startswith("/git/commits/"):
            c = self.commits[path.removeprefix("/git/commits/")]
            parents = [{"sha": p} for p in c["parents"]]
            return httpx.Response(200, json={"tree": {"sha": c["tree"]}, "parents": parents})
        if get and path.startswith("/contents/"):
            folder = path.removeprefix("/contents/")
            tree = self.trees[self.commits[self.refs[request.url.params["ref"]]]["tree"]]
            found = any(p.startswith(folder + "/") for p in tree)
            return httpx.Response(200 if found else 404, json=[] if found else {})
        if path == "/git/blobs":
            return httpx.Response(201, json={"sha": sha(body["content"])})
        if get and path.startswith("/git/trees/"):
            tree = self.trees[path.removeprefix("/git/trees/")]
            entries = [{"path": p, "type": "blob", "sha": v.split()[0]} for p, v in tree.items()]
            return httpx.Response(200, json={"tree": entries, "truncated": False})
        if path == "/git/trees":
            tree = {
                **self.trees[body["base_tree"]],
                **{e["path"]: f"{e['sha']} {e['mode']}" for e in body["tree"]},
            }
            tree = {p: v for p, v in tree.items() if not v.startswith("None ")}
            self.trees[key := sha(tree)] = tree
            return httpx.Response(201, json={"sha": key})
        if path == "/git/commits":
            self.commits[key := sha(body, len(self.commits))] = body
            return httpx.Response(201, json={"sha": key})
        if request.method == "PATCH" and path.startswith("/git/refs/heads/"):
            self.refs[path.removeprefix("/git/refs/heads/")] = body["sha"]
            return httpx.Response(200, json={})
        if path == "/git/refs":
            self.refs[body["ref"].removeprefix("refs/heads/")] = body["sha"]
            return httpx.Response(201, json={})
        if path == "/pulls" and get:
            head = request.url.params.get("head", "").partition(":")[2]
            return httpx.Response(200, json=[p for p in self.pulls if p["head"] == head])
        if path == "/pulls":
            n = len(self.pulls) + 1
            pr = {**body, "number": n, "html_url": f"https://github.com/{REPO}/pull/{n}"}
            self.pulls.append(pr)
            return httpx.Response(201, json=pr)
        raise AssertionError(f"unexpected {request.method} {path}")

    def client(self, token: str = TOKEN) -> httpx.Client:
        return httpx.Client(
            base_url=gp.API,
            headers={"Authorization": f"Bearer {token}"},
            transport=httpx.MockTransport(self),
        )


@pytest.fixture
def inputs(tmp_path: Path) -> list[str]:
    (tmp_path / "script.rpy").write_text("label start:\n")
    (tmp_path / "episode.json").write_text("{}")
    return [str(tmp_path / "script.rpy"), str(tmp_path / "episode.json")]


def run(gh: FakeGitHub, inputs: list[str], folder: str = "episodes/cat") -> dict[str, Any]:
    with gh.client() as http:
        return gp.open_pr(http, REPO, "main", "reel/cat", folder, "Cat (reel)", "link", inputs)


def test_one_commit_on_a_new_branch_and_a_pull_request(inputs: list[str], tmp_path: Path) -> None:
    gh = FakeGitHub()
    pr = run(gh, inputs)
    assert pr == {"number": 1, "url": f"https://github.com/{REPO}/pull/1", "branch": "reel/cat"}
    head = gh.commits[gh.refs["reel/cat"]]
    assert head["parents"] == ["c0"] and head["message"] == "Cat (reel)"
    assert sorted(gh.trees[head["tree"]]) == [
        "README.md",
        "episodes/cat/episode.json",
        "episodes/cat/script.rpy",
    ]
    assert gh.pulls[0]["base"] == "main" and gh.pulls[0]["body"] == "link"
    out = tmp_path / "pr.md"
    gp.write_output(str(out), pr, "Pull request #1")
    assert out.read_text().startswith(
        f"---\nnumber: 1\nurl: https://github.com/{REPO}/pull/1\nbranch: reel/cat\n---\n"
    )


def test_a_retry_returns_the_same_pull_request(inputs: list[str]) -> None:
    gh = FakeGitHub()
    first = run(gh, inputs)
    gh.writes.clear()
    assert run(gh, inputs) == first
    assert gh.writes == []  # nothing made twice


def test_a_retry_after_the_branch_but_before_the_pull_request_opens_it(
    inputs: list[str],
) -> None:
    gh = FakeGitHub()
    run(gh, inputs)
    gh.pulls.clear()  # the call died after the ref was made
    assert run(gh, inputs)["number"] == 1
    assert len([c for c in gh.commits if c != "c0"]) == 1


def test_a_branch_with_other_commits_fails(inputs: list[str]) -> None:
    gh = FakeGitHub()
    gh.commits["c1"] = {"tree": "t0", "parents": ["c0"]}
    gh.refs["reel/cat"] = "c1"
    with pytest.raises(ToolError, match="already exists on me/eps with other commits"):
        run(gh, inputs)
    assert gh.pulls == []


@pytest.mark.parametrize("folder", ["../x", "/abs", "episodes/../../x", "", "."])
def test_a_path_outside_the_folder_is_refused(inputs: list[str], folder: str) -> None:
    gh = FakeGitHub()
    with pytest.raises(ToolError, match="must be a relative path"):
        run(gh, inputs, folder)
    assert gh.writes == []


def test_a_folder_already_on_base_is_refused(inputs: list[str]) -> None:
    gh = FakeGitHub()
    gh.trees["t0"]["episodes/cat/script.rpy"] = "bx"
    with pytest.raises(ToolError, match="episodes/cat/ already exists on main"):
        run(gh, inputs)
    assert gh.writes == []


def test_a_bad_token_says_so_without_showing_it(
    inputs: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    gh = FakeGitHub(token="another")
    with pytest.raises(ToolError, match="401.*Bad credentials.*set a valid one") as e:
        run(gh, inputs)
    assert TOKEN not in str(e.value)
    with gh.client() as http:
        checked = gp.token_check_with(http)
    assert checked["ok"] is False and "401" in checked["message"]
    with FakeGitHub().client() as http:
        assert gp.token_check_with(http) == {
            "ok": True,
            "message": f"Signed in as me. Reaches 1 repositories: {REPO}.",
        }


@pytest.fixture
def episode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[FakeGitHub, list[str]]:
    (tmp_path / "SOURCE.md").write_text(
        '---\nslug: cat-nap\ntitle: "Cat nap"\nurl: https://x/r\n---\n\nThe reel.\n'
    )
    (tmp_path / "build.sh").write_text("#!/bin/sh\n")
    gh = FakeGitHub()
    monkeypatch.setattr(gp, "_client", gh.client)
    return gh, [str(tmp_path / "SOURCE.md"), str(tmp_path / "build.sh")]


def test_placeholders_fill_from_the_vars_frontmatter_and_the_run_is_named(
    episode: tuple[FakeGitHub, list[str]], tmp_path: Path
) -> None:
    gh, paths = episode
    out = tmp_path / "pr.md"
    pr = gp.open_pr_tool(
        output_path=str(out),
        input_paths=paths,
        frontmatter={"world": "chada", "run": "run_7", "stage": "handoff"},
        repo=REPO,
        branch="reel/{slug}",
        folder="episodes/{slug}",
        title="{title} (reel)",
        body="From {url}",
        vars="SOURCE.md",
    )
    assert pr["branch"] == "reel/cat-nap"
    (sent,) = gh.pulls
    assert sent["title"] == "Cat nap (reel)"
    assert sent["body"] == "From https://x/r\n\nOpened by Kriflow run run_7 in world chada."
    tree = gh.trees[gh.commits[gh.refs["reel/cat-nap"]]["tree"]]
    assert tree["episodes/cat-nap/build.sh"].endswith(" 100755")
    assert tree["episodes/cat-nap/SOURCE.md"].endswith(" 100644")
    assert "branch: reel/cat-nap" in out.read_text()


def test_an_unknown_placeholder_fails_before_any_write(
    episode: tuple[FakeGitHub, list[str]],
) -> None:
    gh, paths = episode
    with pytest.raises(ToolError, match=r"\{take\} is not in the vars frontmatter"):
        gp.open_pr_tool(
            input_paths=paths, repo=REPO, branch="reel/{slug}", folder="e/{slug}",
            title="{title}", body="take {take}", vars="SOURCE.md",
        )  # fmt: skip
    assert gh.writes == []


def test_vars_reads_a_file_inside_a_zip_input_committed_once(
    episode: tuple[FakeGitHub, list[str]], tmp_path: Path
) -> None:
    gh, paths = episode
    source = Path(paths[0]).read_bytes()
    z = zipped(tmp_path, {"SOURCE.md": source, "beats/b1.json": b"{}"})
    pr = gp.open_pr_tool(
        input_paths=[z], repo=REPO, branch="reel/{slug}", folder="episodes/{slug}",
        title="{title}: built", vars="SOURCE.md",
    )  # fmt: skip
    assert pr["branch"] == "reel/cat-nap"
    assert gh.pulls[0]["title"] == "Cat nap: built"
    assert sorted(tree_of(gh, "reel/cat-nap")) == [
        "README.md",
        "episodes/cat-nap/SOURCE.md",
        "episodes/cat-nap/beats/b1.json",
    ]
    with pytest.raises(ToolError, match="vars names 'NOTES.md'"):
        gp.open_pr_tool(input_paths=[z], repo=REPO, branch="b", folder="f", vars="NOTES.md")


# zips and update


def zipped(tmp_path: Path, entries: dict[str, bytes], name: str = "episode.zip") -> str:
    import zipfile

    path = tmp_path / name
    with zipfile.ZipFile(path, "w") as z:
        for entry, data in entries.items():
            z.writestr(entry, data)
    return str(path)


def tree_of(gh: FakeGitHub, branch: str = "reel/cat") -> dict[str, str]:
    return gh.trees[gh.commits[gh.refs[branch]]["tree"]]


def test_a_zip_unpacks_under_the_folder_with_its_subfolders(
    inputs: list[str], tmp_path: Path
) -> None:
    wav = bytes(range(256)) * 4  # binary, not UTF-8
    z = zipped(tmp_path, {"beats/b1.json": b"{}", "voice/n1.wav": wav, "build.sh": b"#!/bin/sh"})
    gh = FakeGitHub()
    run(gh, [inputs[0], z])
    tree = tree_of(gh)
    assert sorted(tree) == [
        "README.md",
        "episodes/cat/beats/b1.json",
        "episodes/cat/build.sh",
        "episodes/cat/script.rpy",
        "episodes/cat/voice/n1.wav",
    ]
    assert tree["episodes/cat/voice/n1.wav"].startswith(sha(base64.b64encode(wav).decode()))
    assert tree["episodes/cat/build.sh"].endswith(" 100755")


@pytest.mark.parametrize("entry", ["../x.txt", "a/../../x.txt", "/abs.txt"])
def test_a_zip_entry_escaping_the_folder_is_refused(tmp_path: Path, entry: str) -> None:
    gh = FakeGitHub()
    with pytest.raises(ToolError, match="escapes|outside"):
        run(gh, [zipped(tmp_path, {entry: b"x"})])
    assert gh.writes == []


def test_a_zip_link_is_refused(tmp_path: Path) -> None:
    import zipfile

    path = tmp_path / "e.zip"
    with zipfile.ZipFile(path, "w") as z:
        info = zipfile.ZipInfo("link")
        info.external_attr = (0o120777) << 16
        z.writestr(info, "/etc/passwd")
    gh = FakeGitHub()
    with pytest.raises(ToolError, match="not a regular file"):
        run(gh, [str(path)])
    assert gh.writes == []


def test_size_caps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gp, "FILE_MAX", 10)
    monkeypatch.setattr(gp, "TOTAL_MAX", 15)
    gh = FakeGitHub()
    with pytest.raises(ToolError, match="GitHub's file limit"):
        run(gh, [zipped(tmp_path, {"big.bin": b"x" * 11})])
    with pytest.raises(ToolError, match="in all"):
        run(gh, [zipped(tmp_path, {"a.bin": b"x" * 8, "b/c.bin": b"x" * 8})])
    (tmp_path / "flat.bin").write_bytes(b"x" * 11)
    with pytest.raises(ToolError, match="GitHub's file limit"):
        run(gh, [str(tmp_path / "flat.bin")])
    assert gh.writes == []


def update(gh: FakeGitHub, paths: list[str]) -> dict[str, Any]:
    with gh.client() as http:
        return gp.open_pr(
            http, REPO, "main", "reel/cat", "episodes/cat", "Build", "b", paths, update=True
        )


def test_update_adds_one_commit_replacing_the_folder_on_the_same_pull_request(
    inputs: list[str], tmp_path: Path
) -> None:
    gh = FakeGitHub()
    first = run(gh, inputs)  # script.rpy, episode.json
    before = gh.refs["reel/cat"]
    z = zipped(tmp_path, {"script.rpy": b"label start:\n", "beats/b1.json": b"{}"})
    assert update(gh, [z]) == first
    head = gh.commits[gh.refs["reel/cat"]]
    assert head["parents"] == [before] and head["message"] == "Build"
    assert sorted(tree_of(gh)) == [
        "README.md",
        "episodes/cat/beats/b1.json",
        "episodes/cat/script.rpy",
    ]  # episode.json deleted, README.md beside the folder kept
    assert len(gh.pulls) == 1
    gh.writes.clear()
    after = gh.refs["reel/cat"]
    assert update(gh, [z]) == first  # a retry commits nothing more
    assert gh.refs["reel/cat"] == after
    assert not [w for w in gh.writes if w.startswith(("/git/commits", "/git/refs", "/pulls"))]


def test_update_without_an_open_pull_request_is_refused(inputs: list[str]) -> None:
    gh = FakeGitHub()
    run(gh, inputs)
    gh.pulls.clear()
    with pytest.raises(ToolError, match="update needs an open pull request"):
        update(gh, inputs)


def test_update_on_a_new_branch_opens_it_as_before(inputs: list[str]) -> None:
    gh = FakeGitHub()
    assert update(gh, inputs)["number"] == 1


def test_without_update_a_zip_still_refuses_an_existing_branch(
    inputs: list[str], tmp_path: Path
) -> None:
    gh = FakeGitHub()
    run(gh, inputs)
    gh.pulls.clear()
    with pytest.raises(ToolError, match="with other commits"):
        run(gh, [zipped(tmp_path, {"x.txt": b"x"})])


# gh


@pytest.fixture
def fake_gh(tmp_path: Path) -> str:
    """A gh that answers its args and environment as JSON, and prints the token if asked."""
    path = tmp_path / "bin" / "gh"
    path.parent.mkdir()
    path.write_text(
        f"#!{sys.executable}\nimport json, os, sys\n"
        "if sys.argv[1:] == ['leak']: print('token=' + os.environ['GH_TOKEN'], file=sys.stderr)\n"
        "print(json.dumps({'args': sys.argv[1:], 'env': dict(os.environ), 'cwd': os.getcwd()}))\n"
        "sys.exit(3 if sys.argv[1:] == ['fail'] else 0)\n"
    )
    path.chmod(0o755)
    return str(path)


def test_gh_runs_with_its_args_in_the_stage_folder(fake_gh: str, tmp_path: Path) -> None:
    (tmp_path / "stage" / "work").mkdir(parents=True)
    out = gp.run_gh(["pr", "list"], "work", TOKEN, str(tmp_path / "stage"), fake_gh)
    said = json.loads(out["stdout"])
    assert (out["exit_code"], said["args"]) == (0, ["pr", "list"])
    assert Path(said["cwd"]).resolve() == (tmp_path / "stage" / "work").resolve()


def test_gh_gets_only_a_minimal_environment(fake_gh: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_OF_THE_HOST", "x")
    env = json.loads(gp.run_gh(["status"], "", TOKEN, "", fake_gh)["stdout"])["env"]
    env = {
        k: v
        for k, v in env.items()
        if k not in ("PWD", "SHLVL", "_", "LC_CTYPE", "__CF_USER_TEXT_ENCODING")
    }
    assert sorted(env) == [
        "GH_CONFIG_DIR", "GH_NO_UPDATE_NOTIFIER", "GH_PROMPT_DISABLED", "GH_TOKEN", "HOME",
        "NO_COLOR", "PATH", "XDG_CONFIG_HOME",
    ]  # fmt: skip
    assert env["HOME"] != str(Path.home()) and env["GH_CONFIG_DIR"].startswith(env["HOME"])
    assert env["PATH"].split(":")[0] == str(Path(fake_gh).parent)


def test_gh_keeps_the_sandboxs_proxy(fake_gh: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The connector sandbox lets the network out only through its proxy, named in these
    variables: without them gh dialled api.github.com itself and every call failed."""
    for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "NO_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(k, f"{k}-value")
    env = json.loads(gp.run_gh(["status"], "", TOKEN, "", fake_gh)["stdout"])["env"]
    for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "NO_PROXY", "ALL_PROXY"):
        assert env[k] == f"{k}-value"


def test_gh_output_never_carries_the_token(fake_gh: str) -> None:
    out = gp.run_gh(["leak"], "", TOKEN, "", fake_gh)
    assert TOKEN not in out["stdout"] + out["stderr"]
    assert "token=***" in out["stderr"]
    assert gp.run_gh(["fail"], "", TOKEN, "", fake_gh)["exit_code"] == 3


@pytest.mark.parametrize(
    "args",
    [
        ["auth", "token"], ["--help", "auth", "status"], ["extension", "install", "x/y"],
        ["ext", "list"], ["alias", "set", "a", "b"], ["config", "get", "x"], ["codespace", "ssh"],
        ["cs", "list"], ["secret", "list"], ["variable", "set", "X"], ["var", "list"],
        ["attestation", "verify"], ["ssh-key", "add", "k"], ["gpg-key", "list"],
        ["auth", "status", "--show-token"], ["pr", "list", "--show-token=true"],
        ["api", "/user/keys"], ["api", "user/keys/1", "-X", "DELETE"], ["api", "/authorizations"],
        ["api", "https://api.github.com/applications/1/token"], ["api", "/repos/../user/keys"],
    ],
)  # fmt: skip
def test_gh_refuses_what_reaches_the_token_or_keys(args: list[str], fake_gh: str) -> None:
    with pytest.raises(ToolError, match="refused"):
        gp.run_gh(args, "", TOKEN, "", fake_gh)


@pytest.mark.parametrize("cwd", ["..", "../other", "/etc", "work/../../x"])
def test_gh_refuses_a_cwd_outside_the_stage_folder(cwd: str, fake_gh: str, tmp_path: Path) -> None:
    (tmp_path / "stage" / "work").mkdir(parents=True)
    with pytest.raises(ToolError, match="outside the stage folder"):
        gp.run_gh(["status"], cwd, TOKEN, str(tmp_path / "stage"), fake_gh)


def test_the_installed_package_starts_over_stdio_with_its_tools(tmp_path: Path) -> None:
    skip = shutil.ignore_patterns(".venv", "__pycache__")
    shutil.copytree(HERE, tmp_path / "repo" / "connectors" / "github", ignore=skip)
    with closing(connect(tmp_path / "db.sqlite")) as conn:
        migrate(conn, KERNEL_MIGRATIONS, MIGRATIONS)
    connectors = Connectors(
        SqliteStorage(tmp_path / "db.sqlite"), FakeTransport(), Credentials(tmp_path / ".env"), 0
    )
    connectors.packages.repo = tmp_path / "repo"
    connectors.install_defaults()  # installed, though off by default
    package = Connector(
        "github", "w", "github", "stage", [".venv/bin/python", "github_connector.py"],
        folder=str(tmp_path / "packages" / "github" / VERSION),
    )  # fmt: skip
    tools = {t.name for t in McpTransport().list_tools(package, {"GITHUB_TOKEN": "t"})}
    assert tools == {"check_token", "gh", "github", "open_pr"}


def test_vars_decode_kriflow_json_escaped_values(tmp_path: Path) -> None:
    f = tmp_path / "SOURCE.md"
    title = json.dumps("नक्सा / The Map")  # "\u0928..." as Kriflow writes it
    f.write_text(f"---\nslug: \"the-map\"\ntitle: {title}\nkey: 'k1'\n---\n# x\n")
    v = gp.frontmatter_of([str(f)], "SOURCE.md")
    assert v == {"slug": "the-map", "title": "नक्सा / The Map", "key": "k1"}
