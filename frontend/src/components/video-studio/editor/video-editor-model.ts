/*
Copyright (c) 2025-2026 Filigran SAS

This file is part of the XTM One Enterprise Edition ("EE") and is
licensed under the XTM One Enterprise Edition License (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
*/

/**
 * The Video Studio editor's edits, as pure functions of the spec -
 * `video-editor-model.test.ts` (`yarn test:unit`).
 *
 * The editor edits the spec the author wrote (`project.spec`) and nothing
 * else: every change is a new spec the backend validates on save (the tools'
 * validator) and plans for the preview (the render's planner). Times on the
 * timeline are OUTPUT seconds; a recording's or a clip's trim is SOURCE
 * seconds - the planned scene's `time_map` turns one into the other, idle
 * compression and speed included, so a cut lands on the frame under the
 * playhead.
 */

export type SceneType = "title" | "statement" | "recording" | "slide" | "figure" | "clip" | "image" | "outro" | "motion";

export interface EditorScene {
  id?: string;
  type: SceneType;
  [key: string]: unknown;
}

export interface EditorSpec {
  title: string;
  scenes: EditorScene[];
  [key: string]: unknown;
}

/** A planned scene as the timeline reads it (`timeline.plan`). */
interface PlannedScene {
  id: string;
  start: number;
  end: number;
  time_map?: [number, number][];
}

/** The shortest still a scene may be (`spec.py`: `duration` >= 1). */
const MIN_SCENE_SECONDS = 1;
/** How close to a scene's edge a cut may land (s): a sliver is not a scene. */
const SPLIT_MARGIN = 0.2;
/** The planner's reading pace (`timeline.WORDS_PER_SECOND`). */
const WORDS_PER_SECOND = 2.6;

/** Seconds a still scene lasts when the author set none (`spec.py` defaults). */
export const DEFAULT_DURATION: Record<SceneType, number> = {
  title: 4,
  statement: 4,
  outro: 5,
  slide: 5,
  figure: 6,
  image: 4,
  clip: 4,
  recording: 10,
  motion: 5,
};

/** The built-in compositions of a motion scene (`spec.MOTION_COMPOSITIONS`), and the text each one needs. */
export const MOTION_COMPOSITIONS = {
  kinetic_title: "title",
  logo_reveal: null,
  stat_counter: "figure",
  list_build: "items",
  split_statement: "lines",
  quote: "title",
  constellation: "title",
} as const;
export type MotionComposition = keyof typeof MOTION_COMPOSITIONS;

/** The patch switching a motion scene to *composition*, its needed text filled from what the scene already says. */
export function motionCompositionPatch(scene: EditorScene, composition: MotionComposition, text: string): Record<string, unknown> {
  const patch: Record<string, unknown> = { composition };
  const needs = MOTION_COMPOSITIONS[composition];
  const said = typeof scene.title === "string" && scene.title ? scene.title : text;
  if (needs === "title" && !scene.title) patch.title = said;
  if (needs === "figure" && !scene.figure) patch.figure = "100%";
  if (needs === "items" && !(Array.isArray(scene.items) && scene.items.length)) patch.items = [said];
  if (needs === "lines" && !(Array.isArray(scene.lines) && scene.lines.length >= 2)) patch.lines = twoLines(said);
  return patch;
}

/** *text* as the two to four lines of a split statement: its own lines, else its words halved outside an `*accent*`. */
function twoLines(text: string): string[] {
  const lines = text.split("\n").map((line) => line.trim()).filter(Boolean);
  if (lines.length >= 2) return lines.slice(0, 4);
  const words = text.trim().split(/\s+/);
  const cuts = words.map((_, i) => i).filter((i) => i > 0 && (words.slice(0, i).join(" ").match(/\*/g)?.length ?? 0) % 2 === 0);
  if (!cuts.length) return [text.trim(), text.trim()];
  const cut = cuts.reduce((best, i) => (Math.abs(i - words.length / 2) < Math.abs(best - words.length / 2) ? i : best));
  return [words.slice(0, cut).join(" "), words.slice(cut).join(" ")];
}

/** Seconds a figure's step stays on screen before the next one when the author set none (`spec.DEFAULT_FIGURE_DWELL`). */
export const DEFAULT_FIGURE_DWELL = 0.8;

/** The planner's estimate of a narration's length (`timeline.estimate_narration_seconds`). */
export function estimateNarrationSeconds(text: string | null | undefined, speed = 1): number {
  const words = (text ?? "").match(/[\p{L}\p{N}_]+/gu)?.length ?? 0;
  return words ? words / (WORDS_PER_SECOND * Math.max(speed, 0.5)) + 0.3 : 0;
}

/** `m:ss.t` (tenths), the timeline's clock. */
export function formatTimecode(seconds: number): string {
  const safe = Math.max(0, Number.isFinite(seconds) ? seconds : 0);
  const minutes = Math.floor(safe / 60);
  const rest = safe - minutes * 60;
  const whole = Math.floor(rest);
  const tenths = Math.min(9, Math.floor((rest - whole) * 10));
  return `${minutes}:${String(whole).padStart(2, "0")}.${tenths}`;
}

