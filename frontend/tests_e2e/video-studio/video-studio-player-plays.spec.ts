import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { expect, test, type Page } from '@playwright/test';
import { ok, withAdmin } from '../helpers';

/**
 * The editor preview plays like a video player (#3507): press Play and it plays, picture, voice and music, with no
 * stall after its start buffer, no speed pulled for sync, no hold or dropout at a scene boundary, unthrottled and on
 * Fast 4G, from the start and from a seek. `video-studio-player-sync.spec.ts` (#3450) holds the sync of one cut; this
 * spec measures a longer film the way a viewer sees it, and fails on the thresholds of #3507.
 *
 * The stack has no speech or music model: each scene's narration and the bed are served from fixtures by injecting
 * them into the preview the backend answers (the only part of the response mocked). The picture is a real upload:
 * one 4 s VP9 take, cut into SCENES scenes of 2 s, each with its own narration element.
 *
 * Each case runs twice: with the separate narration and bed elements (the fallback while the one soundtrack is being
 * mixed), and with the one soundtrack (`video.editor.soundtrack`, the narrations and the bed mixed as one track), read
 * as both the voice and the bed.
 *
 * The metrics are printed (console.warn) on one `PLAYER-METRICS` line per case and attached as JSON, so a run reports the numbers
 * whether it passes or not; every criterion is a soft expectation, so a red run names every one it misses.
 */

const FIXTURES = fileURLToPath(new URL('./fixtures', import.meta.url));
const SCENES = 30;
const SCENE_S = 2;
/** How long each case plays, in film seconds. */
const PLAY_S = 20;
/** Where the seek cases start, as a share of the film. */
const SEEK_SHARE = 0.5;
const SAMPLE_MS = 250;
/** #3507 acceptance, unthrottled. */
const FIRST_PICTURE_MS = 2_000;
const FIRST_VOICE_MS = 2_000;
const FIRST_MUSIC_MS = 3_000;
const MAX_DRIFT_S = 0.1;
/** Fast 4G: at most one stall per this many film seconds after the start. */
const FAST_4G_SECONDS_PER_STALL = 300;
/** A picture that advances less than this share of the wall clock over a sample has stalled. */
const STALL_SHARE = 0.5;
/** Seconds around a scene start in which a stall counts as a hold at the boundary. */
const BOUNDARY_S = 0.5;
/** The jitter window around each scene boundary, in film seconds (#3507, 4 Dec 2026: picture and sound "vibrate" for
 * half a second at almost every scene change). */
const JITTER_BEFORE_S = 0.3;
const JITTER_AFTER_S = 0.7;
/** How far before a boundary the incoming take's events are traced (its warm-up starts 1.5 s before its scene). */
const IN_TRACE_S = 2;
/** How far past its first frame the incoming take's events are still traced: a take whose `play` lands after its
 * first frame (a seeked frame shown paused) starts behind the sound and stays there below the half-second catch-up
 * (#3507, drift 0.15..0.18 s peaking just past the first boundary on e0b9bbd2 and 0c719241). */
const IN_TRACE_AFTER_S = 0.3;
/** One frame of the fixture film (30 fps): a picture step past two of them is a skip, a hold past two a repeat. */
const FRAME_S = 1 / 30;
/** A sound whose time moves away from the wall clock by more than this between two reads is heard as a jump. */
const AUDIO_JUMP_S = 0.04;

/** The transitions the fixture cycles through, each TRANSITION_S long but the cut. */
const TRANSITIONS = ['cut', 'crossfade', 'fade_black', 'slide_left', 'zoom', 'wipe', 'blur', 'whip', 'flash', 'slide_up'] as const;
const TRANSITION_S = 0.3;
function transitionOf(index: number): { type: string; duration: number } {
  const type = TRANSITIONS[index % TRANSITIONS.length];
  return { type, duration: type === 'cut' ? 0 : TRANSITION_S };
}

let projectId = '';

// Quarantined from the merge queue (#3988): a single `pictureWaits` hold of the multi-element compositor on a loaded
// runner (one 250 ms sample, `stallEvents` picture -1, waits true) ejected backend-only entries (merge_group runs
// 47577177607, 47589114434, 47589394141). The nightly and main runs keep measuring it with the same PLAYER-METRICS;
// the #3507 slice that re-gates this spec on the one-stream player (#3762) removes the quarantine.
test.skip(process.env.GITHUB_EVENT_NAME === 'merge_group', 'quarantined from the merge queue until #3988');

test.beforeAll(async () => {
  projectId = await withAdmin(async (apiCtx, headers) => {
    const upload = await ok(
      await apiCtx.post('/api/v1/video-studio/files', {
        headers,
        multipart: {
          file: { name: 'take.webm', mimeType: 'video/webm', buffer: readFileSync(path.join(FIXTURES, 'take.webm')) },
        },
      }),
      'upload the take',
    );
    const fileId = (await upload.json()).file_id as string;
    // Every transition the editor offers comes in turn (#3507, 4 Dec 2026: the picture blinks at cuts AND transitions).
    const scenes = Array.from({ length: SCENES }, (_, i) => ({
      type: 'clip',
      file_id: fileId,
      trim_start: (i % 2) * SCENE_S,
      trim_end: (i % 2) * SCENE_S + SCENE_S,
      transition: transitionOf(i),
    }));
    const created = await ok(
      await apiCtx.post('/api/v1/video-studio/projects', {
        headers,
        data: { spec: { title: 'E2E player plays', freestyle: true, scenes } },
      }),
      'create the video',
    );
    return (await created.json()).id as string;
  });
});

test.afterAll(async () => {
  if (!projectId) return;
  await withAdmin((apiCtx, headers) => apiCtx.delete(`/api/v1/video-studio/projects/${projectId}`, { headers })).catch(
    () => undefined,
  );
});

/** A mono 8 kHz tone as long as the film: the bed. */
function toneWav(seconds: number): Buffer {
  const rate = 8_000;
  const n = Math.round(seconds * rate);
  const buf = Buffer.alloc(44 + n * 2);
  buf.write('RIFF', 0);
  buf.writeUInt32LE(36 + n * 2, 4);
  buf.write('WAVE', 8);
  buf.write('fmt ', 12);
  buf.writeUInt32LE(16, 16);
  buf.writeUInt16LE(1, 20);
  buf.writeUInt16LE(1, 22);
  buf.writeUInt32LE(rate, 24);
  buf.writeUInt32LE(rate * 2, 28);
  buf.writeUInt16LE(2, 32);
  buf.writeUInt16LE(16, 34);
  buf.write('data', 36);
  buf.writeUInt32LE(n * 2, 40);
  for (let i = 0; i < n; i++) buf.writeInt16LE(Math.round(3_000 * Math.sin((2 * Math.PI * 220 * i) / rate)), 44 + i * 2);
  return buf;
}

