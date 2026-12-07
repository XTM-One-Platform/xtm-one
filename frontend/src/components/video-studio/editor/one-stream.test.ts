import { describe, expect, it } from "vitest";

import type { VideoPreviewPicturePiece, VideoPreviewSoundtrack } from "@/types";

import {
  evictionCut,
  nextStreamSlots,
  pieceShift,
  piecesAhead,
  playRefused,
  promoteStream,
  quotaExceeded,
  rangesHold,
  readAheadFor,
  resumeReady,
  roomCut,
  soundRestart,
  streamProblem,
  streamReady,
} from "./one-stream";

const piece = (scene: string, from: number, to: number, over: Partial<VideoPreviewPicturePiece> = {}): VideoPreviewPicturePiece => ({
  scene_id: scene,
  from,
  to,
  state: "ready",
  key: `k-${scene}`,
  url: `/picture/${scene}`,
  error: null,
  ...over,
});
const sound: VideoPreviewSoundtrack = { url: "/soundtrack/s", key: "s", state: "ready", error: null };

const ranges = (spans: [number, number][]): TimeRanges => ({
  length: spans.length,
  start: (i: number) => spans[i][0],
  end: (i: number) => spans[i][1],
});

describe("playRefused", () => {
  it("reads the browser's refusal of a play as a stop, a play cut short as nothing (#3507: Pause over a frozen picture)", () => {
    expect(playRefused(new DOMException("no activation", "NotAllowedError"))).toBe(true);
    expect(playRefused(new DOMException("paused", "AbortError"))).toBe(false);
    expect(playRefused(new Error("other"))).toBe(false);
  });
});

describe("nextStreamSlots", () => {
  it("loads a new stream beside the one that plays the film, never in its place (#3507: no blink on a re-cut)", () => {
    const { slots, close } = nextStreamSlots({ current: "a", pending: null }, "b", "a");
    expect(slots).toEqual({ current: "a", pending: "b" });
    expect(close).toEqual([]);
  });

  it("replaces a stream that never played, and a pending one superseded by a newer plan", () => {
    expect(nextStreamSlots({ current: "a", pending: null }, "b", null)).toEqual({ slots: { current: "b", pending: null }, close: ["a"] });
    expect(nextStreamSlots({ current: "a", pending: "b" }, "c", "a")).toEqual({ slots: { current: "a", pending: "c" }, close: ["b"] });
  });

  it("keeps the slots when the plan answers the same stream, drops a pending one when the plan goes back", () => {
    expect(nextStreamSlots({ current: "a", pending: "b" }, "b", "a")).toEqual({ slots: { current: "a", pending: "b" }, close: [] });
    expect(nextStreamSlots({ current: "a", pending: "b" }, "a", "a")).toEqual({ slots: { current: "a", pending: null }, close: ["b"] });
  });

  it("closes every stream when a piece is being made again while paused (the compositor shows the new plan)", () => {
    expect(nextStreamSlots({ current: "a", pending: "b" }, null, "a")).toEqual({ slots: { current: null, pending: null }, close: ["a", "b"] });
    expect(nextStreamSlots({ current: "a", pending: null }, null, null, true)).toEqual({ slots: { current: null, pending: null }, close: ["a"] });
  });

  it("keeps the stream that plays the film when a plan has no stream for a moment (#3507: no repeat, no mid-scene stall)", () => {
    expect(nextStreamSlots({ current: "a", pending: "b" }, null, "a", true)).toEqual({ slots: { current: "a", pending: null }, close: ["b"] });
    expect(nextStreamSlots({ current: "a", pending: null }, null, "a", true)).toEqual({ slots: { current: "a", pending: null }, close: [] });
  });
});

describe("promoteStream", () => {
  it("hands the film to the pending stream and retires the old one", () => {
    expect(promoteStream({ current: "a", pending: "b" })).toEqual({ slots: { current: "b", pending: null }, retire: "a" });
    expect(promoteStream({ current: "a", pending: null })).toEqual({ slots: { current: "a", pending: null }, retire: null });
  });
});