/** The source time of output time *x* on a time map (the compositor's `mapTime`). */
export function mapTime(points: readonly [number, number][] | undefined, x: number): number {
  if (!points || points.length === 0) return x;
  if (x <= points[0][0]) return points[0][1];
  const last = points[points.length - 1];
  if (x >= last[0]) return last[1];
  let lo = 0;
  let hi = points.length - 1;
  while (hi - lo > 1) {
    const mid = (lo + hi) >> 1;
    if (points[mid][0] <= x) lo = mid;
    else hi = mid;
  }
  const a = points[lo];
  const b = points[hi];
  return b[0] === a[0] ? b[1] : a[1] + ((b[1] - a[1]) * (x - a[0])) / (b[0] - a[0]);
}

type Point = readonly [number, number];

/** The rect `[left, top, width, height]` a picture of `srcW` x `srcH` covers in a `w` x `h` box (`object-fit: cover`, the compositor's `coverRect`). */
export function coverRect(w: number, h: number, srcW: number, srcH: number): [number, number, number, number] {
  const s = Math.max(w / Math.max(srcW, 1), h / Math.max(srcH, 1));
  return [(w - srcW * s) / 2, (h - srcH * s) / 2, srcW * s, srcH * s];
}

/** The CSS `matrix3d` drawing a `w` x `h` box (`transform-origin: 0 0`) onto the quad `p`, in pixels (the compositor's `quadMatrix`). */
export function quadMatrix(p: readonly Point[], w: number, h: number): string {
  const [[x0, y0], [x1, y1], [x2, y2], [x3, y3]] = p;
  const dx1 = x1 - x2;
  const dx2 = x3 - x2;
  const dy1 = y1 - y2;
  const dy2 = y3 - y2;
  const sx = x0 - x1 + x2 - x3;
  const sy = y0 - y1 + y2 - y3;
  let g = 0;
  let k = 0;
  if (Math.abs(sx) > 1e-9 || Math.abs(sy) > 1e-9) {
    const den = dx1 * dy2 - dx2 * dy1;
    g = (sx * dy2 - dx2 * sy) / den;
    k = (dx1 * sy - sx * dy1) / den;
  }
  const a = (x1 - x0 + g * x1) / w;
  const b = (x3 - x0 + k * x3) / h;
  const d = (y1 - y0 + g * y1) / w;
  const e = (y3 - y0 + k * y3) / h;
  return `matrix3d(${a},${d},0,${g / w},${b},${e},0,${k / h},0,0,1,0,${x0},${y0},0,1)`;
}

/**
 * A screen insert's plane on footage drawn `w` x `h`, as the compositor's static preview places it
 * (`previewInsert`): the box its source is fitted in - the quad's mean side lengths, so `cover` crops and
 * `contain` letterboxes as on the screen - and the transform laying that box on the quad (0-1 across and down
 * the footage). `null` while the footage has no size.
 */
export function insertPlane(quad: readonly Point[], w: number, h: number): { width: number; height: number; transform: string } | null {
  if (quad.length !== 4 || !(w > 0 && h > 0)) return null;
  const p = quad.map(([x, y]) => [x * w, y * h] as const);
  const width = (Math.hypot(p[1][0] - p[0][0], p[1][1] - p[0][1]) + Math.hypot(p[2][0] - p[3][0], p[2][1] - p[3][1])) / 2;
  const height = (Math.hypot(p[3][0] - p[0][0], p[3][1] - p[0][1]) + Math.hypot(p[2][0] - p[1][0], p[2][1] - p[1][1])) / 2;
  if (!(width > 0 && height > 0)) return null;
  return { width, height, transform: quadMatrix(p, width, height) };
}

export interface HeldMedia {
  url: string;
  /** The file the URL plays (`preview_media_ids`), else the URL itself. */
  file: string;
}

/**
 * The URL each key of a plan's media is shown from: the one it was shown from while it plays the
 * same file and that URL has not failed (`lost`), else the plan's. A plan mints its URLs again every token
 * window, and a `<video>` handed another URL of the same file loads it again, blank until it has - the
 * stage holds its URLs the same way.
 */
export function holdMedia(
  held: Readonly<Record<string, HeldMedia>>,
  media: Readonly<Record<string, string>>,
  ids: Readonly<Record<string, string>>,
  lost: ReadonlySet<string>,
): Record<string, HeldMedia> {
  const next: Record<string, HeldMedia> = {};
  for (const [key, url] of Object.entries(media)) {
    const file = ids[key] ?? url;
    const before = held[key];
    next[key] = before && before.file === file && !lost.has(before.url) ? before : { url, file };
  }
  return next;
}

/** The index of the scene on screen at *t*: the last one started (a transition shows the incoming one). */
export function sceneIndexAt(scenes: readonly { start: number; end: number }[], t: number): number {
  let found = 0;
  for (let i = 0; i < scenes.length; i += 1) {
    if (scenes[i].start <= t + 1e-6) found = i;
    else break;
  }
  return found;
}

/** A scene id the spec does not use yet (`spec.SCENE_ID_PATTERN`). */
export function newSceneId(spec: EditorSpec, random: () => number = Math.random): string {
  const taken = new Set(spec.scenes.map((s) => s.id));
  for (;;) {
    const id = `s${Math.floor(random() * 36 ** 6).toString(36).padStart(6, "0")}`;
    if (!taken.has(id)) return id;
  }
}

