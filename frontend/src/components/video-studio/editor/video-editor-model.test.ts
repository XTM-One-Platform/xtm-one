/**
 * The Video Studio editor's edits - `yarn test:unit`.
 *
 * A cut lands on the frame under the playhead: a recording is cut in its
 * source through the planned time map (idle compression and speed included),
 * a still is cut by duration; the second part starts on a cut and the
 * narration stays with the first.
 */

import { test } from "node:test";
import assert from "node:assert/strict";

import {
  VIDEO_KIND_EXAMPLES,
  VIDEO_KIND_GROUPS,
  VIDEO_KIND_LABELS,
  VIDEO_KIND_REQUESTS,
  VIDEO_OPEN_LABELS,
  exampleBrief,
  isTemplatePurpose,
  NEW_VIDEO_CHOICES_UNSET,
  newVideoChoiceLines,
  newVideoChoicesSet,
  newVideoRequest,
  newVideoSpecChoices,
  sceneSoundReason,
  templatesForKind,
  videoOpenAction,
} from "../video-format.ts";
import {
  adoptDismissalSignatures,
  DEFAULT_START_LATENCY_S,
  followStep,
  nextStartLatency,
  soundStartAt,
  blankScene,
  canDismiss,
  coverRect,
  cueMoves,
  customizeBookend,
  dismissedFindings,
  dismissFinding,
  dismissFindings,
  duckGainAt,
  duplicateScene,
  ensureSceneIds,
  estimateNarrationSeconds,
  formatTimecode,
  historyInit,
  historyPush,
  historyRedo,
  historyUndo,
  holdMedia,
  mediaHolds,
  insertPlane,
  isDismissPending,
  mapTime,
  mergePatch,
  motionCompositionPatch,
  moveScene,
  musicSourcePatch,
  narrationChips,
  narrationGaps,
  plannedType,
  playsBuild,
  quadMatrix,
  removeScene,
  restoreAllFindings,
  restoreFinding,
  sceneClipId,
  sceneIndexAt,
  sceneJump,
  sceneLanding,
  splitScene,
  spokenOffsets,
  takeCueAt,
  takeSpan,
  takeTimeAt,
  statementLines,
  updateScene,
  updateVideo,
  videoMedia,
  type EditorSpec,
} from "./video-editor-model.ts";

const spec = (): EditorSpec => ({
  title: "Demo",
  scenes: [
    { id: "a", type: "title", title: "Hello", duration: 4, narration: "Welcome to the demo." },
    {
      id: "b",
      type: "recording",
      take_id: "00000000-0000-0000-0000-000000000001",
      trim_start: 2,
      narration: "Here is the product.",
      hold_end: 1,
      highlights: [{ at_step: 1 }],
      overlays: [
        { type: "callout", text: "First", start: 1 },
        { type: "callout", text: "Second", start: 6 },
      ],
    },
    { id: "c", type: "outro", title: "Thanks" },
  ],
});

test("a video's media are the recordings and shots its scenes use, backdrops and animated stills included", () => {
  const media = videoMedia({
    title: "x",
    scenes: [
      { id: "a", type: "recording", take_id: "t1" },
      { id: "b", type: "clip", clip_id: "c1" },
      { id: "c", type: "statement", lines: ["Hi"], backdrop: { clip_id: "c2" } },
      { id: "d", type: "image", file_id: "f", animate: { clip_id: "c3" } },
      { id: "e", type: "clip", file_id: "uploaded" },
    ],
  });
  assert.deepEqual([...media.takes], ["t1"]);
  assert.deepEqual([...media.clips].sort(), ["c1", "c2", "c3"]);
  assert.deepEqual(videoMedia(null), { takes: new Set(), clips: new Set() });
});

test("the clock reads minutes, seconds and tenths", () => {
  assert.equal(formatTimecode(0), "0:00.0");
  assert.equal(formatTimecode(65.37), "1:05.3");
  assert.equal(formatTimecode(-3), "0:00.0");
});

test("a time map turns output seconds into source seconds", () => {
  const points: [number, number][] = [[0, 2], [4, 6], [5, 16], [9, 20]];
  assert.equal(mapTime(points, 2), 4);
  // An idle stretch compressed tenfold: one output second covers ten source seconds.
  assert.equal(mapTime(points, 4.5), 11);
  assert.equal(mapTime(points, 99), 20);
  assert.equal(mapTime(undefined, 3), 3);
});

/** Where a CSS `matrix3d` (column-major, `transform-origin: 0 0`) puts the point (x, y) of its box. */
function project(matrix: string, x: number, y: number): [number, number] {
  const m = (matrix.match(/^matrix3d\((.*)\)$/)?.[1] ?? "").split(",").map(Number);
  const w = m[3] * x + m[7] * y + m[15];
  return [(m[0] * x + m[4] * y + m[12]) / w, (m[1] * x + m[5] * y + m[13]) / w];
}

function assertNear(actual: [number, number], expected: [number, number]) {
  assert.ok(Math.abs(actual[0] - expected[0]) < 1e-6 && Math.abs(actual[1] - expected[1]) < 1e-6, `${actual} is not ${expected}`);
}