interface Line {
  start: number;
  seconds: number;
}

type Sound = 'separate' | 'soundtrack';

/** The narrations (one per scene, `voice-<index>.wav`), the bed and the soundtrack, served with byte ranges; the scenes' lines. */
async function serveSources(page: Page, sound: Sound): Promise<Line[]> {
  const voice = readFileSync(path.join(FIXTURES, 'voice.wav'));
  const bed = toneWav(SCENES * SCENE_S + 5);
  await page.route('**/e2e-fixture/*.wav', async (route) => {
    const url = route.request().url();
    const body = url.includes('/bed') || url.includes('/soundtrack') ? bed : voice;
    const range = /bytes=(\d+)-(\d*)/.exec(route.request().headers()['range'] ?? '');
    const headers = { 'Accept-Ranges': 'bytes', 'Content-Type': 'audio/wav' };
    if (!range) {
      await route.fulfill({ status: 200, headers: { ...headers, 'Content-Length': String(body.length) }, body });
      return;
    }
    const start = Number(range[1]);
    const end = range[2] ? Math.min(Number(range[2]), body.length - 1) : body.length - 1;
    await route.fulfill({
      status: 206,
      headers: { ...headers, 'Content-Range': `bytes ${start}-${end}/${body.length}`, 'Content-Length': String(end - start + 1) },
      body: body.subarray(start, end + 1),
    });
  });
  const lines: Line[] = [];
  await page.route(`**/api/v1/video-studio/projects/${projectId}/preview`, async (route) => {
    const response = await route.fetch();
    const preview = await response.json();
    const scenes = (preview.document?.scenes ?? []) as { id: string; start: number; end: number }[];
    lines.length = 0;
    preview.narration = scenes.map((scene, i) => {
      lines.push({ start: scene.start, seconds: scene.end - scene.start });
      return {
        scene_id: scene.id,
        start: scene.start,
        seconds: scene.end - scene.start,
        text: `Scene ${i + 1}`,
        state: 'ready',
        audio_url: `/e2e-fixture/voice-${i}.wav`,
        key: `e2e-voice-${i}`,
        error: null,
        cues: [],
      };
    });
    preview.voice = { state: 'on', volume: 1, error: null };
    preview.music = { url: '/e2e-fixture/bed.wav', key: 'e2e-bed', volume: 0.5, duck: null, source: 'file', state: null };
    preview.soundtrack =
      sound === 'soundtrack' ? { url: '/e2e-fixture/soundtrack.wav', key: 'e2e-soundtrack', state: 'ready', error: null } : null;
    await route.fulfill({ response, json: preview });
  });
  return lines;
}

/** Every value written to a media element's playbackRate, in the editor and in the compositor frame. */
async function recordRates(page: Page): Promise<void> {
  await page.addInitScript(() => {
    const own = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'playbackRate');
    if (!own?.get || !own.set) return;
    const { get, set } = own;
    Object.defineProperty(HTMLMediaElement.prototype, 'playbackRate', {
      configurable: true,
      get() {
        return get.call(this);
      },
      set(value: number) {
        try {
          const top = window.top as unknown as { __e2eRates?: number[] };
          (top.__e2eRates ??= []).push(value);
        } catch {
          // A cross-origin parent: not the editor's frame.
        }
        set.call(this, value);
      },
    });
  });
}

/** What the jitter probe records, in every frame of the page (the editor and the compositor iframe). `at` is an
 * absolute time (timeOrigin + performance.now) so the two frames' records share one clock. */
interface JitterEvent {
  at: number;
  kind: 'write' | 'seeking' | 'seeked' | 'loadeddata' | 'canplay' | 'waiting' | 'pause' | 'play' | 'playing' | 'flip';
  el: string;
  /** A media element's readyState when the event fired (a write: before it). */
  ready?: number;
  /** A write: whether the element was playing, and how far it moved it (seconds). */
  playing?: boolean;
  moved?: number;
}
interface JitterFrame {
  at: number;
  el: string;
  media: number;
  /** Whether the viewer could see the video when it presented the frame: a take warmed up or prerolled in a hidden
   * layer presents frames nobody sees (#3507, b5970d2d: the next scene's warm-up, 1.5 s before its own boundary,
   * was read as a second, late element coming in at the boundary before it). */
  shown: boolean;
}
/** One read of the editor's loop, every animation frame: the picture clock and the sound it plays. */
interface JitterTick {
  at: number;
  clock: number | null;
  sound: { el: string; time: number; paused: boolean; seeking: boolean } | null;
}
interface JitterLog {
  on: boolean;
  events: JitterEvent[];
  frames: JitterFrame[];
  ticks: JitterTick[];
}

/**
 * The jitter probe (#3507 reopened 4 Dec 2026): every currentTime write and every seeking, waiting, pause and play of
 * a media element, every picture frame a video presents (requestVideoFrameCallback), and every layer holding a video
 * shown or hidden, recorded in each frame of the page into the top window's log while `on`.
 */
async function recordJitter(page: Page): Promise<void> {
  await page.addInitScript(() => {
    const top = window.top as unknown as { __e2eJitter?: JitterLog } | null;
    try {
      if (!top || !(top as unknown as Window).document) return;
    } catch {
      return; // A cross-origin parent: not the editor's frame.
    }
    const log = (top.__e2eJitter ??= { on: false, events: [], frames: [], ticks: [] });
    const abs = () => performance.timeOrigin + performance.now();
    const where = window === (top as unknown as Window) ? 'host' : 'frame';
    const ids = new WeakMap<Element, string>();
    let count = 0;
    const idOf = (node: Element) => {
      let id = ids.get(node);
      if (!id) {
        id = `${where}:${node.tagName.toLowerCase()}:${(node as HTMLElement).dataset?.testid ?? ''}#${++count}`;
        ids.set(node, id);
      }
      return id;
    };
    const own = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'currentTime');
    if (own?.get && own.set) {
      const { get, set } = own;
      Object.defineProperty(HTMLMediaElement.prototype, 'currentTime', {
        configurable: true,
        get() {
          return get.call(this);
        },
        set(value: number) {
          if (log.on) {
            const was = get.call(this) as number;
            log.events.push({
              at: abs(),
              kind: 'write',
              el: idOf(this),
              playing: !this.paused,
              moved: value - was,
              ready: (this as HTMLMediaElement).readyState,
            });
          }
          set.call(this, value);
        },
      });
    }
    for (const kind of ['seeking', 'seeked', 'loadeddata', 'canplay', 'waiting', 'pause', 'play', 'playing'] as const) {
      document.addEventListener(
        kind,
        (event) => {
          if (log.on && event.target instanceof HTMLMediaElement)
            log.events.push({ at: abs(), kind, el: idOf(event.target), ready: event.target.readyState });
        },
        true,
      );
    }
    // The picture's cadence: each frame a video presents, with its media time.
    type FrameCallback = (now: number, meta: { mediaTime: number }) => void;
    const watched = new WeakSet<HTMLVideoElement>();
    document.addEventListener(
      'play',
      (event) => {
        const video = event.target;
        if (!(video instanceof HTMLVideoElement) || watched.has(video)) return;
        const rvfc = (video as unknown as { requestVideoFrameCallback?: (cb: FrameCallback) => number }).requestVideoFrameCallback;
        if (!rvfc) return;
        watched.add(video);
        const step: FrameCallback = (now, meta) => {
          if (log.on) {
            const seen = (video as unknown as { checkVisibility?: (o?: { visibilityProperty?: boolean }) => boolean }).checkVisibility;
            const shown = video.isConnected && (seen ? seen.call(video, { visibilityProperty: true }) : true);
            log.frames.push({ at: performance.timeOrigin + now, el: idOf(video), media: meta.mediaTime, shown });
          }
          rvfc.call(video, step);
        };
        rvfc.call(video, step);
      },
      true,
    );
    // A layer holding a video shown or hidden (an element swap at a cut).
    const display = (style: string | null) => /display:\s*([a-z-]+)/.exec(style ?? '')?.[1] ?? '';
    const observe = () =>
      new MutationObserver((records) => {
        if (!log.on) return;
        for (const r of records) {
          const node = r.target as HTMLElement;
          if (display(r.oldValue) === (node.style?.display ?? '') || !node.querySelector?.('video')) continue;
          log.events.push({ at: abs(), kind: 'flip', el: idOf(node) });
        }
      }).observe(document, { attributes: true, attributeFilter: ['style'], attributeOldValue: true, subtree: true });
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', observe, { once: true });
    else observe();
  });
}

