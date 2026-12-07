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
 * The editor's stage and its transport: the video as it will render,
 * without rendering it.
 *
 * The frame is the render's own compositor page (`GET
 * /video-studio/preview-page`, the page the worker drives in headless
 * Chromium), handed the preview document (`window.__xtm.load`) and asked for
 * the frame under the playhead (`render`). In preview mode it plays the
 * recordings and clips from `<video>` elements on confined media URLs: paused,
 * every frame is exact; playing, the videos run at the time map's rate. The
 * music bed plays here, beside it: the bed the render prepares, at its
 * level, lowered under the narration by the render's own envelope. Each spoken
 * narration plays from its start, from the render's own voice cache; one
 * not spoken yet shows its captions, paced, until the preview has spoken it.
 *
 * The editor plans the preview again every few seconds while a shot is being
 * made: a plan that changes nothing is not loaded, the compositor
 * keeps what it shows across the ones that do, the playing loop runs through
 * them, and the music and the narrations keep the URL they play until it
 * stops answering - a newer token of the same sound reloads nothing. A source
 * that stops answering asks the editor for a new plan (`onSourceLost`). An edit's plan says the stage is
 * being updated only once it lasts: one that answers at once flashes nothing.
 * Paused, the stage draws the time the pointer skims in the timeline over a
 * figure's scene (`skim`): the figure's build plays under the pointer.
 * A scene whose keyed or tracked screen insert is shown without its build
 * (`preview_inserts_approximate`) is drawn unlike the render - the source mapped
 * on the quad, no key, no matte, no tracking - and the stage says so while the
 * playhead is on it, instead of passing that picture as the render's.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ChevronFirst,
  ChevronLast,
  Maximize,
  Pause,
  Play,
  Repeat,
  SkipBack,
  SkipForward,
  StepBack,
  StepForward,
  Volume2,
  VolumeX,
} from "lucide-react";

import { STUDIO_STAGE_BACKDROP } from "@/components/studio/StudioChrome";
import { Button } from "@/components/ui/button";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Tip } from "@/components/ui/tooltip";
import { useFormatter } from "@/i18n";
import { withBasePath } from "@/lib/base-path";
import { cn } from "@/lib/utils";
import type { VideoPreview, VideoPreviewDocument, VideoPreviewState } from "@/types";

import {
  bedBackoff,
  bedFailed,
  bedSource,
  cueMoves,
  DEFAULT_START_LATENCY_S,
  duckGainAt,
  followStep,
  formatTimecode,
  mediaHolds,
  nextStartLatency,
  sameBedLoad as same,
  sceneJump,
  soundStartAt,
  spokenOffsets,
  takeCueAt,
  takeSpan,
  type BedSlot,
} from "./video-editor-model";
import { createSkim, usePlayheadTime, useSkimTime, type Playhead, type Skim } from "./playhead";
import { useOneStream } from "./one-stream";
import { Chip, Icon, Spinner } from "@filigran/design-system";

/** No buffered range: a store that never holds a time. */
const NO_BUFFER = createSkim();
const PREVIEW_PAGE = withBasePath("/api/v1/video-studio/preview-page");
const PLAYBACK_RATES = ["0.5", "1", "1.5", "2"] as const;
/**
 * Output seconds every source must hold before Play starts, or before playback resumes after a stall: a video
 * player's start buffer. Long enough that a link slower than the media stalls seldom, rebuffering to it once,
 * never at every chunk; short enough that Play answers in a few seconds.
 */
const START_AHEAD_S = 5;
/** Playing stalls only when a source lacks the next output seconds this short (its buffer ran dry). */
const STARVED_AHEAD_S = 0.25;
/** The read-ahead: the narrations within this many output seconds of the playhead load (the compositor page reads the picture's ahead the same way). */
const READ_AHEAD_S = 30;
/** The steps the buffered range on the scrubber is measured at, in output seconds past the playhead. */
const BUFFER_PROBES_S = [1, 2, 5, 10, 20, READ_AHEAD_S] as const;
/** How often the buffered range is measured, playing. */
const BUFFER_EVERY_MS = 1000;
/** The coarse step of the read-ahead's start: the narrations' preload changes once per step, not every frame. */
const AHEAD_STEP_S = 10;
/** How often the load gate reads the sources: a few times a second, never every frame. */
const GATE_EVERY_MS = 250;
/** How far a waiting sound may stand from the playhead before the gate sends it there (the followers' seek gap). */
const CUE_GAP_S = 0.5;
/** How long a sound sent to a target whose range is still missing waits before the gate sends it there again. */
const CUE_RETRY_MS = 2000;
/** How long a sound just started or moved is left to settle before its gap to the playhead is read again. */
const SOUND_SETTLE_MS = 400;
/** How far ahead of its line a narration not speaking yet is put at its first take second, paused. */
const VOICE_PRIME_S = 1;
/**
 * How long the picture may hold the clock (a video on screen that cannot show its frame yet) before the hold becomes a
 * rebuffer: the clock stops, the stage says Buffering, and playback goes on once every source holds START_AHEAD_S
 * again (#3507: a take that never got its data held the clock at a scene boundary until Play was pressed again).
 */
export const PICTURE_HOLD_MAX_MS = 3000;
/**
 * How long a started playback may stand still, whatever holds it (the load gate, a picture hold, rebuffers in a row),
 * before it plays on: the clock runs, and the gate stops it again only once every source has held its range. A hold
 * on a source nothing loads any more never ends by itself (#3507 reopen, film 83ecc30d: Buffering for good at 2:28.1
 * with every video of the page loaded and nothing in flight); a stand is a stall, never a dead end.
 */
export const STAND_MAX_MS = 10000;

/** What the compositor page installs (`compositor_page.PAGE_JS`). */
interface Compositor {
  load(doc: VideoPreviewDocument): Promise<boolean>;
  render(index: number): Promise<boolean>;
  setPlaying(playing: boolean): void;
  /** Whether the recordings and clips of output seconds `t` to `t + ahead` are loaded. */
  holds?(t: number, ahead: number): boolean;
  /** Playing: the output time the picture on screen shows, read off its video; null where none plays. */
  clock?(): number | null;
  /** Playing: whether a video the screen shows cannot show its frame yet (seeking, or no data there). */
  pictureWaits?(): boolean;
  setMuted(muted: boolean): void;
  /** The transport's speed: the page's videos play at their time map's rate times it. */
  setRate?(rate: number): void;
  onSourceLost?(listener: (() => void) | null): void;
}

interface HeldUrl {
  url: string;
  lost: boolean;
}

export interface TransportState {
  playing: boolean;
  rate: number;
  loop: boolean;
  muted: boolean;
}

export function PreviewStage({
  preview,
  playhead,
  skim,
  transport,
  onTransport,
  stateLabel,
  previewing,
  stageRef,
  onSourceLost,
  buffered,
}: {
  preview: VideoPreview | null;
  playhead: Playhead;
  /** While paused, a time skimmed in the timeline is drawn instead of the playhead's (a figure's build). */
  skim?: Skim;
  transport: TransportState;
  onTransport: (patch: Partial<TransportState>) => void;
  /** The words of a scene shown without its media (a slide, a recording or a shot being made). */
  stateLabel: (state: VideoPreviewState) => string;
  previewing: boolean;
  /** The element fullscreen shows. */
  stageRef: React.RefObject<HTMLDivElement | null>;
  /** A media URL stopped answering (an expired token, a replaced file): a new plan brings a fresh one. */
  onSourceLost?: () => void;
  /** Playing: the output time every source holds up to, unbroken from the playhead (the scrubber draws it). */
  buffered?: Skim;
}) {
  const { t_i18n } = useFormatter();
  const frameRef = useRef<HTMLIFrameElement>(null);
  const boxRef = useRef<HTMLDivElement>(null);
  const voiceRefs = useRef(new Map<string, HTMLAudioElement>());
  const lostRef = useRef(onSourceLost);
  lostRef.current = onSourceLost;

  // Each sound keeps the URL it plays until it stops answering; then the newest one plan brought, which the
  // editor keeps fresh (a quiet plan every few minutes, and one at once when a source is lost).
  const held = useRef(new Map<string, HeldUrl>());
  const [, setLostTick] = useState(0);
  const hold = (key: string | null | undefined, url: string | null | undefined): string | undefined => {
    if (!url) return undefined;
    const id = key || url;
    const current = held.current.get(id);
    if (current && (!current.lost || current.url === url)) return current.url;
    held.current.set(id, { url, lost: false });
    return url;
  };
  const lose = useCallback((url: string) => {
    let known = false;
    for (const entry of held.current.values()) {
      if (entry.url === url && !entry.lost) {
        entry.lost = true;
        known = true;
      }
    }
    if (!known) return false;
    setLostTick((n) => n + 1);
    lostRef.current?.();
    return true;
  }, []);

  const spoken = useMemo(() => (preview?.narration ?? []).filter((line) => line.state === "ready" && !!line.audio_url), [preview?.narration]);
  // Read by the playing loop: a preview that lands while playing (a narration just spoken) changes no clock.
  const spokenRef = useRef(spoken);
  spokenRef.current = spoken;
  const voiceLevel = Math.min(1, Math.max(0, preview?.voice?.volume ?? 1));
  const voiceLevelRef = useRef(voiceLevel);
  voiceLevelRef.current = voiceLevel;
  const music = preview?.music?.url ? preview.music : null;
  const musicUrl = hold(music?.key, music?.url);
  const musicKey = music ? music.key || music.url : null;
  const musicRef = useRef(music);
  musicRef.current = music;
  // The narrations and the bed mixed as one track (#3507): once its element can play, it is the one sound the stage
  // plays, followed to the playhead as a single element, and the separate bed and narrations leave the page, so no
  // scene boundary hands the voice to another element. While it is being mixed, when it failed, and again if it stops
  // answering, the separate elements play as before.
  const track = preview?.soundtrack?.state === "ready" && preview.soundtrack.url ? preview.soundtrack : null;
  const trackUrl = hold(track?.key, track?.url);
  const [trackOn, setTrackOn] = useState<string | null>(null);
  const trackNode = useRef<HTMLAudioElement | null>(null);
  const trackLive = !!trackUrl && trackOn === trackUrl;
  const trackLiveRef = useRef(trackLive);
  trackLiveRef.current = trackLive;
  // The bed playing and, while a new one (a save that changed its length) loads beside it, the next one: the next
  // takes over at the playhead once it can play, so the music never stops for a save. A bed that fails is loaded
  // again after its backoff (BED_RETRY_MS) under a fresh URL, then every BED_RETRY_EVERY_MS: never failed for good.
  const [bed, setBed] = useState<BedSlot | null>(null);
  const [nextBed, setNextBed] = useState<BedSlot | null>(null);
  const bedRef = useRef(bed);
  bedRef.current = bed;
  const nextBedRef = useRef(nextBed);
  nextBedRef.current = nextBed;
  useEffect(() => {
    if (!musicUrl || !musicKey) {
      setBed(null);
      setNextBed(null);
      return;
    }
    const fresh: BedSlot = { key: musicKey, url: musicUrl, phase: "loading", failures: 0, tries: 0 };
    // The same bed under a newer URL (a token renewed after a loss) loads that URL from the start.
    const renewed = (slot: BedSlot): BedSlot => (slot.url === musicUrl ? slot : { ...fresh, failures: slot.failures });
    setBed((current) => {
      if (current?.key === musicKey) return renewed(current);
      // Another bed: it loads beside one that plays; it replaces at once one that does not play.
      return current?.phase === "ready" ? current : fresh;
    });
    setNextBed((next) => {
      if (next?.key === musicKey) return renewed(next);
      const playing = bedRef.current;
      return playing && playing.key !== musicKey && playing.phase === "ready" ? fresh : null;
    });
  }, [musicKey, musicUrl]);
  // The bed elements by their URL: the playing loop reads the one of the bed playing.
  const bedNodes = useRef(new Map<string, HTMLAudioElement>());
  const currentBed = useCallback(() => (bedRef.current ? (bedNodes.current.get(bedRef.current.url) ?? null) : null), []);
  // Load the bed again now (Play, a seek, Retry): a failed one starts its waits over.
  const retryBed = useCallback(() => {
    setBed((current) =>
      current && (current.phase === "failed" || current.phase === "retrying")
        ? { ...current, phase: "loading", failures: 0, tries: current.tries + 1 }
        : current,
    );
  }, []);
  const retryBedRef = useRef(retryBed);
  retryBedRef.current = retryBed;
  // The next bed takes over: the playing loop sees another element and sends it to the playhead.
  const promote = useCallback(() => {
    const next = nextBedRef.current;
    if (!next) return;
    setBed({ ...next, phase: "ready", failures: 0 });
    setNextBed(null);
  }, []);
  const pendingBed = useCallback(
    () => (nextBedRef.current?.phase === "ready" ? (bedNodes.current.get(nextBedRef.current.url) ?? null) : null),
    [],
  );
  // A bed that can play: the one playing is ready. The next one takes over at once while paused; playing, the loop
  // hands over once it holds the music under the playhead, so the swap never stops the preview.
  const bedCanPlay = useCallback(
    (slot: BedSlot) => {
      if (same(bedRef.current, slot)) {
        setBed((current) => (current && same(current, slot) ? { ...current, phase: "ready", failures: 0 } : current));
      } else if (same(nextBedRef.current, slot)) {
        if (!playingRef.current) promote();
        else setNextBed((current) => (current && same(current, slot) ? { ...current, phase: "ready", failures: 0 } : current));
      }
    },
    [promote],
  );
  // A bed that failed is loaded again after its backoff, and a fresh plan is asked for (a new URL once its token
  // window moves on).
  const bedError = useCallback(
    (slot: BedSlot) => {
      setBed((current) => (current && same(current, slot) ? bedFailed(current) : current));
      setNextBed((current) => (current && same(current, slot) ? bedFailed(current) : current));
      if (!lose(slot.url)) lostRef.current?.();
    },
    [lose],
  );
  // A failed load is tried again after its backoff, as long as the editor is open.
  useEffect(() => {
    if (!bed || (bed.phase !== "retrying" && bed.phase !== "failed")) return;
    const timer = window.setTimeout(
      () =>
        setBed((current) =>
          current && current.url === bed.url && current.tries === bed.tries && current.phase === bed.phase
            ? { ...current, phase: current.phase === "failed" ? "recovering" : "loading", tries: current.tries + 1 }
            : current,
        ),
      bedBackoff(bed.failures),
    );
    return () => window.clearTimeout(timer);
  }, [bed]);
  useEffect(() => {
    if (!nextBed || (nextBed.phase !== "retrying" && nextBed.phase !== "failed")) return;
    const timer = window.setTimeout(
      () =>
        setNextBed((current) =>
          current && current.url === nextBed.url && current.tries === nextBed.tries && current.phase === nextBed.phase
            ? { ...current, phase: current.phase === "failed" ? "recovering" : "loading", tries: current.tries + 1 }
            : current,
        ),
      bedBackoff(nextBed.failures),
    );
    return () => window.clearTimeout(timer);
  }, [nextBed]);
  const bedStatus = bed?.phase ?? null;
  const bedStatusRef = useRef(bedStatus);
  bedStatusRef.current = bedStatus;
  const [compositor, setCompositor] = useState<Compositor | null>(null);
  const [loaded, setLoaded] = useState<VideoPreviewDocument | null>(null);
  const loadedRef = useRef(loaded);
  loadedRef.current = loaded;
  const [scale, setScale] = useState(0.4);
  const doc = preview?.document ?? null;
  const width = doc?.width ?? 1920;
  const height = doc?.height ?? 1080;
  const labelRef = useRef(stateLabel);
  labelRef.current = stateLabel;

  const attach = useCallback(() => {
    const win = frameRef.current?.contentWindow as (Window & { __xtm?: Compositor }) | null;
    if (win?.__xtm) setCompositor(win.__xtm);
  }, []);

  // The stage fits its box, whatever the format.
  useEffect(() => {
    const el = boxRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const fit = () => setScale(Math.max(0.05, Math.min((el.clientWidth - 24) / width, (el.clientHeight - 24) / height)));
    const observer = new ResizeObserver(fit);
    observer.observe(el);
    fit();
    return () => observer.disconnect();
  }, [width, height]);

  // Each new document goes into the frame, its placeholders worded here; one that changes nothing does not.
  const requested = useRef<{ compositor: Compositor | null; json: string; seq: number }>({ compositor: null, json: "", seq: 0 });
  useEffect(() => {
    if (!compositor || !doc) return;
    const worded: VideoPreviewDocument = {
      ...doc,
      scenes: doc.scenes.map((scene) =>
        scene.preview_state ? { ...scene, preview_label: labelRef.current(scene.preview_state) } : scene,
      ),
    };
    const json = JSON.stringify(worded);
    if (requested.current.compositor === compositor && requested.current.json === json) return;
    const seq = requested.current.seq + 1;
    requested.current = { compositor, json, seq };
    void compositor.load(worded).then(
      () => {
        if (requested.current.seq !== seq) return;
        if (playhead.get() > doc.duration) playhead.set(doc.duration);
        setLoaded(doc);
      },
      () => {
        // Not loaded: the same plan, asked again, is tried again.
        if (requested.current.seq === seq) requested.current = { ...requested.current, json: "" };
      },
    );
  }, [compositor, doc, playhead]);

  useEffect(() => {
    if (!compositor?.onSourceLost) return;
    compositor.onSourceLost(() => lostRef.current?.());
    return () => compositor.onSourceLost?.(null);
  }, [compositor]);

  // One frame drawn at a time; the newest asked waits, the ones in between are skipped.
  const drawing = useRef(false);
  const queued = useRef<number | null>(null);
  const draw = useCallback(
    (index: number) => {
      if (!compositor) return;
      if (drawing.current) {
        queued.current = index;
        return;
      }
      drawing.current = true;
      void compositor
        .render(index)
        .catch(() => false)
        .finally(() => {
          drawing.current = false;
          const next = queued.current;
          queued.current = null;
          if (next !== null) draw(next);
        });
    },
    [compositor],
  );
  const playingRef = useRef(transport.playing);
  playingRef.current = transport.playing;
  // The frame under the playhead drawn again with no move of it: the playing loop asks it while the clock stands, so
  // the page drives a video that waits there again (its play, its seek) instead of leaving it as it was.
  const repaintRef = useRef<(() => void) | null>(null);
  useEffect(() => {
    if (!loaded) return;
    const paint = () => {
      const skimmed = playingRef.current ? null : (skim?.get() ?? null);
      draw(Math.max(0, Math.min(loaded.frames - 1, Math.round((skimmed ?? playhead.get()) * loaded.fps))));
    };
    paint();
    repaintRef.current = paint;
    const stop = playhead.subscribe(paint);
    const stopSkim = skim?.subscribe(paint);
    return () => {
      repaintRef.current = null;
      stop();
      stopSkim?.();
    };
  }, [draw, loaded, playhead, skim]);

  const mutedRef = useRef(transport.muted);
  mutedRef.current = transport.muted;
  useEffect(() => {
    compositor?.setMuted(transport.muted);
    for (const node of bedNodes.current.values()) node.muted = transport.muted;
    for (const voice of voiceRefs.current.values()) voice.muted = transport.muted;
    if (trackNode.current) trackNode.current.muted = transport.muted;
  }, [compositor, transport.muted]);

  // The speed reaches the page too: the music and the narrations play at it here, the videos there.
  useEffect(() => {
    compositor?.setRate?.(transport.rate);
  }, [compositor, transport.rate]);

  // Playing: the playhead is the one clock, run from the wall clock; the picture (in the page), the music and the
  // narrations follow it by their speed and never move it, so no two clocks chase each other. A seek while playing
  // rebases it. One load gate, read a few times a second: Play starts, and playback goes on after a stop, only once
  // every source holds the next START_AHEAD_S; playing stops only when one lacks the next STARVED_AHEAD_S. Nothing
  // plays ahead of a source still loading, however long it takes; only one that failed is left out (its chip says so).
  // A new plan landing meanwhile (a poll, a save) changes no clock: the loop reads the sources as they are now.
  const { playing, rate, loop } = transport;
  const ready = !!loaded;
  // The one stream (#3507 slice 3d-1): once its picture pieces and its sound are made and its video can play, ONE
  // `<video>` plays the film on the browser's own buffering and the compositor's loop and sounds stand down. While a
  // piece or the sound is being made, and after a failure, the compositor plays it as before.
  const stopPlaying = useCallback(() => onTransport({ playing: false }), [onTransport]);
  const oneStream = useOneStream({
    preview: preview ?? null,
    playhead,
    skim,
    playing,
    rate,
    loop,
    muted: transport.muted,
    onEnd: stopPlaying,
    buffered,
    onLost: onSourceLost,
  });
  const streamLive = oneStream.live;
  // Which path plays, said once per change in the console, so a retest can tell (the one-stream element's `data-live`
  // says it on the page too).
  useEffect(() => {
    if (!playing) return;
    console.warn(
      streamLive
        ? "The preview plays from the one stream."
        : `The preview plays from the compositor: ${oneStream.url ? "the one stream is still loading" : (oneStream.reason ?? "the one stream is not started yet")}.`,
    );
  }, [playing, streamLive, oneStream.url, oneStream.reason]);
  const bufferedRef = useRef(buffered);
  bufferedRef.current = buffered;
  // Where the read-ahead starts, in AHEAD_STEP_S steps: the narrations of the next READ_AHEAD_S load, the others
  // wait (`preload="none"`), so the sound under the playhead never shares the link with a whole film's narrations.
  const [aheadFrom, setAheadFrom] = useState(0);
  useEffect(() => {
    const step = () => setAheadFrom(Math.floor(playhead.get() / AHEAD_STEP_S) * AHEAD_STEP_S);
    step();
    return playhead.subscribe(step);
  }, [playhead]);
  const [waitingFor, setWaitingFor] = useState<"music" | "media" | null>(null);
  useEffect(() => {
    if (!compositor || !ready || !playing || streamLive) return;
    // Play tries a bed that failed again at once.
    retryBedRef.current();
    const total = () => loadedRef.current?.duration ?? 0;
    let from = playhead.get() >= total() - 0.05 ? 0 : playhead.get();
    playhead.set(from);
    let running = false;
    let startedAt = 0;
    let expected = from;
    let gatedAt = -Infinity;
    let measuredAt = -Infinity;
    let waiting: "music" | "media" | null = null;
    let heldSince: number | null = null;
    // A picture rebuffer is open: "Buffering" stays on the stage until the picture shows its frame and the playhead
    // moves again, whatever the gate reads in between (its range is loaded, so the gate alone would clear it).
    let rebuffering = false;
    // Since when the started playback stands still (null: it moves), across the gate's waits and the picture's holds.
    let standingSince: number | null = null;
    // Played on past a stand, until then (wall clock): neither the gate nor the picture holds the clock, unless every
    // source holds again first. Bounded, so a link slower than the film stalls again rather than playing ahead of it.
    let playingOnUntil = -Infinity;
    // The playhead has moved since Play: the start buffer is waited for as long as it takes, a stand after it is not.
    let started = false;
    const voices = voiceRefs.current;
    // The bed is the render's (its length, its fades): only its ducking is applied here, from the same envelope.
    const level = (t: number) => {
      const music = musicRef.current;
      return music ? Math.min(1, Math.max(0, music.volume * duckGainAt(music.duck, t))) : 0;
    };
    // Whether the bed is not there yet for output seconds `t` to `t + ahead`. It never holds the clock (#3507: the
    // start waited 55 s on a cold bed): the picture and the voices play, the bed joins where the playhead is once it
    // holds there, and its chip says it is still coming. One whose retries ran out is left out.
    const musicLate = (t: number, ahead: number): boolean => {
      if (trackLiveRef.current) return false;
      const audio = currentBed();
      const phase = bedStatusRef.current;
      if (!audio || !musicRef.current || phase === "failed" || phase === "recovering") return false;
      return phase === "retrying" || !mediaHolds(audio, t, t + ahead);
    };
    // What output seconds `t` to `t + ahead` still wait for: a narration or the picture's footage.
    const lacking = (t: number, ahead: number): "media" | null => {
      const track = trackLiveRef.current ? trackNode.current : null;
      if (track && !mediaHolds(track, t, t + ahead)) return "media";
      for (const line of track ? [] : spokenRef.current) {
        const start = Math.max(t, line.start);
        const end = Math.min(t + ahead, line.start + line.seconds);
        const voice = voices.get(line.scene_id);
        if (end <= start || !voice) continue;
        // A take said in cues: the take seconds this window plays, its laid silences left out.
        const [takeFrom, takeTo] = takeSpan(line, start - line.start, end - line.start);
        if (!mediaHolds(voice, takeFrom, takeTo)) return "media";
      }
      return compositor.holds && !compositor.holds(t, ahead) ? "media" : null;
    };
    // A sound follows the playhead at the transport's speed, moved only past a gap, stopped past its end. The leading
    // sound is the playhead itself while it plays (`leadingSound`): its gap is zero.
    // A sound sent to play sounds a moment later (the browser's audio output): it is put that far ahead
    // (`soundStartAt`), the latency measured on each start once it settled. A sound just started or moved is left
    // to settle: read at once it still lags, and moving it again starts it again, so a narration coming in at a scene
    // change was moved about ten times in a row, heard as half a second of jitter (#3507, 4 Dec 2026).
    const soundStarted = new WeakMap<HTMLAudioElement, number>();
    let latency: number | null = null;
    const follow = (sound: HTMLAudioElement, target: number) => {
      if (Number.isFinite(sound.duration) && target >= sound.duration) {
        if (!sound.paused) sound.pause();
        return;
      }
      const now = performance.now();
      const since = soundStarted.get(sound);
      if (since !== undefined && !sound.paused) {
        if (now - since < SOUND_SETTLE_MS || sound.seeking || sound.readyState < 3) return;
        latency = nextStartLatency(latency, (latency ?? DEFAULT_START_LATENCY_S) + (target - sound.currentTime) / rate);
        soundStarted.delete(sound);
      }
      const startAt = soundStartAt(target, latency, rate);
      const step = followStep(sound, sound.paused ? startAt : target, rate);
      if (step.seek) sound.currentTime = startAt;
      if (Math.abs(sound.playbackRate - step.rate) > 0.01) sound.playbackRate = step.rate;
      if (step.play) void sound.play().catch(() => undefined);
      if (step.seek || step.play) soundStarted.set(sound, now);
    };
    // A narration about to speak stands at its first take second (ahead by the start latency) before its line comes
    // in, so it comes in with a play and no seek.
    const primeVoices = (t: number) => {
      for (const line of spokenRef.current) {
        if (line.start <= t || line.start - t > VOICE_PRIME_S) continue;
        const voice = voices.get(line.scene_id);
        const first = takeCueAt(line, 0);
        if (!voice || first === null || !voice.paused || voice.seeking || voice.readyState < 1) continue;
        const at = soundStartAt(first, latency, rate);
        if (Math.abs(voice.currentTime - at) > 0.02) voice.currentTime = at;
      }
    };
    let bed: HTMLAudioElement | null = null;
    let played: HTMLAudioElement | null = null;
    const syncSounds = (t: number) => {
      // The one soundtrack, once it plays: nothing else sounds beside it.
      const track = trackLiveRef.current ? trackNode.current : null;
      if (played && played !== track) played.pause();
      played = track;
      if (track) {
        bed?.pause();
        bed = null;
        for (const voice of voices.values()) if (!voice.paused) voice.pause();
        follow(track, t);
        return;
      }
      // A bed whose source changed (another bed, a new try) picks up where the playhead is.
      const audio = currentBed();
      if (audio !== bed) bed?.pause();
      bed = audio;
      if (audio && musicRef.current) {
        audio.volume = level(t);
        follow(audio, t);
      }
      // Each narration plays while the playhead is inside it, from where the playhead is.
      for (const [sceneId, offset] of spokenOffsets(spokenRef.current, t)) {
        const voice = voices.get(sceneId);
        if (!voice) continue;
        if (offset === null) {
          if (!voice.paused) voice.pause();
          continue;
        }
        voice.volume = voiceLevelRef.current;
        follow(voice, offset);
      }
      primeVoices(t);
    };
    // While the gate waits, each sound is sent to where the playhead stands (paused, one seek at a time), so a
    // seek target it has not loaded yet is asked for: the gate never waits on a range nothing requests.
    // A sound already standing on its target but missing the range ahead is sent there again, every CUE_RETRY_MS while
    // the range stays missing (`cueMoves`), so a load that stalled is asked for again.
    const sentTo = new WeakMap<HTMLAudioElement, { target: number; at: number }>();
    const cue = (sound: HTMLAudioElement, target: number, ahead?: number) => {
      if (sound.seeking || !Number.isFinite(target) || target < 0) return;
      if (Number.isFinite(sound.duration) && target >= sound.duration) return;
      const holds = ahead === undefined || mediaHolds(sound, target, target + ahead);
      const now = performance.now();
      if (!cueMoves(sound.currentTime, target, CUE_GAP_S, holds, sentTo.get(sound), now, CUE_RETRY_MS)) return;
      sound.currentTime = target;
      sentTo.set(sound, { target, at: now });
    };
    const cueSounds = (t: number) => {
      const track = trackLiveRef.current ? trackNode.current : null;
      if (track) {
        cue(track, t, START_AHEAD_S * Math.max(1, rate));
        return;
      }
      const audio = currentBed();
      if (audio && musicRef.current) cue(audio, t);
      // A take said in cues, stopped in a laid silence, is cued to its next cue: the gate waits for that range.
      for (const line of spokenRef.current) {
        if (t < line.start || t >= line.start + line.seconds) continue;
        const voice = voices.get(line.scene_id);
        const offset = takeCueAt(line, t - line.start);
        if (voice && offset !== null) cue(voice, offset, START_AHEAD_S * Math.max(1, rate));
      }
    };
    const hush = () => {
      compositor.setPlaying(false);
      played?.pause();
      bed?.pause();
      for (const voice of voices.values()) voice.pause();
    };
    const at = (now: number) => from + ((now - startedAt) / 1000) * rate;
    // The sound that leads while the film plays on: the one soundtrack, else the bed, once it plays settled at its
    // place. Like a browser's video player, the sound is the clock and the picture follows it: a sound chased by a
    // picture clock that steps at each scene change (a take just started stands still, then catches up) was seeked
    // about 8 times per boundary and paused while the take started, heard and seen as a half-second jitter at almost
    // every scene change (#3507, 4 Dec 2026). Never seeked at a boundary: only by a seek of the playhead, Play or a stall.
    const leadingSound = (): HTMLAudioElement | null => {
      const sound = trackLiveRef.current ? trackNode.current : musicRef.current ? currentBed() : null;
      if (!sound || sound.paused || sound.seeking || sound.ended || sound.readyState < 3) return null;
      return Number.isFinite(sound.duration) && sound.currentTime >= sound.duration - 0.05 ? null : sound;
    };
    // A stand past STAND_MAX_MS: the clock runs from where it stands, said in the console with what held it.
    const playOn = (now: number) => {
      const ahead = START_AHEAD_S * Math.max(1, rate);
      const picture = compositor.holds ? !compositor.holds(from, ahead) : false;
      const held = picture ? "the picture's footage" : compositor.pictureWaits?.() ? "a video on screen" : "a narration or the soundtrack";
      console.warn(
        `The preview stood ${Math.round(now - (standingSince ?? now))} ms at ${from.toFixed(2)} s on ${held}: playing on.`,
      );
      standingSince = null;
      heldSince = null;
      rebuffering = false;
      playingOnUntil = now + STAND_MAX_MS;
      running = true;
      startedAt = now;
      expected = from;
      compositor.setPlaying(true);
      syncSounds(from);
    };
    let frame = 0;
    const tick = (now: number) => {
      if (Math.abs(playhead.get() - expected) > 0.05) {
        // A seek: the gate reads the new place at once, and a bed that failed is tried again at once. The leading
        // sound goes there at once: it would otherwise carry the clock back to where it was.
        retryBedRef.current();
        const lead = running ? leadingSound() : null;
        if (lead) lead.currentTime = playhead.get();
        rebuffering = false;
        standingSince = null;
        playingOnUntil = -Infinity;
        from = playhead.get();
        startedAt = now;
        expected = from;
        gatedAt = -Infinity;
      }
      if (now - gatedAt >= GATE_EVERY_MS) {
        gatedAt = now;
        const t = running ? at(now) : from;
        const lack = lacking(t, (running ? STARVED_AHEAD_S : START_AHEAD_S) * Math.max(1, rate));
        // Every source holds again: the gate and the picture govern the clock again.
        if (!lack && !compositor.pictureWaits?.()) playingOnUntil = -Infinity;
        if (running && lack && now >= playingOnUntil) {
          // Starved: the clock stops where it is, everything with it, until the gate holds START_AHEAD_S again.
          running = false;
          from = t;
          expected = t;
          playhead.set(t);
          hush();
        } else if (!running && !lack) {
          running = true;
          startedAt = now;
          compositor.setPlaying(true);
          syncSounds(from);
        }
        if (!running && lack) {
          if (started) standingSince ??= now;
          if (standingSince !== null && now - standingSince >= STAND_MAX_MS) playOn(now);
          else {
            cueSounds(from);
            // The picture's video is sent to the playhead again too: a stand with nothing asked would never end.
            repaintRef.current?.();
          }
        }
        // A new bed loaded beside the one playing is sent where the playhead is, and takes over once it holds there.
        const incoming = pendingBed();
        if (incoming) {
          const here = running ? at(now) : from;
          cue(incoming, here);
          if (mediaHolds(incoming, here, here + START_AHEAD_S * Math.max(1, rate))) promote();
        }
        const next = rebuffering
          ? "media"
          : running
            ? musicLate(t, STARVED_AHEAD_S)
              ? "music"
              : null
            : (lack ?? (musicLate(t, START_AHEAD_S) ? "music" : null));
        // A late bed is sent where the playhead is while the picture plays on, so the range it joins at is asked for.
        if (running && next === "music") {
          const audio = currentBed();
          if (audio) cue(audio, t);
        }
        if (next !== waiting) {
          waiting = next;
          setWaitingFor(next);
        }
        // The buffered range: how far past the playhead every source holds, unbroken (the longest probe that holds).
        if (bufferedRef.current && now - measuredAt >= BUFFER_EVERY_MS) {
          measuredAt = now;
          let held = 0;
          for (const probe of BUFFER_PROBES_S) {
            if (lacking(t, probe)) break;
            held = probe;
          }
          bufferedRef.current.set(Math.min(total(), t + held));
        }
      }
      if (!running) {
        frame = requestAnimationFrame(tick);
        return;
      }
      const lead = leadingSound();
      // A video on screen that cannot show its frame yet holds the clock and the sounds where they are, unless a
      // sound leads: then the sound plays on and the picture joins it (`drive` moves a video past half a second).
      // It goes on by itself; this is no stop of the gate.
      if (!lead && now >= playingOnUntil && compositor.pictureWaits?.()) {
        if (started) standingSince ??= now;
        if (standingSince !== null && now - standingSince >= STAND_MAX_MS) {
          from = playhead.get();
          playOn(now);
          frame = requestAnimationFrame(tick);
          return;
        }
        from = playhead.get();
        startedAt = now;
        expected = from;
        played?.pause();
        bed?.pause();
        for (const voice of voices.values()) voice.pause();
        heldSince ??= now;
        if (now - heldSince >= PICTURE_HOLD_MAX_MS) {
          // Held too long: a rebuffer, as a stop and a new Play would do, said on the stage.
          console.warn(`The preview picture waited ${Math.round(now - heldSince)} ms at ${from.toFixed(2)} s: rebuffering.`);
          heldSince = null;
          rebuffering = true;
          running = false;
          gatedAt = -Infinity;
          hush();
          if (waiting !== "media") {
            waiting = "media";
            setWaitingFor("media");
          }
        }
        // Within PICTURE_HOLD_MAX_MS the waiting video is left to reach its frame by itself: drawing the frame again
        // drove it once more (its play, its seek) on every gate tick, and each drive showed repeated frames at the
        // scene boundary (#3507, E2E PLAYER-JITTER). Past it, the rebuffer above starts it again.
        frame = requestAnimationFrame(tick);
        return;
      }
      heldSince = null;
      standingSince = null;
      started = true;
      // The picture shows its frame and the playhead moves again: the rebuffer is over, the next gate tick clears it.
      rebuffering = false;
      // The leading sound is the clock while it plays. Without one (no music, a sound still loading), a playing video
      // is: the playhead reads its time, so a picture that loads or decodes slower than the wall clock takes the sound
      // and the subtitles with it. A card or a still reads no time: the wall clock carries on from where it was.
      const shown = lead ? lead.currentTime : (compositor.clock?.() ?? null);
      if (shown !== null) {
        from = shown;
        startedAt = now;
      }
      let t = at(now);
      const end = total();
      if (t >= end) {
        if (!loop) {
          playhead.set(end);
          onTransport({ playing: false });
          return;
        }
        from = 0;
        startedAt = now;
        t = 0;
      }
      expected = t;
      playhead.set(t);
      syncSounds(t);
      frame = requestAnimationFrame(tick);
    };
    frame = requestAnimationFrame(tick);
    return () => {
      cancelAnimationFrame(frame);
      hush();
      setWaitingFor(null);
      bufferedRef.current?.set(null);
    };
  }, [compositor, ready, loop, onTransport, playhead, playing, rate, currentBed, pendingBed, promote, streamLive]);

  return (
    <div
      ref={(node) => {
        boxRef.current = node;
        stageRef.current = node;
      }}
      className={cn("relative flex min-h-0 flex-1 items-center justify-center overflow-hidden", STUDIO_STAGE_BACKDROP)}
      data-testid="video.editor.stage"
    >
      <div
        className="relative overflow-hidden rounded-sm ring-1 ring-[var(--border-elevation-subtle)]"
        // Data-driven geometry: the video's own format, fitted to the box.
        style={{ width: width * scale, height: height * scale }}
        onClick={() => onTransport({ playing: !playing })}
      >
        <iframe
          ref={frameRef}
          src={PREVIEW_PAGE}
          title={t_i18n("Video preview")}
          onLoad={attach}
          sandbox="allow-scripts allow-same-origin"
          tabIndex={-1}
          className="pointer-events-none origin-top-left border-0 bg-scrim"
          style={{ width, height, transform: `scale(${scale})` }}
        />
        {oneStream.videos.map((video) => (
          // The one stream: shown over the compositor once it plays the film, kept loading under it until then. A newer
          // stream (pieces cut again) loads hidden beside the one on screen and takes over once it holds the playhead.
          <video
            key={video.key}
            ref={video.attach}
            src={video.url}
            playsInline
            preload="auto"
            className={cn("pointer-events-none absolute inset-0 h-full w-full bg-scrim object-contain", !video.shown && "invisible")}
            data-testid={video.url === oneStream.url ? "video.editor.oneStream" : "video.editor.oneStream.other"}
            data-live={video.url === oneStream.url && streamLive ? "true" : "false"}
          />
        ))}
        {!loaded && (
          <div className="absolute inset-0 flex items-center justify-center bg-elevation-default">
            <Spinner size="lg" tone="inherit" className="text-accent" label={t_i18n("Loading the preview")} />
          </div>
        )}
        {!playing && loaded && (
          <span className="pointer-events-none absolute inset-0 flex items-center justify-center opacity-0 transition-opacity hover:opacity-100">
            <span className="rounded-full bg-elevation-default p-3 backdrop-blur">
              <Play className="h-6 w-6 text-default-primary" />
            </span>
          </span>
        )}
      </div>
      {loaded && (
        // One row for the stage's chips: on a narrow stage the second wraps under the first, never over it.
        <div className="pointer-events-none absolute inset-x-3 top-3 flex flex-wrap items-start gap-2" data-testid="video.editor.stageChips">
          <ApproximateInsertsBadge plan={loaded} playhead={playhead} />
          {!trackLive && (bedStatus === "failed" || bedStatus === "recovering") && (
            // The retries ran out: said, with a way to try again now (Play and a seek try again too).
            <span className="pointer-events-auto inline-flex min-w-0 items-center gap-1">
              <Chip
                label={t_i18n("The music could not be loaded")}
                severity="critical"
                startIcon={<Icon name="triangle-alert" size={16} />}
                className="min-w-0"
                data-testid="video.editor.musicFailed"
              />
              <Button
                variant="secondary"
                size="sm"
                onClick={(event) => {
                  event.stopPropagation();
                  retryBed();
                }}
                data-testid="video.editor.musicRetry"
              >
                {t_i18n("Retry")}
              </Button>
            </span>
          )}
          {streamLive && oneStream.waiting && playing && (
            <span
              className="inline-flex items-center gap-1.5 rounded-sm bg-elevation-default px-2 py-1 content-caption text-default-secondary backdrop-blur"
              data-testid="video.editor.mediaLoading"
            >
              <Spinner size="sm" tone="inherit" /> {t_i18n("Buffering")}
            </span>
          )}
          {!streamLive && waitingFor && playing && (
            <span
              className="inline-flex items-center gap-1.5 rounded-sm bg-elevation-default px-2 py-1 content-caption text-default-secondary backdrop-blur"
              data-testid={waitingFor === "music" ? "video.editor.musicLoading" : "video.editor.mediaLoading"}
            >
              <Spinner size="sm" tone="inherit" /> {t_i18n(waitingFor === "music" ? "Loading the music" : "Buffering")}
            </span>
          )}
          {previewing && (
            <span className="ml-auto inline-flex animate-appear-late items-center gap-1.5 rounded-sm bg-elevation-default px-2 py-1 content-caption text-default-secondary backdrop-blur">
              <Spinner size="sm" tone="inherit" /> {t_i18n("Updating the preview")}
            </span>
          )}
        </div>
      )}
      {/* The bed playing and the one a save brought, loading beside it: keyed by URL and try, so the next keeps its
          element (and what it loaded) when it takes over at the playhead. */}
      {trackUrl && !streamLive && (
        <audio
          key={trackUrl}
          ref={(node) => {
            trackNode.current = node;
            if (node) node.muted = mutedRef.current;
          }}
          src={trackUrl}
          preload="auto"
          className="hidden"
          onCanPlay={() => setTrackOn(trackUrl)}
          onError={() => {
            setTrackOn((on) => (on === trackUrl ? null : on));
            lose(trackUrl);
          }}
          data-testid="video.editor.soundtrack"
        />
      )}
      {/* The separate sounds, while the soundtrack is not playing. */}
      {!trackLive && !streamLive && [bed, nextBed].map((slot) =>
        slot ? (
          <BedAudio
            key={`${slot.url}#${slot.tries}`}
            slot={slot}
            nodes={bedNodes.current}
            muted={mutedRef.current}
            testId={slot === bed ? "video.editor.music" : "video.editor.musicNext"}
            onCanPlay={bedCanPlay}
            onError={bedError}
          />
        ) : null,
      )}
      {(trackLive || streamLive ? [] : spoken).map((line) => {
        const url = hold(line.key, line.audio_url);
        const near = line.start + line.seconds >= aheadFrom - 1 && line.start <= aheadFrom + AHEAD_STEP_S + READ_AHEAD_S;
        return (
          <audio
            key={line.scene_id}
            ref={(node) => {
              if (!node) {
                voiceRefs.current.delete(line.scene_id);
                return;
              }
              node.muted = mutedRef.current;
              voiceRefs.current.set(line.scene_id, node);
            }}
            src={url}
            preload={near ? "auto" : "none"}
            className="hidden"
            onError={() => url && lose(url)}
            data-testid="video.editor.voice"
          />
        );
      })}
    </div>
  );
}