test("a picture covering a box overflows it on the axis it is longer on, centred", () => {
  // A 16:9 poster in a block wider than it: cut top and bottom.
  assert.deepEqual(coverRect(320, 90, 1280, 720), [0, -45, 320, 180]);
  // In a narrow block: cut left and right.
  assert.deepEqual(coverRect(80, 90, 1280, 720), [-40, 0, 160, 90]);
});

test("a screen insert's box lands corner on corner on its quad, under perspective", () => {
  const quad: [number, number][] = [[0.1, 0.2], [0.55, 0.1], [0.6, 0.9], [0.05, 0.8]];
  const plane = insertPlane(quad, 200, 100);
  assert.ok(plane);
  assertNear(project(plane.transform, 0, 0), [20, 20]);
  assertNear(project(plane.transform, plane.width, 0), [110, 10]);
  assertNear(project(plane.transform, plane.width, plane.height), [120, 90]);
  assertNear(project(plane.transform, 0, plane.height), [10, 80]);
  // The box is the quad's mean side lengths: a source is fitted to the surface's own proportions.
  const top = Math.hypot(90, -10);
  const bottom = Math.hypot(110, 10);
  assert.ok(Math.abs(plane.width - (top + bottom) / 2) < 1e-9);
});

test("a rectangle needs no perspective, and footage with no size has no plane yet", () => {
  const matrix = quadMatrix([[10, 20], [50, 20], [50, 40], [10, 40]], 40, 20);
  assert.equal(matrix, "matrix3d(1,0,0,0,0,1,0,0,0,0,1,0,10,20,0,1)");
  assert.equal(insertPlane([[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9]], 0, 90), null);
});

test("a thumbnail keeps the URL it shows while it plays the same file, and takes the plan's for another file or once it failed", () => {
  const first = holdMedia({}, { "poster/s1": "/p?t=1", "insert/s1.0": "/v?t=1" }, { "poster/s1": "P", "insert/s1.0": "V" }, new Set());
  // The next token window: the same files under newer tokens.
  const again = holdMedia(first, { "poster/s1": "/p?t=2", "insert/s1.0": "/v?t=2" }, { "poster/s1": "P", "insert/s1.0": "V" }, new Set());
  assert.equal(again["poster/s1"].url, "/p?t=1");
  assert.equal(again["insert/s1.0"].url, "/v?t=1");
  // Another take under the key, a URL that stopped answering, a key the plan dropped.
  const later = holdMedia(again, { "poster/s1": "/p2?t=2", "insert/s1.0": "/v?t=2" }, { "poster/s1": "P2", "insert/s1.0": "V" }, new Set(["/v?t=1"]));
  assert.deepEqual(later, { "poster/s1": { url: "/p2?t=2", file: "P2" }, "insert/s1.0": { url: "/v?t=2", file: "V" } });
  assert.deepEqual(holdMedia(later, {}, {}, new Set()), {});
  // Without file ids, a key is held by its URL alone.
  assert.equal(holdMedia(first, { logo: "/l?t=2" }, {}, new Set()).logo.url, "/l?t=2");
});

test("the scene on screen is the last one started", () => {
  const planned = [{ start: 0, end: 4 }, { start: 3.4, end: 10 }, { start: 10, end: 15 }];
  assert.equal(sceneIndexAt(planned, 0), 0);
  assert.equal(sceneIndexAt(planned, 3.5), 1);
  assert.equal(sceneIndexAt(planned, 14), 2);
});

test("a scene jump goes back to the scene's own start first", () => {
  const planned = [{ start: 0, end: 4 }, { start: 4, end: 10 }, { start: 10, end: 15 }];
  assert.equal(sceneJump(planned, 6, -1), 1);
  assert.equal(sceneJump(planned, 4.1, -1), 0);
  assert.equal(sceneJump(planned, 6, 1), 2);
  assert.equal(sceneJump(planned, 14, 1), 2);
  assert.equal(sceneJump([], 3, 1), 0);
});

test("selecting a figure whose build plays lands on it built in whole, before the next scene comes in", () => {
  const planned = [
    { type: "title", start: 0, end: 4 },
    { type: "clip", figure: true, preview_figure_whole: 12.6, start: 3.4, end: 20.4 },
    { type: "clip", figure: true, preview_figure_whole: 9, start: 19.8, end: 26 },
    { type: "image", figure: true, start: 26, end: 32 },
  ];
  assert.equal(sceneLanding(planned, 0), 0.01);
  assert.equal(sceneLanding(planned, 1), 3.4 + 12.6);
  // Whole only once the next scene is already coming in: just before it.
  assert.ok(Math.abs(sceneLanding(planned, 2) - (26 - 0.05)) < 1e-9);
  // A figure still showing its still (no build yet) lands on its start, like any scene.
  assert.equal(sceneLanding(planned, 3), 26.01);
  assert.deepEqual(planned.map(playsBuild), [false, true, true, false]);
  // Planned as a clip, it is still a figure for the author.
  assert.deepEqual(planned.map((scene) => plannedType(scene)), ["title", "figure", "figure", "figure"]);
});