/** Starts the probe, and the editor-side read of the picture clock and the sound on every animation frame. */
async function startJitter(page: Page): Promise<void> {
  await page.evaluate(() => {
    const w = window as unknown as { __e2eJitter?: JitterLog; __e2eJitterLoop?: number };
    const log = (w.__e2eJitter ??= { on: false, events: [], frames: [], ticks: [] });
    log.events.length = 0;
    log.frames.length = 0;
    log.ticks.length = 0;
    log.on = true;
    const ids = new WeakMap<Element, string>();
    let count = 0;
    const read = () => {
      const frame = document.querySelector<HTMLIFrameElement>('iframe[src*="/video-studio/preview-page"]');
      const xtm = (frame?.contentWindow as unknown as { __xtm?: { clock?: () => number | null } } | null)?.__xtm;
      const node =
        document.querySelector<HTMLAudioElement>('[data-testid="video.editor.soundtrack"]') ??
        document.querySelector<HTMLAudioElement>('[data-testid="video.editor.music"]');
      let el = '';
      if (node) {
        el = ids.get(node) ?? `sound#${++count}`;
        ids.set(node, el);
      }
      log.ticks.push({
        at: performance.timeOrigin + performance.now(),
        clock: xtm?.clock?.() ?? null,
        sound: node ? { el, time: node.currentTime, paused: node.paused, seeking: node.seeking } : null,
      });
      if (log.on) w.__e2eJitterLoop = requestAnimationFrame(read);
    };
    w.__e2eJitterLoop = requestAnimationFrame(read);
  });
}

async function stopJitter(page: Page): Promise<JitterLog & { origin: number }> {
  return page.evaluate(() => {
    const w = window as unknown as { __e2eJitter?: JitterLog; __e2eJitterLoop?: number };
    const log = w.__e2eJitter ?? { on: false, events: [], frames: [], ticks: [] };
    log.on = false;
    if (w.__e2eJitterLoop) cancelAnimationFrame(w.__e2eJitterLoop);
    return { ...log, origin: performance.timeOrigin };
  });
}

/** What happened around one scene boundary while the film played on. */
interface BoundaryJitter {
  boundary: number;
  /** currentTime writes on the soundtrack or the bed, or on a playing video or voice; seeking events of those. */
  seeks: number;
  /** Every currentTime write on any element in the window, a paused element's prime included (evidence). */
  writes: number;
  /** Picture clock steps back, past two frames ahead of the wall clock, or held past two frames; frames a video
   * presented out of order or after a gap past two frame periods. */
  backward: number;
  skipped: number;
  repeated: number;
  /** Of `repeated`: the editor's picture clock held (the rest are frames a video presented late). */
  repeatedClock: number;
  /** Late frames by the part their video plays at this boundary: `out` (the scene leaving), `in` (the scene coming
   * in), `warm` (a later take warming up), so a repeat is put on the element that shows it (#3507, 4 Dec 2026). */
  repeatedBy: Record<string, number>;
  /** Each late frame as part, film seconds from the boundary and the gap before it in ms (`out-0.120/83`), so the
   * next reading puts a repeat on the instant it happens (#3507, e81d4bf5: out and in about even, cause unread). */
  repeatAt: string[];
  /** `waits` by the same parts, `sound` for an element that presents no picture. */
  waitsBy: Record<string, number>;
  /** Film seconds from the boundary to the first frame the incoming scene's video presented in the window (null:
   * none came in, or it had presented one before): a late first frame leaves its layer empty under a transition. */
  inFirstFrameS: number | null;
  /** What the incoming scene's video did from IN_TRACE_S before the boundary to its first frame: each event as
   * kind, readyState and film seconds from the boundary (`play3@-0.012`), so a late first frame names its cause: no
   * seek before the boundary, a seek still pending, or a play that took long to present (#3507, c391a9f3). */
  inTrace: string[];
  /** The sound (soundtrack, else bed) moved away from the wall clock by more than AUDIO_JUMP_S, or paused. */
  audioJumps: number;
  waits: number;
  flips: number;
}

/** The film time at an absolute instant: the editor's tick read last before it (the picture clock the eye follows). */
function filmClock(log: JitterLog): (at: number) => number | null {
  const ticks = log.ticks.filter((t) => t.clock !== null);
  return (at: number): number | null => {
    if (!ticks.length) return null;
    let lo = 0;
    let hi = ticks.length - 1;
    if (at < ticks[0].at) return null;
    while (hi - lo > 1) {
      const mid = (lo + hi) >> 1;
      if (ticks[mid].at <= at) lo = mid;
      else hi = mid;
    }
    return ticks[ticks[hi].at <= at ? hi : lo].clock;
  };
}

