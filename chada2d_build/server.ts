// The chada2d_build connector's MCP server (README.md beside this file), run by Bun.
// chada2d_render: the render the core calls after the Build Session, a long job (build, watermark, the
// files to commit, the draft for the Chada app); chada2d_render_status polls it. check, stills and sheet
// are the session's own looks at its episode. `bun server.ts --job <job.json>` is the detached render.
import fs from "node:fs";
import path from "node:path";
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { z } from "zod";

const HERE = import.meta.dir;
export const ENGINE = process.env.CHADA2D_BUILD_ENGINE || path.join(HERE, "node_modules/chada2d");
const CLI = () => path.join(ENGINE, "bin/chada2d.mjs");
export const POLL = "chada2d_render_status";
export const ENGINE_ASK = "ENGINE.md"; // the session's word that the episode needs a chada2d change
const DRAFTS = "chada_drafts"; // the Owned Folder the Chada app takes drafts from
const AUDIO = /\.(wav|mp3|ogg|flac|m4a)$/i;

const env = (k: string) => process.env[`KRIFLOW_${k}`] || process.env[`SWARMIFY_${k}`] || "";
const readJson = (f: string) => JSON.parse(fs.readFileSync(f, "utf8"));
const writeJson = (f: string, v: unknown) => { fs.writeFileSync(f + ".tmp", JSON.stringify(v, null, 2)); fs.renameSync(f + ".tmp", f); };

/** What chada2d reads instead of the home folder (its README, Paths): the world's brand files and
 * sound library, a scratch cache, the mixer's Python from the install, no config file of the host. */
export function chadaEnv(assets: string, scratch: string, soundlib = "soundlib"): Record<string, string> {
  const a = (...p: string[]) => path.join(assets, ...p);
  const out: Record<string, string> = {
    CHADA2D_CONFIG: path.join(HERE, "config.json"),
    CHADA2D_HOME: ENGINE,
    CHADA2D_CACHE: path.join(scratch, "chada2d-cache"),
    CHADA2D_UV: path.join(HERE, "mixpy"),
    CHADA2D_WORKERS: process.env.CHADA2D_WORKERS || "8",
    TMPDIR: scratch,
  };
  if (assets && fs.existsSync(a(soundlib, "soundlib.db"))) out.CHADA2D_SOUNDLIB = a(soundlib);
  if (assets && fs.existsSync(a("brand/follow-card.mp4"))) out.CHADA2D_BRAND_TOOL = a("brand/follow-card.mp4");
  if (assets && fs.existsSync(a("brand/badge.png"))) out.CHADA2D_BADGE = a("brand/badge.png");
  return out;
}

function run(argv: string[], opts: { cwd?: string; env?: Record<string, string>; log?: number } = {}) {
  const r = Bun.spawnSync(argv, { cwd: opts.cwd, env: { ...process.env, ...opts.env }, stdout: opts.log ?? "pipe", stderr: opts.log ?? "pipe" });
  const text = opts.log === undefined ? r.stdout.toString() + r.stderr.toString() : "";
  return { code: r.exitCode, text };
}

function folderOf(project: string) {
  if (!path.isAbsolute(project) || !fs.existsSync(path.join(project, "episode.json"))) throw new Error(`project must be an episode folder's full path (with episode.json), got ${project}`);
  // beats import 'chada2d': linked before Bun starts, since Bun remembers a package it did not find (nepali-katha render.sh)
  const link = path.join(project, "node_modules/chada2d");
  let now = ""; try { now = fs.readlinkSync(link); } catch {}
  if (now !== ENGINE) { fs.mkdirSync(path.dirname(link), { recursive: true }); fs.rmSync(link, { force: true }); fs.symlinkSync(ENGINE, link, "dir"); }
  return project;
}

/** The engine change the session asked for, which stops the render: its ENGINE.md, else "". */
export const engineAsk = (project: string) => { const f = path.join(project, ENGINE_ASK); return fs.existsSync(f) ? fs.readFileSync(f, "utf8").trim() : ""; };

