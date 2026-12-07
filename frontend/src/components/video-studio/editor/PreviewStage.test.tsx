// The stage comes through the editor's plans untouched: a plan that
// changes nothing is not loaded again, a sound keeps the URL it plays until it
// stops answering, and a source that stops answering asks for a new plan.

import { act, fireEvent, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { renderWithProviders } from "@/testing/providers";
import type { VideoPreview, VideoPreviewMusic, VideoPreviewSoundtrack } from "@/types";

import { PICTURE_HOLD_MAX_MS, PreviewStage, STAND_MAX_MS, Transport, type TransportState } from "./PreviewStage";
import { BED_RETRY_EVERY_MS, BED_RETRY_MS, bedBackoff, bedSource, DEFAULT_START_LATENCY_S } from "./video-editor-model";
import { createPlayhead, createSkim } from "./playhead";

// The frame loads no page here: the test hands it a compositor.
vi.mock("@/lib/base-path", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/base-path")>();
  return { ...actual, withBasePath: (path: string) => (path.endsWith("/preview-page") ? "about:blank" : actual.withBasePath(path)) };
});

const TRANSPORT: TransportState = { playing: false, rate: 1, loop: false, muted: false };

function plan({
  token = "1",
  music = null,
  title = "Hello",
  approximate = false,
}: { token?: string; music?: VideoPreviewMusic | null; title?: string; approximate?: boolean } = {}): VideoPreview {
  return {
    revision: 1,
    spec: { title: "Film", scenes: [] },
    document: {
      width: 1920,
      height: 1080,
      fps: 30,
      duration: 4,
      frames: 120,
      scenes: [
        { id: "s1", type: "clip", start: 0, end: 2, title, ...(approximate ? { preview_inserts_approximate: true } : {}) },
        { id: "s2", type: "clip", start: 2, end: 4 },
      ],
      captions: { enabled: false, cues: [] },
      preview_media: { "clip/s1": `/media/a?t=${token}` },
      preview_media_ids: { "clip/s1": "file-a" },
    },
    duration: 4,
    narration: [{ scene_id: "s1", start: 0, seconds: 2, text: "Hi", state: "ready", audio_url: `/voice/n?t=${token}`, key: "said-1" }],
    music,
    template_scenes: [],
    notes: [],
  };
}

const bed = (token: string, key = "bed-1"): VideoPreviewMusic => ({
  url: `/bed?t=${token}`,
  key,
  volume: 0.8,
  duck: null,
  source: "track",
  state: null,
});

function fakeCompositor() {
  let listener: (() => void) | null = null;
  return {
    load: vi.fn(() => Promise.resolve(true)),
    render: vi.fn(() => Promise.resolve(true)),
    setPlaying: vi.fn(),
    setMuted: vi.fn(),
    setRate: vi.fn(),
    onSourceLost: vi.fn((next: (() => void) | null) => {
      listener = next;
    }),
    lose: () => listener?.(),
  };
}

function mount(first: VideoPreview, playhead = createPlayhead(), previewing = false, transport: TransportState = TRANSPORT) {
  const compositor = fakeCompositor();
  const onSourceLost = vi.fn();
  const stage = (preview: VideoPreview, current: TransportState = transport) => (
    <PreviewStage
      preview={preview}
      playhead={playhead}
      transport={current}
      onTransport={() => {}}
      stateLabel={() => "Being made"}
      previewing={previewing}
      stageRef={{ current: null }}
      onSourceLost={onSourceLost}
    />
  );
  const view = renderWithProviders(stage(first));
  const frame = view.container.querySelector("iframe") as HTMLIFrameElement;
  Object.defineProperty(frame, "contentWindow", { value: { __xtm: compositor } });
  fireEvent.load(frame);
  return {
    compositor,
    onSourceLost,
    update: (preview: VideoPreview) => view.rerender(stage(preview)),
    play: (preview: VideoPreview) => view.rerender(stage(preview, { ...transport, playing: true })),
  };
}

const settle = () => act(async () => {});

/** The animation frames, the clock and the timers are the test's; the media elements play and pause for nothing. */
function drive() {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  let now = 0;
  const frames: FrameRequestCallback[] = [];
  vi.spyOn(performance, "now").mockImplementation(() => now);
  vi.spyOn(window, "requestAnimationFrame").mockImplementation((callback) => frames.push(callback));
  vi.spyOn(window, "cancelAnimationFrame").mockImplementation(() => undefined);
  vi.spyOn(HTMLMediaElement.prototype, "play").mockResolvedValue(undefined);
  vi.spyOn(HTMLMediaElement.prototype, "pause").mockReturnValue(undefined);
  return {
    now: () => now,
    step: (ms: number) =>
      act(() => {
        now += ms;
        for (const callback of frames.splice(0)) callback(now);
      }),
  };
}