/** Per boundary: the window [b - JITTER_BEFORE_S, b + JITTER_AFTER_S] of film time, read off the editor's ticks. */
function jitter(log: JitterLog & { origin: number }, lines: Line[], from: number, played: number): BoundaryJitter[] {
  const ticks = log.ticks.filter((t) => t.clock !== null);
  if (ticks.length < 2) return [];
  const filmAt = filmClock(log);
  const end = from + played;
  const boundaries = lines.map((l) => l.start).filter((b) => b > from + JITTER_AFTER_S && b + JITTER_AFTER_S < end);
  const out = boundaries.map((boundary) => ({
    boundary,
    seeks: 0,
    writes: 0,
    backward: 0,
    skipped: 0,
    repeated: 0,
    repeatedClock: 0,
    repeatedBy: {} as Record<string, number>,
    repeatAt: [] as string[],
    waitsBy: {} as Record<string, number>,
    inFirstFrameS: null as number | null,
    inTrace: [] as string[],
    audioJumps: 0,
    waits: 0,
    flips: 0,
  }));
  // Each video's frames on the film clock: what it does around a boundary tells its part there.
  // Only the frames the viewer could see: a hidden layer's warm-up and preroll are neither late nor repeated.
  const frames = log.frames.filter((f) => f.shown);
  const filmOf = new Map<string, number[]>();
  for (const f of frames) {
    const t = filmAt(f.at);
    if (t === null) continue;
    const times = filmOf.get(f.el) ?? [];
    times.push(t);
    filmOf.set(f.el, times);
  }
  const sound = (el: string) => el.includes('video.editor.soundtrack') || el.includes('video.editor.music');
  const roleAt = (el: string, b: number): string => {
    const times = filmOf.get(el);
    if (!times?.length) return sound(el) || el.includes(':audio:') ? 'sound' : 'other';
    if (times.some((t) => t >= b - JITTER_BEFORE_S && t <= b - 0.05)) return 'out';
    if (times.some((t) => t > b + JITTER_AFTER_S && t <= b + JITTER_AFTER_S + 0.8)) return 'in';
    return 'warm';
  };
  const bump = (counts: Record<string, number>, key: string) => {
    counts[key] = (counts[key] ?? 0) + 1;
  };
  for (const b of out) {
    for (const [el, times] of filmOf) {
      if (roleAt(el, b.boundary) !== 'in') continue;
      const first = Math.min(...times.filter((t) => t >= b.boundary - JITTER_BEFORE_S));
      if (!Number.isFinite(first)) continue;
      b.inFirstFrameS = Math.round((first - b.boundary) * 1000) / 1000;
      // Which element (its part and number): a boundary can bring in several (#3507, 0374a761).
      b.inTrace.push(`[${el.replace(/^frame:video:/, '')}]`);
      for (const e of log.events) {
        if (e.el !== el) continue;
        const t = filmAt(e.at);
        if (t === null || t < b.boundary - IN_TRACE_S || t > first + IN_TRACE_AFTER_S) continue;
        b.inTrace.push(`${e.kind}${e.ready ?? ''}@${(t - b.boundary).toFixed(3)}`);
      }
      b.inTrace.push(`frame@${(first - b.boundary).toFixed(3)}`);
    }
  }
  const near = (t: number | null) =>
    t === null ? undefined : out.find((b) => t >= b.boundary - JITTER_BEFORE_S && t <= b.boundary + JITTER_AFTER_S);
  const seekingPlaying = new Set<string>();
  for (const e of log.events) {
    const b = near(filmAt(e.at));
    if (e.kind === 'play' || e.kind === 'playing') seekingPlaying.add(e.el);
    if (e.kind === 'pause') seekingPlaying.delete(e.el);
    if (!b) continue;
    if (e.kind === 'write') {
      b.writes += 1;
      if (sound(e.el) || e.playing) b.seeks += 1;
    } else if (e.kind === 'seeking' && (sound(e.el) || seekingPlaying.has(e.el))) b.seeks += 1;
    else if (e.kind === 'waiting') {
      b.waits += 1;
      bump(b.waitsBy, roleAt(e.el, b.boundary));
    }
    else if (e.kind === 'pause' && sound(e.el)) b.audioJumps += 1;
    else if (e.kind === 'flip') b.flips += 1;
  }
  // The picture clock, frame to frame of the editor.
  let still = 0;
  for (let i = 1; i < ticks.length; i++) {
    const a = ticks[i - 1];
    const z = ticks[i];
    const wall = (z.at - a.at) / 1000;
    const step = (z.clock as number) - (a.clock as number);
    const b = near(z.clock);
    still = step === 0 ? still + wall : 0;
    if (!b) continue;
    if (step < -FRAME_S / 2) b.backward += 1;
    else if (step - wall > 2 * FRAME_S) b.skipped += 1;
    else if (step === 0 && still > 2 * FRAME_S && still - wall <= 2 * FRAME_S) {
      b.repeated += 1;
      b.repeatedClock += 1;
    }
    // The sound against the wall clock, both reads playing and settled.
    if (a.sound && z.sound && a.sound.el === z.sound.el && !a.sound.paused && !z.sound.paused && !a.sound.seeking && !z.sound.seeking) {
      if (Math.abs(z.sound.time - a.sound.time - wall) > AUDIO_JUMP_S) b.audioJumps += 1;
    }
  }
  // Each video's presented frames: out of order, or after a gap past two frame periods while it plays on screen.
  const last = new Map<string, JitterFrame>();
  for (const f of [...frames].sort((x, y) => x.at - y.at)) {
    const prev = last.get(f.el);
    last.set(f.el, f);
    if (!prev) continue;
    const b = near(filmAt(f.at));
    if (!b) continue;
    if (f.media < prev.media - FRAME_S / 2) b.backward += 1;
    else if (f.at - prev.at > 2 * FRAME_S * 1000 + 8 && f.at - prev.at < 1000) {
      b.repeated += 1;
      const role = roleAt(f.el, b.boundary);
      bump(b.repeatedBy, role);
      const t = filmAt(f.at) as number;
      b.repeatAt.push(`${role}${(t - b.boundary).toFixed(3)}/${Math.round(f.at - prev.at)}`);
    }
  }
  return out;
}

/** The late frames of the shown videos away from every boundary, outside [b - JITTER_BEFORE_S, b + JITTER_AFTER_S]:
 * the rate a boundary's `repeated` is read against. Repeats as frequent mid-scene as around the cuts are the runner's
 * decode or compositing pace, not a boundary defect (#3762, 47795397314: out and in late frames about even, every
 * boundary jittery whatever the clock and preroll experiment). */
function midScene(log: JitterLog, lines: Line[], from: number, played: number): { seconds: number; repeated: number; perSecond: number } {
  const filmAt = filmClock(log);
  const end = from + played;
  const starts = lines.map((l) => l.start);
  const away = (t: number) => t > from + JITTER_AFTER_S && t < end && starts.every((b) => t < b - JITTER_BEFORE_S || t > b + JITTER_AFTER_S);
  let repeated = 0;
  const last = new Map<string, JitterFrame>();
  for (const f of log.frames.filter((x) => x.shown).sort((x, y) => x.at - y.at)) {
    const prev = last.get(f.el);
    last.set(f.el, f);
    if (!prev) continue;
    const t = filmAt(f.at);
    if (t === null || !away(t)) continue;
    if (f.at - prev.at > 2 * FRAME_S * 1000 + 8 && f.at - prev.at < 1000) repeated += 1;
  }
  // Film seconds away from the boundaries, on a 10 ms grid.
  let steps = 0;
  for (let t = from; t < end; t += 0.01) if (away(t)) steps += 1;
  const seconds = Math.round(steps) / 100;
  return { seconds, repeated, perSecond: seconds > 0 ? Math.round((repeated / seconds) * 100) / 100 : 0 };
}