// Watermark (the rule book, Finish): the badge 64 px at 15%, drifting, off from the follow card's first frame.
/** The follow card's start: the biggest jump of frame brightness (YAVG) in the last 5 s, from ffmpeg's signalstats print. */
export function cardStart(signalstats: string, from: number): number {
  const ts = [...signalstats.matchAll(/pts_time:([0-9.]+)/g)].map(m => +m[1]), ys = [...signalstats.matchAll(/YAVG=([0-9.]+)/g)].map(m => +m[1]);
  let j = 1; for (let i = 1; i < ys.length; i++) if (Math.abs(ys[i] - ys[i - 1]) > Math.abs(ys[j] - ys[j - 1])) j = i;
  return +(from + (ts[j] ?? 0)).toFixed(3);
}
export const badgeFilter = (card: number) =>
  `[1:v]scale=64:-1,format=rgba,colorchannelmixer=aa=0.15[l];[0:v][l]overlay=x='40+(W-w-80)*abs(mod(t*2/23+0.3,2)-1)':y='160+(H-h-420)*abs(mod(t*2/31+0.15,2)-1)':enable='lt(t,${card})'`;
const seconds = (f: string) => +run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", f]).text.trim();

function watermark(out: string, badge: string, log: number) {
  for (const n of ["posted", "posted-phone"]) fs.copyFileSync(path.join(out, `${n}.mp4`), path.join(out, `${n}-nowm.mp4`));
  const clean = path.join(out, "posted-nowm.mp4"), from = Math.max(0, seconds(clean) - 5);
  const stats = run(["ffmpeg", "-v", "error", "-ss", String(from), "-i", clean, "-vf", "signalstats,metadata=print:key=lavfi.signalstats.YAVG:file=-", "-f", "null", "-"]).text;
  const card = cardStart(stats, from);
  fs.writeSync(log, `follow card starts at ${card} s\n`);
  for (const [n, rate] of [["posted", "8300k"], ["posted-phone", "3000k"]]) {
    const r = run(["ffmpeg", "-v", "error", "-y", "-i", path.join(out, `${n}-nowm.mp4`), "-i", badge, "-filter_complex", badgeFilter(card), "-c:v", "libx264", "-b:v", rate, "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", path.join(out, `${n}.mp4`)], { log });
    if (r.code) throw new Error(`the watermark of ${n}.mp4 failed`);
  }
}

