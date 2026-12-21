// Unit tests with a fake chada2d (CHADA2D_BUILD_ENGINE): the render job end to end (build, watermark,
// episode.zip, the draft), the engine stop, the session's looks, and the pure helpers.
import { expect, test, beforeAll } from "bun:test";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "chada2d-build-"));
const engine = path.join(tmp, "engine");
process.env.CHADA2D_BUILD_ENGINE = engine;
const S = await import("./server.ts");

// A fake chada2d: `build` writes the out/ files a real build leaves (a 3 s phone cut with a white card from 2 s);
// `still` and `sheet` write a PNG and say so; `check` prints its env.
beforeAll(() => {
  fs.mkdirSync(path.join(engine, "bin"), { recursive: true });
  fs.writeFileSync(path.join(engine, "package.json"), '{"version":"9.9.9"}');
  fs.writeFileSync(path.join(engine, "bin/chada2d.mjs"), `
import fs from 'node:fs'; import path from 'node:path';
const [cmd, dir, ...rest] = process.argv.slice(2), out = path.join(dir, 'out'); fs.mkdirSync(out, { recursive: true });
const png = f => Bun.spawnSync(['ffmpeg','-v','error','-y','-f','lavfi','-i','color=red:s=64x64','-frames:v','1',f]);
if (cmd === 'check') { console.log('HOME=' + process.env.CHADA2D_HOME + ' SOUNDLIB=' + (process.env.CHADA2D_SOUNDLIB || '')); console.log('ok'); }
else if (cmd === 'still') for (const t of rest) { png(path.join(out, 'still-' + t + '.png')); console.log('wrote out/still-' + t + '.png b1 1a'); }
else if (cmd === 'sheet') { png(path.join(out, 'sheet-film.png')); console.log('wrote ' + path.join(out, 'sheet-film.png')); }
else if (cmd === 'build') {
  for (const [n, b] of [['posted', '2M'], ['posted-phone', '1M']]) Bun.spawnSync(['ffmpeg','-v','error','-y','-f','lavfi','-i','color=black:s=108x192:d=2:r=30','-f','lavfi','-i','color=white:s=108x192:d=1:r=30','-f','lavfi','-i','anullsrc=r=48000:cl=mono','-filter_complex','[0:v][1:v]concat=n=2:v=1[v]','-map','[v]','-map','2:a','-t','3','-c:v','libx264','-b:v',b,'-c:a','aac',path.join(out, n + '.mp4')]);
  fs.writeFileSync(path.join(out, 'cuts.json'), JSON.stringify([{ beat: 'b1', cut: '1a', voiceStart: 0, voiceEnd: 2.2, postedStart: 0, postedEnd: 2 }]));
  fs.writeFileSync(path.join(out, 'sound-sheet.json'), JSON.stringify({ sounds: [{ what: 'boom', file: 'b.mp3', time_s: 1.1, level_vs_voice_db: 0 }] }));
  fs.writeFileSync(path.join(out, 'licences.json'), JSON.stringify({ sounds: [{ file: 'b.mp3', licence: 'unknown (myinstants)', unknown: true, title: 'vine boom' }] }));
  fs.writeFileSync(path.join(out, 'licences.md'), '# Licences\\n- vine boom: unknown');
  if (process.env.FAKE_LINT) { console.log('frames 1/1'); console.error('lint failed:\\nFAIL reach-warning: 8a-temple f1127..f1131: निर्मला मिस arm f: target 173 > reach 144\\nwarning forearm-strap: x for 0.6 s'); process.exit(1); }
  if (process.env.FAKE_FAIL) process.exit(1);
}`);
});