/** Every scene with an id (the backend names the ones it gets without): the editor selects by id. */
export function ensureSceneIds(spec: EditorSpec): EditorSpec {
  if (spec.scenes.every((s) => s.id)) return spec;
  const next: EditorSpec = { ...spec, scenes: [...spec.scenes] };
  next.scenes = next.scenes.map((scene) => (scene.id ? scene : { ...scene, id: newSceneId(next) }));
  return next;
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** *base* with *patch* merged in: objects merge, a `null` or `undefined` value removes the key. */
export function mergePatch<T extends Record<string, unknown>>(base: T, patch: Record<string, unknown>): T {
  const out: Record<string, unknown> = { ...base };
  for (const [key, value] of Object.entries(patch)) {
    if (value === null || value === undefined) delete out[key];
    else if (isPlainObject(value) && isPlainObject(out[key])) out[key] = mergePatch(out[key] as Record<string, unknown>, value);
    else out[key] = value;
  }
  return out as T;
}

export function sceneIndex(spec: EditorSpec, id: string): number {
  return spec.scenes.findIndex((s) => s.id === id);
}

export function updateScene(spec: EditorSpec, id: string, patch: Record<string, unknown>): EditorSpec {
  const index = sceneIndex(spec, id);
  if (index < 0) return spec;
  const scenes = [...spec.scenes];
  scenes[index] = mergePatch(scenes[index], patch);
  return { ...spec, scenes };
}

/** The spec's own fields (title, format, theme, voice-over...), merged the same way. */
export function updateVideo(spec: EditorSpec, patch: Record<string, unknown>): EditorSpec {
  const { scenes: _ignored, ...rest } = patch;
  return { ...mergePatch(spec, rest), scenes: spec.scenes };
}

/** The fields of a video's music that name what plays: one source at a time. */
const MUSIC_SOURCE_FIELDS = ["track", "music_id", "file_id", "prompt", "model", "provider_id"] as const;

/** The patch making *source* the video's music: its levels kept, whatever played before dropped. */
export function musicSourcePatch(
  music: Record<string, unknown> | null | undefined,
  source: { track: string } | { music_id: string } | { file_id: string },
): Record<string, unknown> {
  const dropped = Object.keys(music ?? {})
    .filter((key) => key === "enabled" || (MUSIC_SOURCE_FIELDS as readonly string[]).includes(key))
    .map((key) => [key, null]);
  return { music: { ...Object.fromEntries(dropped), ...source } };
}

/** The gain of the music's ducking envelope at *t* (`[seconds, gain]` points, linear between them). */
export function duckGainAt(points: readonly (readonly [number, number])[] | null | undefined, t: number): number {
  if (!points || points.length === 0) return 1;
  if (t <= points[0][0]) return points[0][1];
  for (let i = 1; i < points.length; i += 1) {
    const [t1, g1] = points[i];
    if (t <= t1) {
      const [t0, g0] = points[i - 1];
      return t1 > t0 ? g0 + ((g1 - g0) * (t - t0)) / (t1 - t0) : g1;
    }
  }
  return points[points.length - 1][1];
}

/** A piece of a take said in cues: take seconds `from` to `to`, played at `at` seconds of its line. */
interface SpokenPiece {
  from: number;
  to: number;
  at: number;
}

/** A narration the preview can play: where it starts and how long it lasts, in output seconds. */
export interface SpokenLine {
  scene_id: string;
  start: number;
  seconds: number;
  /** A take said in cues, laid as the render lays it (silence before each cue); absent: played as it is. */
  pieces?: readonly SpokenPiece[] | null;
}

/**
 * Where in its take a line is `x` seconds into it: the take's own second, or `null` in a silence the render lays
 * before a cue. A take played as it is answers `x`.
 */
export function takeTimeAt(line: SpokenLine, x: number): number | null {
  const pieces = line.pieces;
  if (!pieces || pieces.length === 0) return x;
  for (const piece of pieces) {
    const shift = piece.at - piece.from;
    if (x < piece.at) return null;
    if (x < piece.to + shift) return x - shift;
  }
  return null;
}

/** The take seconds a line's `a` to `b` plays (its silences left out): what the load gate asks of its voice. */
export function takeSpan(line: SpokenLine, a: number, b: number): [number, number] {
  const pieces = line.pieces;
  if (!pieces || pieces.length === 0) return [a, b];
  const clampTo = (x: number) => {
    let take = 0;
    for (const piece of pieces) {
      const shift = piece.at - piece.from;
      if (x < piece.at) return take;
      take = Math.min(x - shift, piece.to);
    }
    return take;
  };
  return [clampTo(a), clampTo(b)];
}

/**
 * Where a line's voice is cued while the load gate waits, `x` seconds into the line: its take second, or in a laid
 * silence the first second of the next cue, so the take range the gate waits for is requested. `null` past the last cue.
 */
export function takeCueAt(line: SpokenLine, x: number): number | null {
  const take = takeTimeAt(line, x);
  if (take !== null || !line.pieces) return take;
  const next = line.pieces.find((piece) => x < piece.at);
  return next ? next.from : null;
}

/**
 * Whether the load gate sends a waiting sound to `target`: when it stands farther than `gap` from it, or when it stands
 * there (a laid silence ends where the next cue's take starts) without holding the range the gate waits for, since a
 * paused sound left in place requests nothing. A send to the same target is not taken as a load: while the range is
 * still missing it is sent again once `retryMs` have run since the last send (`sent`), never on every gate tick.
 */
export function cueMoves(
  current: number,
  target: number,
  gap: number,
  holds: boolean,
  sent: { target: number; at: number } | undefined,
  now: number,
  retryMs: number,
): boolean {
  if (Math.abs(current - target) > gap) return true;
  if (holds) return false;
  return sent === undefined || sent.target !== target || now - sent.at >= retryMs;
}

/**
 * Where each spoken line's take is at `t`: `null` for a line not speaking at `t` (narrations never overlap), or
 * in a silence its cues are laid with.
 */
export function spokenOffsets(lines: readonly SpokenLine[], t: number): Map<string, number | null> {
  return new Map(
    lines.map((line) => [line.scene_id, t >= line.start && t < line.start + line.seconds ? takeTimeAt(line, t - line.start) : null]),
  );
}

/** What the playing loop reads of a sound's `<audio>` element (the music bed, a narration). */
export interface SoundClock {
  /** `HTMLMediaElement.readyState`: 1 metadata, 3 data ahead of the current position, 4 enough to play through. */
  readyState: number;
  seeking: boolean;
  paused: boolean;
  currentTime: number;
}

const HAVE_FUTURE_DATA = 3;
const HAVE_ENOUGH_DATA = 4;
/** How far from where a media element stands its ready state still answers for a window (a step of the 4 Hz gate). */
const READY_STATE_SPAN_S = 0.5;

/**
 * Past this gap a sound is moved to the playhead; under it, it plays on at the transport's speed (#3507). Under the
 * 100 ms the eye and ear accept between picture and sound: at 0.25 s a voice started late stayed 0.2 s behind for good.
 */
const SOUND_RESEEK_S = 0.08;
/** A paused sound further than this from the playhead is moved before it plays: a seek costs nothing while silent. */
const SOUND_START_SNAP_S = 0.04;
/**
 * What the playing loop asks of a sound that should be at `target` seconds of itself, every tick. The playhead
 * is the one clock: the sound follows it and never moves it. Nothing while it cannot play at its position (still
 * loading, a seek under way): asking it to seek again restarts the seek. A sound about to play (paused) starts
 * exactly at the playhead. While playing it always plays at the transport's speed (`rate`): a speed pulled in and
 * out to close a gap is heard as music and voices slowing down and speeding up (#3507). A gap past SOUND_RESEEK_S
 * (a seek of the playhead, a slow drift) is closed by one seek.
 */
export function followStep(sound: SoundClock, target: number, rate: number): { seek: boolean; rate: number; play: boolean } {
  if (sound.seeking || sound.readyState < HAVE_FUTURE_DATA) return { seek: false, rate, play: false };
  const gap = target - sound.currentTime;
  if (Math.abs(gap) > SOUND_RESEEK_S || (sound.paused && Math.abs(gap) > SOUND_START_SNAP_S)) {
    return { seek: true, rate, play: sound.paused };
  }
  return { seek: false, rate, play: sound.paused };
}

/** The longest start latency a sound's start is moved ahead by: past it the measure is a stall, not a start. */
const MAX_START_LATENCY_S = 0.3;
/**
 * The start latency assumed before the page measured one. Started at the playhead itself, the first sounds of a play
 * lagged and were moved once settled, and the bed taking the clock stepped the picture back: the seeks and the
 * backward step seen at the first scene change after a start or a seek (#3507, E2E job 144932546073).
 */
export const DEFAULT_START_LATENCY_S = 0.1;

/**
 * Where a sound sent to play (from a stop, or moved while playing) is put so it sounds at `target` once it has
 * started: `target` plus the start latency the page measured (`latency`, wall seconds), at the transport's speed.
 * Started at `target` itself it lags by that latency, and closing the lag with a seek starts it again: a narration
 * started at each scene change was moved about ten times in a row, heard as half a second of jitter (#3507, 4 Dec 2026).
 */
export function soundStartAt(target: number, latency: number | null, rate: number): number {
  return target + Math.min(MAX_START_LATENCY_S, Math.max(0, latency ?? DEFAULT_START_LATENCY_S)) * rate;
}

/**
 * The start latency once one more start is measured (`measured`, wall seconds from the play or the move to the sound
 * at its place): the first measure as is, then an average that follows the browser's audio output.
 */
export function nextStartLatency(previous: number | null, measured: number): number {
  const m = Math.min(MAX_START_LATENCY_S, Math.max(0, measured));
  return previous === null ? m : previous * 0.7 + m * 0.3;
}

/** What the load gate reads of a media element: its state and the seconds of it already loaded. */
export interface LoadedMedia {
  readyState: number;
  error: unknown;
  duration: number;
  currentTime: number;
  seeking?: boolean;
  buffered?: { length: number; start(index: number): number; end(index: number): number } | null;
}

/** The waits before a failed music bed is loaded again; the picture plays on through them, the music said loading. */
export const BED_RETRY_MS = [1000, 2000, 4000, 8000] as const;
/** Past them the stage says the music failed and plays without it, and the bed is still tried again this often. */
export const BED_RETRY_EVERY_MS = 15000;

/**
 * A music bed and where its load stands: `loading` (the gate waits for it), `ready`, `retrying` (failed, loaded
 * again after its backoff; the gate still waits), `failed` (the retries ran out: said on the stage, left out of the
 * gate, still tried again every BED_RETRY_EVERY_MS) and `recovering` (one of those tries, still left out).
 */
export interface BedSlot {
  key: string;
  url: string;
  phase: "loading" | "ready" | "retrying" | "failed" | "recovering";
  failures: number;
  /** Each new load of the same URL is asked under another query, so neither the browser nor a cache answers the failure again. */
  tries: number;
}

/** How long a bed that failed `failures` times waits before it is loaded again. */
export function bedBackoff(failures: number): number {
  return BED_RETRY_MS[failures - 1] ?? BED_RETRY_EVERY_MS;
}

/** The URL a bed's element loads: its own, then one per new try. */
export function bedSource(url: string, tries: number): string {
  return tries > 0 ? `${url}${url.includes("?") ? "&" : "?"}retry=${tries}` : url;
}

/** Whether `a` is the same load of the same bed as `b` (an event of an older try changes nothing). */
export function sameBedLoad(a: BedSlot | null, b: BedSlot): boolean {
  return !!a && a.url === b.url && a.tries === b.tries;
}

/** A bed whose load failed: tried again after its backoff, or said failed once the backoff ran out. */
export function bedFailed(slot: BedSlot): BedSlot {
  const failures = slot.failures + 1;
  const exhausted = slot.phase === "failed" || slot.phase === "recovering" || failures > BED_RETRY_MS.length;
  return { ...slot, failures, phase: exhausted ? "failed" : "retrying" };
}

/**
 * Whether a media element holds its seconds `from` to `to`: loaded in one range (a few hundredths of slack),
 * or able to play through. One that failed holds (it is said on the stage, never waited on); one still being
 * prepared holds nothing, however long it takes: the preview never plays ahead of a sound still loading.
 * Its ready state speaks only of where it stands: it counts for a window that starts there, never during a seek
 * or for a window elsewhere (a seek target), which its loaded ranges alone answer.
 */
export function mediaHolds(media: LoadedMedia, from: number, to: number): boolean {
  if (media.error) return true;
  const end = Number.isFinite(media.duration) && media.duration > 0 ? Math.min(to, media.duration) : to;
  if (end - from <= 0.05) return true;
  const here = !media.seeking && Math.abs(media.currentTime - from) <= READY_STATE_SPAN_S;
  if (here && media.readyState >= HAVE_ENOUGH_DATA) return true;
  const ranges = media.buffered;
  for (let i = 0; ranges && i < ranges.length; i++) {
    if (ranges.start(i) <= from + 0.05 && ranges.end(i) >= end - 0.05) return true;
  }
  return false;
}

export function insertScene(spec: EditorSpec, scene: EditorScene, at = spec.scenes.length): EditorSpec {
  const scenes = [...spec.scenes];
  const withId = scene.id ? scene : { ...scene, id: newSceneId(spec) };
  scenes.splice(Math.max(0, Math.min(at, scenes.length)), 0, withId);
  return { ...spec, scenes };
}

/** Without the scene - a video keeps at least one (`spec.py`: `scenes` min 1). */
export function removeScene(spec: EditorSpec, id: string): EditorSpec {
  if (spec.scenes.length <= 1) return spec;
  return { ...spec, scenes: spec.scenes.filter((s) => s.id !== id) };
}

interface PlannedFigure {
  start: number;
  end: number;
  /** A figure scene, however it plays (its still, or its build as a clip: `timeline.plan`). */
  figure?: unknown;
  /** Seconds into a figure's scene from which every step is in, the whole figure framed: set when its build plays. */
  preview_figure_whole?: unknown;
}

/** What a planned scene is, as its author wrote it: a figure playing its build is planned as a clip. */
export function plannedType<T extends string>(scene: { type: T; figure?: unknown }): T | "figure" {
  return scene.figure === true ? "figure" : scene.type;
}

/** Whether a planned scene is a figure playing its build: what the timeline skims. */
export function playsBuild(scene: PlannedFigure): boolean {
  return scene.figure === true && typeof scene.preview_figure_whole === "number";
}

/**
 * Where selecting the scene at *index* puts the playhead: its start - a
 * figure whose build plays, the moment it is whole, before the next
 * scene starts coming in.
 */
export function sceneLanding(scenes: readonly PlannedFigure[], index: number): number {
  const scene = scenes[index];
  if (!playsBuild(scene)) return scene.start + 0.01;
  const next = scenes[index + 1]?.start ?? scene.end;
  return Math.max(scene.start + 0.01, Math.min(scene.start + (scene.preview_figure_whole as number), next - 0.05));
}

/** The scene a jump of *delta* scenes from *t* lands on; back from inside a scene goes to its own start first. */
export function sceneJump(scenes: readonly { start: number; end: number }[], t: number, delta: -1 | 1): number {
  if (scenes.length === 0) return 0;
  const index = sceneIndexAt(scenes, t);
  if (delta < 0 && t - scenes[index].start > 0.3) return index;
  return Math.max(0, Math.min(scenes.length - 1, index + delta));
}

/** *newId* is the copy's id when the caller must know it before the edit lands. */
export function duplicateScene(spec: EditorSpec, id: string, newId?: string): { spec: EditorSpec; id: string | null } {
  const index = sceneIndex(spec, id);
  if (index < 0) return { spec, id: null };
  const copy: EditorScene = { ...structuredClone(spec.scenes[index]), id: newId ?? newSceneId(spec) };
  return { spec: insertScene(spec, copy, index + 1), id: copy.id ?? null };
}

/** What a template's opening (closing) card says - never how it looks, which the template keeps dressing. */
const BOOKEND_WORDS = ["title", "subtitle", "kicker", "cta", "url", "narration"] as const;

/**
 * The video's own copy of the opening or closing card its template adds,
 * placed first (last) where it replaces the template's (`templates.apply_template`).
 * Null for any other scene.
 */
export function customizeBookend(spec: EditorSpec, planned: EditorScene, newId: string): EditorSpec | null {
  if (planned.type !== "title" && planned.type !== "outro") return null;
  const scene: EditorScene = { id: newId, type: planned.type };
  for (const key of BOOKEND_WORDS) {
    if (typeof planned[key] === "string" && planned[key]) scene[key] = planned[key];
  }
  return insertScene(spec, scene, planned.type === "title" ? 0 : spec.scenes.length);
}

export function moveScene(spec: EditorSpec, id: string, to: number): EditorSpec {
  const from = sceneIndex(spec, id);
  if (from < 0) return spec;
  const scenes = [...spec.scenes];
  const [scene] = scenes.splice(from, 1);
  scenes.splice(Math.max(0, Math.min(to, scenes.length)), 0, scene);
  return { ...spec, scenes };
}

type TimedOverlay = { start?: number; at_step?: number; [key: string]: unknown };

/** The overlays of a scene split at *t*: the first part keeps those that start before, the second the rest, re-timed. */
function splitOverlays(overlays: unknown, t: number): [TimedOverlay[], TimedOverlay[]] {
  const list = Array.isArray(overlays) ? (overlays as TimedOverlay[]) : [];
  const first: TimedOverlay[] = [];
  const second: TimedOverlay[] = [];
  for (const overlay of list) {
    if (overlay.at_step !== undefined || (overlay.start ?? 0) < t) first.push(overlay);
    else second.push({ ...overlay, start: Math.round(((overlay.start ?? 0) - t) * 100) / 100 });
  }
  return [first, second];
}

const round2 = (value: number) => Math.round(value * 100) / 100;

/**
 * The spec with scene *id* cut in two at *t* seconds into it (output time),
 * or `null` when *t* is too close to an edge. The first part keeps the
 * narration, the transition in and the overlays that start before the cut;
 * the second starts on a cut and takes the rest. A recording or a clip is cut
 * in its SOURCE: the planned `time_map` says which source second is under
 * the playhead.
 */
export function splitScene(
  spec: EditorSpec,
  id: string,
  t: number,
  planned: PlannedScene | undefined,
  newId?: string,
): { spec: EditorSpec; id: string } | null {
  const index = sceneIndex(spec, id);
  if (index < 0 || !planned) return null;
  const scene = spec.scenes[index];
  const length = planned.end - planned.start;
  if (t < SPLIT_MARGIN || t > length - SPLIT_MARGIN) return null;
  const [overlaysA, overlaysB] = splitOverlays(scene.overlays, t);
  const secondId = newId ?? newSceneId(spec);
  let first: EditorScene;
  let second: EditorScene;
  if (scene.type === "recording" || scene.type === "clip") {
    const trimStart = typeof scene.trim_start === "number" ? scene.trim_start : 0;
    const source = round2(mapTime(planned.time_map, t));
    const trimEnd = typeof scene.trim_end === "number" ? scene.trim_end : null;
    if (source <= trimStart + SPLIT_MARGIN / 2 || (trimEnd !== null && source >= trimEnd - SPLIT_MARGIN / 2)) return null;
    first = { ...scene, trim_end: source, overlays: overlaysA };
    delete first.hold_end;
    second = { ...structuredClone(scene), id: secondId, trim_start: source, overlays: overlaysB };
    delete second.highlights;
  } else {
    if (t < MIN_SCENE_SECONDS || length - t < MIN_SCENE_SECONDS) return null;
    first = { ...scene, duration: round2(t), overlays: overlaysA };
    second = { ...structuredClone(scene), id: secondId, duration: round2(length - t), overlays: overlaysB };
  }
  delete second.narration;
  delete second.narration_delay;
  second.transition = { type: "cut" };
  if (overlaysA.length === 0) delete first.overlays;
  if (overlaysB.length === 0) delete second.overlays;
  const scenes = [...spec.scenes];
  scenes.splice(index, 1, first, second);
  return { spec: { ...spec, scenes }, id: secondId };
}

/**
 * A new scene of *type*, ready to edit (the fields the spec requires filled); a statement's *text* is its first
 * line, a motion scene's the title of its kinetic title.
 */
export function blankScene(type: "title" | "outro" | "statement" | "motion", text: string): EditorScene {
  if (type === "statement") return { type, lines: [text], duration: DEFAULT_DURATION.statement };
  if (type === "motion") return { type, composition: "kinetic_title", title: text, duration: DEFAULT_DURATION.motion };
  return { type, title: text, duration: DEFAULT_DURATION[type] };
}

/** A statement's lines as the editor writes them, one per line of text (`spec.StatementScene`: 1-4). */
export function statementLines(text: string): string[] {
  return text
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean)
    .slice(0, 4);
}