test("a recording is cut in its source, under the playhead", () => {
  const planned = { id: "b", start: 4, end: 14, time_map: [[0, 2], [4, 6], [5, 16], [10, 21]] as [number, number][] };
  const result = splitScene(spec(), "b", 4.5, planned);
  assert.ok(result);
  const [, first, second] = result.spec.scenes;
  assert.equal(first.trim_end, 11);
  assert.equal(second.trim_start, 11);
  assert.equal(second.id, result.id);
  assert.notEqual(second.id, "b");
  // The narration and the transition in stay with the first part, which no longer holds its end.
  assert.equal(first.narration, "Here is the product.");
  assert.equal(second.narration, undefined);
  assert.deepEqual(second.transition, { type: "cut" });
  assert.equal(first.hold_end, undefined);
  // The overlays follow their time; the second part's are re-timed from the cut.
  assert.deepEqual((first.overlays as { text: string }[]).map((o) => o.text), ["First"]);
  assert.deepEqual(second.overlays, [{ type: "callout", text: "Second", start: 1.5 }]);
  assert.equal(second.highlights, undefined);
});

test("a still is cut by duration, and never into a sliver", () => {
  const planned = { id: "a", start: 0, end: 4 };
  const result = splitScene(spec(), "a", 1.5, planned);
  assert.ok(result);
  assert.equal(result.spec.scenes[0].duration, 1.5);
  assert.equal(result.spec.scenes[1].duration, 2.5);
  assert.equal(splitScene(spec(), "a", 0.5, planned), null);
  assert.equal(splitScene(spec(), "a", 3.9, planned), null);
  assert.equal(splitScene(spec(), "missing", 2, planned), null);
});

test("scenes are duplicated, moved and removed by id, and a video keeps one", () => {
  const dup = duplicateScene(spec(), "a");
  assert.equal(dup.spec.scenes.length, 4);
  assert.equal(dup.spec.scenes[1].id, dup.id);
  assert.equal(dup.spec.scenes[1].title, "Hello");
  assert.deepEqual(moveScene(spec(), "c", 0).scenes.map((s) => s.id), ["c", "a", "b"]);
  assert.deepEqual(removeScene(spec(), "b").scenes.map((s) => s.id), ["a", "c"]);
  const single: EditorSpec = { title: "x", scenes: [{ id: "z", type: "title", title: "Only" }] };
  assert.equal(removeScene(single, "z"), single);
});

test("a template's card becomes the video's own: its words, placed where it replaces the template's", () => {
  const authored: EditorSpec = { title: "x", scenes: [{ id: "r", type: "recording", take_id: "t" }] };
  const closing = { id: "outro", type: "outro" as const, title: "Uncover threats.\n*Take action.*", url: "filigran.io", style: "aurora", duration: 5 };
  const withClosing = customizeBookend(authored, closing, "own");
  assert.ok(withClosing);
  // The words only: the template keeps dressing the copy with its look.
  assert.deepEqual(withClosing.scenes[withClosing.scenes.length - 1], { id: "own", type: "outro", title: "Uncover threats.\n*Take action.*", url: "filigran.io" });
  const opening = { id: "intro", type: "title" as const, title: "Demo", kicker: "Filigran", subtitle: "" };
  const withOpening = customizeBookend(authored, opening, "first");
  assert.deepEqual(withOpening?.scenes[0], { id: "first", type: "title", title: "Demo", kicker: "Filigran" });
  assert.equal(customizeBookend(authored, { id: "r2", type: "recording" }, "nope"), null);
});

test("a patch merges objects and a null removes a field", () => {
  const merged = mergePatch({ camera: { mode: "auto", max_zoom: 2 }, speed: 2 }, { camera: { mode: "static" }, speed: null });
  assert.deepEqual(merged, { camera: { mode: "static", max_zoom: 2 } });
  const edited = updateScene(spec(), "a", { title: "Hi", narration: null });
  assert.equal(edited.scenes[0].title, "Hi");
  assert.equal(edited.scenes[0].narration, undefined);
  const video = updateVideo(spec(), { title: "Renamed", captions: { style: "bar" }, scenes: [] });
  assert.equal(video.title, "Renamed");
  assert.equal(video.scenes.length, 3);
});

test("scenes without an id get one", () => {
  const filled = ensureSceneIds({ title: "x", scenes: [{ type: "title", title: "A" }, { id: "k", type: "outro", title: "B" }] });
  assert.match(String(filled.scenes[0].id), /^s[0-9a-z]{6}$/);
  assert.equal(filled.scenes[1].id, "k");
});

test("the narration is paced like the planner", () => {
  assert.equal(estimateNarrationSeconds(""), 0);
  assert.ok(Math.abs(estimateNarrationSeconds("one two three four five six seven eight nine ten one two three") - 5.3) < 0.01);
});

test("undo and redo walk the edits; a run of keystrokes is one step", () => {
  let history = historyInit("a");
  history = historyPush(history, "ab");
  history = historyPush(history, "abc", true);
  history = historyPush(history, "abcd");
  assert.deepEqual(history.past, ["a", "abc"]);
  history = historyUndo(history);
  assert.equal(history.present, "abc");
  history = historyUndo(history);
  assert.equal(history.present, "a");
  history = historyRedo(history);
  assert.equal(history.present, "abc");
  history = historyPush(history, "x");
  assert.deepEqual(history.future, []);
});