function episode(name: string) {
  const dir = path.join(tmp, name, "build");
  fs.mkdirSync(path.join(dir, "voice"), { recursive: true }); fs.mkdirSync(path.join(dir, "beats"));
  fs.writeFileSync(path.join(dir, "episode.json"), JSON.stringify({ title: "tabij", voice: { track: "voice/tabij-voice.wav", words: "voice/tabij-words.json", lines: "voice/tabij-lines.json" }, beats: ["beats/b1-tabij.mjs"], cast: [{ id: "harke", say: "harke", name: "हर्के" }, { id: "w", say: "W", name: "बहिनी" }], speed: [{ from: 0, to: 2.2, rate: 1.1 }], end: 2.2 }));
  fs.writeFileSync(path.join(dir, "voice/tabij-lines.json"), JSON.stringify([{ line: "W1", who: "W", text: "बाबा", start: 0.2, end: 1.3 }, { line: "H1", who: "harke", text: "हो", start: 1.4, end: 2 }]));
  Bun.spawnSync(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono", "-t", "1", path.join(dir, "voice/tabij-voice.wav")]);
  for (const f of ["voice/take-3.wav", "beats/b1-tabij.mjs", "script.rpy", "breakdown.md", "SOURCE.md", "build.sh", "shared.mjs", "voice/tabij-words.json"]) fs.writeFileSync(path.join(dir, f), "x");
  fs.mkdirSync(path.join(dir, "out")); fs.writeFileSync(path.join(dir, "out/old.mp4"), "x");
  const assets = path.join(tmp, name, "assets"); fs.mkdirSync(path.join(assets, "brand"), { recursive: true });
  Bun.spawnSync(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=orange:s=64x64", "-frames:v", "1", path.join(assets, "brand/badge.png")]);
  fs.writeFileSync(path.join(assets, "brand/speakers.json"), JSON.stringify({ "": { N: "Narrator" }, tabij: { W: "Bahini" } }));
  fs.mkdirSync(path.join(assets, "soundlib")); fs.writeFileSync(path.join(assets, "soundlib/soundlib.db"), "");
  return { dir, assets, output: path.join(tmp, name, "artifacts/posted-phone.mp4") };
}

async function finish(job: string) {
  for (let i = 0; i < 300; i++) { const st: any = S.renderStatus(job); if (st.status !== "running") return st; await Bun.sleep(200); }
  throw new Error("render never ended");
}

test("a render builds, watermarks, zips the episode and drops the draft", async () => {
  const e = episode("ok");
  const a = S.startRender({ idempotency_key: "s1", output_path: e.output, project: e.dir, assets_path: e.assets, draft: "$draft", min_free_gb: "0" });
  expect(a.poll).toBe("chada2d_render_status");
  expect(S.startRender({ idempotency_key: "s1", output_path: e.output, project: e.dir, assets_path: e.assets }).message).toBe("render already started");
  const st = await finish(a.job_id);
  expect(st.status).toBe("done");
  const out = path.dirname(e.output), log = fs.readFileSync(path.join(out, ".posted-phone.mp4.log"), "utf8");
  expect(log).toMatch(/follow card starts at 2(\.0\d*)? s/);
  expect(fs.existsSync(path.join(e.dir, "out/posted-phone-nowm.mp4"))).toBe(true);
  for (const f of ["posted-phone.mp4", "posted.mp4", "cuts.json", "sound-sheet.json", "licences.md", "episode.zip", "posted-phone.mp4.md"]) expect(fs.existsSync(path.join(out, f))).toBe(true);
  const listed = Bun.spawnSync(["python3", "-c", "import sys,zipfile;print('\\n'.join(sorted(zipfile.ZipFile(sys.argv[1]).namelist())))", path.join(out, "episode.zip")]).stdout.toString().trim().split("\n");
  expect(listed).toEqual(["SOURCE.md", "beats/b1-tabij.mjs", "breakdown.md", "build.sh", "episode.json", "script.rpy", "shared.mjs", "voice/tabij-lines.json", "voice/tabij-voice.wav", "voice/tabij-words.json"]);
  const drafts = path.join(e.assets, "chada_drafts"), [draft] = fs.readdirSync(drafts);
  expect(draft).toMatch(/^tabij-\d+-box$/);
  expect(fs.readdirSync(path.join(drafts, draft)).sort()).toEqual(["add.json", "doc.json", "video.mp4", "voice.m4a"]);
  const doc = JSON.parse(fs.readFileSync(path.join(drafts, draft, "doc.json"), "utf8"));
  expect(doc.lines[0]).toMatchObject({ id: "W1", who: "Bahini", at: 0.182 });
  expect(doc.lines[1]).toMatchObject({ id: "H1", who: "हर्के" }); // named by episode.json's cast, not in speakers.json
  expect(doc.sounds[0]).toMatchObject({ what: "boom", unknown: true, at: 1 });
  expect(doc.docs.map((d: any) => d.kind)).toEqual(["screenplay", "breakdown"]);
  expect(JSON.parse(fs.readFileSync(path.join(drafts, draft, "add.json"), "utf8"))).toMatchObject({ where: "episodes/tabij", by: "box", title: "tabij" });
  expect(fs.readFileSync(e.output + ".md", "utf8")).toContain("chada2d 9.9.9");
});

test("a failed build fails the job with its log; draft false sends nothing", async () => {
  const e = episode("bad");
  process.env.FAKE_FAIL = "1";
  try { const st = await finish(S.startRender({ idempotency_key: "s2", output_path: e.output, project: e.dir, assets_path: e.assets, draft: "false" }).job_id); expect(st.status).toBe("failed"); expect(st.error).toContain("chada2d build failed"); }
  finally { delete process.env.FAKE_FAIL; }
  expect(fs.existsSync(path.join(e.assets, "chada_drafts"))).toBe(false);
});

test("a build stopped by a post-render lint fails as fixable, carrying the lint lines", async () => {
  const e = episode("lint");
  process.env.FAKE_LINT = "1";
  try {
    const st = await finish(S.startRender({ idempotency_key: "s5", output_path: e.output, project: e.dir, assets_path: e.assets, draft: "false" }).job_id);
    expect(st.status).toBe("failed");
    expect(st.error).toMatch(/^fixable: chada2d build stopped on the episode \(lint failed\)/);
    expect(st.error).toContain("FAIL reach-warning: 8a-temple f1127..f1131: निर्मला मिस arm f: target 173 > reach 144");
    expect(st.error).toContain("(1 warning(s) beside them, not stops)");
  } finally { delete process.env.FAKE_LINT; }
  expect(S.episodeFault("render worker 0/8 failed (exit code 1)")).toBe("");
});

test("a folder missing a file the PR keeps is refused as fixable, naming it", () => {
  const e = episode("gone");
  fs.rmSync(path.join(e.dir, "SOURCE.md"));
  expect(() => S.startRender({ idempotency_key: "s4", output_path: e.output, project: e.dir })).toThrow(/^fixable: the episode folder lacks SOURCE.md/);
});

test("a render the world's Soundlib store is not readable for is refused up front, starting nothing", () => {
  const e = episode("nolib");
  // the core gave no assets_path (run 01MAAYJ1GE4ZEX4MNGPHX4Y3X7 rendered 44 min of session into "missing file soundlib:...")
  expect(() => S.startRender({ idempotency_key: "s5", output_path: e.output, project: e.dir })).toThrow(/^no world assets folder.*nothing was rendered/);
  // given, but no store there (or the sandbox hides it)
  fs.rmSync(path.join(e.assets, "soundlib"), { recursive: true });
  expect(() => S.startRender({ idempotency_key: "s5", output_path: e.output, project: e.dir, assets_path: e.assets })).toThrow(/^no Soundlib store at .*soundlib\/soundlib\.db/);
  expect(fs.existsSync(path.join(path.dirname(e.output), ".posted-phone.mp4.job.json"))).toBe(false);
  // a store under the soundlib param's folder is the one read
  fs.mkdirSync(path.join(e.assets, "sl2")); fs.writeFileSync(path.join(e.assets, "sl2/soundlib.db"), "");
  expect(S.noSoundlib(e.assets, "sl2")).toBe("");
  // the session's looks say it first
  process.env.KRIFLOW_ASSETS = e.assets;
  try { expect(S.look(e.dir, ["check"]).text).toMatch(/^WARNING: no Soundlib store at /); } finally { delete process.env.KRIFLOW_ASSETS; }
});

test("ENGINE.md stops the render, naming the change", () => {
  const e = episode("engine");
  fs.writeFileSync(path.join(e.dir, "ENGINE.md"), "https://github.com/Kriflow/chada2d/issues/60: a kneel move");
  expect(() => S.startRender({ idempotency_key: "s3", output_path: e.output, project: e.dir })).toThrow(/needs an engine change.*issues\/60/);
  expect(Object.keys(S.episodeFiles(e.dir, "x"))).not.toContain("x/ENGINE.md");
});

test("the looks run chada2d with the install as CHADA2D_HOME and the world's sound library", () => {
  const e = episode("look");
  process.env.KRIFLOW_ASSETS = e.assets;
  try {
    expect(S.look(e.dir, ["check"]).text).toContain(`HOME=${engine} SOUNDLIB=${path.join(e.assets, "soundlib")}`);
    expect(fs.readlinkSync(path.join(e.dir, "node_modules/chada2d"))).toBe(engine);
    const s = S.look(e.dir, ["still", "1.5"]);
    expect(s.wrote).toEqual([path.join(e.dir, "out/still-1.5.png")]);
    expect(S.look(e.dir, ["sheet"]).wrote).toEqual([path.join(e.dir, "out/sheet-film.png")]);
  } finally { delete process.env.KRIFLOW_ASSETS; }
  expect(() => S.look("relative/path", ["check"])).toThrow(/full path/);
});

test("helpers: card start, the badge filter, arguments as the core fills them, free memory", () => {
  expect(S.cardStart("frame:0 pts_time:0\nlavfi.signalstats.YAVG=16\nframe:1 pts_time:1.5\nlavfi.signalstats.YAVG=17\nframe:2 pts_time:1.533\nlavfi.signalstats.YAVG=200\n", 18.2)).toBe(19.733);
  expect(S.badgeFilter(20.2)).toContain("enable='lt(t,20.2)'");
  expect(S.badgeFilter(1)).toContain("scale=64:-1") && expect(S.badgeFilter(1)).toContain("aa=0.15");
  expect([S.given("$draft"), S.given(""), S.given("false"), S.given(22)]).toEqual([undefined, undefined, "false", 22]);
  const mem = path.join(tmp, "meminfo"); fs.writeFileSync(mem, "MemTotal: 1\nMemAvailable:   23068672 kB\n");
  expect(S.freeGb(mem)).toBe(22); expect(S.freeGb(path.join(tmp, "none"))).toBe(Infinity);
});