/** The AI shot a scene plays (a clip scene's, or the one behind a statement), or `null`. */
export function sceneClipId(scene: EditorScene | undefined): string | null {
  if (!scene) return null;
  if (scene.type === "clip" && typeof scene.clip_id === "string") return scene.clip_id;
  const backdrop = scene.backdrop as { clip_id?: unknown } | undefined;
  if (scene.type === "statement" && typeof backdrop?.clip_id === "string") return backdrop.clip_id;
  return null;
}

/** The recordings and AI shots the video's scenes use (`spec.referenced_ids`'s `take` / `clip`). */
export function videoMedia(spec: EditorSpec | null | undefined): { takes: Set<string>; clips: Set<string> } {
  const takes = new Set<string>();
  const clips = new Set<string>();
  for (const scene of spec?.scenes ?? []) {
    if (scene.type === "recording" && typeof scene.take_id === "string") takes.add(scene.take_id);
    if (scene.type === "clip" && typeof scene.clip_id === "string") clips.add(scene.clip_id);
    for (const key of ["backdrop", "animate"] as const) {
      const nested = scene[key] as { clip_id?: unknown } | undefined;
      if (nested && typeof nested === "object" && typeof nested.clip_id === "string") clips.add(nested.clip_id);
    }
  }
  return { takes, clips };
}