test("a statement is written one line per line of text", () => {
  assert.deepEqual(blankScene("statement", "Your *message*"), { type: "statement", lines: ["Your *message*"], duration: 4 });
  assert.deepEqual(statementLines("Too much *noise*.\n\n  Not enough *context*.  \nthree\nfour\nfive"), [
    "Too much *noise*.",
    "Not enough *context*.",
    "three",
    "four",
  ]);
});

test("a motion scene starts as a kinetic title and keeps its words across compositions", () => {
  const scene = blankScene("motion", "Your *message* here");
  assert.deepEqual(scene, { type: "motion", composition: "kinetic_title", title: "Your *message* here", duration: 5 });
  assert.deepEqual(motionCompositionPatch(scene, "quote", "x"), { composition: "quote" });
  assert.deepEqual(motionCompositionPatch(scene, "list_build", "x"), { composition: "list_build", items: ["Your *message* here"] });
  assert.deepEqual(motionCompositionPatch(scene, "stat_counter", "x"), { composition: "stat_counter", figure: "100%" });
  assert.deepEqual(motionCompositionPatch(scene, "logo_reveal", "x"), { composition: "logo_reveal" });
  // A split statement halves the words, never inside an accent.
  assert.deepEqual(motionCompositionPatch(scene, "split_statement", "x").lines, ["Your", "*message* here"]);
  assert.deepEqual(motionCompositionPatch({ type: "motion", title: "One\nTwo\nThree" }, "split_statement", "x").lines, ["One", "Two", "Three"]);
  assert.deepEqual(motionCompositionPatch({ type: "motion", title: "*All accent*" }, "split_statement", "x").lines, ["*All accent*", "*All accent*"]);
  // What the scene already says is kept.
  assert.deepEqual(motionCompositionPatch({ type: "motion", title: "A", items: ["b"] }, "list_build", "x"), { composition: "list_build" });
  assert.deepEqual(motionCompositionPatch({ type: "motion" }, "kinetic_title", "Fallback"), { composition: "kinetic_title", title: "Fallback" });
});

test("the AI shot a scene shows: a clip's, or the one behind a statement", () => {
  assert.equal(sceneClipId({ type: "clip", clip_id: "c1" }), "c1");
  assert.equal(sceneClipId({ type: "statement", lines: ["x"], backdrop: { clip_id: "c2" } }), "c2");
  assert.equal(sceneClipId({ type: "statement", lines: ["x"], backdrop: { file_id: "f" } }), null);
  assert.equal(sceneClipId({ type: "clip", file_id: "f" }), null);
  assert.equal(sceneClipId(undefined), null);
});

test("a kind of video suggests the templates made for it, built-ins first, and opens the request", () => {
  const rows = [
    { id: "mine", purposes: ["brand_film"], is_builtin: false },
    { id: "demo", purposes: ["product_demo"], is_builtin: true },
    { id: "film", purposes: ["brand_film", "launch"], is_builtin: true },
  ];
  assert.deepEqual(templatesForKind(rows, "brand_film").map((r) => r.id), ["film", "mine", "demo"]);
  assert.deepEqual(templatesForKind(rows, null).map((r) => r.id), ["mine", "demo", "film"]);
  assert.equal(newVideoRequest("Make this video a brand film:", "  Two minutes about us  "), "Make this video a brand film:\n\nTwo minutes about us");
  assert.equal(newVideoRequest(null, "Cats"), "Cats");
});

test("new video: a choice left to the assistant says and sets nothing; a choice set is one line and, where it can, on the spec", () => {
  const t = (id: string, values?: Record<string, string | number>) =>
    Object.entries(values ?? {}).reduce((text, [key, value]) => text.replace(`{${key}}`, String(value)), id.replace(/\{seconds, plural.*\}\}/, "{seconds} seconds"));
  assert.deepEqual(newVideoChoiceLines(NEW_VIDEO_CHOICES_UNSET, t), []);
  assert.deepEqual(newVideoSpecChoices(NEW_VIDEO_CHOICES_UNSET), {});
  assert.equal(newVideoRequest("Make this video a brand film:", "Us", []), "Make this video a brand film:\n\nUs");

  const none = { ...NEW_VIDEO_CHOICES_UNSET, music: "none" as const, narration: "none" as const, captions: "off" as const };
  assert.deepEqual(newVideoChoiceLines(none, t), ["Music: none.", "Narration: none.", "Captions: none."]);
  assert.deepEqual(newVideoSpecChoices(none), { music: { enabled: false }, voiceover: { enabled: false }, captions: { enabled: false } });

  const set = {
    ...NEW_VIDEO_CHOICES_UNSET,
    music: "track" as const,
    musicTrack: "deep-focus",
    musicTrackName: "Deep Focus",
    narration: "on" as const,
    narrationLanguage: "French",
    narrationVoice: "warm",
    captions: "file" as const,
    seconds: 45,
    pace: "dynamic" as const,
  };
  const lines = newVideoChoiceLines(set, t);
  assert.deepEqual(lines, [
    "Music: the built-in track Deep Focus.",
    "Narration: yes, in French.",
    "Voice: warm.",
    "Captions: a subtitle file only, not drawn on the video.",
    "Length: about 45 seconds.",
    "Pace: dynamic.",
  ]);
  assert.deepEqual(newVideoSpecChoices(set), { music: { track: "deep-focus" }, captions: { enabled: true, burn_in: false }, pace: "dynamic" });
  assert.equal(newVideoRequest(null, "Cats", lines.slice(0, 1)), "Cats\n\nMusic: the built-in track Deep Focus.");

  // A track composed by AI is said with its mood and left to the assistant to start; without a mood it says nothing.
  const ai = { ...NEW_VIDEO_CHOICES_UNSET, music: "ai" as const, musicMood: "warm piano", captions: "burned" as const, pace: "calm" as const };
  assert.deepEqual(newVideoChoiceLines(ai, t), ["Music: a track composed for this video - warm piano.", "Captions: burned into the video.", "Pace: calm."]);
  assert.deepEqual(newVideoSpecChoices(ai), { captions: { enabled: true, burn_in: true }, pace: "calm" });
  assert.deepEqual(newVideoChoiceLines({ ...ai, musicMood: " " }, t).length, 2);

  // The summary counts choices, not request lines: narration with a voice is one choice (UX #11540 r1 A1).
  assert.equal(newVideoChoicesSet(NEW_VIDEO_CHOICES_UNSET), 0);
  assert.equal(lines.length, 6);
  assert.equal(newVideoChoicesSet(set), 5);
  assert.equal(newVideoChoicesSet({ ...ai, musicMood: "" }), 2);
});

