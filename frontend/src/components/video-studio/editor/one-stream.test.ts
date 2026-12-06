import { describe, expect, it } from "vitest";

import type { VideoPreviewPicturePiece, VideoPreviewSoundtrack } from "@/types";

import { piecesAhead, rangesHold, soundRestart, streamReady } from "./one-stream";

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
  });
});