// ── Quality advisories dismissed ──────────────────────────────────────────

/** The advisories an author may dismiss (`spec.DISMISSIBLE_FINDING_KINDS`): advice, never a finding that holds the render. */
const DISMISSIBLE_FINDING_KINDS: readonly string[] = ["pace", "demo_narration", "demo_camera", "demo_speed"];

interface DismissedFinding {
  kind: string;
  scene_id: string;
  signature?: string;
}

function dismissedOf(spec: EditorSpec): DismissedFinding[] {
  const quality = spec.quality as { dismissed?: DismissedFinding[] } | undefined;
  return Array.isArray(quality?.dismissed) ? quality.dismissed : [];
}

/** The advisories the draft dismissed, in their order, each with its scene's index (-1: the scene is gone): the strip's
 *  `Show dismissed` list, where each one can be restored (UX round 1 B1 of #3358). */
export function dismissedFindings(spec: EditorSpec): { kind: string; scene_id: string; scene_index: number }[] {
  return dismissedOf(spec).map((entry) => ({ kind: entry.kind, scene_id: entry.scene_id, scene_index: sceneIndex(spec, entry.scene_id) }));
}

function withDismissed(spec: EditorSpec, dismissed: DismissedFinding[]): EditorSpec {
  const quality = (spec.quality as Record<string, unknown> | undefined) ?? {};
  return { ...spec, quality: { ...quality, dismissed } };
}