test("every kind of video opens its request, and a creative one has no template made for it", () => {
  const kinds = VIDEO_KIND_GROUPS.flatMap((group) => group.kinds);
  assert.equal(new Set(kinds).size, kinds.length);
  for (const kind of kinds) {
    assert.ok(VIDEO_KIND_LABELS[kind] && VIDEO_KIND_REQUESTS[kind] && VIDEO_KIND_EXAMPLES[kind], kind);
  }
  assert.deepEqual(VIDEO_KIND_GROUPS.find((group) => group.id === "creative")?.kinds.filter(isTemplatePurpose), []);
  assert.ok(VIDEO_KIND_GROUPS.find((group) => group.id === "work")?.kinds.every(isTemplatePurpose));
  const rows = [{ id: "demo", purposes: ["product_demo"], is_builtin: true }];
  assert.deepEqual(templatesForKind(rows, "fun").map((r) => r.id), ["demo"]);
  assert.equal(exampleBrief("A cat astronaut on a candy planet..."), "A cat astronaut on a candy planet");
  assert.equal(exampleBrief("Un chat astronaute\u2026"), "Un chat astronaute");
  assert.equal(exampleBrief("No ellipsis"), "No ellipsis");
});

test("choosing a music source keeps its levels and drops what played before", () => {
  const withUpload = updateVideo(spec(), { music: { file_id: "f1", volume: 0.3, duck_db: 12 } });
  const withTrack = updateVideo(withUpload, musicSourcePatch(withUpload.music as Record<string, unknown>, { track: "signal" }));
  assert.deepEqual(withTrack.music, { volume: 0.3, duck_db: 12, track: "signal" });
  const ai = updateVideo(withTrack, musicSourcePatch(withTrack.music as Record<string, unknown>, { music_id: "m1" }));
  assert.deepEqual(ai.music, { volume: 0.3, duck_db: 12, music_id: "m1" });
  // A video without music gets the source alone, no null left behind.
  assert.deepEqual(updateVideo(spec(), musicSourcePatch(undefined, { track: "ascent" })).music, { track: "ascent" });
});

test("the preview's music follows the render's ducking envelope", () => {
  const points: [number, number][] = [[0, 1], [7.65, 1], [8, 0.3162], [20, 0.3162], [20.7, 1], [30, 1]];
  assert.equal(duckGainAt(points, 3), 1);
  assert.ok(Math.abs(duckGainAt(points, 7.825) - (1 + 0.3162) / 2) < 1e-9);
  assert.equal(duckGainAt(points, 12), 0.3162);
  assert.equal(duckGainAt(points, 40), 1);
  assert.equal(duckGainAt(null, 5), 1);
});

test("the preview plays each spoken narration from its own start, one at a time", () => {
  const lines = [
    { scene_id: "a", start: 0.35, seconds: 4.2 },
    { scene_id: "b", start: 6.1, seconds: 3 },
  ];
  assert.deepEqual([...spokenOffsets(lines, 0.2)], [["a", null], ["b", null]]);
  const inA = spokenOffsets(lines, 2.35);
  assert.ok(Math.abs((inA.get("a") ?? 0) - 2) < 1e-9 && inA.get("b") === null);
  // Its end is the next line's business: nothing speaks between two narrations.
  assert.deepEqual([...spokenOffsets(lines, 4.55)], [["a", null], ["b", null]]);
  assert.equal(spokenOffsets(lines, 6.1).get("b"), 0);
});