/** episode.zip: the episode folder as the repo keeps it (episodeFiles), paths relative to it, for github's open_pr to unpack under episodes/<slug>. */
export function zipEpisode(project: string, zip: string) {
  const files = episodeFiles(project, "");
  const py = "import json,sys,zipfile\nz=zipfile.ZipFile(sys.argv[1],'w',zipfile.ZIP_DEFLATED)\nfor k,v in json.load(sys.stdin).items(): z.write(v,k)\nz.close()";
  const r = Bun.spawnSync(["python3", "-c", py, zip + ".part"], { stdin: Buffer.from(JSON.stringify(Object.fromEntries(Object.entries(files).map(([k, v]) => [k.replace(/^\//, ""), v])))) });
  if (r.exitCode) throw new Error(`episode.zip: ${r.stderr}`);
  fs.renameSync(zip + ".part", zip);
}

/** The episode folder's files the PR branch holds, as nepali-katha keeps them (tools/ready.mjs): everything
 * but out/ and node_modules/, and in voice/ no audio but the final track. Repo path -> file. */
export function episodeFiles(project: string, repoFolder: string): Record<string, string> {
  const ep = readJson(path.join(project, "episode.json")), track = path.resolve(project, ep.voice.track), files: Record<string, string> = {};
  const walk = (d: string) => { for (const e of fs.readdirSync(d, { withFileTypes: true })) {
    const f = path.join(d, e.name), rel = path.relative(project, f);
    if (e.isSymbolicLink() || ["out", "node_modules", ".git", ENGINE_ASK].includes(rel.split(path.sep)[0]) || e.name === ".DS_Store") continue;
    if (e.isDirectory()) walk(f);
    else if (!(rel.startsWith("voice" + path.sep) && AUDIO.test(rel) && f !== track)) files[`${repoFolder}/${rel.split(path.sep).join("/")}`] = f;
  } };
  walk(project);
  return files;
}

// The draft (nepali-katha tools/draft.py's snapshot): what the Chada app shows beside the video.
const posted = (speed: { from: number; to: number; rate: number }[], end: number, v: number) => speed.reduce((s, r) => s + Math.max(0, Math.min(v, end, r.to) - r.from) / r.rate, 0);
export function draftDoc(project: string, speakers: Record<string, Record<string, string>>) {
  const ep = readJson(path.join(project, "episode.json")), out = path.join(project, "out"), slug = path.basename(ep.title || project);
  // a reel's new cast is named by its episode.json (cast[].say -> name) before speakers.json has it
  const cast = Object.fromEntries((ep.cast || []).filter((c: any) => c.say && c.name).map((c: any) => [c.say, c.name]));
  const at = (v: number) => +posted(ep.speed, ep.end, v).toFixed(3), names = { ...(speakers[""] || {}), ...cast, ...(speakers[slug] || {}) };
  const docs = [["screenplay", "script.rpy"], ["breakdown", "breakdown.md"]].filter(([, f]) => fs.existsSync(path.join(project, f)))
    .map(([kind, name]) => ({ kind, name, text: fs.readFileSync(path.join(project, name), "utf8").slice(0, 60000) }));
  const cuts = readJson(path.join(out, "cuts.json")).map((c: any) => ({ id: `${c.beat}:${c.cut}`, name: c.cut, at: c.postedStart, to: c.postedEnd }));
  const lines = readJson(path.resolve(project, ep.voice.lines)).map((l: any) => ({ id: l.line, who: names[l.who] || `${l.who} (name not set)`, text: l.text, at: at(l.start), to: at(l.end), from: l.start, till: l.end }));
  const lic = fs.existsSync(path.join(out, "licences.json")) ? readJson(path.join(out, "licences.json")).sounds : [];
  const about = Object.fromEntries(lic.map((s: any) => [s.file, s]));
  const sounds = readJson(path.join(out, "sound-sheet.json")).sounds.map((s: any) => {
    const a = about[s.file] || {}, licence = s.licence || a.licence || "unknown";
    return { what: s.what, at: at(s.time_s), db: s.level_vs_voice_db ?? null, licence, unknown: !!a.unknown || licence.toLowerCase().startsWith("unknown"), source: a.source || "", title: a.title || s.file, url: a.url || "" };
  }).sort((a: any, b: any) => a.at - b.at);
  return { slug, title: ep.title || slug, doc: { lines, cuts, sounds, docs, missing: {} } };
}

/** Drop the draft in the world's chada_drafts folder as one finished folder (renamed into place last),
 * for the Chada app to take in with `web.py add episodes/<slug> box <made> <folder>`. */
function sendDraft(project: string, assets: string, video: string, log: number) {
  const speakersFile = path.join(assets, "brand/speakers.json");
  const { slug, title, doc } = draftDoc(project, fs.existsSync(speakersFile) ? readJson(speakersFile) : {});
  const made = Math.floor(fs.statSync(video).mtimeMs / 1000), name = `${slug}-${made}-box`, root = path.join(assets, DRAFTS);
  const part = path.join(root, `.${name}.part`), done = path.join(root, name);
  fs.rmSync(part, { recursive: true, force: true }); fs.mkdirSync(part, { recursive: true });
  fs.copyFileSync(video, path.join(part, "video.mp4"));
  fs.writeFileSync(path.join(part, "doc.json"), JSON.stringify(doc));
  const ep = readJson(path.join(project, "episode.json"));
  run(["ffmpeg", "-y", "-v", "error", "-i", path.resolve(project, ep.voice.track), "-vn", "-ac", "1", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", path.join(part, "voice.m4a")], { log });
  fs.writeFileSync(path.join(part, "add.json"), JSON.stringify({ where: `episodes/${slug}`, by: "box", made, title }));
  fs.rmSync(done, { recursive: true, force: true }); fs.renameSync(part, done);
  return done;
}

/** chada2d build's stop on the episode itself (its check, or a lint: the post-render ones, reach-warning, arm-cross,
 * elbow-face and identical frames, and the mix's, run only in the build, so the session's check never saw them), as the
 * builder's fix list; "" for any other failure (a crash, the mixer, the machine). */
export function episodeFault(said: string) {
  const at = said.search(/^(lint failed|episode check failed):$/m);
  if (at < 0) return "";
  const lines = said.slice(at).trim().split("\n"), fails = lines.filter(l => !l.startsWith("warning ")), warns = lines.length - fails.length;
  return `chada2d build stopped on the episode (${fails[0].replace(/:$/, "")}), found in the build, where the lints check cannot run (reach-warning, arm-cross, elbow-face, identical frames, the mix's) run (frame n is n/30 s on the voice clock: stills at those seconds show it). Fix every FAIL, run check and stills on those frames, and end:\n${fails.slice(1).join("\n").slice(0, 6000)}${warns ? `\n(${warns} warning(s) beside them, not stops)` : ""}`;
}

/** Free memory in GB (Linux MemAvailable), or Infinity where there is no /proc. */
export const freeGb = (meminfo = "/proc/meminfo") => { try { return +(/MemAvailable:\s+(\d+)/.exec(fs.readFileSync(meminfo, "utf8"))![1]) / 1048576; } catch { return Infinity; } };

// The detached render: runs under hold.py (one Slot of the chada_render Resource).
export async function runJob(jobFile: string) {
  let s = readJson(jobFile);
  const log = fs.openSync(s.log, "a"), project = s.project, out = path.join(project, "out"), say = (t: string) => fs.writeSync(log, t + "\n");
  const done = (extra: object) => { s = { ...readJson(jobFile), ...extra, ended: new Date().toISOString() }; writeJson(jobFile, s); };
  try {
    while (freeGb() < s.min_free_gb) { say(`waiting for ${s.min_free_gb} GB of free memory (${freeGb().toFixed(1)} GB now)`); await Bun.sleep(15000); }
    writeJson(jobFile, { ...readJson(jobFile), stage: "build" });
    fs.mkdirSync(s.scratch, { recursive: true });
    const env = chadaEnv(s.assets, s.scratch, s.soundlib);
    say(`$ bun ${CLI()} build ${project}`);
    const from = fs.fstatSync(log).size;
    if (run(["nice", "-n", "10", process.execPath, CLI(), "build", project], { cwd: project, env, log }).code) {
      const fault = episodeFault(fs.readFileSync(s.log, "utf8").slice(from));
      throw new Error(fault ? `fixable: ${fault}` : "chada2d build failed");
    }
    for (const f of ["posted.mp4", "posted-phone.mp4", "cuts.json", "sound-sheet.json"]) if (!fs.existsSync(path.join(out, f))) throw new Error(`chada2d build left no out/${f}`);
    writeJson(jobFile, { ...readJson(jobFile), stage: "watermark" });
    if (env.CHADA2D_BADGE) watermark(out, env.CHADA2D_BADGE, log); else say("no brand/badge.png in the world's assets: no watermark");
    const output = s.output, beside = path.dirname(output);
    fs.copyFileSync(path.join(out, "posted-phone.mp4"), output);
    for (const f of ["posted.mp4", "cuts.json", "sound-sheet.json", "licences.md", "licences.json", "reach.txt"]) if (fs.existsSync(path.join(out, f))) fs.copyFileSync(path.join(out, f), path.join(beside, f));
    const ep = readJson(path.join(project, "episode.json")), slug = path.basename(ep.title);
    zipEpisode(project, path.join(beside, "episode.zip"));
    let draft = "";
    if (s.draft && s.assets) { draft = sendDraft(project, s.assets, path.join(out, "posted-phone.mp4"), log); say(`draft for the Chada app: ${draft}`); }
    const lic = fs.existsSync(path.join(out, "licences.md")) ? fs.readFileSync(path.join(out, "licences.md"), "utf8") : "";
    const head = { type: "video", ...s.frontmatter, created: new Date().toISOString(), author: "chada2d_build", file: path.basename(output), episode: slug, duration_s: seconds(output) };
    fs.writeFileSync(output + ".md", `---\n${Object.entries(head).map(([k, v]) => `${k}: ${JSON.stringify(v)}`).join("\n")}\n---\n\n# ${slug}: the phone cut\n\nchada2d ${readJson(path.join(ENGINE, "package.json")).version}, watermarked, beside it posted.mp4, cuts.json, sound-sheet.json, licences.md and episode.zip (the episode folder for the PR branch).${draft ? `\nSent to the Chada app as ${path.basename(draft)}.` : ""}\n\n${lic}`);
    done({ status: "done", stage: "done", draft });
  } catch (e: any) { say(String(e?.message || e)); done({ status: "failed", error: String(e?.message || e) }); }
  fs.closeSync(log);
}

const tail = (f: string, n = 40) => fs.existsSync(f) ? fs.readFileSync(f, "utf8").trim().split("\n").slice(-n).join("\n") : "";
const alive = (pid: number) => { if (pid <= 0) return false; try { process.kill(pid, 0); return true; } catch (e: any) { return e.code === "EPERM"; } };
const text = (t: string) => ({ content: [{ type: "text" as const, text: t }] });
const image = (f: string) => ({ type: "image" as const, data: fs.readFileSync(f).toString("base64"), mimeType: "image/png" });

/** A build_session argument as the core fills it: a string, or `$name` left as written when the stage set no such param. */
export const given = (v: unknown) => (v === undefined || v === null || (typeof v === "string" && (v === "" || v.startsWith("$"))) ? undefined : v);

/** What episode.zip must hold, since github's open_pr update makes the PR's folder exactly the zip. */
export const KEPT = ["script.rpy", "breakdown.md", "SOURCE.md", "episode.json", "build.sh", "shared.mjs"];
export function missing(project: string) {
  const ep = readJson(path.join(project, "episode.json"));
  return [...KEPT, ep.voice.track, ep.voice.lines, ep.voice.words, ...(ep.beats || []).map((b: any) => typeof b === "string" ? b : b.file)].filter(f => !fs.existsSync(path.resolve(project, f)));
}

/** Why the world's Soundlib store cannot be read (no assets folder given, or no readable soundlib.db in it), else "". */
export function noSoundlib(assets: string, soundlib = "soundlib") {
  if (!assets) return "no world assets folder: the call gave no assets_path and the process no KRIFLOW_ASSETS";
  const db = path.join(assets, soundlib, "soundlib.db");
  try { fs.accessSync(db, fs.constants.R_OK); return ""; } catch { return `no Soundlib store at ${db} (missing, or hidden by the sandbox: the package reads the world's assets through permissions.folders)`; }
}

export function startRender(a: { idempotency_key: string; output_path: string; project: string; assets_path?: string; frontmatter?: object; draft?: boolean | string; soundlib?: string; min_free_gb?: number | string }) {
  const project = folderOf(a.project), ask = engineAsk(project);
  if (ask) throw new Error(`needs an engine change (chada2d), so nothing was rendered: ${ask}`);
  // fixable: the core hands it back to the builder once (Kriflow/kriflow#651)
  const gone = missing(project);
  if (gone.length) throw new Error(`fixable: the episode folder lacks ${gone.join(", ")}: copy them from the stage's inputs (the PR branch takes the folder whole, so a missing file would be deleted there)`);
  // refused up front, not after the session: without the store every soundlib: sound is "missing" at the build
  const assets = a.assets_path || env("ASSETS"), soundlib = (given(a.soundlib) as string) || "soundlib", lost = noSoundlib(assets, soundlib);
  if (lost) throw new Error(`${lost}, so nothing was rendered`);
  const output = a.output_path, job = path.join(path.dirname(output), `.${path.basename(output)}.job.json`), answer = { job_id: job, poll: POLL, progress: 0 };
  if (fs.existsSync(job)) { const st = readJson(job); if (st.key === a.idempotency_key && (st.status === "done" || (st.status === "running" && alive(st.pid)))) return { ...answer, message: "render already started" }; }
  fs.mkdirSync(path.dirname(output), { recursive: true });
  const stage = env("STAGE_DIR") || path.dirname(path.dirname(output));
  const state = { key: a.idempotency_key, status: "running", stage: "waiting", project, output, assets, log: path.join(path.dirname(output), `.${path.basename(output)}.log`),
    scratch: path.join(stage, "chada2d-tmp"), soundlib, min_free_gb: +(given(a.min_free_gb) ?? 22), draft: !/^(false|0|no)$/i.test(String(given(a.draft) ?? true)), frontmatter: a.frontmatter || {}, started: new Date().toISOString(), pid: 0 };
  fs.writeFileSync(state.log, "");
  writeJson(job, state);
  const child = Bun.spawn(["python3", path.join(HERE, "hold.py"), "chada_render", "--", process.execPath, path.join(HERE, "server.ts"), "--job", job], { env: { ...process.env }, stdin: "ignore", stdout: Bun.file(state.log), stderr: Bun.file(state.log), detached: true });
  child.unref();
  if (readJson(job).status === "running") writeJson(job, { ...readJson(job), pid: child.pid });
  return { ...answer, message: "render started" };
}

export function renderStatus(job_id: string, cancel = false) {
  if (!job_id.endsWith(".job.json") || !fs.existsSync(job_id)) throw new Error(`no render job at ${job_id}`);
  let s = readJson(job_id);
  if (cancel && s.status === "running") { try { process.kill(-s.pid, "SIGTERM"); } catch {} s = { ...s, status: "failed", error: "the render was cancelled" }; writeJson(job_id, s); }
  if (s.status === "done") return { status: "done", progress: 1, message: s.draft ? "rendered, watermarked, draft sent to the Chada app" : "rendered and watermarked", output: s.output, sidecar: s.output + ".md" };
  if (s.status === "running" && !alive(s.pid) && readJson(job_id).status === "running") { s = { ...s, status: "failed", error: "the render process died" }; writeJson(job_id, s); }
  if (s.status === "failed") return { status: "failed", error: `${s.error}\n${tail(s.log)}` };
  const p = path.join(s.project, "out/progress.json"), pr = fs.existsSync(p) ? readJson(p) : null;
  const frames = pr?.total ? pr.done / pr.total : 0;
  return { status: "running", progress: s.stage === "build" ? +(0.85 * frames).toFixed(3) : s.stage === "watermark" ? 0.9 : 0, message: s.stage === "build" ? `drawing ${pr?.done ?? 0}/${pr?.total ?? "?"} frames, then the mix and finish` : s.stage === "waiting" ? "waiting for the render slot or memory" : s.stage };
}

/** One chada2d command on an episode, for the session's looks; its output, and the files it says it wrote. */
export function look(project: string, args: string[]) {
  folderOf(project);
  const scratch = path.join(env("STAGE_DIR") || path.dirname(project), "chada2d-tmp");
  fs.mkdirSync(scratch, { recursive: true });
  const r = run([process.execPath, CLI(), args[0], project, ...args.slice(1)], { cwd: project, env: chadaEnv(env("ASSETS"), scratch) });
  // an install fault, said first, so the builder does not chase "missing file soundlib:..." in the episode
  const lost = noSoundlib(env("ASSETS"));
  if (lost) r.text = `WARNING: ${lost}; every soundlib: sound reads as missing, and the render will refuse to start. Not the episode's fault: say so and stop.\n${r.text}`;
  return { ...r, wrote: [...r.text.matchAll(/^wrote (\S+\.png)/gm)].map(m => path.resolve(project, m[1])) };
}

if (import.meta.main) {
  if (process.argv[2] === "--job") await runJob(process.argv[3]);
  else {
    const mcp = new McpServer({ name: "chada2d_build", version: "1.0.0" });
    const safe = <T,>(f: () => T) => { try { return f(); } catch (e: any) { return { ...text(String(e?.message || e)), isError: true }; } };
    mcp.tool("chada2d_render", "Build the episode with chada2d, watermark it, list the files for the PR branch and send the draft to the Chada app. Long job.",
      { idempotency_key: z.string(), output_path: z.string(), project: z.string(), input_path: z.string().optional(), input_paths: z.array(z.string()).optional(), assets_path: z.string().optional(), frontmatter: z.record(z.any()).optional(), draft: z.union([z.boolean(), z.string()]).optional(), soundlib: z.string().optional(), min_free_gb: z.union([z.number(), z.string()]).optional() },
      async a => safe(() => text(JSON.stringify(startRender(a)))));
    mcp.tool(POLL, "Poll a chada2d render; cancel: true stops it.", { job_id: z.string(), cancel: z.boolean().optional() }, async a => safe(() => text(JSON.stringify(renderStatus(a.job_id, a.cancel)))));
    mcp.tool("check", "chada2d check: the episode check and every lint that needs no render, in a second.", { project: z.string() }, async a => safe(() => { const r = look(a.project, ["check"]); return text(`exit ${r.code}\n${r.text}`); }));
    mcp.tool("stills", "chada2d still: full-size frames at voice-clock seconds, with their reach warnings, as images.", { project: z.string(), seconds: z.array(z.number()).min(1).max(12) },
      async a => safe(() => { const r = look(a.project, ["still", ...a.seconds.map(String)]); return { content: [...r.wrote.filter(f => fs.existsSync(f)).map(image), { type: "text" as const, text: `exit ${r.code}\n${r.text}` }], isError: r.code !== 0 }; }));
    mcp.tool("sheet", "chada2d sheet: contact sheets (a beat at 3.75 fps, or the whole film at 2 fps without one), as images.", { project: z.string(), beat: z.string().optional() },
      async a => safe(() => { const r = look(a.project, ["sheet", ...(a.beat ? [a.beat] : [])]); return { content: [...r.wrote.filter(f => fs.existsSync(f)).map(image), { type: "text" as const, text: `exit ${r.code}\n${r.text}` }], isError: r.code !== 0 }; }));
    await mcp.connect(new StdioServerTransport());
  }
}
