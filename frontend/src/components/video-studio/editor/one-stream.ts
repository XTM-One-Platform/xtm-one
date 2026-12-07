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
 * The editor preview's one-stream player (#3507 slice 3d-1): the film played by ONE `<video>` through Media Source
 * Extensions, the way a video player plays a film.
 *
 * The plan names the picture piece by piece (`picture`: one silent fragmented MP4 per scene, cut from its draft
 * preview, each starting at 0) and the sound as one fragmented track (`sound_stream`: the narrations, the bed and
 * every clip's own sound, mixed). The picture pieces are appended to one video source buffer, each at the time it
 * plays in the film (`timestampOffset`), the sound to one audio source buffer; the browser buffers, decodes and plays
 * them on its own clock, so no scene boundary hands the picture to another element and no rate is ever written for
 * sync. The compositor stays the fallback while a piece or the sound is not made yet (`streamReady`).
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import type { VideoPreview, VideoPreviewPicturePiece } from "@/types";

import type { Playhead, Skim } from "./playhead";

/** The picture's codec: the pieces are H.264 High (`preview_picture.encode_args`). */
const STREAM_VIDEO_TYPE = 'video/mp4; codecs="avc1.64002a"';
/** The sound's codec: AAC-LC (`preview_soundtrack.BITRATE`, fragmented). */
const STREAM_AUDIO_TYPE = 'audio/mp4; codecs="mp4a.40.2"';
/**
 * Wall seconds read ahead of the playhead at 1x: the pieces and the sound bytes past it wait. Faster, the read-ahead
 * grows with the speed ({@link readAheadFor}): 30 film seconds at 2x were 15 wall seconds of lead, and the film paused
 * to buffer (#4102).
 */
const STREAM_AHEAD_S = 30;
/**
 * Wall seconds the buffer must hold past the playhead before a stalled film plays again: resuming on the first frame
 * that arrived played and stopped in turn (#4102).
 */
const RESUME_HOLD_S = 4;
/** Output seconds kept behind the playhead when the browser refuses an append for room (`QuotaExceededError`). */
const QUOTA_KEEP_BEHIND_S = 2;
/** Output seconds the playhead moves on before a buffer still full after the room was made takes an append again. */
const QUOTA_RETRY_S = 5;
/** Output seconds kept behind the playhead; older media is removed from the buffers. */
const STREAM_BEHIND_S = 30;
/**
 * Bytes of the sound appended at a time, all read from ONE request: the first second plays without the whole track,
 * and the bytes never come from two answers. With one byte-range request per chunk the live player failed its append
 * (`CHUNK_DEMUXER_ERROR_APPEND_FAILED`, #3507 replay of 6 Dec 2026) while the same chunks appended in order did not:
 * one read in order leaves no splice between answers, restarts or aborts to get wrong.
 */
const SOUND_CHUNK_BYTES = 256 * 1024;
/**
 * Seconds a piece's own first frame may sit past the time it plays at: the encoder's first timestamp and its
 * composition offset put it about two frames late, which left a hole at every scene join (#3507). A larger shift is
 * not a late frame but another piece's range, and is left as it is.
 */
const PIECE_SHIFT_MAX_S = 0.5;
/** A shift under this is a piece that starts where it plays. */
const PIECE_SHIFT_MIN_S = 0.005;
/**
 * Seconds the append window reaches past a piece's ends: float rounding never drops its first frame (a keyframe: the
 * whole first second would go with it) nor its last one. Less than half a frame, so no frame of a neighbour fits.
 */
const PIECE_EDGE_S = 0.01;
/** Seconds of the sound's start that still count as under the playhead (the encoder's priming). */
const SOUND_START_SLACK_S = 0.25;

/** The one stream the plan answers, once every piece of its picture and its sound are made. */
export interface OneStream {
  /** Keyed by what it is made from: a new plan of the same pieces and sound keeps the player as it is. */
  key: string;
  pieces: { key: string; url: string; from: number; to: number }[];
  sound: { key: string; url: string };
  duration: number;
}

/** Whether this browser plays the one stream (Media Source Extensions with both codecs). */
function streamSupported(): boolean {
  const source = typeof window === "undefined" ? undefined : window.MediaSource;
  return !!source && source.isTypeSupported(STREAM_VIDEO_TYPE) && source.isTypeSupported(STREAM_AUDIO_TYPE);
}

/**
 * The one stream of a plan, or null while the compositor plays it: a piece not cut yet (or failed), a gap between
 * pieces, or the sound not made yet.
 */
export function streamReady(preview: Pick<VideoPreview, "picture" | "sound_stream" | "duration"> | null): OneStream | null {
  if (!preview || streamProblem(preview) !== null) return null;
  const sound = preview.sound_stream as { key: string; url: string };
  const ready = [...(preview.picture ?? [])].sort((a, b) => a.from - b.from) as (VideoPreviewPicturePiece & { url: string; key: string })[];
  return {
    key: [sound.key, ...ready.map((piece) => piece.key)].join("|"),
    pieces: ready.map((piece) => ({ key: piece.key, url: piece.url, from: piece.from, to: piece.to })),
    sound: { key: sound.key, url: sound.url },
    duration: preview.duration,
  };
}

/**
 * Why a plan has no one stream yet, in words a retest reads in the console (null: it has one): the first piece not
 * made, a gap, the sound not made. The console says it rather than a guess, so a fallback is told from a lost stream.
 */
export function streamProblem(preview: Pick<VideoPreview, "picture" | "sound_stream" | "duration"> | null): string | null {
  if (!preview) return "no plan yet";
  const pieces = preview.picture ?? [];
  if (pieces.length === 0) return "the plan has no picture pieces";
  const sound = preview.sound_stream;
  if (!sound || sound.state !== "ready" || !sound.url) return `its sound is ${sound ? sound.state : "not planned"}`;
  let at = 0;
  for (const piece of [...pieces].sort((a, b) => a.from - b.from)) {
    if (piece.state !== "ready" || !piece.url || !piece.key) return `the piece of ${piece.scene_id} is ${piece.state}`;
    if (Math.abs(piece.from - at) > 0.05) return `a gap at ${at.toFixed(3)} s before ${piece.scene_id}`;
    at = piece.to;
  }
  if (Math.abs(at - preview.duration) > 0.1) return `the pieces end at ${at.toFixed(3)} s, the film at ${preview.duration.toFixed(3)} s`;
  return null;
}

/** Output seconds read ahead of the playhead at playback rate `rate`: the 1x lead in wall seconds, never less. */
export function readAheadFor(rate: number): number {
  return STREAM_AHEAD_S * Math.max(1, Number.isFinite(rate) ? rate : 1);
}

/**
 * Whether a film stalled at `t` may play again at rate `rate`: the buffer holds {@link RESUME_HOLD_S} wall seconds past
 * the playhead, unbroken (to the end of the film when less is left).
 */
export function resumeReady(buffered: TimeRanges, t: number, rate: number, duration: number): boolean {
  const to = Math.min(t + RESUME_HOLD_S * Math.max(1, Number.isFinite(rate) ? rate : 1), duration);
  return rangesHold(buffered, t, to);
}

/** Whether an append was refused for room: the buffer is full, the stream is not lost. */
export function quotaExceeded(error: unknown): boolean {
  return error instanceof DOMException && error.name === "QuotaExceededError";
}

/** Where the picture is cut to make room for an append: behind the playhead only, on a piece boundary. */
export function roomCut(stream: OneStream, t: number): number {
  return evictionCut(stream, t - QUOTA_KEEP_BEHIND_S);
}

/** The pieces to fetch next: the one under `t` first, then those that start within `ahead` seconds, in film order. */
export function piecesAhead(stream: OneStream, t: number, ahead: number, appended: ReadonlySet<number>): number[] {
  const out: number[] = [];
  stream.pieces.forEach((piece, index) => {
    if (appended.has(index)) return;
    if (piece.to > t && piece.from < t + ahead) out.push(index);
  });
  return out;
}

/**
 * Where the eviction may cut the picture: the end of the last piece that lies wholly behind `before` (0 when none
 * does). Cutting on a piece boundary never leaves a piece half in the buffer, so a piece is either whole (and stays
 * appended) or gone (and is fetched again when the playhead comes back to it).
 */
export function evictionCut(stream: OneStream, before: number): number {
  let cut = 0;
  for (const piece of stream.pieces) {
    if (piece.to <= before) cut = Math.max(cut, piece.to);
  }
  return cut;
}

/** Whether the buffered ranges of `buffered` hold `from` to `to`, unbroken. */
export function rangesHold(buffered: TimeRanges, from: number, to: number): boolean {
  for (let i = 0; i < buffered.length; i += 1) {
    if (buffered.start(i) <= from + 0.05 && buffered.end(i) >= to - 0.05) return true;
  }
  return false;
}

/**
 * Whether the sound must be read again from its first byte: some of it was read, and the eviction removed what lay
 * under the playhead (a seek back, a replay, a loop to the start): the buffer starts past `t`, or it is empty though
 * the whole track was read (`soundDone`). An empty buffer mid-read is a first chunk still being parsed, never a restart.
 */
export function soundRestart(buffered: TimeRanges, t: number, soundAt: number, soundDone: boolean): boolean {
  if (soundAt === 0) return false;
  // A track whose first sample sits a few hundredths in (the encoder's priming) is not evicted: restarting on it read
  // the first chunk again and again and never reached the picture.
  return buffered.length === 0 ? soundDone : buffered.start(0) > t + SOUND_START_SLACK_S;
}

/**
 * Whether a rejected `play()` was the browser refusing it (`NotAllowedError`: no user activation left, an autoplay
 * policy), not a play cut short by a pause or a new source (`AbortError`), which the transport already says.
 */
export function playRefused(error: unknown): boolean {
  return error instanceof DOMException && error.name === "NotAllowedError";
}

/**
 * How late the piece appended at `from` (to `to`) landed: the start of the buffered range that holds its middle,
 * minus `from` (0 when it starts where it plays, or when that range began before it: it joined the piece before).
 * The player re-appends a late piece earlier by that much, so the joins have no hole (#3507).
 */
export function pieceShift(buffered: TimeRanges, from: number, to: number): number {
  const probe = from + Math.min(0.25, (to - from) / 2);
  for (let i = 0; i < buffered.length; i += 1) {
    if (buffered.start(i) <= probe && buffered.end(i) >= probe) {
      const shift = buffered.start(i) - from;
      return shift > PIECE_SHIFT_MIN_S && shift < PIECE_SHIFT_MAX_S ? shift : 0;
    }
  }
  return 0;
}

/**
 * Plays a {@link OneStream} in one `<video>`: one MediaSource, the picture pieces appended at their place in the film,
 * the sound appended in byte ranges from its start. `pump(t, rate)` is called with the playhead a few times a second;
 * it fetches what the read-ahead at that speed needs ({@link readAheadFor}) and removes what lies far behind. A step
 * that appended something chains the next one at once while the read-ahead is short, so the fill never waits for the
 * next tick at 2x (#4102).
 */
class OneStreamPlayer {
  readonly url: string;
  private source: MediaSource;
  private video: SourceBuffer | null = null;
  private audio: SourceBuffer | null = null;
  private appended = new Set<number>();
  private soundAt = 0;
  private soundSize: number | null = null;
  /** The one read of the sound in progress (null: none; the next append starts one at its first byte). */
  private soundReader: ReadableStreamDefaultReader<Uint8Array> | null = null;
  /** How late the pieces land, learnt on the first one appended: every piece is cut the same way. */
  private shift = 0;
  private busy = false;
  private closed = false;
  /** The latest playhead and speed `pump` was given: a chained step reads them, never the ones of its first call. */
  private at = 0;
  private rate = 1;
  /** A sound chunk read from the track but not appended yet (the buffer was full): appended before the next read. */
  private soundPending: { bytes: ArrayBuffer; size: number; done: boolean } | null = null;
  /** The playhead at which the buffers were full with nothing behind to remove (null: not full); no append near it. */
  private fullAt: number | null = null;
  private aborter = new AbortController();

  constructor(
    private readonly stream: OneStream,
    private readonly onLost: (url: string, why: string) => void,
  ) {
    this.source = new MediaSource();
    this.url = URL.createObjectURL(this.source);
    this.source.addEventListener("sourceopen", () => this.open(), { once: true });
  }

  private open(): void {
    if (this.closed) return;
    this.source.duration = this.stream.duration;
    this.video = this.source.addSourceBuffer(STREAM_VIDEO_TYPE);
    this.audio = this.source.addSourceBuffer(STREAM_AUDIO_TYPE);
    this.pump(0);
  }

  /** Whether the media of output seconds `from` to `to` is in both buffers. */
  holds(from: number, to: number): boolean {
    if (!this.video || !this.audio) return false;
    const end = Math.min(to, this.stream.duration);
    return rangesHold(this.video.buffered, from, end) && rangesHold(this.audio.buffered, from, end);
  }

  /**
   * Fetches and appends the next thing the playhead at `t`, played at `rate`, needs; one at a time, never in parallel.
   * A step that appended something is followed by the next one at once (the read-ahead is still short of its target).
   */
  pump(t: number, rate = 1): void {
    this.at = t;
    this.rate = rate;
    // An ended source still takes appends (the browser reopens it): a seek back after the end refetches what it needs.
    if (this.closed || this.busy || !this.video || !this.audio || this.source.readyState === "closed") return;
    this.busy = true;
    let more = false;
    void this.step(t, rate)
      .then((appended) => {
        more = appended;
      })
      .catch((error: unknown) => {
        if (!this.closed && !(error instanceof DOMException && error.name === "AbortError")) this.lose(error);
      })
      .finally(() => {
        this.busy = false;
        if (more && !this.closed) this.pump(this.at, this.rate);
      });
  }

  /** Appends the next thing the playhead needs; true when it appended (or made room for) something. */
  private async step(t: number, rate: number): Promise<boolean> {
    try {
      return await this.fill(t, rate);
    } catch (error) {
      if (!quotaExceeded(error) || this.closed) throw error;
      // The buffers are full: room is made behind the playhead, never in the lead, and the append is tried again.
      if (await this.makeRoom(t)) return true;
      this.fullAt = t;
      return false;
    }
  }

  private async fill(t: number, rate: number): Promise<boolean> {
    const video = this.video;
    const audio = this.audio;
    if (!video || !audio) return false;
    // A full buffer takes an append again once the playhead moved on (room behind it) or back (a seek).
    if (this.fullAt !== null && t >= this.fullAt && t < this.fullAt + QUOTA_RETRY_S) return false;
    this.fullAt = null;
    const ahead = readAheadFor(rate);
    // The sound first while it lags the picture: it is small, and a film with no sound under the playhead stalls.
    const soundAhead = !rangesHold(audio.buffered, t, Math.min(t + ahead, this.stream.duration));
    const soundDone = this.soundSize !== null && this.soundAt >= this.soundSize;
    if (soundAhead && soundRestart(audio.buffered, t, this.soundAt, soundDone)) {
      // The sound under the playhead was evicted: read the track again from its start (its init segment first). A read
      // stopped mid-box leaves the parser waiting for the rest; abort() resets it (only an open source allows it).
      if (this.source.readyState === "open" && !soundDone) audio.abort();
      this.stopSoundRead();
      this.soundPending = null;
      this.soundAt = 0;
    }
    if (soundAhead && (this.soundSize === null || this.soundAt < this.soundSize)) {
      await this.appendSound(audio);
      return true;
    }
    const [next] = piecesAhead(this.stream, t, ahead, this.appended);
    if (next !== undefined) {
      await this.appendPiece(video, next);
      return true;
    }
    await this.evict(video, audio, t);
    // The stream ends once its last piece and the whole sound are in; pieces evicted behind the playhead do not count.
    if (this.appended.has(this.stream.pieces.length - 1) && this.soundSize !== null && this.soundAt >= this.soundSize) {
      if (this.source.readyState === "open" && !video.updating && !audio.updating) this.source.endOfStream();
    }
    return false;
  }

  /** Removes what lies behind the playhead at `t` from both buffers; true when anything was removed. */
  private async makeRoom(t: number): Promise<boolean> {
    const video = this.video;
    const audio = this.audio;
    if (!video || !audio) return false;
    let made = false;
    const cut = roomCut(this.stream, t);
    if (cut > 0 && video.buffered.length > 0 && video.buffered.start(0) < cut - 0.05) {
      await this.remove(video, 0, cut);
      this.stream.pieces.forEach((piece, index) => {
        if (piece.to <= cut) this.appended.delete(index);
      });
      made = true;
    }
    const before = t - QUOTA_KEEP_BEHIND_S;
    if (before > 0 && audio.buffered.length > 0 && audio.buffered.start(0) < before - 0.05) {
      await this.remove(audio, 0, before);
      made = true;
    }
    return made;
  }

  private async appendPiece(buffer: SourceBuffer, index: number): Promise<void> {
    const piece = this.stream.pieces[index];
    const response = await fetch(piece.url, { signal: this.aborter.signal });
    if (!response.ok) throw new Error(`piece ${index}: ${response.status}`);
    const bytes = await response.arrayBuffer();
    if (this.closed) return;
    await this.placePiece(buffer, piece, bytes, this.shift);
    // A piece that landed late is put back where it plays: its first frame at `from`, so no hole before it.
    const late = pieceShift(buffer.buffered, piece.from, piece.to);
    if (late > 0 && !this.closed) {
      this.shift += late;
      // Its frames all start before `to`; the next piece's first frame (a keyframe) starts at `to` and stays.
      await this.remove(buffer, Math.max(0, piece.from - PIECE_EDGE_S), piece.to - PIECE_EDGE_S);
      if (this.closed) return;
      await this.placePiece(buffer, piece, bytes, this.shift);
    }
    this.appended.add(index);
  }

  private async placePiece(buffer: SourceBuffer, piece: OneStream["pieces"][number], bytes: ArrayBuffer, shift: number): Promise<void> {
    buffer.timestampOffset = piece.from - shift;
    // The piece ends where the next one starts: a frame past it never covers the next piece's first.
    buffer.appendWindowStart = 0;
    buffer.appendWindowEnd = piece.to + PIECE_EDGE_S;
    buffer.appendWindowStart = Math.max(0, piece.from - PIECE_EDGE_S);
    await this.append(buffer, bytes);
  }

  private async appendSound(buffer: SourceBuffer): Promise<void> {
    if (this.soundPending) {
      // The chunk the full buffer refused: the bytes after it are never appended before it.
      await this.appendSoundChunk(buffer, this.soundPending);
      return;
    }
    if (!this.soundReader) {
      const response = await fetch(this.stream.sound.url, { signal: this.aborter.signal });
      if (!response.ok || !response.body) throw new Error(`sound: ${response.status}`);
      if (this.closed) return;
      this.soundReader = response.body.getReader();
    }
    const reader = this.soundReader;
    const parts: Uint8Array[] = [];
    let size = 0;
    let done = false;
    while (size < SOUND_CHUNK_BYTES) {
      const read = await reader.read();
      if (read.done) {
        done = true;
        break;
      }
      parts.push(read.value);
      size += read.value.byteLength;
    }
    if (this.closed || this.soundReader !== reader) return;
    await this.appendSoundChunk(buffer, { bytes: joinBytes(parts, size), size, done });
  }

  private async appendSoundChunk(buffer: SourceBuffer, chunk: { bytes: ArrayBuffer; size: number; done: boolean }): Promise<void> {
    // Kept until the buffer takes it: a QuotaExceededError leaves it here for the next step, after the room is made.
    this.soundPending = chunk;
    if (chunk.size > 0) await this.append(buffer, chunk.bytes);
    if (this.soundPending !== chunk) return;
    this.soundPending = null;
    this.soundAt += chunk.size;
    if (chunk.done) {
      this.soundReader = null;
      this.soundSize = this.soundAt;
    }
  }

  private stopSoundRead(): void {
    void this.soundReader?.cancel().catch(() => undefined);
    this.soundReader = null;
    this.soundPending = null;
  }

  private async evict(video: SourceBuffer, audio: SourceBuffer, t: number): Promise<void> {
    const before = t - STREAM_BEHIND_S;
    if (before <= 1) return;
    // The picture is cut on a piece boundary: a piece cut in half would stay marked appended and never be fetched again
    // after a seek back, a replay or a loop. The sound is read again from its start when needed (soundRestart).
    const cut = evictionCut(this.stream, before);
    if (cut > 0 && video.buffered.length > 0 && video.buffered.start(0) < cut) await this.remove(video, 0, cut);
    if (audio.buffered.length > 0 && audio.buffered.start(0) < before) await this.remove(audio, 0, before);
    // A piece removed whole is fetched again if the playhead comes back to it.
    this.stream.pieces.forEach((piece, index) => {
      if (piece.to <= cut) this.appended.delete(index);
    });
  }

  private append(buffer: SourceBuffer, bytes: ArrayBuffer): Promise<void> {
    return this.settle(buffer, () => buffer.appendBuffer(bytes));
  }

  private remove(buffer: SourceBuffer, from: number, to: number): Promise<void> {
    return this.settle(buffer, () => buffer.remove(from, to));
  }

  private settle(buffer: SourceBuffer, act: () => void): Promise<void> {
    return new Promise((resolve, reject) => {
      const done = () => {
        buffer.removeEventListener("updateend", done);
        buffer.removeEventListener("error", failed);
        resolve();
      };
      const failed = () => {
        buffer.removeEventListener("updateend", done);
        buffer.removeEventListener("error", failed);
        // Which buffer and where: a retest tells the sound from the picture, and the bytes read so far (#3507).
        const which = buffer === this.audio ? `the sound at byte ${this.soundAt}` : `the picture (${this.appended.size} pieces in)`;
        reject(new Error(`source buffer error on ${which}`));
      };
      buffer.addEventListener("updateend", done);
      buffer.addEventListener("error", failed);
      try {
        act();
      } catch (error) {
        // Thrown at once (a QuotaExceededError on a full buffer): no update runs, so no event will come.
        buffer.removeEventListener("updateend", done);
        buffer.removeEventListener("error", failed);
        reject(error);
      }
    });
  }

  private lose(error: unknown): void {
    console.warn("The one-stream preview fell back to the compositor:", error);
    this.onLost(this.url, error instanceof Error ? error.message : String(error));
  }

  close(): void {
    this.closed = true;
    this.stopSoundRead();
    this.aborter.abort();
    URL.revokeObjectURL(this.url);
  }
}

/** The bytes of `parts` in one buffer, `size` bytes long. */
function joinBytes(parts: Uint8Array[], size: number): ArrayBuffer {
  const out = new Uint8Array(size);
  let at = 0;
  for (const part of parts) {
    out.set(part, at);
    at += part.byteLength;
  }
  return out.buffer;
}

/** How often the one stream's read-ahead and buffered range are read, playing or paused. */
const PUMP_EVERY_MS = 250;
/** A playhead this far from the video's time is a seek (the timeline, a key), never the video's own progress. */
const SEEK_GAP_S = 0.25;
/** Output seconds a new stream must hold under the playhead before it takes over from the one on screen. */
const HANDOFF_HOLD_S = 1;
/** A new stream loading beside the one on screen parks its video this far ahead of the playhead, so it buffers there. */
const HANDOFF_LEAD_S = 1;
/** The longest a stream that handed over stays on screen under the new one, waiting for its first frame. */
const RETIRE_AFTER_MS = 1500;

/**
 * The one streams the stage holds: `current`, the one that plays the film (or loads, before any played), and
 * `pending`, a newer stream loading beside it while `current` keeps playing.
 */
export interface StreamSlots {
  current: string | null;
  pending: string | null;
}

/**
 * The slots once the plan's stream is `key` (null: a piece or the sound is being made again; the compositor plays the
 * new plan unless a stream already plays the film, which keeps it), with the streams to close. A new stream while
 * the current one plays the film loads as `pending`: the current one stays on screen until the new one holds the
 * playhead ({@link promoteStream}), so a plan whose pieces were cut again never hands the picture back to the
 * compositor for the time the new stream takes to load.
 */
export function nextStreamSlots(
  slots: StreamSlots,
  key: string | null,
  liveKey: string | null,
  playing = false,
): { slots: StreamSlots; close: string[] } {
  const drop = (...keys: (string | null)[]) => keys.filter((each): each is string => !!each && each !== key);
  // A plan that has no stream for a moment (a mix not on the worker that answered, a piece cut again) never takes the
  // film from a stream that plays it: the compositor taking over mid-play replayed and stalled the scene (#3507).
  // Paused, the new plan is shown at once (an edit is seen as it is).
  if (!key && playing && slots.current && liveKey === slots.current) return { slots: { current: slots.current, pending: null }, close: drop(slots.pending) };
  if (!key) return { slots: { current: null, pending: null }, close: drop(slots.current, slots.pending) };
  if (key === slots.current) return { slots: { current: key, pending: null }, close: drop(slots.pending) };
  if (key === slots.pending) return { slots, close: [] };
  if (slots.current && liveKey === slots.current) return { slots: { current: slots.current, pending: key }, close: drop(slots.pending) };
  return { slots: { current: key, pending: null }, close: drop(slots.current, slots.pending) };
}

/** The slots once the pending stream holds the playhead: it plays the film, the old one retires. */
export function promoteStream(slots: StreamSlots): { slots: StreamSlots; retire: string | null } {
  if (!slots.pending) return { slots, retire: null };
  return { slots: { current: slots.pending, pending: null }, retire: slots.current };
}

/** One `<video>` the stage renders for the one stream: its source, its ref, and whether it is on screen. */
export interface OneStreamVideo {
  key: string;
  url: string;
  attach: (node: HTMLVideoElement | null) => void;
  shown: boolean;
}

/**
 * The stage's one-stream player: the `<video>` elements it plays (`videos`: the stream on screen, a newer one loading
 * beside it, and for a moment the one it replaced), whether it plays the film (`live`: its stream holds the playhead's
 * first second; until then and after a failure the compositor plays it), and whether it waits for data. Playing, the
 * video is the clock and the playhead reads it; a seek moves the video. The transport's speed is the video's
 * `playbackRate`, the only rate ever written.
 */
export function useOneStream({
  preview,
  playhead,
  skim,
  playing,
  rate,
  loop,
  muted,
  onEnd,
  buffered,
  onLost,
}: {
  preview: Pick<VideoPreview, "picture" | "sound_stream" | "duration"> | null;
  playhead: Playhead;
  skim?: Skim;
  playing: boolean;
  rate: number;
  loop: boolean;
  muted: boolean;
  onEnd: () => void;
  buffered?: Skim;
  onLost?: () => void;
}): { live: boolean; url: string | null; videos: OneStreamVideo[]; waiting: boolean; reason: string | null } {
  const supported = useMemo(() => streamSupported(), []);
  const ready = supported ? streamReady(preview) : null;
  const problem = supported ? streamProblem(preview) : "this browser cannot play the one stream (Media Source Extensions with H.264 and AAC)";
  const key = ready?.key ?? null;
  const streamRef = useRef(ready);
  streamRef.current = ready;
  const players = useRef(new Map<string, OneStreamPlayer>());
  const attachers = useRef(new Map<string, (node: HTMLVideoElement | null) => void>());
  const [slots, setSlots] = useState<StreamSlots>({ current: null, pending: null });
  const slotsRef = useRef(slots);
  const [retiring, setRetiring] = useState<string | null>(null);
  const [lost, setLost] = useState<string | null>(null);
  // Why the stream that failed failed, said in the console with the fallback (a media error was silent before, #3507).
  const [lostWhy, setLostWhy] = useState<string | null>(null);
  const [playable, setPlayable] = useState<ReadonlySet<string>>(new Set());
  const [nodes, setNodes] = useState<Readonly<Record<string, HTMLVideoElement>>>({});
  const [waiting, setWaiting] = useState(false);
  const lostRef = useRef(onLost);
  lostRef.current = onLost;
  const endRef = useRef(onEnd);
  endRef.current = onEnd;

  const current = slots.current;
  const live = !!current && players.current.has(current) && playable.has(current) && lost !== current;
  const liveRef = useRef<string | null>(null);
  liveRef.current = live ? current : null;

  const lose = useCallback((streamKey: string, why = "its player stopped") => {
    setLost(streamKey);
    setLostWhy(why);
    // A newer stream lost while loading changes nothing on screen: only the stream that plays falls back.
    if (slotsRef.current.pending !== streamKey) lostRef.current?.();
  }, []);

  const close = useCallback((streamKey: string) => {
    players.current.get(streamKey)?.close();
    players.current.delete(streamKey);
    attachers.current.delete(streamKey);
    setPlayable((previous) => {
      if (!previous.has(streamKey)) return previous;
      const next = new Set(previous);
      next.delete(streamKey);
      return next;
    });
  }, []);

  const apply = useCallback((next: StreamSlots) => {
    slotsRef.current = next;
    setSlots(next);
  }, []);

  // One player per stream: a plan with the same pieces and sound keeps it. Another stream loads beside the one on
  // screen while that one plays the film, and takes over once it holds the playhead; before any stream played, it
  // replaces the loading one and the compositor plays meanwhile.
  useEffect(() => {
    const stream = streamRef.current;
    if (key && lost === key && slotsRef.current.pending === key) {
      // A newer stream that failed while loading: the one on screen keeps playing the film.
      close(key);
      apply({ current: slotsRef.current.current, pending: null });
      return;
    }
    const wanted = key && stream && lost !== key ? key : null;
    const { slots: next, close: closing } = nextStreamSlots(slotsRef.current, wanted, liveRef.current, playing);
    for (const streamKey of closing) close(streamKey);
    if (wanted && stream && !players.current.has(wanted)) {
      players.current.set(wanted, new OneStreamPlayer(stream, (_url, why) => lose(wanted, why)));
    }
    apply(next);
  }, [key, lost, playing, close, lose, apply]);

  // A failed stream is tried again at the next Play (#3507 finding b): a loss once kept the film on the compositor
  // for good, the same plan answering the same key. Only a press of Play retries, never a plan landing mid-play, so a
  // stream that fails every time costs one fallback per Play, never a loop.
  const wasPlaying = useRef(playing);
  useEffect(() => {
    const pressed = playing && !wasPlaying.current;
    wasPlaying.current = playing;
    if (!pressed || !lost || lost !== key || slotsRef.current.pending === lost) return;
    close(lost);
    setLost(null);
    setLostWhy(null);
  }, [playing, lost, key, close]);

  // Every player is closed with the stage (a remount starts from empty slots).
  useEffect(() => {
    const held = players.current;
    return () => {
      for (const player of held.values()) player.close();
      held.clear();
      slotsRef.current = { current: null, pending: null };
    };
  }, []);

  const node = current ? nodes[current] : undefined;
  const player = current ? players.current.get(current) : undefined;
  const pending = slots.pending;
  const pendingNode = pending ? nodes[pending] : undefined;
  const pendingPlayer = pending ? players.current.get(pending) : undefined;

  useEffect(() => {
    for (const each of Object.values(nodes)) each.muted = muted;
  }, [nodes, muted]);
  useEffect(() => {
    if (node) node.playbackRate = rate;
  }, [node, rate, player]);
  // The speed the read-ahead and the resume read, without restarting the timers on a change of speed.
  const rateRef = useRef(rate);
  rateRef.current = rate;

  // The read-ahead, and paused the frame under the playhead (or the time skimmed): a few times a second.
  useEffect(() => {
    if (!node || !player) return;
    const timer = window.setInterval(() => {
      const t = playing ? node.currentTime : (skim?.get() ?? playhead.get());
      player.pump(t, playing ? rateRef.current : 1);
      if (playing && buffered) {
        const ahead = node.buffered;
        for (let i = 0; i < ahead.length; i += 1) {
          if (ahead.start(i) <= t + 0.05 && ahead.end(i) > t) buffered.set(ahead.end(i));
        }
      }
    }, PUMP_EVERY_MS);
    return () => window.clearInterval(timer);
  }, [node, player, playing, playhead, skim, buffered]);

  // A newer stream loads where the playhead is, its video parked just ahead of it, and takes over once it holds the
  // playhead: the stream on screen keeps playing until then.
  useEffect(() => {
    if (!pending || !pendingNode || !pendingPlayer) return;
    const timer = window.setInterval(() => {
      const t = skim?.get() ?? playhead.get();
      pendingPlayer.pump(t);
      if (Math.abs(pendingNode.currentTime - (t + HANDOFF_LEAD_S)) > 2 * HANDOFF_LEAD_S) pendingNode.currentTime = t + HANDOFF_LEAD_S;
      if (!playable.has(pending) || !pendingPlayer.holds(t, t + HANDOFF_HOLD_S)) return;
      const { slots: next, retire } = promoteStream(slotsRef.current);
      setRetiring(retire);
      apply(next);
    }, PUMP_EVERY_MS);
    return () => window.clearInterval(timer);
  }, [pending, pendingNode, pendingPlayer, playable, playhead, skim, apply]);

  // The stream that handed over stays under the new one until the new one shows a frame, then it is closed.
  useEffect(() => {
    if (!retiring) return;
    const done = () => {
      close(retiring);
      setRetiring(null);
    };
    const timer = window.setTimeout(done, RETIRE_AFTER_MS);
    if (!node) return () => window.clearTimeout(timer);
    node.addEventListener("playing", done);
    node.addEventListener("seeked", done);
    return () => {
      window.clearTimeout(timer);
      node.removeEventListener("playing", done);
      node.removeEventListener("seeked", done);
    };
  }, [retiring, node, close]);

  // Paused: the video shows the playhead's frame (or the skimmed one).
  useEffect(() => {
    if (!node || !player || playing) return;
    const show = () => {
      const t = skim?.get() ?? playhead.get();
      if (Math.abs(node.currentTime - t) > 0.01) node.currentTime = t;
      player.pump(t);
    };
    show();
    const stop = playhead.subscribe(show);
    const stopSkim = skim?.subscribe(show);
    return () => {
      stop();
      stopSkim?.();
    };
  }, [node, player, playing, playhead, skim]);

  // Playing: the video plays the film on its own clock; the playhead reads it every frame.
  useEffect(() => {
    if (!node || !live || !playing) return;
    const total = streamRef.current?.duration ?? node.duration;
    if (playhead.get() >= total - 0.05) playhead.set(0);
    node.currentTime = playhead.get();
    let expected = playhead.get();
    // A play the browser refuses (no user activation left when the stream takes over) leaves the transport paused:
    // a player that shows Pause over a frozen picture says nothing is wrong (#3507 replay dd9000a0).
    const refused = (error: unknown) => {
      if (playRefused(error)) endRef.current();
    };
    void node.play().catch(refused);
    let frame = 0;
    const tick = () => {
      const asked = playhead.get();
      if (Math.abs(asked - expected) > SEEK_GAP_S) {
        // A seek while playing: the video goes there and buffers from there.
        node.currentTime = asked;
        expected = asked;
      } else {
        expected = node.currentTime;
        playhead.set(expected);
      }
      frame = requestAnimationFrame(tick);
    };
    const ended = () => {
      if (loop) {
        node.currentTime = 0;
        playhead.set(0);
        expected = 0;
        void node.play().catch(refused);
      } else {
        playhead.set(total);
        endRef.current();
      }
    };
    // A stall holds the video until the buffer holds enough for the speed (#4102): the browser resumes on the first
    // frames that arrive, and at 2x it played and stopped in turn. The transport stays on Play meanwhile.
    let held = 0;
    const release = () => {
      window.clearInterval(held);
      held = 0;
    };
    const wait = () => {
      setWaiting(true);
      if (held || node.ended) return;
      node.pause();
      held = window.setInterval(() => {
        if (!resumeReady(node.buffered, node.currentTime, rateRef.current, total)) return;
        release();
        void node.play().catch(refused);
      }, PUMP_EVERY_MS);
    };
    const go = () => {
      release();
      setWaiting(false);
    };
    node.addEventListener("ended", ended);
    node.addEventListener("waiting", wait);
    node.addEventListener("playing", go);
    frame = requestAnimationFrame(tick);
    return () => {
      release();
      cancelAnimationFrame(frame);
      node.removeEventListener("ended", ended);
      node.removeEventListener("waiting", wait);
      node.removeEventListener("playing", go);
      node.pause();
      setWaiting(false);
      buffered?.set(null);
    };
  }, [node, live, playing, loop, playhead, buffered]);

  const attachFor = useCallback(
    (streamKey: string) => {
      const known = attachers.current.get(streamKey);
      if (known) return known;
      const attach = (video: HTMLVideoElement | null) => {
        setNodes((previous) => {
          if (video ? previous[streamKey] === video : !(streamKey in previous)) return previous;
          const next = { ...previous };
          if (video) next[streamKey] = video;
          else delete next[streamKey];
          return next;
        });
        if (!video) return;
        video.oncanplay = () => setPlayable((previous) => (previous.has(streamKey) ? previous : new Set(previous).add(streamKey)));
        video.onerror = () => {
          const error = video.error;
          const why = `its video element failed${error ? ` (media error ${error.code}${error.message ? `: ${error.message}` : ""})` : ""}`;
          console.warn("The one-stream preview fell back to the compositor:", why);
          lose(streamKey, why);
        };
      };
      attachers.current.set(streamKey, attach);
      return attach;
    },
    [lose],
  );

  // The stream that retires first (under), then the one that plays, then the one loading (never shown).
  const videos: OneStreamVideo[] = [];
  for (const [streamKey, shown] of [
    [retiring, true],
    [current, live],
    [pending, false],
  ] as const) {
    const url = streamKey ? players.current.get(streamKey)?.url : undefined;
    if (streamKey && url) videos.push({ key: streamKey, url, attach: attachFor(streamKey), shown });
  }

  // Why the compositor plays, in words: the stream failed (and why), or what the plan still lacks.
  const reason = live ? null : key && lost === key ? `the one stream failed: ${lostWhy ?? "its player stopped"}` : problem;
  return { live, url: player?.url ?? null, videos, waiting, reason };
}