test("a take said in cues plays laid as the render lays it: silent before each cue, each cue on its step (#3443)", () => {
  // Take: cue 1 said 0-3 s, cue 2 from 3.3 s; the render puts cue 2 at 10 s of the line (6.7 s of silence before it).
  const line = { scene_id: "rec", start: 2, seconds: 15, pieces: [{ from: 0, to: 3.18, at: 0 }, { from: 3.18, to: 8, at: 9.88 }] };
  assert.equal(takeTimeAt(line, 1), 1);
  // The laid silence: nothing is said, the take waits where it stopped.
  assert.equal(takeTimeAt(line, 5), null);
  assert.equal(spokenOffsets([line], 2 + 5).get("rec"), null);
  // Cue 2's first word (3.3 s of the take) is said 10 s into the line, not 3.3 s.
  assert.ok(Math.abs((takeTimeAt(line, 10) ?? 0) - 3.3) < 1e-9);
  assert.ok(Math.abs((spokenOffsets([line], 12).get("rec") ?? 0) - 3.3) < 1e-9);
  // The gate asks the take for what the window plays, the silence left out.
  const [a, b] = takeSpan(line, 2, 12);
  assert.ok(Math.abs(a - 2) < 1e-9 && Math.abs(b - 5.3) < 1e-9);
  // A take with no pieces plays as it is.
  assert.equal(takeTimeAt({ scene_id: "x", start: 0, seconds: 4 }, 2.5), 2.5);
  assert.deepEqual(takeSpan({ scene_id: "x", start: 0, seconds: 4 }, 1, 3), [1, 3]);
});

test("a take stopped in a laid silence is cued to its next cue, so the gate's range is requested (#3443)", () => {
  const line = { scene_id: "rec", start: 2, seconds: 15, pieces: [{ from: 0, to: 3.18, at: 0 }, { from: 3.18, to: 8, at: 9.88 }] };
  assert.equal(takeCueAt(line, 1), 1);
  // In the silence before cue 2: cued to cue 2's first take second, not left where it stopped.
  assert.equal(takeCueAt(line, 5), 3.18);
  assert.equal(takeCueAt(line, 20), null);
  assert.equal(takeCueAt({ scene_id: "x", start: 0, seconds: 4 }, 2.5), 2.5);
});

test("a voice standing on its next cue without that range is sent there, again while it stays missing, so the gate resumes (#3443)", () => {
  // The laid silence ends where the next piece starts: the paused voice already stands on 3.18 but holds nothing ahead.
  assert.equal(cueMoves(3.18, 3.18, 0.5, false, undefined, 1000, 2000), true);
  // Sent there: not again on the next gate ticks while the range loads, so the gate never loops on seeks.
  assert.equal(cueMoves(3.18, 3.18, 0.5, false, { target: 3.18, at: 1000 }, 1250, 2000), false);
  // The range still missing after the retry delay: a stalled load is asked for again.
  assert.equal(cueMoves(3.18, 3.18, 0.5, false, { target: 3.18, at: 1000 }, 3000, 2000), true);
  // Sent to another target before: sent to this one at once.
  assert.equal(cueMoves(3.18, 3.18, 0.5, false, { target: 1, at: 1000 }, 1250, 2000), true);
  // Holding the range ahead: left where it stands; far from the target: moved.
  assert.equal(cueMoves(3.18, 3.18, 0.5, true, undefined, 1000, 2000), false);
  assert.equal(cueMoves(1, 3.18, 0.5, true, { target: 3.18, at: 1000 }, 1250, 2000), true);
});

test("a sound plays at the transport's speed and is moved only past a gap (#3507: no speed swings)", () => {
  // Still being prepared: no seek, no play, so its load is never restarted.
  assert.deepEqual(followStep({ readyState: 1, seeking: false, paused: true, currentTime: 0 }, 0.4, 1), { seek: false, rate: 1, play: false });
  // A seek under way: never asked again.
  assert.equal(followStep({ readyState: 4, seeking: true, paused: true, currentTime: 0 }, 0.6, 1).seek, false);
  // Behind by a little: played on at the transport's speed, never seeked (a seek drops sound) nor sped up.
  assert.deepEqual(followStep({ readyState: 4, seeking: false, paused: false, currentTime: 1.95 }, 2, 1), { seek: false, rate: 1, play: false });
  // Ahead by a little at 2x: still exactly 2x.
  assert.deepEqual(followStep({ readyState: 4, seeking: false, paused: false, currentTime: 2.06 }, 2, 2), { seek: false, rate: 2, play: false });
  // Drifted past the reseek gap (80 ms, under the 100 ms sync bound): one seek, at the transport's speed.
  assert.deepEqual(followStep({ readyState: 4, seeking: false, paused: false, currentTime: 2.1 }, 2, 1), { seek: true, rate: 1, play: false });
  // A voice started 0.2 s late is moved, never left behind for the scene (#3507 gate: 0.17 to 0.24 s drift).
  assert.equal(followStep({ readyState: 4, seeking: false, paused: false, currentTime: 1.8 }, 2, 1).seek, true);
  // A seek of the playhead: moved, and played.
  assert.deepEqual(followStep({ readyState: 3, seeking: false, paused: true, currentTime: 0 }, 2, 1), { seek: true, rate: 1, play: true });
  // Paused a little behind (a hold, a restart): moved to the playhead before it plays, never left to catch up.
  assert.deepEqual(followStep({ readyState: 4, seeking: false, paused: true, currentTime: 1.1 }, 1.2, 1), { seek: true, rate: 1, play: true });
  // Paused on the playhead: played from where it is.
  assert.equal(followStep({ readyState: 4, seeking: false, paused: true, currentTime: 1.19 }, 1.2, 1).seek, false);
});