/** The spec with this dismissal removed: the next save checks the scene again and the advisory comes back if it still holds. */
export function restoreFinding(spec: EditorSpec, kind: string, sceneId: string): EditorSpec {
  const all = dismissedOf(spec);
  const kept = all.filter((entry) => !(entry.kind === kind && entry.scene_id === sceneId));
  return kept.length === all.length ? spec : withDismissed(spec, kept);
}

/** The spec with every dismissal removed. */
export function restoreAllFindings(spec: EditorSpec): EditorSpec {
  return dismissedOf(spec).length ? withDismissed(spec, []) : spec;
}

/** The spec with each of these advisories dismissed (`Dismiss all`): the ones that cannot be dismissed are skipped. */
export function dismissFindings(spec: EditorSpec, findings: readonly { kind: string; severity: string; scene_id: string | null }[]): EditorSpec {
  return findings.reduce(
    (current, finding) => (canDismiss(finding) && finding.scene_id ? dismissFinding(current, finding.kind, finding.scene_id) : current),
    spec,
  );
}

/** Whether a finding of this kind and severity offers a dismiss: an advisory of a dismissible kind on a scene. */
export function canDismiss(finding: { kind: string; severity: string; scene_id: string | null }): boolean {
  return finding.severity === "advisory" && !!finding.scene_id && DISMISSIBLE_FINDING_KINDS.includes(finding.kind);
}

