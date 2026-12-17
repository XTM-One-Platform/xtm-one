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
/**
 * The start-up pause tolerated once per scene change (Sam, 7 Dec 2026, #3507): the incoming scene's take barely
 * advances for 300 to 390 ms after its play() on a CI Chromium, and the picture waits for it rather than trailing the
 * sound or stepping back. One stall at a scene start lasting at most this long is recorded as `scenePauses`, not as a
 * stall or a boundary hold; a second stall at the same scene change, a longer one, or one away from a scene start
 * still fails.
 */
const SCENE_START_PAUSE_MS = 400;

let projectId = '';

// Back in the merge queue (#6077, after the quarantine of #6040): the compositor pre-rolls the next scene's take,
// muted and slowed, before its boundary, so its decoder runs when the clock reaches it and the scene-start pause stays
// under SCENE_START_PAUSE_MS. The queue measures it on the exact commit main moves to.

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
    const cut = { type: 'cut', duration: 0 };
    const scenes = Array.from({ length: SCENES }, (_, i) => ({
      type: 'clip',
      file_id: fileId,
      trim_start: (i % 2) * SCENE_S,
      trim_end: (i % 2) * SCENE_S + SCENE_S,
      transition: cut,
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
    // A preview read the editor aborts (a newer read supersedes it, more often under the fast-4g throttle) disposes the
    // fetched response: that read is let through untouched and the newer one, served by this handler, sets the lines.
    const read = await route
      .fetch()
      .then(async (response) => ({ response, preview: await response.json() }))
      .catch((error: unknown) => {
        if (!/disposed|closed|aborted/i.test(String(error))) throw error;
        return null;
      });
    if (!read) {
      await route.continue().catch(() => undefined);
      return;
    }
    const { response, preview } = read;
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

/**
 * Every value written to a media element's playbackRate, in the editor and in the compositor frame, while the element
 * is seen or heard. The next scene's take pre-rolls muted in a hidden layer (#6077): its rate is neither seen nor heard,
 * so it is not a pull of the transport speed (#3507) and is left out.
 */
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
        const element = this as HTMLMediaElement;
        const unseen = element.muted && typeof element.checkVisibility === 'function' && !element.checkVisibility();
        try {
          if (unseen) {
            set.call(this, value);
            return;
          }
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

interface ClockSource {
  scene: number;
  active: boolean;
  covered: boolean;
  paused: boolean;
  seeking: boolean;
  ready: number;
  off: number | null;
}

interface Sample {
  /** The page's own clock (performance.now, ms) at the read: the samples are spaced by it, never by the test's clock
   * after the round trip, whose jitter alone read as a stall. */
  wall: number;
  picture: number | null;
  pictureWaits: boolean;
  /** What the compositor's clock weighed at the read (`clockSources`, diagnosis only, #3507): recorded on each stall. */
  sources: ClockSource[];
  /** The narration of the scene under the picture: its element's time and state; null when none is on the page. */
  voice: { time: number; paused: boolean } | null;
  line: number;
  bed: number;
  bedPaused: boolean;
  /** The voice or the bed element is seeking at the read: a drift read then is the seek's, recorded with the peak. */
  voiceSeeking: boolean;
  bedSeeking: boolean;
  /** The voice and the bed elements' readyState at the read (-1: none): the player moves a sound only from 3 (#3507). */
  voiceReady: number;
  bedReady: number;
}

/** Picture, voice and bed read in ONE synchronous task of the page, so the three are compared at one instant. */
async function sample(page: Page, lines: Line[]): Promise<Sample> {
  const read = await page.evaluate((spans) => {
    const frame = document.querySelector<HTMLIFrameElement>('iframe[src*="/video-studio/preview-page"]');
    const xtm = (
      frame?.contentWindow as unknown as {
        __xtm?: { clock?: () => number | null; pictureWaits?: () => boolean; clockSources?: () => ClockSource[] };
      } | null
    )?.__xtm;
    const picture = xtm?.clock?.() ?? null;
    const sources = xtm?.clockSources?.() ?? [];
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
        sources,
        voice: span ? { time: track.currentTime - span.start, paused: track.paused } : null,
        line,
        bed: track.currentTime,
        bedPaused: track.paused,
        voiceSeeking: track.seeking,
        bedSeeking: track.seeking,
        voiceReady: track.readyState,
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
      sources,
      voice: voice ? { time: voice.currentTime, paused: voice.paused } : null,
      line,
      bed: bed.currentTime,
      bedPaused: bed.paused,
      voiceSeeking: voice?.seeking ?? false,
      bedSeeking: bed.seeking,
      voiceReady: voice?.readyState ?? -1,
      bedReady: bed.readyState,
    };
  }, lines);
  if (!read) throw new Error('the preview frame or the bed is not on the page');
  return read;
}

interface DriftPeak {
  picture: number;
  seeking: boolean;
  ready: [number, number];
  lead: number;
  step: number | null;
  ms: number;
}

/** One held drift peak, read at sample `s` against the sample before it. */
function driftPeak(s: Sample, prev: Sample, picture: number, lead: number, lane: 'voice' | 'bed'): DriftPeak {
  const round = (v: number) => Math.round(v * 1000) / 1000;
  return {
    picture: Math.round(picture * 100) / 100,
    seeking: lane === 'voice' ? s.voiceSeeking : s.bedSeeking,
    ready: lane === 'voice' ? [prev.voiceReady, s.voiceReady] : [prev.bedReady, s.bedReady],
    lead: round(lead),
    step: prev.picture === null ? null : round(picture - prev.picture),
    ms: Math.round(s.wall - prev.wall),
  };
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
   * Where each held peak was read (picture time), whether its sound was seeking then, and why the player did not close
   * it (#3507: nightly 48709038259 held 0.11 s on the one soundtrack, not seeking): the sound's readyState at this
   * sample and the one before, the sound minus the picture (positive: the sound ahead), and the picture's step and the
   * page ms since the sample before (a picture that jumps reads as a sound left behind).
   */
  maxVoiceDriftAt: DriftPeak | null;
  maxBedDriftAt: DriftPeak | null;
  /** The largest drift read at one sample, recorded as evidence only. */
  maxVoiceSpikeS: number;
  maxBedSpikeS: number;
  /** Scene starts whose one start-up pause was tolerated (SCENE_START_PAUSE_MS), with the page ms it lasted. */
  scenePauses: { scene: number; ms: number }[];
  /**
   * Each stall: picture time, whether the page said the picture waits, the page ms it lasted, and the scene start it
   * sits at (within BOUNDARY_S, null elsewhere).
   */
  stallEvents: {
    picture: number;
    waits: boolean;
    ms: number;
    scene: number | null;
    clock: (number | null)[];
    sources: ClockSource[];
  }[];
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
    scenePauses: [],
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
        // Which video the clock read across the stall (#3507 waits-false holds): the picture of the sample before it
        // and of this one, with every scene video the clock weighed at this read.
        // A stall whose sample reads no picture (the incoming take still seeking, clock null) is placed at the last
        // picture read, so a start-up pause at a scene change is weighed against that scene start (#3507: e2e
        // 48024046715, separate/fast-4g/seek, 276 ms at 49.72 before the scene at 50 counted as a stall).
        const at = s.picture ?? base.picture;
        const near = at === null ? undefined : lines.find((l) => Math.abs(at - l.start) <= BOUNDARY_S && l.start > from);
        m.stallEvents.push({
          picture: Math.round(picture * 100) / 100,
          waits: s.pictureWaits,
          ms: 0,
          scene: near ? near.start : null,
          clock: [prev.picture, s.picture],
          sources: s.sources,
        });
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
          m.maxVoiceDriftAt = driftPeak(s, prev, picture, s.voice.time - offset, 'voice');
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
          m.maxBedDriftAt = driftPeak(s, prev, picture, s.bed - picture, 'bed');
        }
        lastBed = { at: i, drift };
      }
    }
  }
  // Each stall is weighed once it has ended: the first one at a scene start that lasted at most SCENE_START_PAUSE_MS
  // is that scene change's start-up pause; every other stall counts, and one at a scene start is a boundary hold.
  for (const event of m.stallEvents) {
    const first = event.scene !== null && !m.scenePauses.some((p) => p.scene === event.scene);
    if (first && event.scene !== null && event.ms <= SCENE_START_PAUSE_MS) {
      m.scenePauses.push({ scene: event.scene, ms: event.ms });
      m.stalls -= 1;
      m.stalledMs -= event.ms;
    } else if (event.scene !== null) {
      m.boundaryHolds.push(event.scene);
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
      await play.click();
      const samples: Sample[] = [];
      const deadline = Date.now() + PLAY_S * 3_000 + 15_000;
      for (;;) {
        const s = await sample(page, lines);
        samples.push(s);
        if ((s.picture ?? 0) >= from + PLAY_S || Date.now() > deadline) break;
        await page.waitForTimeout(SAMPLE_MS);
      }
      const rates = await page.evaluate(() => (window as unknown as { __e2eRates?: number[] }).__e2eRates ?? []);
      const m = measure(`${sound}/${network}/${start}`, from, pressed, samples, lines, rates);
      console.warn(`PLAYER-METRICS ${JSON.stringify(m)}`);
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