/** One music bed's element: each try is a new element under its own query, so the browser loads it again. */
function BedAudio({
  slot,
  nodes,
  muted,
  testId,
  onCanPlay,
  onError,
}: {
  slot: BedSlot;
  nodes: Map<string, HTMLAudioElement>;
  muted: boolean;
  testId: string;
  onCanPlay: (slot: BedSlot) => void;
  onError: (slot: BedSlot) => void;
}) {
  return (
    <audio
      ref={(node) => {
        if (!node) {
          nodes.delete(slot.url);
          return;
        }
        node.muted = muted;
        nodes.set(slot.url, node);
      }}
      src={bedSource(slot.url, slot.tries)}
      preload="auto"
      className="hidden"
      onCanPlay={() => onCanPlay(slot)}
      onError={() => onError(slot)}
      data-testid={testId}
    />
  );
}

/** Shown while the playhead is on a scene whose screen insert the stage cannot draw as the render does. */
function ApproximateInsertsBadge({ plan, playhead }: { plan: VideoPreviewDocument; playhead: Playhead }) {
  const { t_i18n } = useFormatter();
  const time = usePlayheadTime(playhead);
  const approximate = useMemo(() => plan.scenes.filter((scene) => scene.preview_inserts_approximate), [plan]);
  if (!approximate.some((scene) => time >= scene.start && time < scene.end)) return null;
  return (
    <Chip
      label={t_i18n("Preview approximate: insert compositing")}
      severity="medium"
      startIcon={<Icon name="triangle-alert" size={16} />}
      className="min-w-0"
      data-testid="video.editor.insertsApproximate"
    />
  );
}