describe("streamReady", () => {
  it("answers the one stream once every piece and the sound are made, in film order", () => {
    const stream = streamReady({ picture: [piece("b", 4, 10), piece("a", 0, 4)], sound_stream: sound, duration: 10 });
    expect(stream?.pieces.map((p) => p.url)).toEqual(["/picture/a", "/picture/b"]);
    expect(stream?.key).toBe("s|k-a|k-b");
  });

  it("leaves the film to the compositor while a piece is being cut", () => {
    expect(streamReady({ picture: [piece("a", 0, 4), piece("b", 4, 10, { state: "cutting", url: null })], sound_stream: sound, duration: 10 })).toBeNull();
  });

  it("leaves the film to the compositor while the sound is being mixed", () => {
    expect(streamReady({ picture: [piece("a", 0, 10)], sound_stream: { ...sound, state: "making" }, duration: 10 })).toBeNull();
    expect(streamReady({ picture: [piece("a", 0, 10)], sound_stream: null, duration: 10 })).toBeNull();
  });

  it("leaves the film to the compositor when the pieces leave a gap or stop short of the film", () => {
    expect(streamReady({ picture: [piece("a", 0, 4), piece("b", 5, 10)], sound_stream: sound, duration: 10 })).toBeNull();
    expect(streamReady({ picture: [piece("a", 0, 4)], sound_stream: sound, duration: 10 })).toBeNull();
    expect(streamReady({ picture: [], sound_stream: sound, duration: 10 })).toBeNull();
  });
});

describe("streamProblem", () => {
  it("says nothing once the plan has its one stream (#3507: the console never blames pieces that are made)", () => {
    expect(streamProblem({ picture: [piece("a", 0, 4), piece("b", 4, 10)], sound_stream: sound, duration: 10 })).toBeNull();
  });

  it("names what the plan still lacks: the piece, the sound, the gap or the short end", () => {
    expect(streamProblem({ picture: [piece("a", 0, 4), piece("b", 4, 10, { state: "cutting", url: null })], sound_stream: sound, duration: 10 })).toBe("the piece of b is cutting");
    expect(streamProblem({ picture: [piece("a", 0, 10)], sound_stream: { ...sound, state: "making" }, duration: 10 })).toBe("its sound is making");
    expect(streamProblem({ picture: [piece("a", 0, 10)], sound_stream: null, duration: 10 })).toBe("its sound is not planned");
    expect(streamProblem({ picture: [piece("a", 0, 4), piece("b", 5, 10)], sound_stream: sound, duration: 10 })).toBe("a gap at 4.000 s before b");
    expect(streamProblem({ picture: [piece("a", 0, 4)], sound_stream: sound, duration: 10 })).toBe("the pieces end at 4.000 s, the film at 10.000 s");
    expect(streamProblem(null)).toBe("no plan yet");
  });
});

describe("piecesAhead", () => {
  const stream = streamReady({ picture: [piece("a", 0, 4), piece("b", 4, 10), piece("c", 10, 50)], sound_stream: sound, duration: 50 })!;

  it("fetches the piece under the playhead first, then the ones starting within the read-ahead", () => {
    expect(piecesAhead(stream, 5, 6, new Set())).toEqual([1, 2]);
    expect(piecesAhead(stream, 0, 3, new Set())).toEqual([0]);
  });

  it("skips the pieces already appended", () => {
    expect(piecesAhead(stream, 0, 30, new Set([0, 1]))).toEqual([2]);
  });
});

describe("evictionCut", () => {
  const stream = streamReady({
    picture: [piece("a", 0, 10), piece("b", 10, 20), piece("c", 20, 30), piece("d", 30, 44.1)],
    sound_stream: sound,
    duration: 44.1,
  })!;

  it("cuts at the end of the last piece wholly behind, never inside a piece", () => {
    expect(evictionCut(stream, 8.7)).toBe(0);
    expect(evictionCut(stream, 14.1)).toBe(10);
    expect(evictionCut(stream, 20)).toBe(20);
  });

  it("puts a piece the playhead comes back to into the next fetch", () => {
    // Played to 38.7 s: the cut stops at 0, piece a stays whole and appended. Played on to 44.1 s (before = 14.1): piece a
    // is removed whole and unmarked, so a seek to the start fetches it again.
    const appended = new Set([0, 1, 2, 3]);
    const cut = evictionCut(stream, 44.1 - 30);
    stream.pieces.forEach((p, index) => {
      if (p.to <= cut) appended.delete(index);
    });
    expect(piecesAhead(stream, 0, 30, appended)).toEqual([0]);
    expect(piecesAhead(stream, 12, 30, appended)).toEqual([]);
  });
});

describe("readAheadFor", () => {
  it("reads the same wall seconds ahead at every speed, never less than at 1x (#4102: 15 s of lead at 2x)", () => {
    expect(readAheadFor(1)).toBe(30);
    expect(readAheadFor(1.5)).toBe(45);
    expect(readAheadFor(2)).toBe(60);
    expect(readAheadFor(0.5)).toBe(30);
    expect(readAheadFor(Number.NaN)).toBe(30);
  });
});

