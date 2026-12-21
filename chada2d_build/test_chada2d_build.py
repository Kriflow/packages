"""The chada2d_build package: its Manifest as the core reads it (a Build Session rendering with
its own tool, a Bun runtime), the brief and its input notes, and the Bun unit tests of its server
(server.test.ts, a fake chada2d). The real render is proved by hand on an episode (README,
Tests)."""

import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

from kriflow_connectors import build_session, read_manifest

HERE = Path(__file__).parent
MANIFEST = read_manifest(HERE)
INPUTS = ["script.rpy", "breakdown.md", "episode.json", "build.sh", "SOURCE.md", "voice.json"]


def test_it_is_a_bun_build_session_that_renders_with_its_own_tool() -> None:
    session = MANIFEST["build_session"]
    assert MANIFEST["runtime"] == "bun" and MANIFEST["command"] == ["bun", "server.ts"]
    assert MANIFEST["capabilities"] == ["build_session"] and "connector" not in session
    assert (session["tool"], session["output"]) == ("chada2d_render", "posted-phone.mp4")
    assert session["tools"] == ["check", "stills", "sheet"]  # never the render itself
    assert session["arguments"]["project"] == "$folder"
    assert MANIFEST["permissions"]["resources"] == ["chada_render"]  # one render at a time
    # the sandbox shows it the world's Soundlib store and brand files only when granted
    assert MANIFEST["permissions"]["folders"] == ["worlds/{world}/assets"]
    assert [f["folder"] for f in MANIFEST["owned_folders"]] == ["chada_drafts"]
    params = MANIFEST["params"]["properties"]
    assert (params["max_turns"]["default"], params["minutes"]["default"]) == (200, 120)


def test_the_install_refuses_a_chada2d_that_is_not_the_pinned_release() -> None:
    install = MANIFEST["install"][2]
    pinned = next(
        line for line in (HERE / "bundle.sh").read_text().splitlines() if "COMMIT=" in line
    )
    commit = pinned.split("COMMIT=")[1].strip()
    assert f'"$(cat chada2d/.release 2>/dev/null)\\" = {commit}'.replace("\\", "") in install
    assert "bun install --frozen-lockfile" in install
    assert tomllib.loads((HERE / "kriflow-connector.toml").read_text())["version"] == "1.3.1"


def test_the_brief_copies_the_inputs_and_the_notes_turn_voice_and_send_back(tmp_path: Path) -> None:
    script = tmp_path / "script.rpy"
    inputs = [script, *(tmp_path / n for n in INPUTS[1:]), tmp_path / "timings.json"]
    values = {"input": script, "folder": tmp_path / "build"}
    brief = build_session.task(MANIFEST, HERE, values, inputs)
    assert f"from the approved script at {script}" in brief and "Never edit script.rpy" in brief
    assert (
        f"{tmp_path / 'timings.json'} is the assembled voice" in brief
        and "voice/<slug>-voice.wav" in brief
    )
    assert "open notes" not in brief
    revision = build_session.task(MANIFEST, HERE, values, [*inputs, tmp_path / "notes.md"])
    assert "Fix exactly those notes" in revision and "out/cuts.json" in revision


def test_the_builder_reads_the_rules_looks_and_never_changes_the_engine() -> None:
    system = (HERE / MANIFEST["build_session"]["system"]).read_text()
    for must in (
        "chada-craft.md",
        "critic-checklist.md",
        "designing-environments",
        "mcp__chada2d_build__*",
        "never run `build`",
        "gh issue create --repo Kriflow/chada2d",
        "ENGINE.md",
        "Never approve your own draft",
    ):
        assert must in system, must


@pytest.mark.skipif(not (shutil.which("bun") and shutil.which("ffmpeg")), reason="no bun or ffmpeg")
def test_the_server_unit_tests_pass() -> None:
    if not (HERE / "node_modules").is_dir():
        pytest.skip("not installed: run bundle.sh and bun install here")
    done = subprocess.run(
        ["bun", "test", "server.test.ts"], cwd=HERE, capture_output=True, text=True, timeout=600
    )
    assert done.returncode == 0, done.stdout + done.stderr