/**
 * The transport's width tiers. A control a key also
 * reaches leaves the bar below its tier: frame steps, start and end under 42rem,
 * loop and mute under 36rem, scene jumps (Shift+Left, Shift+Right) and the clock's
 * duration under 24rem, the width of the bar at 1024 with the Studio rail open.
 * Play, the time, the scrubber, the speed and full screen always stay. The tier is
 * also written as data-leaves-below, which the tests read (never a class name).
 */
type TransportTier = "2xl" | "xl" | "sm";
const LEAVES_BELOW: Record<TransportTier, string> = {
  "2xl": "@max-2xl:hidden",
  xl: "@max-xl:hidden",
  sm: "@max-sm:hidden",
};

function Clock({ playhead, duration }: { playhead: Playhead; duration: number }) {
  const time = usePlayheadTime(playhead);
  return (
    // One line at any width: the scrubber beside it gives way, never the time.
    <span className="shrink-0 whitespace-nowrap font-mono-plex content-compact tabular-nums" data-testid="video.editor.clock">
      <span className="text-default-primary">{formatTimecode(time)}</span>
      <span className={cn("text-default-secondary", LEAVES_BELOW.sm)} data-leaves-below="sm" data-testid="video.editor.clockDuration">
        {" "}
        / {formatTimecode(duration)}
      </span>
    </span>
  );
}