/** Whether the draft dismissed this advisory since the last save: unsigned, the check has not read it yet, so the
 * strip hides it now. A signed one is the check's to say: the advisory it shows came back with a changed scene. */
export function isDismissPending(spec: EditorSpec, kind: string, sceneId: string | null): boolean {
  return !!sceneId && dismissedOf(spec).some((entry) => entry.kind === kind && entry.scene_id === sceneId && !entry.signature);
}

/** *spec* with the signatures the server stamped on save adopted: each unsigned dismissal takes the signature the
 * saved spec holds for the same `(kind, scene_id)`, so the next save sends it back signed and a later scene edit
 * brings the advisory back instead of renewing the dismissal (review of #3358). Every other field of *spec* is kept,
 * an edit made while the save was on its way included; the spec itself when nothing is to adopt. */
export function adoptDismissalSignatures(spec: EditorSpec, saved: Record<string, unknown> | EditorSpec): EditorSpec {
  const entries = dismissedOf(spec);
  if (!entries.some((entry) => !entry.signature)) return spec;
  const stamped = new Map<string, string>();
  for (const entry of dismissedOf(saved as EditorSpec)) {
    if (entry.signature) stamped.set(`${entry.kind}\u0000${entry.scene_id}`, entry.signature);
  }
  let changed = false;
  const adopted = entries.map((entry) => {
    const signature = entry.signature ? undefined : stamped.get(`${entry.kind}\u0000${entry.scene_id}`);
    if (!signature) return entry;
    changed = true;
    return { ...entry, signature };
  });
  return changed ? withDismissed(spec, adopted) : spec;
}