describe("the music bed's retries", () => {
  it("waits 1, 2, 4 and 8 s, then every 15 s, and asks each try under its own query", () => {
    expect([1, 2, 3, 4, 5, 9].map(bedBackoff)).toEqual([1000, 2000, 4000, 8000, BED_RETRY_EVERY_MS, BED_RETRY_EVERY_MS]);
    expect(bedSource("/bed/tok", 0)).toBe("/bed/tok");
    expect(bedSource("/bed/tok", 2)).toBe("/bed/tok?retry=2");
    expect(bedSource("/bed?t=1", 1)).toBe("/bed?t=1&retry=1");
  });
});

describe("PreviewStage across the editor's plans", () => {
  it("loads a plan that changes nothing only once", async () => {
    const { compositor, update } = mount(plan());
    await settle();
    expect(compositor.load).toHaveBeenCalledTimes(1);
    // The poll while a shot is being made: a new object, the same document.
    update(plan());
    await settle();
    expect(compositor.load).toHaveBeenCalledTimes(1);
    update(plan({ title: "Hello again" }));
    await settle();
    expect(compositor.load).toHaveBeenCalledTimes(2);
  });

  it("keeps a sound's URL across newer tokens of it, and takes the newest once it stops answering", async () => {
    const { onSourceLost, update } = mount(plan({ music: bed("1") }));
    await settle();
    const music = () => screen.getByTestId("video.editor.music");
    const voice = () => screen.getByTestId("video.editor.voice");
    update(plan({ token: "2", music: bed("2") }));
    expect(music().getAttribute("src")).toBe("/bed?t=1");
    expect(voice().getAttribute("src")).toBe("/voice/n?t=1");
    // Its token ran out: the newest URL the plans brought, and a new plan asked for.
    fireEvent.error(music());
    expect(music().getAttribute("src")).toBe("/bed?t=2");
    expect(onSourceLost).toHaveBeenCalledTimes(1);
    // Another bed (the music was changed): its own URL at once.
    update(plan({ token: "3", music: bed("3", "bed-2") }));
    expect(music().getAttribute("src")).toBe("/bed?t=3");
  });

  it("stays on a lost URL until a plan brings another one", async () => {
    const { onSourceLost, update } = mount(plan({ music: bed("1") }));
    await settle();
    const music = () => screen.getByTestId("video.editor.music");
    fireEvent.error(music());
    // The same plan again (the new one not there yet), then the fresh one.
    update(plan({ music: bed("1") }));
    expect(music().getAttribute("src")).toBe("/bed?t=1");
    update(plan({ token: "2", music: bed("2") }));
    expect(music().getAttribute("src")).toBe("/bed?t=2");
    expect(onSourceLost).toHaveBeenCalledTimes(1);
  });

  it("says the preview is approximate only on a scene whose insert it cannot draw as the render does", async () => {
    const playhead = createPlayhead();
    const { update } = mount(plan({ approximate: true }), playhead);
    await settle();
    expect(screen.getByTestId("video.editor.insertsApproximate").textContent).toContain("Preview approximate: insert compositing");
    // Past the scene, on one drawn as the render draws it: nothing said.
    act(() => playhead.set(3));
    expect(screen.queryByTestId("video.editor.insertsApproximate")).toBeNull();
    act(() => playhead.set(1));
    expect(screen.getByTestId("video.editor.insertsApproximate")).toBeTruthy();
    // Its build drawn: the next plan marks nothing, the badge goes.
    update(plan({ title: "Built" }));
    await settle();
    expect(screen.queryByTestId("video.editor.insertsApproximate")).toBeNull();
  });

  it("hands the transport's speed to the compositor, so the videos play at the speed of the sound", async () => {
    const { compositor } = mount(plan(), createPlayhead(), false, { ...TRANSPORT, rate: 2 });
    await settle();
    expect(compositor.setRate).toHaveBeenLastCalledWith(2);
  });

  it("lays the approximate badge and the update chip out in one row, never one over the other", async () => {
    mount(plan({ approximate: true }), createPlayhead(), true);
    await settle();
    const row = screen.getByTestId("video.editor.stageChips");
    expect(within(row).getByTestId("video.editor.insertsApproximate").textContent).toContain("Preview approximate: insert compositing");
    expect(within(row).getByText("Updating the preview")).toBeTruthy();
  });

  it("never holds the start on a cold bed: the picture plays at once and the music joins at the playhead (#3507)", async () => {
    // The animation frames and the clock are the test's.
    let now = 0;
    const frames: FrameRequestCallback[] = [];
    vi.spyOn(performance, "now").mockImplementation(() => now);
    vi.spyOn(window, "requestAnimationFrame").mockImplementation((callback) => frames.push(callback));
    vi.spyOn(window, "cancelAnimationFrame").mockImplementation(() => undefined);
    const played = vi.spyOn(HTMLMediaElement.prototype, "play").mockResolvedValue(undefined);
    vi.spyOn(HTMLMediaElement.prototype, "pause").mockReturnValue(undefined);
    const step = (ms: number) =>
      act(() => {
        now += ms;
        const due = frames.splice(0);
        for (const callback of due) callback(now);
      });
    try {
      const playhead = createPlayhead();
      const { compositor, play } = mount(plan({ music: bed("1") }), playhead);
      await settle();
      const music = screen.getByTestId("video.editor.music") as HTMLAudioElement;
      Object.defineProperty(screen.getByTestId("video.editor.voice"), "readyState", { configurable: true, value: 4 });
      // Cold cache: the bed has no data yet (readyState 0) when Play is pressed.
      play(plan({ music: bed("1") }));
      await settle();
      step(16);
      // The picture starts at once; the chip says the music is still coming.
      expect(compositor.setPlaying).toHaveBeenCalledWith(true);
      expect(screen.getByTestId("video.editor.musicLoading").textContent).toContain("Loading the music");
      step(500);
      expect(playhead.get()).toBeCloseTo(0.5, 5);
      expect(played.mock.contexts).not.toContain(music);
      // The bed is ready: it joins where the playhead is, put ahead by the start latency so it sounds there once
      // started (`soundStartAt`, nothing measured yet), and the chip goes.
      Object.defineProperty(music, "readyState", { configurable: true, value: 4 });
      fireEvent.canPlay(music);
      step(250);
      expect(played.mock.contexts).toContain(music);
      expect(music.currentTime).toBeCloseTo(0.75 + DEFAULT_START_LATENCY_S, 5);
      // The chip follows at the next gate step (it is said, never waited for).
      step(250);
      expect(screen.queryByTestId("video.editor.musicLoading")).toBeNull();
    } finally {
      vi.restoreAllMocks();
    }
  });

  it("plays while a bed is still loading or retried, says it is coming, and says it failed once its retries ran out (#3507)", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    let now = 0;
    const frames: FrameRequestCallback[] = [];
    vi.spyOn(performance, "now").mockImplementation(() => now);
    vi.spyOn(window, "requestAnimationFrame").mockImplementation((callback) => frames.push(callback));
    vi.spyOn(window, "cancelAnimationFrame").mockImplementation(() => undefined);
    vi.spyOn(HTMLMediaElement.prototype, "play").mockResolvedValue(undefined);
    vi.spyOn(HTMLMediaElement.prototype, "pause").mockReturnValue(undefined);
    try {
      const { compositor, play } = mount(plan({ music: bed("1") }));
      await settle();
      Object.defineProperty(screen.getByTestId("video.editor.voice"), "readyState", { configurable: true, value: 4 });
      play(plan({ music: bed("1") }));
      await settle();
      const step = (ms: number) =>
        act(() => {
          now += ms;
          for (const callback of frames.splice(0)) callback(now);
        });
      // A second of a bed that cannot play yet (the 4 s film must not end under the test): the picture plays, the
      // stage says the music is coming.
      for (let i = 0; i < 4; i++) step(250);
      expect(compositor.setPlaying).toHaveBeenCalledWith(true);
      expect(compositor.setPlaying).not.toHaveBeenCalledWith(false);
      expect(screen.getByTestId("video.editor.musicLoading")).toBeTruthy();
      // A failed load is tried again through its backoff, the picture playing on, nothing said failed meanwhile.
      for (const wait of BED_RETRY_MS) {
        fireEvent.error(screen.getByTestId("video.editor.music"));
        step(250);
        expect(compositor.setPlaying).not.toHaveBeenCalledWith(false);
        expect(screen.queryByTestId("video.editor.musicFailed")).toBeNull();
        expect(screen.getByTestId("video.editor.musicLoading")).toBeTruthy();
        act(() => vi.advanceTimersByTime(wait));
      }
      // The retries ran out: the preview plays without it, the stage says so and offers to try again.
      fireEvent.error(screen.getByTestId("video.editor.music"));
      step(250);
      expect(compositor.setPlaying).toHaveBeenCalledWith(true);
      expect(screen.getByTestId("video.editor.musicFailed").textContent).toContain("The music could not be loaded");
      expect(screen.getByTestId("video.editor.musicRetry").textContent).toContain("Retry");
      step(250);
      expect(screen.queryByTestId("video.editor.musicLoading")).toBeNull();
      // It is still tried again: one that answers now plays, and the chip goes.
      act(() => vi.advanceTimersByTime(BED_RETRY_EVERY_MS));
      const music = screen.getByTestId("video.editor.music") as HTMLAudioElement;
      expect(music.getAttribute("src")).toBe(bedSource("/bed?t=1", BED_RETRY_MS.length + 1));
      Object.defineProperty(music, "readyState", { configurable: true, value: 4 });
      fireEvent.canPlay(music);
      expect(screen.queryByTestId("video.editor.musicFailed")).toBeNull();
    } finally {
      vi.useRealTimers();
      vi.restoreAllMocks();
    }
  });

  it("recovers from a failed first load (a 503 while a pod rolls out) without a reload, the music in sync", async () => {
    const { now, step } = drive();
    try {
      const playhead = createPlayhead();
      const { compositor, play, onSourceLost } = mount(plan({ music: bed("1") }), playhead);
      await settle();
      Object.defineProperty(screen.getByTestId("video.editor.voice"), "readyState", { configurable: true, value: 4 });
      play(plan({ music: bed("1") }));
      await settle();
      fireEvent.error(screen.getByTestId("video.editor.music"));
      expect(onSourceLost).toHaveBeenCalledTimes(1);
      step(250);
      expect(screen.getByTestId("video.editor.musicLoading")).toBeTruthy();
      // After the first wait, the same bed is asked again under another query, and plays from where the playhead is.
      act(() => vi.advanceTimersByTime(BED_RETRY_MS[0]));
      const music = screen.getByTestId("video.editor.music") as HTMLAudioElement;
      expect(music.getAttribute("src")).toBe("/bed?t=1&retry=1");
      Object.defineProperty(music, "readyState", { configurable: true, value: 4 });
      fireEvent.canPlay(music);
      step(250);
      expect(compositor.setPlaying).toHaveBeenCalledWith(true);
      // Joined where the playhead is, never from 0 behind it.
      expect(Math.abs(music.currentTime - playhead.get())).toBeLessThan(0.3);
      expect(screen.queryByTestId("video.editor.musicFailed")).toBeNull();
      expect(now()).toBeGreaterThan(0);
    } finally {
      vi.useRealTimers();
      vi.restoreAllMocks();
    }
  });

  it("tries a bed whose retries ran out again at once when Play is pressed", async () => {
    drive();
    try {
      const view = mount(plan({ music: bed("1") }));
      await settle();
      for (const wait of BED_RETRY_MS) {
        fireEvent.error(screen.getByTestId("video.editor.music"));
        act(() => vi.advanceTimersByTime(wait));
      }
      fireEvent.error(screen.getByTestId("video.editor.music"));
      expect(screen.getByTestId("video.editor.musicFailed")).toBeTruthy();
      view.play(plan({ music: bed("1") }));
      await settle();
      // No wait: a new load at once, said loading, not failed.
      expect(screen.getByTestId("video.editor.music").getAttribute("src")).toBe(bedSource("/bed?t=1", BED_RETRY_MS.length + 1));
      expect(screen.queryByTestId("video.editor.musicFailed")).toBeNull();
    } finally {
      vi.useRealTimers();
      vi.restoreAllMocks();
    }
  });

  it("swaps a new bed (a save that changed the scenes' length) in place while playing, the music never stopped", async () => {
    const { step } = drive();
    try {
      const playhead = createPlayhead();
      const { play } = mount(plan({ music: bed("1") }), playhead);
      await settle();
      Object.defineProperty(screen.getByTestId("video.editor.voice"), "readyState", { configurable: true, value: 4 });
      const first = screen.getByTestId("video.editor.music") as HTMLAudioElement;
      Object.defineProperty(first, "readyState", { configurable: true, value: 4 });
      fireEvent.canPlay(first);
      play(plan({ music: bed("1") }));
      await settle();
      step(250);
      step(1000);
      // The save: another bed. The one playing keeps playing while the new one loads beside it.
      play(plan({ token: "2", music: bed("2", "bed-2") }));
      await settle();
      expect(screen.getByTestId("video.editor.music")).toBe(first);
      const incoming = screen.getByTestId("video.editor.musicNext") as HTMLAudioElement;
      expect(incoming.getAttribute("src")).toBe("/bed?t=2");
      expect(screen.queryByTestId("video.editor.musicFailed")).toBeNull();
      // It can play where the playhead is: it takes over there, in the same element.
      Object.defineProperty(incoming, "readyState", { configurable: true, value: 4 });
      fireEvent.canPlay(incoming);
      step(250);
      step(250);
      expect(screen.getByTestId("video.editor.music")).toBe(incoming);
      expect(screen.queryByTestId("video.editor.musicNext")).toBeNull();
      expect(Math.abs(incoming.currentTime - playhead.get())).toBeLessThan(0.6);
    } finally {
      vi.useRealTimers();
      vi.restoreAllMocks();
    }
  });

  it("stops while the picture's footage starves and goes on, from where it stopped, once it holds again", async () => {
    let now = 0;
    const frames: FrameRequestCallback[] = [];
    vi.spyOn(performance, "now").mockImplementation(() => now);
    vi.spyOn(window, "requestAnimationFrame").mockImplementation((callback) => frames.push(callback));
    vi.spyOn(window, "cancelAnimationFrame").mockImplementation(() => undefined);
    vi.spyOn(HTMLMediaElement.prototype, "play").mockResolvedValue(undefined);
    vi.spyOn(HTMLMediaElement.prototype, "pause").mockReturnValue(undefined);
    const step = (ms: number) =>
      act(() => {
        now += ms;
        for (const callback of frames.splice(0)) callback(now);
      });
    try {
      const playhead = createPlayhead();
      // A film long enough to stall inside it: 20 s, the second scene running to the end.
      const long = (): VideoPreview => {
        const base = plan();
        const document = { ...base.document!, duration: 20, frames: 600 };
        document.scenes = [document.scenes[0], { ...document.scenes[1], end: 20 }];
        return { ...base, duration: 20, document };
      };
      const { compositor, play } = mount(long(), playhead);
      let loadedTo = 1;
      const holds = vi.fn((t: number, ahead: number) => t + ahead <= loadedTo);
      (compositor as unknown as { holds: typeof holds }).holds = holds;
      await settle();
      const voice = screen.getByTestId("video.editor.voice");
      Object.defineProperty(voice, "readyState", { configurable: true, value: 4 });
      play(long());
      await settle();
      step(250);
      // The start buffer (5 s) is not loaded: held at the start, the stage says it buffers.
      expect(compositor.setPlaying).not.toHaveBeenCalledWith(true);
      expect(screen.getByTestId("video.editor.mediaLoading").textContent).toContain("Buffering");
      // Two seconds loaded is not enough to start any more: a player never starts on a buffer it would drain at once.
      loadedTo = 2.5;
      step(250);
      expect(compositor.setPlaying).not.toHaveBeenCalledWith(true);
      loadedTo = 5.5;
      step(250);
      expect(compositor.setPlaying).toHaveBeenLastCalledWith(true);
      // Playing up to where the footage runs out, then stopped there, not ahead of it: one stall, not one per chunk.
      for (let i = 0; i < 24; i++) step(250);
      expect(compositor.setPlaying).toHaveBeenLastCalledWith(false);
      const stoppedAt = playhead.get();
      expect(stoppedAt).toBeGreaterThan(5);
      expect(stoppedAt).toBeLessThanOrEqual(5.5);
      step(250);
      expect(playhead.get()).toBe(stoppedAt);
      // It rebuffers to the start buffer, not to the next chunk.
      loadedTo = stoppedAt + 2;
      step(250);
      expect(compositor.setPlaying).toHaveBeenLastCalledWith(false);
      loadedTo = stoppedAt + 5.5;
      step(250);
      expect(compositor.setPlaying).toHaveBeenLastCalledWith(true);
      step(250);
      expect(playhead.get()).toBeCloseTo(stoppedAt + 0.25, 5);
    } finally {
      vi.restoreAllMocks();
    }
  });

  it("leaves the waiting video alone while the picture holds the clock, and rebuffers after a long hold instead of standing there (#3507)", async () => {
    const { step } = drive();
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    try {
      const playhead = createPlayhead();
      const { compositor, play } = mount(plan(), playhead);
      let waits = false;
      Object.assign(compositor, { pictureWaits: () => waits, holds: () => true });
      await settle();
      Object.defineProperty(screen.getByTestId("video.editor.voice"), "readyState", { configurable: true, value: 4 });
      play(plan());
      await settle();
      step(250);
      expect(compositor.setPlaying).toHaveBeenLastCalledWith(true);
      step(250);
      const at = playhead.get();
      // Its range is loaded (the gate holds), yet the video on screen cannot show its frame: the stall Sam saw.
      waits = true;
      compositor.render.mockClear();
      compositor.setPlaying.mockClear();
      // Each step lets the draw in flight finish (one frame drawn at a time).
      for (let i = 0; i < 4; i++) {
        step(250);
        await settle();
      }
      expect(playhead.get()).toBe(at);
      // No drive of the waiting video within the hold: each one showed repeated frames at the boundary.
      expect(compositor.render).not.toHaveBeenCalled();
      expect(compositor.setPlaying).not.toHaveBeenCalled();
      // Still standing past PICTURE_HOLD_MAX_MS: a stop and a new start, as Stop then Play did by hand.
      for (let i = 0; i < PICTURE_HOLD_MAX_MS / 250; i++) step(250);
      expect(compositor.setPlaying).toHaveBeenCalledWith(false);
      expect(warn).toHaveBeenCalledWith(expect.stringContaining("rebuffering"));
      // The stage says it buffers, and keeps saying it on every gate tick while the picture still cannot show its
      // frame: its range is loaded, so the gate alone would clear the chip and blink it (UX round 1, B1).
      for (let i = 0; i < 4; i++) {
        step(250);
        await settle();
        expect(screen.getByTestId("video.editor.mediaLoading").textContent).toContain("Buffering");
      }
      expect(playhead.get()).toBe(at);
      // The page drove it again: the picture shows its frame, and playback goes on from where it stood.
      waits = false;
      step(250);
      step(250);
      await settle();
      expect(compositor.setPlaying).toHaveBeenLastCalledWith(true);
      expect(playhead.get()).toBeGreaterThan(at);
      // Once the playhead moves again, the chip goes away.
      expect(screen.queryByTestId("video.editor.mediaLoading")).toBeNull();
    } finally {
      warn.mockRestore();
      vi.useRealTimers();
      vi.restoreAllMocks();
    }
  });

  it("plays on past a boundary hold that never clears, with every source loaded (#3507 reopen, film 83ecc30d)", async () => {
    const { step } = drive();
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    try {
      const playhead = createPlayhead();
      const { compositor, play } = mount(plan(), playhead);
      // The page answers a hold for good at the boundary: its picture waits, its gate never holds, whatever loads.
      let stuck = false;
      Object.assign(compositor, { pictureWaits: () => stuck, holds: () => !stuck });
      await settle();
      Object.defineProperty(screen.getByTestId("video.editor.voice"), "readyState", { configurable: true, value: 4 });
      play(plan());
      await settle();
      step(250);
      expect(compositor.setPlaying).toHaveBeenLastCalledWith(true);
      step(250);
      expect(playhead.get()).toBeGreaterThan(0);
      stuck = true;
      // The gate reads the boundary: the clock stops where it is.
      step(250);
      await settle();
      const at = playhead.get();
      compositor.setPlaying.mockClear();
      // The gate's wait: the clock stands and the stage says Buffering, up to STAND_MAX_MS.
      for (let i = 0; i < (STAND_MAX_MS - 500) / 250; i++) {
        step(250);
        await settle();
      }
      expect(playhead.get()).toBe(at);
      expect(screen.getByTestId("video.editor.mediaLoading").textContent).toContain("Buffering");
      // Past STAND_MAX_MS it plays on from where it stood, never standing there for good.
      for (let i = 0; i < 4; i++) {
        step(250);
        await settle();
      }
      expect(warn).toHaveBeenCalledWith(expect.stringContaining("playing on"));
      expect(compositor.setPlaying).toHaveBeenLastCalledWith(true);
      step(250);
      step(250);
      await settle();
      expect(playhead.get()).toBeGreaterThan(at);
      expect(screen.queryByTestId("video.editor.mediaLoading")).toBeNull();
    } finally {
      warn.mockRestore();
      vi.useRealTimers();
      vi.restoreAllMocks();
    }
  });

  it("loads only the narrations of the read-ahead window, and moves it with the playhead", async () => {
    const playhead = createPlayhead();
    const base = plan();
    const far = { ...base.narration[0], scene_id: "s2", start: 90, seconds: 3, key: "said-2", audio_url: "/voice/m?t=1" };
    const film: VideoPreview = { ...base, duration: 100, document: { ...base.document!, duration: 100, frames: 3000 }, narration: [base.narration[0], far] };
    mount(film, playhead);
    await settle();
    const [near, later] = screen.getAllByTestId("video.editor.voice") as HTMLAudioElement[];
    expect(near.getAttribute("preload")).toBe("auto");
    expect(later.getAttribute("preload")).toBe("none");
    act(() => playhead.set(70));
    expect(later.getAttribute("preload")).toBe("auto");
    expect(near.getAttribute("preload")).toBe("none");
  });

  it("draws how far every source holds past the playhead on the scrubber while playing", async () => {
    const { step } = drive();
    try {
      const playhead = createPlayhead();
      const buffered = createSkim();
      const compositor = fakeCompositor();
      const holds = vi.fn((t: number, ahead: number) => t + ahead <= 3);
      const view = renderWithProviders(
        <>
          <PreviewStage
            preview={plan()}
            playhead={playhead}
            transport={{ ...TRANSPORT, playing: true }}
            onTransport={() => {}}
            stateLabel={() => "Being made"}
            previewing={false}
            stageRef={{ current: null }}
            buffered={buffered}
          />
          <Transport preview={plan()} playhead={playhead} transport={TRANSPORT} onTransport={() => {}} onFullscreen={() => {}} buffered={buffered} />
        </>,
      );
      const frame = view.container.querySelector("iframe") as HTMLIFrameElement;
      Object.defineProperty(frame, "contentWindow", { value: { __xtm: { ...compositor, holds } } });
      fireEvent.load(frame);
      await settle();
      Object.defineProperty(screen.getByTestId("video.editor.voice"), "readyState", { configurable: true, value: 4 });
      step(250);
      // Two of the probes hold (1 s and 2 s), the 5 s one does not.
      expect(buffered.get()).toBe(2);
      expect(screen.getByTestId("video.editor.buffered")).toBeTruthy();
    } finally {
      vi.useRealTimers();
      vi.restoreAllMocks();
    }
  });

  it("sends a bed to a seek target it has not loaded while the picture plays on, and it joins there once it holds (#3507)", async () => {
    let now = 0;
    const frames: FrameRequestCallback[] = [];
    vi.spyOn(performance, "now").mockImplementation(() => now);
    vi.spyOn(window, "requestAnimationFrame").mockImplementation((callback) => frames.push(callback));
    vi.spyOn(window, "cancelAnimationFrame").mockImplementation(() => undefined);
    vi.spyOn(HTMLMediaElement.prototype, "play").mockResolvedValue(undefined);
    vi.spyOn(HTMLMediaElement.prototype, "pause").mockReturnValue(undefined);
    const step = (ms: number) =>
      act(() => {
        now += ms;
        for (const callback of frames.splice(0)) callback(now);
      });
    const ranges = (...spans: [number, number][]) => ({
      length: spans.length,
      start: (i: number) => spans[i][0],
      end: (i: number) => spans[i][1],
    });
    try {
      const playhead = createPlayhead();
      const { compositor, play } = mount(plan({ music: bed("1") }), playhead);
      await settle();
      const music = screen.getByTestId("video.editor.music") as HTMLAudioElement;
      Object.defineProperty(screen.getByTestId("video.editor.voice"), "readyState", { configurable: true, value: 4 });
      Object.defineProperty(music, "duration", { configurable: true, value: 60 });
      // Ready at its start, the first seconds loaded only.
      let loaded = ranges([0, 2.5]);
      let ready = 4;
      Object.defineProperty(music, "readyState", { configurable: true, get: () => ready });
      Object.defineProperty(music, "buffered", { configurable: true, get: () => loaded });
      play(plan({ music: bed("1") }));
      await settle();
      step(250);
      expect(compositor.setPlaying).toHaveBeenLastCalledWith(true);
      // A seek to 3 s, a part the bed has not loaded: the picture plays on, the bed is sent there to ask for it.
      ready = 1;
      act(() => playhead.set(3));
      step(250);
      expect(compositor.setPlaying).toHaveBeenLastCalledWith(true);
      expect(music.currentTime).toBeCloseTo(3, 5);
      expect(screen.getByTestId("video.editor.musicLoading")).toBeTruthy();
      step(250);
      expect(playhead.get()).toBeCloseTo(3.25, 5);
      // Loaded there: the chip goes and the bed follows the playhead.
      loaded = ranges([0, 2.5], [2.9, 10]);
      ready = 4;
      step(250);
      expect(compositor.setPlaying).toHaveBeenLastCalledWith(true);
      expect(screen.queryByTestId("video.editor.musicLoading")).toBeNull();
      expect(Math.abs(music.currentTime - playhead.get())).toBeLessThan(0.3);
    } finally {
      vi.restoreAllMocks();
    }
  });

  describe("the one soundtrack (#3507)", () => {
    const track = (state: "ready" | "making" | "failed", token = "1"): VideoPreviewSoundtrack => ({
      url: `/soundtrack/tok-${token}`,
      key: "mix-1",
      state,
      error: null,
    });
    const withTrack = (state: "ready" | "making" | "failed", token = "1"): VideoPreview => ({
      ...plan({ token, music: bed(token) }),
      soundtrack: track(state, token),
    });

    it("plays the separate bed and narrations while the soundtrack is being mixed", async () => {
      mount(withTrack("making"));
      await settle();
      expect(screen.queryByTestId("video.editor.soundtrack")).toBeNull();
      expect(screen.getByTestId("video.editor.music")).toBeTruthy();
      expect(screen.getByTestId("video.editor.voice")).toBeTruthy();
    });

    it("hands every sound to the soundtrack once it can play, and back to the separate ones when it stops answering", async () => {
      const { onSourceLost } = mount(withTrack("ready"));
      await settle();
      const sound = screen.getByTestId("video.editor.soundtrack") as HTMLAudioElement;
      expect(sound.getAttribute("src")).toBe("/soundtrack/tok-1");
      // Loading: the separate sounds stay until it can play.
      expect(screen.getByTestId("video.editor.music")).toBeTruthy();
      fireEvent.canPlay(sound);
      expect(screen.queryByTestId("video.editor.music")).toBeNull();
      expect(screen.queryByTestId("video.editor.voice")).toBeNull();
      // Its token ran out: the separate sounds are back at once, and a new plan is asked for.
      fireEvent.error(sound);
      expect(screen.getByTestId("video.editor.music")).toBeTruthy();
      expect(screen.getByTestId("video.editor.voice")).toBeTruthy();
      expect(onSourceLost).toHaveBeenCalledTimes(1);
    });

    it("keeps the soundtrack's URL across newer tokens of the same mix", async () => {
      const { update } = mount(withTrack("ready"));
      await settle();
      update(withTrack("ready", "2"));
      expect(screen.getByTestId("video.editor.soundtrack").getAttribute("src")).toBe("/soundtrack/tok-1");
    });

    it("plays the soundtrack alone at the playhead, never pulling its speed", async () => {
      const clock = drive();
      try {
        const playhead = createPlayhead();
        const { compositor, play } = mount(withTrack("ready"), playhead);
        await settle();
        const sound = screen.getByTestId("video.editor.soundtrack") as HTMLAudioElement;
        Object.defineProperty(sound, "readyState", { configurable: true, value: 4 });
        fireEvent.canPlay(sound);
        const played = vi.mocked(HTMLMediaElement.prototype.play);
        play(withTrack("ready"));
        await settle();
        clock.step(16);
        expect(compositor.setPlaying).toHaveBeenLastCalledWith(true);
        clock.step(500);
        expect(played.mock.contexts).toContain(sound);
        expect(sound.playbackRate).toBe(1);
        expect(Math.abs(sound.currentTime - playhead.get())).toBeLessThan(0.3);
      } finally {
        vi.useRealTimers();
        vi.restoreAllMocks();
      }
    });
  });

  it("asks for a new plan when the compositor loses a source", async () => {
    const { compositor, onSourceLost } = mount(plan());
    await settle();
    expect(compositor.onSourceLost).toHaveBeenCalledWith(expect.any(Function));
    compositor.lose();
    expect(onSourceLost).toHaveBeenCalledTimes(1);
  });
});
