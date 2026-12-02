// The stage comes through the editor's plans untouched: a plan that
// changes nothing is not loaded again, a sound keeps the URL it plays until it
// stops answering, and a source that stops answering asks for a new plan.

import { act, fireEvent, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { renderWithProviders } from "@/testing/providers";
import type { VideoPreview, VideoPreviewMusic } from "@/types";

import { PreviewStage, type TransportState } from "./PreviewStage";
import { createPlayhead } from "./playhead";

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
    clock: vi.fn((): number | null => null),
    holds: vi.fn((_t: number, _ahead: number) => true),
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

  it("lays the approximate badge and the update chip out in one row, never one over the other", async () => {
    mount(plan({ approximate: true }), createPlayhead(), true);
    await settle();
    const row = screen.getByTestId("video.editor.stageChips");
    expect(within(row).getByTestId("video.editor.insertsApproximate").textContent).toContain("Preview approximate: insert compositing");
    expect(within(row).getByText("Updating the preview")).toBeTruthy();
  });

  // The animation frames and the clock are the test's; the media load when the test says so.
  function clockAndMedia() {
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
        for (const callback of frames.splice(0)) callback(now);
      });
    const loaded = (media: HTMLMediaElement, state = 4) => Object.defineProperty(media, "readyState", { configurable: true, value: state });
    return { played, step, loaded };
  }

  it("plays nothing before the music and the voice are loaded, and says it is loading", async () => {
    const { played, step, loaded } = clockAndMedia();
    try {
      const playhead = createPlayhead();
      const { compositor, play } = mount(plan({ music: bed("1") }), playhead);
      await settle();
      const music = screen.getByTestId("video.editor.music") as HTMLAudioElement;
      const voice = screen.getByTestId("video.editor.voice") as HTMLAudioElement;
      // Cold cache: nothing has data yet when Play is pressed.
      play(plan({ music: bed("1") }));
      await settle();
      step(500);
      expect(compositor.setPlaying).not.toHaveBeenCalledWith(true);
      expect(playhead.get()).toBe(0);
      expect(played).not.toHaveBeenCalled();
      expect(screen.getByTestId("video.editor.buffering").textContent).toContain("Loading the picture and sound");
      // The music alone is not enough: the voice of the next seconds is still loading.
      loaded(music);
      step(500);
      expect(compositor.setPlaying).not.toHaveBeenCalledWith(true);
      // Both loaded: the picture, the voice and the music start together, from the first frame.
      loaded(voice);
      step(16);
      expect(compositor.setPlaying).toHaveBeenCalledWith(true);
      expect(played).toHaveBeenCalled();
      expect(music.currentTime).toBe(0);
      expect(screen.queryByTestId("video.editor.buffering")).toBeNull();
      step(500);
      expect(playhead.get()).toBeCloseTo(0.5, 5);
    } finally {
      vi.restoreAllMocks();
    }
  });

  it("waits for the footage of the next seconds, and again when what plays next is not loaded", async () => {
    const { step, loaded } = clockAndMedia();
    try {
      const playhead = createPlayhead();
      const { compositor, play } = mount(plan(), playhead);
      let footage = false;
      compositor.holds.mockImplementation(() => footage);
      await settle();
      loaded(screen.getByTestId("video.editor.voice") as HTMLAudioElement);
      play(plan());
      await settle();
      step(300);
      expect(compositor.setPlaying).not.toHaveBeenCalledWith(true);
      expect(compositor.holds).toHaveBeenCalledWith(0, 4);
      footage = true;
      step(16);
      expect(compositor.setPlaying).toHaveBeenLastCalledWith(true);
      step(400);
      // The connection slows down: the next second is not there, so the preview stops where it is.
      footage = false;
      step(16);
      expect(compositor.setPlaying).toHaveBeenLastCalledWith(false);
      const held = playhead.get();
      step(500);
      expect(playhead.get()).toBe(held);
      footage = true;
      step(16);
      expect(compositor.setPlaying).toHaveBeenLastCalledWith(true);
    } finally {
      vi.restoreAllMocks();
    }
  });

  it("follows the picture's own time, not the wall clock", async () => {
    const { step, loaded } = clockAndMedia();
    try {
      const playhead = createPlayhead();
      const { compositor, play } = mount(plan(), playhead);
      let shown: number | null = null;
      compositor.clock.mockImplementation(() => shown);
      await settle();
      const voice = screen.getByTestId("video.editor.voice") as HTMLAudioElement;
      loaded(voice);
      play(plan());
      await settle();
      step(16);
      expect(compositor.setPlaying).toHaveBeenCalledWith(true);
      // The video stalled a moment: a second of wall time, a third of a second of picture.
      shown = 0.33;
      step(1000);
      expect(playhead.get()).toBeCloseTo(0.33, 5);
      // The voice is put back where the picture is.
      expect(voice.currentTime).toBeCloseTo(0.33, 5);
      expect(voice.playbackRate).toBe(1);
      // A drift under the re-seek threshold (120 ms) is closed by speed, never by a seek: jitter never clicks.
      shown = 0.45;
      step(16);
      expect(voice.currentTime).toBeCloseTo(0.33, 5);
      expect(voice.playbackRate).toBeCloseTo(1.05, 5);
      // Back within 80 ms: the transport's own speed.
      voice.currentTime = 0.44;
      shown = 0.47;
      step(16);
      expect(voice.currentTime).toBeCloseTo(0.44, 5);
      expect(voice.playbackRate).toBe(1);
    } finally {
      vi.restoreAllMocks();
    }
  });

  it("plays without a source that never loads, and says so when the music fails", async () => {
    const { step } = clockAndMedia();
    try {
      const { compositor, play } = mount(plan({ music: bed("1") }));
      await settle();
      play(plan({ music: bed("1") }));
      await settle();
      step(16);
      // Past the longest wait, the picture plays on its own; the sound joins once it can.
      step(12001);
      expect(compositor.setPlaying).toHaveBeenCalledWith(true);
      fireEvent.error(screen.getByTestId("video.editor.music"));
      expect(screen.getByTestId("video.editor.musicFailed").textContent).toContain("The music could not be loaded");
    } finally {
      vi.restoreAllMocks();
    }
  });

  it("keeps playing past the longest wait when a stalled source never loads, and waits again after a seek", async () => {
    const { step } = clockAndMedia();
    try {
      const playhead = createPlayhead();
      const { compositor, play } = mount(plan(), playhead);
      // A stalled request: the footage and the voice never load and never fail.
      compositor.holds.mockImplementation(() => false);
      await settle();
      play(plan());
      await settle();
      step(16);
      step(12001);
      expect(compositor.setPlaying).toHaveBeenLastCalledWith(true);
      // The running gate does not take the given-up sources back: the playhead moves on.
      step(500);
      step(500);
      expect(compositor.setPlaying).toHaveBeenLastCalledWith(true);
      expect(playhead.get()).toBeGreaterThan(0.9);
      // Played without, never silently: each source left out is named on the stage.
      expect(screen.getByTestId("video.editor.pictureFailed").textContent).toContain("The picture could not be loaded");
      expect(screen.getByTestId("video.editor.voiceFailed").textContent).toContain("A voice-over could not be loaded");
      // A seek is a new start: what plays from there is waited for again.
      playhead.set(3);
      step(16);
      expect(compositor.setPlaying).toHaveBeenLastCalledWith(false);
      expect(screen.queryByTestId("video.editor.buffering")).toBeNull();
      expect(screen.queryByTestId("video.editor.pictureFailed")).toBeNull();
      step(500);
      expect(screen.getByTestId("video.editor.buffering")).toBeTruthy();
      expect(playhead.get()).toBe(3);
    } finally {
      vi.restoreAllMocks();
    }
  });

  it("asks for a new plan when the compositor loses a source", async () => {
    const { compositor, onSourceLost } = mount(plan());
    await settle();
    expect(compositor.onSourceLost).toHaveBeenCalledWith(expect.any(Function));
    compositor.lose();
    expect(onSourceLost).toHaveBeenCalledTimes(1);
  });
});