/** A frame of the page as the compositor presented it (CDP screencast): its absolute time (ms) and JPEG. */
interface StageShot {
  at: number;
  data: string;
  deviceWidth: number;
}

/** Records what the eye sees: every composited frame of the page, while the film plays. */
async function startScreencast(page: Page): Promise<() => Promise<StageShot[]>> {
  const cdp = await page.context().newCDPSession(page);
  const shots: StageShot[] = [];
  cdp.on('Page.screencastFrame', (frame) => {
    shots.push({
      at: (frame.metadata.timestamp ?? Date.now() / 1000) * 1000,
      data: frame.data,
      deviceWidth: frame.metadata.deviceWidth,
    });
    void cdp.send('Page.screencastFrameAck', { sessionId: frame.sessionId }).catch(() => undefined);
  });
  await cdp.send('Page.startScreencast', { format: 'jpeg', quality: 70, maxWidth: 640, maxHeight: 400, everyNthFrame: 1 });
  return async () => {
    await cdp.send('Page.stopScreencast').catch(() => undefined);
    await cdp.detach().catch(() => undefined);
    return shots;
  };
}

const THUMB_W = 16;
const THUMB_H = 9;

/** Each shot cropped to the stage and shrunk to a 16 x 9 grey thumbnail (0 to 255), decoded in a blank page. */
async function thumbnails(page: Page, shots: StageShot[], box: { x: number; y: number; width: number; height: number }): Promise<number[][]> {
  const lab = await page.context().newPage();
  try {
    const out: number[][] = [];
    for (let i = 0; i < shots.length; i += 40) {
      const batch = shots.slice(i, i + 40).map((s) => ({ data: s.data, deviceWidth: s.deviceWidth }));
      out.push(
        ...(await lab.evaluate(
          async ({ batch, box, w, h }) => {
            const res: number[][] = [];
            for (const s of batch) {
              const bytes = Uint8Array.from(atob(s.data), (c) => c.charCodeAt(0));
              const bmp = await createImageBitmap(new Blob([bytes], { type: 'image/jpeg' }));
              const k = bmp.width / (s.deviceWidth || bmp.width);
              const canvas = new OffscreenCanvas(w, h);
              const g = canvas.getContext('2d');
              if (!g) throw new Error('no 2d context');
              g.drawImage(bmp, box.x * k, box.y * k, box.width * k, box.height * k, 0, 0, w, h);
              const px = g.getImageData(0, 0, w, h).data;
              const grey: number[] = [];
              for (let p = 0; p < px.length; p += 4) grey.push((px[p] + px[p + 1] + px[p + 2]) / 3);
              res.push(grey);
            }
            return res;
          },
          { batch, box, w: THUMB_W, h: THUMB_H },
        )),
      );
    }
    return out;
  } finally {
    await lab.close();
  }
}

const mean = (a: number[]) => a.reduce((n, v) => n + v, 0) / a.length;
const spread = (a: number[]) => {
  const m = mean(a);
  return Math.sqrt(a.reduce((n, v) => n + (v - m) ** 2, 0) / a.length);
};
const distance = (a: number[], b: number[]) => a.reduce((n, v, i) => n + Math.abs(v - b[i]), 0) / a.length;
/** A frame this much closer to one scene than the other shows that scene (grey levels, mean absolute). */
const SHOWS_MARGIN = 8;
/** Two scenes this far apart can be told apart on a thumbnail. */
const DISTINCT = 12;

/** What the eye saw around one boundary. */
interface BoundaryBlink {
  boundary: number;
  transition: string;
  shots: number;
  /** A frame darker than half of both scenes (out of a fade to black), or flat (an empty stage) where neither is. */
  dark: number;
  /** The outgoing scene shown again after the incoming one came in, or the incoming one before its start. */
  flashes: number;
  /** Each dark frame as film seconds from the boundary, its mean grey and the floor (`0.083:41/96`), so a blink is put
   * on the moment of the transition it falls in (#3507, e81d4bf5: zoom on nearly every case). */
  darkAt: string[];
}

function blinks(
  shots: StageShot[],
  thumbs: number[][],
  filmAt: (at: number) => number | null,
  lines: Line[],
  from: number,
  played: number,
): BoundaryBlink[] {
  const film = shots.map((s) => filmAt(s.at));
  const end = from + played;
  const out: BoundaryBlink[] = [];
  lines.forEach((line, index) => {
    const b = line.start;
    if (index === 0 || b <= from + JITTER_AFTER_S || b + JITTER_AFTER_S >= end) return;
    const tr = transitionOf(index);
    const nearest = (t: number) => {
      let best = -1;
      film.forEach((f, i) => {
        if (f !== null && (best < 0 || Math.abs(f - t) < Math.abs((film[best] as number) - t))) best = i;
      });
      return best >= 0 && Math.abs((film[best] as number) - t) < 0.15 ? thumbs[best] : null;
    };
    const before = nearest(b - 0.2);
    const after = nearest(b + JITTER_AFTER_S - 0.1);
    const r: BoundaryBlink = { boundary: b, transition: tr.type, shots: 0, dark: 0, flashes: 0, darkAt: [] };
    out.push(r);
    if (!before || !after) return;
    const floor = Math.min(mean(before), mean(after));
    const flat = Math.min(spread(before), spread(after)) > 6;
    const distinct = distance(before, after) > DISTINCT;
    const edge = 2 * FRAME_S;
    film.forEach((f, i) => {
      if (f === null || f < b - JITTER_BEFORE_S || f > b + JITTER_AFTER_S) return;
      r.shots += 1;
      const t = thumbs[i];
      const inTransition = f >= b - edge && f <= b + tr.duration + edge;
      // A fade to black is dark, and a flash a flat white burst, by design inside their transition.
      const designed = inTransition && (tr.type === 'fade_black' || (tr.type === 'flash' && mean(t) >= floor));
      if (!designed && (mean(t) < 0.5 * floor || (flat && spread(t) < 2))) {
        r.dark += 1;
        r.darkAt.push(`${(f - b).toFixed(3)}:${Math.round(mean(t))}/${Math.round(floor)}`);
      }
      if (!distinct || inTransition) return;
      const toOut = distance(t, before);
      const toIn = distance(t, after);
      if (f > b && toOut + SHOWS_MARGIN < toIn) r.flashes += 1;
      else if (f < b && toIn + SHOWS_MARGIN < toOut) r.flashes += 1;
    });
  });
  return out;
}