test("a sound is started ahead by the measured start latency, so it is not moved again once it plays (#3507 jitter)", () => {
  // Nothing measured yet: started the assumed latency ahead, so the first sounds are not moved once settled.
  assert.ok(Math.abs(soundStartAt(2, null, 1) - (2 + DEFAULT_START_LATENCY_S)) < 1e-9);
  // 120 ms measured: started 0.12 s ahead, twice that at 2x.
  assert.ok(Math.abs(soundStartAt(2, 0.12, 1) - 2.12) < 1e-9);
  assert.ok(Math.abs(soundStartAt(2, 0.12, 2) - 2.24) < 1e-9);
  // A stall read as a latency is capped; a negative read is none.
  assert.ok(Math.abs(soundStartAt(2, 5, 1) - 2.3) < 1e-9);
  assert.equal(soundStartAt(2, -1, 1), 2);
  // The first measure is taken as is, the next ones averaged.
  assert.equal(nextStartLatency(null, 0.1), 0.1);
  assert.ok(Math.abs(nextStartLatency(0.1, 0.2) - 0.13) < 1e-9);
  assert.equal(nextStartLatency(null, 9), 0.3);
});

test("a media element holds a window only once it is loaded, however long that takes, unless it failed", () => {
  const ranges = (...spans: [number, number][]) => ({ length: spans.length, start: (i: number) => spans[i][0], end: (i: number) => spans[i][1] });
  const loading = { readyState: 1, error: null, duration: 60, currentTime: 0, buffered: ranges([0, 1]) };
  assert.equal(mediaHolds(loading, 0, 2), false);
  assert.equal(mediaHolds({ ...loading, buffered: ranges([0, 2.5]) }, 0, 2), true);
  // Two ranges that do not join hold nothing between them.
  assert.equal(mediaHolds({ ...loading, buffered: ranges([0, 1], [1.5, 3]) }, 0, 2), false);
  assert.equal(mediaHolds({ ...loading, readyState: 4 }, 0, 2), true);
  // Its ready state answers for where it stands only: a seek target elsewhere, or a seek under way, needs its ranges.
  assert.equal(mediaHolds({ ...loading, readyState: 4 }, 30, 32), false);
  assert.equal(mediaHolds({ ...loading, readyState: 4, seeking: true }, 0, 2), false);
  assert.equal(mediaHolds({ ...loading, readyState: 4, buffered: ranges([0, 1], [29.5, 33]) }, 30, 32), true);
  // Past its end there is nothing to wait for; a failed one is said, never waited on.
  assert.equal(mediaHolds({ ...loading, buffered: ranges([0, 60]) }, 59.5, 61.5), true);
  assert.equal(mediaHolds({ ...loading, error: { code: 2 } }, 0, 2), true);
  assert.equal(mediaHolds({ readyState: 0, error: null, duration: Number.NaN, currentTime: 0, buffered: null }, 0, 2), false);
});

test("a video's card offers the editor to who may change it and a view to a reader", () => {
  assert.equal(VIDEO_OPEN_LABELS[videoOpenAction({ can_manage: true })], "Open in the editor");
  assert.equal(VIDEO_OPEN_LABELS[videoOpenAction({ can_manage: false })], "View now");
  assert.equal(videoOpenAction({}), "view");
});

test("a clip scene's sound choice is explained only when the scene left it to the rule", () => {
  assert.equal(sceneSoundReason({ plays: false, reason: "music" }), "music");
  assert.equal(sceneSoundReason({ plays: true, reason: "auto" }), "auto_kept");
  assert.equal(sceneSoundReason({ plays: false, reason: "video" }), "video_off");
  assert.equal(sceneSoundReason({ plays: true, reason: "video" }), "video_kept");
  assert.equal(sceneSoundReason({ plays: false, reason: "silent" }), "silent");
  assert.equal(sceneSoundReason({ plays: true, reason: "scene" }), null);
  assert.equal(sceneSoundReason(undefined), null);
});

test("a pace advisory dismissed is written once into quality.dismissed, a dense finding is never dismissible", () => {
  const base = spec();
  assert.equal(canDismiss({ kind: "pace", severity: "advisory", scene_id: "a" }), true);
  assert.equal(canDismiss({ kind: "pace", severity: "dense", scene_id: "a" }), false);
  assert.equal(canDismiss({ kind: "text_overlap", severity: "advisory", scene_id: "a" }), false);
  const once = dismissFinding(base, "pace", "a");
  assert.deepEqual(once.quality, { dismissed: [{ kind: "pace", scene_id: "a" }] });
  assert.equal(isDismissPending(once, "pace", "a"), true);
  assert.equal(dismissFinding(once, "pace", "a"), once);
  // A signed entry whose scene changed since is dismissed again, unsigned, for the save to sign anew.
  const signed: EditorSpec = { ...base, quality: { dismissed: [{ kind: "pace", scene_id: "a", signature: "abc" }] } };
  assert.equal(isDismissPending(signed, "pace", "a"), false);
  assert.deepEqual(dismissFinding(signed, "pace", "a").quality, { dismissed: [{ kind: "pace", scene_id: "a" }] });
});