function Scrubber({
  playhead,
  duration,
  starts,
  buffered,
}: {
  playhead: Playhead;
  duration: number;
  starts: number[];
  buffered?: Skim;
}) {
  const { t_i18n } = useFormatter();
  const time = usePlayheadTime(playhead);
  const held = useSkimTime(buffered ?? NO_BUFFER);
  const seek = (event: React.PointerEvent<HTMLDivElement>) => {
    const box = event.currentTarget.getBoundingClientRect();
    playhead.set(Math.min(duration, Math.max(0, ((event.clientX - box.left) / box.width) * duration)));
  };
  const share = duration > 0 ? Math.min(1, time / duration) : 0;
  return (
    <div
      role="slider"
      tabIndex={0}
      aria-label={t_i18n("Position")}
      aria-valuemin={0}
      aria-valuemax={Math.round(duration * 10) / 10}
      aria-valuenow={Math.round(time * 10) / 10}
      onPointerDown={(event) => {
        event.currentTarget.setPointerCapture(event.pointerId);
        seek(event);
      }}
      onPointerMove={(event) => {
        if (event.buttons === 1) seek(event);
      }}
      onKeyDown={(event) => {
        if (event.key === "ArrowLeft") playhead.set(time - 1);
        if (event.key === "ArrowRight") playhead.set(Math.min(duration, time + 1));
      }}
      className="group relative h-4 min-w-6 flex-1 cursor-pointer"
    >
      <span className="absolute inset-x-0 top-1/2 h-1 -translate-y-1/2 rounded-full bg-elevation-hover" />
      {held !== null && duration > 0 && held > time && (
        // What is loaded ahead of the playhead, as a video player shows it: lighter than the part played.
        <span
          aria-hidden
          className="absolute top-1/2 h-1 -translate-y-1/2 rounded-full bg-accent/30"
          style={{ left: `${share * 100}%`, width: `${(Math.min(1, held / duration) - share) * 100}%` }}
          data-testid="video.editor.buffered"
        />
      )}
      <span className="absolute left-0 top-1/2 h-1 -translate-y-1/2 rounded-full bg-accent" style={{ width: `${share * 100}%` }} />
      {duration > 0 &&
        starts.slice(1).map((start) => (
          <span
            key={start}
            aria-hidden
            className="absolute top-1/2 h-2 w-px -translate-y-1/2 bg-elevation-hover"
            style={{ left: `${(start / duration) * 100}%` }}
          />
        ))}
      <span
        className="absolute top-1/2 h-3 w-3 -translate-x-1/2 -translate-y-1/2 rounded-full bg-accent shadow ring-2 ring-[var(--bg-elevation-default)] transition-transform group-hover:scale-110"
        style={{ left: `${share * 100}%` }}
      />
    </div>
  );
}

