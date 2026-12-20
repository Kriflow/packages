"""The github connector against a fake GitHub: httpx's MockTransport answers the git data and
pulls endpoints from an in-memory repository, so the commit, branch and pull request are asserted
without a network. Then the package installed through the real install path and started over
stdio MCP, as the core runs it."""

import hashlib
import json
import shutil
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
        if path == "/git/trees":
            tree = {**self.trees[body["base_tree"]], **{e["path"]: e["sha"] for e in body["tree"]}}
            self.trees[key := sha(tree)] = tree
            return httpx.Response(201, json={"sha": key})
        if path == "/git/commits":
            self.commits[key := sha(body, len(self.commits))] = body
            return httpx.Response(201, json={"sha": key})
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
        if path == "/issues":
            if any(lb != "bug" for lb in body["labels"]):
                return httpx.Response(422, json={"message": "Validation Failed"})
            n = 100 + len(self.writes)
            return httpx.Response(201, json={"number": n, "html_url": f"https://x/issues/{n}"})
        if path.endswith("/comments"):
            return httpx.Response(201, json={"id": 7, "html_url": "https://x/c/7"})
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


def test_an_issue_opens_with_its_labels() -> None:
    with FakeGitHub().client() as http:
        made = gp.create_issue_with(http, REPO, "Broken", "steps", ["bug"])
    assert made == {"number": 101, "url": "https://x/issues/101"}


def test_an_issue_with_an_unknown_label_says_what_github_said() -> None:
    with FakeGitHub().client() as http, pytest.raises(ToolError, match="422.*Validation"):
        gp.create_issue_with(http, REPO, "Broken", "steps", ["nope"])


def test_a_comment_answers_its_id_and_url() -> None:
    with FakeGitHub().client() as http:
        assert gp.comment_with(http, REPO, 3, "done") == {"id": 7, "url": "https://x/c/7"}


def test_a_comment_on_a_repository_the_token_cannot_see_fails() -> None:
    with FakeGitHub().client() as http, pytest.raises(ToolError, match="404.*cannot see it"):
        gp.comment_with(http, "other/repo", 3, "done")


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
    assert tools == {"check_token", "comment", "create_issue", "github", "open_pr"}