describe("resumeReady", () => {
  it("plays a stalled film again only once the buffer holds the resume lead for its speed (#4102: no play/stop cycles)", () => {
    expect(resumeReady(ranges([[0, 14.5]]), 10, 1, 60)).toBe(true);
    expect(resumeReady(ranges([[0, 14.5]]), 10, 2, 60)).toBe(false);
    expect(resumeReady(ranges([[0, 18.1]]), 10, 2, 60)).toBe(true);
    // A hole inside the lead is not a lead.
    expect(resumeReady(ranges([[0, 12], [13, 30]]), 10, 2, 60)).toBe(false);
  });

  it("needs only what is left to the end of the film", () => {
    expect(resumeReady(ranges([[50, 60]]), 57, 2, 60)).toBe(true);
    expect(resumeReady(ranges([]), 57, 2, 60)).toBe(false);
  });
});

describe("quotaExceeded and roomCut", () => {
  const stream = streamReady({
    picture: [piece("a", 0, 10), piece("b", 10, 20), piece("c", 20, 30), piece("d", 30, 90)],
    sound_stream: sound,
    duration: 90,
  })!;

  it("tells a full buffer from a lost stream", () => {
    expect(quotaExceeded(new DOMException("full", "QuotaExceededError"))).toBe(true);
    expect(quotaExceeded(new DOMException("gone", "InvalidStateError"))).toBe(false);
    expect(quotaExceeded(new Error("QuotaExceededError"))).toBe(false);
  });

  it("makes room behind the playhead only, on a piece boundary, never in the lead (#4102)", () => {
    expect(roomCut(stream, 25)).toBe(20);
    expect(roomCut(stream, 11)).toBe(0);
    expect(roomCut(stream, 32)).toBe(30);
    for (const t of [5, 11, 25, 32, 60]) expect(roomCut(stream, t)).toBeLessThan(t);
  });
});

describe("rangesHold", () => {
  it("holds a window inside one buffered range only", () => {
    expect(rangesHold(ranges([[0, 12]]), 2, 10)).toBe(true);
    expect(rangesHold(ranges([[0, 5], [6, 12]]), 2, 10)).toBe(false);
    expect(rangesHold(ranges([]), 0, 1)).toBe(false);
  });
});

describe("soundRestart", () => {
  it("reads the sound again from its start once the eviction removed it under the playhead", () => {
    // Seek back or replay: the buffer starts 30 s behind the old playhead, past the new one.
    expect(soundRestart(ranges([[70, 120]]), 0, 2_000_000, true)).toBe(true);
    expect(soundRestart(ranges([[70, 120]]), 40, 1_500_000, false)).toBe(true);
    expect(soundRestart(ranges([]), 10, 2_000_000, true)).toBe(true);
  });

  it("keeps reading forward while the buffered sound covers the playhead or nothing was read yet", () => {
    expect(soundRestart(ranges([[0, 20]]), 5, 300_000, false)).toBe(false);
    expect(soundRestart(ranges([[70, 120]]), 80, 2_000_000, true)).toBe(false);
    expect(soundRestart(ranges([]), 0, 0, false)).toBe(false);
    // The first chunk is still being parsed: nothing buffered yet, the track not all read.
    expect(soundRestart(ranges([]), 0, 262_144, false)).toBe(false);
    // The track's first sample a few hundredths in (the encoder's priming) is not an eviction.
    expect(soundRestart(ranges([[0.07, 20]]), 0, 262_144, false)).toBe(false);
  });
});

describe("pieceShift", () => {
  it("measures how late a piece landed (#3507: a hole at every scene join)", () => {
    // The replay of 6 Dec 2026: the first piece at 0.07, the second at 8.47 for a join at 8.4.
    expect(pieceShift(ranges([[0.07, 8.37]]), 0, 8.4)).toBeCloseTo(0.07);
    expect(pieceShift(ranges([[0.07, 8.37], [8.47, 21.87]]), 8.4, 21.89)).toBeCloseTo(0.07);
  });

  it("says 0 once the piece starts where it plays, or joins the piece before", () => {
    expect(pieceShift(ranges([[0, 8.4]]), 0, 8.4)).toBe(0);
    expect(pieceShift(ranges([[0, 21.89]]), 8.4, 21.89)).toBe(0);
  });

  it("ignores a range that is not this piece's late start", () => {
    expect(pieceShift(ranges([[3, 8.4]]), 0, 8.4)).toBe(0);
    expect(pieceShift(ranges([]), 0, 8.4)).toBe(0);
  });
});