export function Transport({
  preview,
  playhead,
  transport,
  onTransport,
  onFullscreen,
  buffered,
}: {
  preview: VideoPreview | null;
  playhead: Playhead;
  transport: TransportState;
  onTransport: (patch: Partial<TransportState>) => void;
  onFullscreen: () => void;
  /** The stage's buffered range, drawn on the scrubber. */
  buffered?: Skim;
}) {
  const { t_i18n } = useFormatter();
  const doc = preview?.document;
  const duration = doc?.duration ?? 0;
  const fps = doc?.fps ?? 30;
  const starts = useMemo(() => (doc?.scenes ?? []).map((s) => s.start), [doc]);
  const stepFrame = (delta: number) => {
    onTransport({ playing: false });
    playhead.set(Math.min(duration, Math.max(0, playhead.get() + delta / fps)));
  };
  const jumpScene = (delta: -1 | 1) => {
    const scenes = doc?.scenes ?? [];
    if (!scenes.length) return;
    const target = sceneJump(scenes, playhead.get(), delta);
    playhead.set(scenes[target].start + (target === 0 ? 0 : 0.01));
  };
  const icon = (label: string, keys: string, Icon: React.ElementType, onClick: () => void, active = false, leavesBelow?: TransportTier) => (
    <Tip content={`${label} (${keys})`}>
      <Button
        variant="ghost"
        size="sm"
        className={cn("h-8 w-8 shrink-0 px-0", active && "bg-accent/15 text-accent", leavesBelow && LEAVES_BELOW[leavesBelow])}
        data-leaves-below={leavesBelow}
        onClick={onClick}
        aria-label={label}
        aria-pressed={active || undefined}
        disabled={!doc}
      >
        <Icon className="h-4 w-4" />
      </Button>
    </Tip>
  );
  return (
    // A container: on a narrow bar the controls a key also
    // reaches leave by tier (LEAVES_BELOW), so Play, the time and the scrubber keep their room.
    <div
      className="@container flex h-12 shrink-0 items-center gap-1 border-t border-elevation-subtle-soft bg-elevation-default px-3"
      data-testid="video.editor.transport"
    >
      {icon(t_i18n("To the start"), "Home", ChevronFirst, () => playhead.set(0), false, "2xl")}
      {icon(t_i18n("Previous scene"), "Shift+Left", SkipBack, () => jumpScene(-1), false, "sm")}
      {icon(t_i18n("Previous frame"), "Left", StepBack, () => stepFrame(-1), false, "2xl")}
      <Tip content={`${transport.playing ? t_i18n("Pause") : t_i18n("Play")} (Space)`}>
        <Button
          size="sm"
          className="h-9 w-9 shrink-0 rounded-full px-0"
          onClick={() => onTransport({ playing: !transport.playing })}
          aria-label={transport.playing ? t_i18n("Pause") : t_i18n("Play")}
          disabled={!doc}
        >
          {transport.playing ? <Pause className="h-4 w-4" /> : <Play className="h-4 w-4 translate-x-px" />}
        </Button>
      </Tip>
      {icon(t_i18n("Next frame"), "Right", StepForward, () => stepFrame(1), false, "2xl")}
      {icon(t_i18n("Next scene"), "Shift+Right", SkipForward, () => jumpScene(1), false, "sm")}
      {icon(t_i18n("To the end"), "End", ChevronLast, () => playhead.set(duration), false, "2xl")}
      {/* min-w-fit: the group never shrinks below the time and a 24 px scrubber; only the scrubber gives way. */}
      <div className="mx-2 flex min-w-fit flex-1 items-center gap-3" data-testid="video.editor.timeGroup">
        <Clock playhead={playhead} duration={duration} />
        <Scrubber playhead={playhead} duration={duration} starts={starts} buffered={buffered} />
      </div>
      <Select value={String(transport.rate)} onValueChange={(value) => onTransport({ rate: Number(value) })}>
        <SelectTrigger className="h-8 w-[72px] shrink-0 content-compact" aria-label={t_i18n("Playback speed")}>
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          {PLAYBACK_RATES.map((value) => (
            <SelectItem key={value} value={value}>
              {value}x
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      {icon(t_i18n("Loop"), "L", Repeat, () => onTransport({ loop: !transport.loop }), transport.loop, "xl")}
      {icon(
        transport.muted ? t_i18n("Unmute") : t_i18n("Mute"),
        "M",
        transport.muted ? VolumeX : Volume2,
        () => onTransport({ muted: !transport.muted }),
        false,
        "xl",
      )}
      {icon(t_i18n("Full screen"), "F", Maximize, onFullscreen)}
    </div>
  );
}