/**
 * A boundary a viewer sees or hears jitter at, under the #3507 acceptance of 4 Dec 2026: a seek, a frame shown back or
 * skipped, a sound jump. Its repeated (late) frames are not judged one boundary at a time: the runner repeats frames as
 * often mid-scene (#3762, E2E 47803605819: 4.41/s around the cuts against 4.04/s away from them), so they are judged
 * against the mid-scene rate of the same attempt ({@link MAX_BOUNDARY_REPEAT_RATIO}).
 */
function jittery(b: BoundaryJitter): boolean {
  return b.seeks > 0 || b.backward + b.skipped > 1 || b.audioJumps > 0;
}

/** The late frames per second around the scene changes may be at most this many times the mid-scene rate of the same
 * attempt (Sam, 7 Dec 2026, #3507 acceptance, option A). */
const MAX_BOUNDARY_REPEAT_RATIO = 1.25;

/** Fast 4G as Chrome DevTools defines it. */
async function throttle(page: Page): Promise<void> {
  const cdp = await page.context().newCDPSession(page);
  await cdp.send('Network.enable');
  await cdp.send('Network.emulateNetworkConditions', {
    offline: false,
    latency: 165,
    downloadThroughput: (9 * 1024 * 1024) / 8,
    uploadThroughput: (1.5 * 1024 * 1024) / 8,
  });
}

interface Sample {
  /** The page's own clock (performance.now, ms) at the read: the samples are spaced by it, never by the test's clock
   * after the round trip, whose jitter alone read as a stall. */
  wall: number;
  picture: number | null;
  pictureWaits: boolean;
  /** The narration of the scene under the picture: its element's time and state; null when none is on the page. */
  voice: { time: number; paused: boolean } | null;
  line: number;
  bed: number;
  bedPaused: boolean;
  /** The voice or the bed element is seeking at the read: a drift read then is the seek's, recorded with the peak. */
  voiceSeeking: boolean;
  bedSeeking: boolean;
  /** The bed's (or soundtrack's) ready state at the read: a dip below 3 hands the clock from the sound to the picture. */
  bedReady: number;
}

/** Picture, voice and bed read in ONE synchronous task of the page, so the three are compared at one instant. */
async function sample(page: Page, lines: Line[]): Promise<Sample> {
  const read = await page.evaluate((spans) => {
    const frame = document.querySelector<HTMLIFrameElement>('iframe[src*="/video-studio/preview-page"]');
    const xtm = (frame?.contentWindow as unknown as { __xtm?: { clock?: () => number | null; pictureWaits?: () => boolean } } | null)
      ?.__xtm;
    const picture = xtm?.clock?.() ?? null;
    const line = picture === null ? -1 : spans.findIndex((s) => picture >= s.start && picture < s.start + s.seconds);
    // The one soundtrack, once it plays, is both the voice and the bed: read on the film's clock.
    const track = document.querySelector<HTMLAudioElement>('[data-testid="video.editor.soundtrack"]');
    const bedNode = document.querySelector<HTMLAudioElement>('[data-testid="video.editor.music"]');
    if (!frame || (!bedNode && !track)) return null;
    if (track && !bedNode) {
      const span = line >= 0 ? spans[line] : null;
      return {
        wall: performance.now(),
        picture,
        pictureWaits: xtm?.pictureWaits?.() ?? false,
        voice: span ? { time: track.currentTime - span.start, paused: track.paused } : null,
        line,
        bed: track.currentTime,
        bedPaused: track.paused,
        voiceSeeking: track.seeking,
        bedSeeking: track.seeking,
        bedReady: track.readyState,
      };
    }
    const bed = bedNode as HTMLAudioElement;
    const voice = Array.from(document.querySelectorAll<HTMLAudioElement>('[data-testid="video.editor.voice"]')).find((a) =>
      a.src.includes(`/voice-${line}.wav`),
    );
    return {
      wall: performance.now(),
      picture,
      pictureWaits: xtm?.pictureWaits?.() ?? false,
      voice: voice ? { time: voice.currentTime, paused: voice.paused } : null,
      line,
      bed: bed.currentTime,
      bedPaused: bed.paused,
      voiceSeeking: voice?.seeking ?? false,
      bedSeeking: bed.seeking,
      bedReady: bed.readyState,
    };
  }, lines);
  if (!read) throw new Error('the preview frame or the bed is not on the page');
  return read;
}

interface Metrics {
  case: string;
  from: number;
  firstPictureMs: number | null;
  firstVoiceMs: number | null;
  firstMusicMs: number | null;
  stalls: number;
  stalledMs: number;
  boundaryHolds: number[];
  rateWrites: number[];
  voiceDropouts: number[];
  bedDropouts: number;
  /**
   * The largest drift HELD over two consecutive samples (the smaller of the pair): the gap a viewer hears. The player
   * moves a sound back to the playhead on its next animation frame once the gap passes SOUND_RESEEK_S (0.08 s,
   * video-editor-model.ts), so a gap read once and gone at the next sample is the instant between a picture step and
   * that frame, not a sound out of sync (#3677: nightly 47262079862 read 0.105 to 0.121 s once, never seeking).
   */
  maxVoiceDriftS: number;
  maxBedDriftS: number;
  /**
   * Where each held peak was read (picture time), whether its sound was seeking then, the signed gap (sound minus
   * picture: positive when the sound is ahead) and the bed's ready state: which side drifts (#3762, drift held mid-scene).
   */
  maxVoiceDriftAt: { picture: number; seeking: boolean; signed: number; bedReady: number } | null;
  maxBedDriftAt: { picture: number; seeking: boolean; signed: number; bedReady: number } | null;
  /** The largest drift read at one sample, recorded as evidence only. */
  maxVoiceSpikeS: number;
  maxBedSpikeS: number;
  /** Each stall: picture time, whether the page said the picture waits, and the page ms it lasted. */
  stallEvents: { picture: number; waits: boolean; ms: number }[];
  /** Samples whose picture clock read nothing after the start (no stall by themselves: the next known read decides). */
  unknownSamples: number;
  played: number;
}

