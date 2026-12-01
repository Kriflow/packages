"""The remotion_build package: what its Manifest gives the core's Build Session (ADR 0018), the
Remotion brief, the voice-first note, the 3D guidance and the starter. The session itself, the
render after it and the revisions are tested through the API (apps/api/tests/test_build_http.py)."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from kriflow_connectors import build_session, read_manifest
from kriflow_swarm import build

HERE = Path(__file__).parent
MANIFEST = read_manifest(HERE)
VOICE_RULES = ["createTikTokStyleCaptions", "white-space: pre", "trimBefore", "durationInFrames"]


def _task(*inputs: Path) -> str:
    values = {"composition": "Main", "input": inputs[0], "folder": HERE / "build"}
    return build_session.task(MANIFEST, HERE, values, list(inputs))


def test_it_requests_a_build_session_and_renders_through_remotion_render() -> None:
    session = MANIFEST["build_session"]
    assert MANIFEST["capabilities"] == ["build_session", "templates"] and "command" not in MANIFEST
    assert MANIFEST["templates"]["folder"] == "remotion_templates"  # one of its owned_folders
    assert [f["folder"] for f in MANIFEST["owned_folders"]] == ["remotion_templates"]
    assert (session["connector"], session["tool"], session["output"]) == (
        "remotion_render",
        "remotion_render",
        "video.mp4",
    )
    assert session["arguments"] == {"project": "$folder", "composition": "$composition"}
    assert session["tools"] == ["stills"]  # remotion_render's, the builder's preview
    # Save as Template strips final.txt: no build seeded from it delivers an old export
    assert "final.txt" in MANIFEST["templates"]["strip"]
    assert MANIFEST["permissions"]["network"] == [
        "registry.npmjs.org",
        "fonts.googleapis.com",
        "fonts.gstatic.com",
    ]


def test_the_brief_names_the_script_and_the_composition(tmp_path: Path) -> None:
    script = tmp_path / "script.md"
    brief = _task(script)
    assert f"composition `Main` turns the script at {script}" in brief
    assert "getInputProps()" in brief and "public/" in brief


def test_speech_timings_make_the_brief_voice_first(tmp_path: Path) -> None:
    script, timings = tmp_path / "script.md", tmp_path / "timings.json"
    plain = _task(script, tmp_path / "notes.md")
    assert not any(rule in plain for rule in VOICE_RULES)
    voiced = _task(script, timings)
    assert all(rule in voiced for rule in VOICE_RULES)
    assert f"{timings} is the narration" in voiced and "Copy timings.json into public/" in voiced
    assert "```tsx\n" in voiced  # the spike's composition, as a sample


def test_the_builder_knows_3d_is_available_and_how_to_keep_it_deterministic() -> None:
    """A 3D scene renders locally and in Docker (spike 2026-10-30), if every frame is a function
    of the frame number and every asset is in the project."""
    system = (HERE / MANIFEST["build_session"]["system"]).read_text()
    for must in (
        "@remotion/three",
        "<ThreeCanvas>",
        "useCurrentFrame()",
        "never React Three",
        "world's assets",
    ):
        assert must in system, must


def test_the_builder_pins_the_versions_remotion_requires() -> None:
    """A package at another version than Remotion requires (zod 4.1.12 where 4.5.4 is required)
    makes every Remotion command warn first, render and decode alike (Kriflow/kriflow#645)."""
    system = (HERE / MANIFEST["build_session"]["system"]).read_text()
    assert "`pnpm exec remotion versions`" in system and "install the exact version" in system


@pytest.mark.skipif(not shutil.which("pnpm"), reason="no pnpm here")
def test_the_starter_builds_with_the_voice_first_example(tmp_path: Path) -> None:
    """The starter installs with pnpm, as the builder is told, at its package-lock.json's versions
    (`pnpm import`), from a store outside the folder, and type-checks with the note's sample as
    its Main, reading a timings.json in the speech connector's shape. The starter ships
    @remotion/captions."""
    folder = tmp_path / "build"
    shutil.copytree(HERE / "starter", folder, ignore=shutil.ignore_patterns("node_modules"))
    assert "@remotion/captions" in json.loads((folder / "package.json").read_text())["dependencies"]
    note = (HERE / MANIFEST["build_session"]["notes"]["timings.json"]).read_text()
    sample = re.search(r"```tsx\n(.*?)```", note, re.S)
    assert sample is not None
    (folder / "src/Main.tsx").write_text(sample[1])
    word = {"startMs": 0, "endMs": 400, "timestampMs": None, "confidence": None}
    line = {"pause_after": 0.3, "cut_in": 0.0, "cut_out": 0.5, "joined_next": False}
    take = {"scene": "hook", "file": "narration/hook.wav", "duration": 0.6}
    take["lines"] = [{**line, "text": "Shh!", "words": [{**word, "text": "Shh!"}]}]
    (folder / "public").mkdir()
    (folder / "public/timings.json").write_text(json.dumps({"takes": [take]}))
    env = {**os.environ, **build.pnpm_env(tmp_path / "store")}
    steps = (["import"], ["install", "--frozen-lockfile"], ["exec", "tsc"])
    for argv in (["pnpm", *step] for step in steps):
        done = subprocess.run(argv, cwd=folder, capture_output=True, text=True, env=env)
        assert done.returncode == 0, done.stdout + done.stderr
    locked = json.loads((folder / "package-lock.json").read_text())["packages"]
    installed = json.loads((folder / "node_modules/remotion/package.json").read_text())
    assert installed["version"] == locked["node_modules/remotion"]["version"]
    assert (folder / "node_modules/remotion").resolve().is_relative_to(tmp_path / "store")


def test_the_builder_looks_at_stills_and_never_renders_the_video() -> None:
    system = (HERE / MANIFEST["build_session"]["system"]).read_text()
    for must in (
        "Do not render the video",
        "mcp__remotion_render__stills",
        "`input_path`",
        "first frame of every\n  scene",
        "TEMPLATE.md names an audit prop",
        "every scene has stills you have read",
    ):
        assert must in system, must