/** The spec with this advisory dismissed (`quality.dismissed`, issue #3357): a signed entry a changed scene outlived
 * is dismissed again unsigned; the spec itself when it already is pending. */
export function dismissFinding(spec: EditorSpec, kind: string, sceneId: string): EditorSpec {
  if (isDismissPending(spec, kind, sceneId)) return spec;
  const others = dismissedOf(spec).filter((entry) => !(entry.kind === kind && entry.scene_id === sceneId));
  return withDismissed(spec, [...others, { kind, scene_id: sceneId }]);
}

// ── Undo / redo ───────────────────────────────────────────────────────────

export interface History<T> {
  past: T[];
  present: T;
  future: T[];
}

/** How many steps back the editor keeps. */
const HISTORY_LIMIT = 100;

export function historyInit<T>(present: T): History<T> {
  return { past: [], present, future: [] };
}

/** A new present; *replace* folds it into the current step (a run of keystrokes is one undo). */
export function historyPush<T>(history: History<T>, present: T, replace = false): History<T> {
  if (Object.is(present, history.present)) return history;
  if (replace) return { ...history, present, future: [] };
  return { past: [...history.past, history.present].slice(-HISTORY_LIMIT), present, future: [] };
}

export function historyUndo<T>(history: History<T>): History<T> {
  if (history.past.length === 0) return history;
  const present = history.past[history.past.length - 1];
  return { past: history.past.slice(0, -1), present, future: [history.present, ...history.future] };
}

export function historyRedo<T>(history: History<T>): History<T> {
  if (history.future.length === 0) return history;
  const [present, ...future] = history.future;
  return { past: [...history.past, history.present], present, future };
}

interface NarrationLine {
  scene_id: string;
  start: number;
  seconds: number;
  text: string;
  state?: string;
  cues?: { text: string; step?: number | null; start: number; seconds: number; overrun: number; measured?: boolean }[];
}

interface NarrationChip {
  key: string;
  text: string;
  start: number;
  seconds: number;
  /** Seconds the cue is said after its step; 0 on time. */
  overrun: number;
  /** The step of the take the cue is tied to; null for a narration not said in cues. */
  step: number | null;
  /** Its length is the reading pace, not measured in the spoken take. */
  estimated: boolean;
}

/**
 * The narration lane's chips of one scene: a recording said in narration cues
 * shows one chip per cue, at the time the voice says it and for its length
 * measured in the spoken take (estimated at the reading pace until then); any
 * other narration is one chip from its start, estimated until it is spoken.
 */
export function narrationChips(line: NarrationLine): NarrationChip[] {
  const spoken = line.state === "ready";
  if (line.cues && line.cues.length > 0) {
    return line.cues.map((cue, index) => ({
      key: `${line.scene_id}#${index}`,
      text: cue.text,
      start: cue.start,
      seconds: cue.seconds,
      overrun: cue.overrun,
      step: cue.step ?? null,
      estimated: !(spoken && cue.measured),
    }));
  }
  return [{ key: line.scene_id, text: line.text, start: line.start, seconds: line.seconds, overrun: 0, step: null, estimated: !spoken }];
}

/** A silence of a narrated scene the lane draws: no narration is said over it. */
interface NarrationGap {
  key: string;
  start: number;
  seconds: number;
}

/** The shortest silence inside a narrated scene the lane draws, in seconds. */
const NARRATION_GAP_SECONDS = 2;

/**
 * The silences longer than {@link NARRATION_GAP_SECONDS} inside each scene that
 * has a narration: between two of its chips, before its first one and after
 * its last one, within the scene's span. A scene without narration has none.
 */
export function narrationGaps(
  lines: readonly NarrationLine[],
  scenes: readonly { id?: string | null; start: number; end: number }[],
): NarrationGap[] {
  const chips = lines.flatMap((line) => narrationChips(line));
  const gaps: NarrationGap[] = [];
  for (const line of lines) {
    const scene = scenes.find((candidate) => candidate.id === line.scene_id);
    if (!scene) continue;
    const spans = chips
      .map((chip) => [Math.max(chip.start, scene.start), Math.min(chip.start + chip.seconds, scene.end)] as const)
      .filter(([from, to]) => to > from)
      .sort((a, b) => a[0] - b[0]);
    let cursor = scene.start;
    for (const [from, to] of [...spans, [scene.end, scene.end] as const]) {
      if (from - cursor > NARRATION_GAP_SECONDS) gaps.push({ key: `${line.scene_id}@${cursor.toFixed(2)}`, start: cursor, seconds: from - cursor });
      cursor = Math.max(cursor, to);
    }
  }
  return gaps;
}