/** What the samples of one case say, the start counted from `pressed`. */
function measure(name: string, from: number, pressed: number, samples: Sample[], lines: Line[], rates: number[]): Metrics {
  const m: Metrics = {
    case: name,
    from,
    firstPictureMs: null,
    firstVoiceMs: null,
    firstMusicMs: null,
    stalls: 0,
    stalledMs: 0,
    boundaryHolds: [],
    rateWrites: rates.filter((r) => Math.abs(r - 1) > 0.01),
    voiceDropouts: [],
    bedDropouts: 0,
    maxVoiceDriftS: 0,
    maxBedDriftS: 0,
    maxVoiceDriftAt: null,
    maxBedDriftAt: null,
    maxVoiceSpikeS: 0,
    maxBedSpikeS: 0,
    stallEvents: [],
    unknownSamples: 0,
    played: 0,
  };
  let started = -1;
  let stalled = false;
  // The last sample whose picture clock read a time: the picture's advance is measured from it, on the page's clock.
  let known: Sample | null = null;
  // The drift each lane read at the previous sample, kept only when that sample was read: a held drift needs both.
  let lastVoice: { at: number; drift: number } | null = null;
  let lastBed: { at: number; drift: number } | null = null;
  let bedPausedAt = -2;
  for (let i = 0; i < samples.length; i++) {
    const s = samples[i];
    const picture = s.picture ?? -1;
    if (started < 0 && picture > from + 0.05) {
      started = i;
      m.firstPictureMs = s.wall - pressed;
    }
    if (m.firstVoiceMs === null && s.voice && !s.voice.paused && s.voice.time > 0.05) m.firstVoiceMs = s.wall - pressed;
    if (m.firstMusicMs === null && !s.bedPaused && s.bed > from + 0.05) m.firstMusicMs = s.wall - pressed;
    if (started < 0) continue;
    if (i === started) {
      known = s;
      continue;
    }
    const prev = samples[i - 1];
    // A picture clock that reads nothing at one sample says nothing of the picture: the next sample that reads a time
    // is measured from the last known one, so a picture that did not play is a stall there (and a film that never
    // reads again fails the window). #3677: one null read right after the start counted as a 263 ms stall.
    if (s.picture === null) m.unknownSamples += 1;
    const base = known ?? prev;
    const wall = (s.wall - base.wall) / 1000;
    const advanced = s.picture === null ? 0 : picture - (base.picture ?? picture);
    const stall = s.pictureWaits || (s.picture !== null && advanced < wall * STALL_SHARE);
    if (s.picture !== null) known = s;
    if (stall) {
      m.stalledMs += s.wall - prev.wall;
      if (!stalled) {
        m.stalls += 1;
        m.stallEvents.push({ picture: Math.round(picture * 100) / 100, waits: s.pictureWaits, ms: 0 });
        const near = lines.find((l) => Math.abs(picture - l.start) <= BOUNDARY_S && l.start > from);
        if (near) m.boundaryHolds.push(near.start);
      }
      const event = m.stallEvents.at(-1);
      if (event) event.ms += Math.round(s.wall - prev.wall);
    }
    stalled = stall;
    if (stall || s.picture === null || s.line < 0) continue;
    const line = lines[s.line];
    const offset = picture - line.start;
    if (offset > 0.2 && offset < line.seconds - 0.2) {
      if (!s.voice || s.voice.paused) m.voiceDropouts.push(Math.round(picture * 10) / 10);
      else {
        const drift = Math.abs(s.voice.time - offset);
        m.maxVoiceSpikeS = Math.max(m.maxVoiceSpikeS, drift);
        const held = lastVoice?.at === i - 1 ? Math.min(drift, lastVoice.drift) : 0;
        if (held > m.maxVoiceDriftS) {
          m.maxVoiceDriftS = held;
          m.maxVoiceDriftAt = {
            picture: Math.round(picture * 100) / 100,
            seeking: s.voiceSeeking,
            signed: Math.round((s.voice.time - offset) * 1000) / 1000,
            bedReady: s.bedReady,
          };
        }
        lastVoice = { at: i, drift };
      }
    }
    if (m.firstMusicMs !== null) {
      // A bed paused at two consecutive samples (a quarter second at least) is a dropout; one paused read is the
      // frame the player resumes it on after a picture wait (#3677: one read in 13 attempts of nightly 47262079862).
      if (s.bedPaused) {
        if (bedPausedAt === i - 1) m.bedDropouts += 1;
        bedPausedAt = i;
      } else {
        const drift = Math.abs(s.bed - picture);
        m.maxBedSpikeS = Math.max(m.maxBedSpikeS, drift);
        const held = lastBed?.at === i - 1 ? Math.min(drift, lastBed.drift) : 0;
        if (held > m.maxBedDriftS) {
          m.maxBedDriftS = held;
          m.maxBedDriftAt = {
            picture: Math.round(picture * 100) / 100,
            seeking: s.bedSeeking,
            signed: Math.round((s.bed - picture) * 1000) / 1000,
            bedReady: s.bedReady,
          };
        }
        lastBed = { at: i, drift };
      }
    }
  }
  const last = samples.at(-1)?.picture ?? from;
  m.played = Math.round((last - from) * 10) / 10;
  return m;
}