test("after a save the draft adopts the server-stamped signature, so a later scene edit does not renew the dismissal", () => {
  const pending = dismissFinding(spec(), "pace", "a");
  const saved = { ...pending, quality: { dismissed: [{ kind: "pace", scene_id: "a", signature: "sig-1" }] } };
  // An edit made while the save was on its way is kept; only the signature is taken from the saved spec.
  const edited: EditorSpec = { ...pending, title: "edited meanwhile" };
  const adopted = adoptDismissalSignatures(edited, saved);
  assert.deepEqual(adopted.quality, { dismissed: [{ kind: "pace", scene_id: "a", signature: "sig-1" }] });
  assert.equal(adopted.title, "edited meanwhile");
  assert.equal(isDismissPending(adopted, "pace", "a"), false);
  // Nothing to adopt: the spec itself, and a signed entry is never overwritten.
  assert.equal(adoptDismissalSignatures(adopted, saved), adopted);
  assert.equal(adoptDismissalSignatures(pending, spec()), pending);
  const other = { ...saved, quality: { dismissed: [{ kind: "pace", scene_id: "a", signature: "sig-2" }] } };
  assert.equal(adoptDismissalSignatures(adopted, other), adopted);
});

test("a dismissal is listed with its scene, restored one by one or all at once, and dismiss all skips what holds the render", () => {
  const base = spec();
  const sceneId = base.scenes[0].id ?? "";
  assert.ok(sceneId);
  const both = dismissFindings(base, [
    { kind: "pace", severity: "advisory", scene_id: sceneId },
    { kind: "pace", severity: "dense", scene_id: "x" },
    { kind: "demo_camera", severity: "advisory", scene_id: "gone" },
  ]);
  assert.deepEqual(dismissedFindings(both), [
    { kind: "pace", scene_id: sceneId, scene_index: 0 },
    { kind: "demo_camera", scene_id: "gone", scene_index: -1 },
  ]);
  assert.deepEqual(dismissedFindings(restoreFinding(both, "pace", sceneId)), [{ kind: "demo_camera", scene_id: "gone", scene_index: -1 }]);
  assert.equal(restoreFinding(base, "pace", sceneId), base);
  assert.deepEqual(restoreAllFindings(both).quality, { dismissed: [] });
  assert.equal(restoreAllFindings(base), base);
});

test("a narration said in cues is one chip per cue, where the voice says it; any other narration is one chip", () => {
  const line = { scene_id: "T1", start: 2, seconds: 64.8, text: "All of it" };
  assert.deepEqual(narrationChips(line), [{ key: "T1", text: "All of it", start: 2, seconds: 64.8, overrun: 0, step: null, estimated: true }]);
  assert.equal(narrationChips({ ...line, state: "ready" })[0].estimated, false);
  assert.deepEqual(narrationChips({ ...line, cues: [] }), narrationChips(line));
  const cued = narrationChips({
    ...line,
    cues: [
      { text: "Open the menu.", start: 2, seconds: 3.1, overrun: 0 },
      { text: "Pick the case.", start: 9.4, seconds: 4.2, overrun: 1.5 },
    ],
  });
  assert.deepEqual(
    cued.map((chip) => [chip.key, chip.text, chip.start, chip.seconds, chip.overrun]),
    [
      ["T1#0", "Open the menu.", 2, 3.1, 0],
      ["T1#1", "Pick the case.", 9.4, 4.2, 1.5],
    ],
  );
});

test("a cue is measured only once its take is spoken and measured; its step travels with it", () => {
  const cues = [
    { text: "Open the menu.", step: 1, start: 2, seconds: 3.1, overrun: 0, measured: true },
    { text: "Pick the case.", step: 4, start: 9.4, seconds: 4.2, overrun: 0, measured: false },
  ];
  const line = { scene_id: "T1", start: 2, seconds: 20, text: "Open the menu. Pick the case.", cues };
  assert.deepEqual(
    narrationChips({ ...line, state: "ready" }).map((chip) => [chip.step, chip.estimated]),
    [
      [1, false],
      [4, true],
    ],
  );
  assert.deepEqual(
    narrationChips({ ...line, state: "none" }).map((chip) => chip.estimated),
    [true, true],
  );
});

test("a silence over 2 s inside a narrated scene is a gap; a shorter one and an unnarrated scene are not", () => {
  const scenes = [
    { id: "T1", start: 0, end: 30 },
    { id: "quiet", start: 30, end: 40 },
  ];
  const line = {
    scene_id: "T1",
    start: 1,
    seconds: 20,
    text: "x",
    cues: [
      { text: "a", start: 1, seconds: 3, overrun: 0 },
      { text: "b", start: 5, seconds: 2, overrun: 0 },
      { text: "c", start: 15, seconds: 4, overrun: 0 },
    ],
  };
  assert.deepEqual(
    narrationGaps([line], scenes).map((gap) => [gap.start, gap.seconds]),
    [
      [7, 8],
      [19, 11],
    ],
  );
});