for (const sound of ['separate', 'soundtrack'] as const) {
for (const network of ['unthrottled', 'fast-4g'] as const) {
  for (const start of ['start', 'seek'] as const) {
    test(`the editor preview plays like a video player (${sound}, ${network}, from the ${start})`, async ({ page }, testInfo) => {
      test.setTimeout(150_000);
      await recordRates(page);
      await recordJitter(page);
      const lines = await serveSources(page, sound);
      if (network === 'fast-4g') await throttle(page);
      await page.goto(`/videos/${projectId}`);
      const transport = page.getByTestId('video.editor.transport');
      const play = transport.getByRole('button', { name: 'Play', exact: true });
      await expect(play).toBeEnabled({ timeout: 30_000 });
      if (sound === 'soundtrack') {
        // The one track takes over once it can play: the separate bed and narrations leave the page.
        await expect(page.getByTestId('video.editor.soundtrack')).toHaveCount(1);
        await expect(page.getByTestId('video.editor.music')).toHaveCount(0, { timeout: 30_000 });
        await expect(page.getByTestId('video.editor.voice')).toHaveCount(0);
      } else {
        await expect(page.getByTestId('video.editor.music')).toHaveCount(1);
      }
      await expect.poll(() => page.frames().some((f) => f.url().includes('/video-studio/preview-page'))).toBe(true);
      expect(lines.length, 'one narration per scene').toBe(SCENES);
      testInfo.annotations.push({ type: 'sound', description: sound });

      let from = 0;
      if (start === 'seek') {
        const scrubber = transport.getByRole('slider');
        const box = await scrubber.boundingBox();
        if (!box) throw new Error('the scrubber has no box');
        await scrubber.click({ position: { x: box.width * SEEK_SHARE, y: box.height / 2 } });
        from = Number(await scrubber.getAttribute('aria-valuenow'));
        expect(from, 'the seek moved the playhead').toBeGreaterThan(5);
      }

      await page.evaluate(() => {
        (window as unknown as { __e2eRates?: number[] }).__e2eRates = [];
      });
      // The start is counted on the page's clock, like the samples.
      const pressed = await page.evaluate(() => performance.now());
      await startJitter(page);
      const stopScreencast = await startScreencast(page);
      await play.click();
      const samples: Sample[] = [];
      const deadline = Date.now() + PLAY_S * 3_000 + 15_000;
      for (;;) {
        const s = await sample(page, lines);
        samples.push(s);
        if ((s.picture ?? 0) >= from + PLAY_S || Date.now() > deadline) break;
        await page.waitForTimeout(SAMPLE_MS);
      }
      const shots = await stopScreencast();
      const probe = await stopJitter(page);
      const stage = await page.locator('iframe[src*="/video-studio/preview-page"]').boundingBox();
      const rates = await page.evaluate(() => (window as unknown as { __e2eRates?: number[] }).__e2eRates ?? []);
      const m = measure(`${sound}/${network}/${start}`, from, pressed, samples, lines, rates);
      console.warn(`PLAYER-METRICS ${JSON.stringify(m)}`);
      const boundaries = jitter(probe, lines, from, m.played);
      const shaky = boundaries.filter(jittery);
      type Count = Exclude<keyof BoundaryJitter, 'boundary' | 'repeatedBy' | 'repeatAt' | 'waitsBy' | 'inFirstFrameS' | 'inTrace'>;
      const sum = (key: Count) => boundaries.reduce((n, b) => n + b[key], 0);
      const byPart = (key: 'repeatedBy' | 'waitsBy') => {
        const total: Record<string, number> = {};
        for (const b of boundaries) for (const [part, n] of Object.entries(b[key])) total[part] = (total[part] ?? 0) + n;
        return total;
      };
      const mid = midScene(probe, lines, from, m.played);
      const jitterSummary = {
        case: m.case,
        boundaries: boundaries.length,
        jittery: shaky.length,
        seeks: sum('seeks'),
        writes: sum('writes'),
        backward: sum('backward'),
        skipped: sum('skipped'),
        repeated: sum('repeated'),
        repeatedClock: sum('repeatedClock'),
        repeatedBy: byPart('repeatedBy'),
        // The same late frames per second inside the boundary windows, and away from them (`midScene`).
        repeatedPerSecond: boundaries.length
          ? Math.round((sum('repeated') / (boundaries.length * (JITTER_BEFORE_S + JITTER_AFTER_S))) * 100) / 100
          : 0,
        midScene: mid,
        repeatAt: boundaries.flatMap((b) => b.repeatAt.map((r) => `${b.boundary}:${r}`)).slice(0, 60),
        waitsBy: byPart('waitsBy'),
        inFirstFrameS: boundaries.map((b) => b.inFirstFrameS),
        inTrace: boundaries.map((b) => b.inTrace.slice(-20).join(' ')),
        audioJumps: sum('audioJumps'),
        waits: sum('waits'),
        flips: sum('flips'),
        worst: shaky.slice(0, 4),
      };
      console.warn(`PLAYER-JITTER ${JSON.stringify(jitterSummary)}`);
      await testInfo.attach('player-jitter', { body: JSON.stringify({ summary: jitterSummary, boundaries }, null, 2), contentType: 'application/json' });
      // What the eye saw: every composited frame around every boundary.
      if (!stage) throw new Error('the preview frame has no box');
      const seen = blinks(shots, await thumbnails(page, shots, stage), filmClock(probe), lines, from, m.played);
      const blinked = seen.filter((b) => b.dark + b.flashes > 0);
      const byTransition: Record<string, number> = {};
      for (const b of blinked) byTransition[b.transition] = (byTransition[b.transition] ?? 0) + 1;
      const blinkSummary = {
        case: m.case,
        shots: shots.length,
        boundaries: seen.length,
        blinked: blinked.length,
        dark: seen.reduce((n, b) => n + b.dark, 0),
        flashes: seen.reduce((n, b) => n + b.flashes, 0),
        byTransition,
        darkAt: blinked.map((b) => `${b.boundary}:${b.transition}[${b.darkAt.join(' ')}]`),
        thin: seen.filter((b) => b.shots < 10).length,
      };
      console.warn(`PLAYER-BLINKS ${JSON.stringify(blinkSummary)}`);
      await testInfo.attach('player-blinks', { body: JSON.stringify({ summary: blinkSummary, boundaries: seen }, null, 2), contentType: 'application/json' });
      await testInfo.attach('player-metrics', { body: JSON.stringify(m, null, 2), contentType: 'application/json' });
      await testInfo.attach('player-samples', { body: JSON.stringify(samples), contentType: 'application/json' });

      expect(m.firstPictureMs, 'the picture started').not.toBeNull();
      expect.soft(m.played, 'the film played its window').toBeGreaterThanOrEqual(PLAY_S - 1);
      expect.soft(m.rateWrites, 'playbackRate pulled away from the transport speed').toEqual([]);
      expect.soft(m.boundaryHolds, 'the picture held at a scene boundary').toEqual([]);
      expect.soft(m.voiceDropouts, 'the narration dropped out at these picture times').toEqual([]);
      expect.soft(m.bedDropouts, 'samples with the bed paused while the film played').toBe(0);
      expect.soft(m.maxVoiceDriftS, 'voice drift (s)').toBeLessThan(MAX_DRIFT_S);
      expect.soft(m.maxBedDriftS, 'bed drift (s)').toBeLessThan(MAX_DRIFT_S);
      expect.soft(boundaries.length, 'scene boundaries measured for jitter').toBeGreaterThan(3);
      expect.soft(shaky, 'scene boundaries with a seek, a frame shown back or skipped, or a sound jump').toEqual([]);
      expect
        .soft(jitterSummary.repeatedPerSecond, `late frames per second at the scene changes, at most ${MAX_BOUNDARY_REPEAT_RATIO}x mid-scene (${mid.perSecond}/s)`)
        .toBeLessThanOrEqual(Math.round(MAX_BOUNDARY_REPEAT_RATIO * mid.perSecond * 100) / 100);
      expect.soft(seen.length, 'scene boundaries seen on the stage').toBeGreaterThan(3);
      expect.soft(blinked, 'scene boundaries where the stage blinked (dark frame or the wrong scene)').toEqual([]);
      if (network === 'unthrottled') {
        expect.soft(m.firstPictureMs ?? Infinity, 'first picture (ms)').toBeLessThan(FIRST_PICTURE_MS);
        expect.soft(m.firstVoiceMs ?? Infinity, 'first voice (ms)').toBeLessThan(FIRST_VOICE_MS);
        expect.soft(m.firstMusicMs ?? Infinity, 'first music (ms)').toBeLessThan(FIRST_MUSIC_MS);
        expect.soft(m.stalls, 'stalls after the start').toBe(0);
      } else {
        expect.soft(m.stalls, 'stalls after the start').toBeLessThanOrEqual(Math.floor(m.played / FAST_4G_SECONDS_PER_STALL));
      }
    });
  }
}
}
