import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { expect, test, type Page } from '@playwright/test';
import { ok, withAdmin } from '../helpers';

/**
 * The editor preview on a slow connection (#3450, follow-up of #3443 / #3446):
 * picture, voice and music stay on the picture's clock, nothing plays before
 * its sources load, and a cut between two scenes of one take shows no gap.
 *
 * The stack has no speech or music model: the voice and the bed are served
 * from fixtures by injecting them into the preview the backend answers, which
 * is the only part of the response mocked. The picture is a real upload: one
 * 4 s VP9 take (an unprobed upload is planned at 4 s, `preview._ClipPlaceholder`),
 * cut into two 2 s scenes.
 */

const FIXTURES = fileURLToPath(new URL('./fixtures', import.meta.url));
const VOICE_URL = '/e2e-fixture/x3450-voice.wav';
const BED_URL = '/e2e-fixture/x3450-bed.wav';
/** How long the fixture server holds the voice and the bed: the preview must wait for them. */
const SOURCE_DELAY_MS = 2_500;
/** Picture against sound, at most (seconds). */
const MAX_DRIFT_S = 0.1;
const SAMPLE_MS = 500;

let projectId = '';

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
    const created = await ok(
      await apiCtx.post('/api/v1/video-studio/projects', {
        headers,
        data: {
          spec: {
            title: 'E2E player sync',
            freestyle: true,
            scenes: [
              { type: 'clip', file_id: fileId, trim_start: 0, trim_end: 2, transition: cut },
              { type: 'clip', file_id: fileId, trim_start: 2, trim_end: 4, transition: cut },
            ],
          },
        },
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

/**
 * The voice and the bed, held until `release()` (called right after Play is pressed) and then SOURCE_DELAY_MS more,
 * so the hold never depends on how long the page took to mount; `served` says when each was sent (ms since epoch).
 */
async function serveSources(page: Page): Promise<{ served: Record<'voice' | 'bed', number>; release: () => void }> {
  const served = { voice: 0, bed: 0 };
  let release!: () => void;
  const pressed = new Promise<void>((resolve) => {
    release = resolve;
  });
  await page.route('**/e2e-fixture/*.wav', async (route) => {
    const name = route.request().url().includes('voice') ? 'voice' : 'bed';
    await pressed;
    if (!served[name]) {
      await new Promise((resolve) => setTimeout(resolve, SOURCE_DELAY_MS));
      served[name] = Date.now();
    }
    // Byte ranges as the backend's media route serves them: the element can seek in the sound.
    const body = readFileSync(path.join(FIXTURES, `${name}.wav`));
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
  await page.route(`**/api/v1/video-studio/projects/${projectId}/preview`, async (route) => {
    const response = await route.fetch();
    const preview = await response.json();
    preview.narration = [
      { scene_id: 'clip-1', start: 0, seconds: 4, text: 'Sync', state: 'ready', audio_url: VOICE_URL, key: 'e2e-voice', error: null, cues: [] },
    ];
    preview.voice = { state: 'on', volume: 1, error: null };
    preview.music = { url: BED_URL, key: 'e2e-bed', volume: 0.5, duck: null, source: 'file', state: null };
    await route.fulfill({ response, json: preview });
  });
  return { served, release };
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

interface Sample {
  wall: number;
  picture: number | null;
  /** The compositor holds the clock and the sounds while a video on screen cannot show its frame (`pictureWaits`). */
  pictureWaits: boolean;
  voice: number;
  voicePaused: boolean;
  /** readyState, networkState and seekable end of the voice element, for the failure message. */
  voiceState: string;
  bed: number;
  bedPaused: boolean;
}

/**
 * Picture, voice and bed read in ONE synchronous task of the page: the media clocks do not move inside a task, so
 * the three are compared at the same instant. Separate evaluate calls read each a round trip later, and on a
 * loaded runner that skew alone passed MAX_DRIFT_S (xtm-one merge_group run 47063538987).
 *
 * The read runs in an animation frame, after the player's own frame: `PreviewStage` reads the picture's clock and
 * moves each sound to it (`followStep`, a seek past SOUND_RESEEK_S 0.08 s) in a requestAnimationFrame callback it
 * registered in the frame before, so it runs ahead of this one. Read from a plain task, a sample could land between
 * the picture's step past a cut and the player's next frame, before the sound was moved: 0.106 to 0.108 s in
 * merge_group run 47601232574, the sounds back under 0.06 s at the samples around it. Read in the frame, the sample
 * sees what the player left on screen and in the speakers for that frame.
 */
async function sample(page: Page): Promise<Sample> {
  const read = await page.evaluate(async () => {
    await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
    const frame = document.querySelector<HTMLIFrameElement>('iframe[src*="/video-studio/preview-page"]');
    const xtm = (frame?.contentWindow as unknown as { __xtm?: { clock?: () => number | null; pictureWaits?: () => boolean } } | null)
      ?.__xtm;
    const voice = document.querySelector<HTMLAudioElement>('[data-testid="video.editor.voice"]');
    const bed = document.querySelector<HTMLAudioElement>('[data-testid="video.editor.music"]');
    if (!frame || !voice || !bed) return null;
    return {
      picture: xtm?.clock?.() ?? null,
      pictureWaits: xtm?.pictureWaits?.() ?? false,
      voice: voice.currentTime,
      voicePaused: voice.paused,
      voiceState: `ready ${voice.readyState} network ${voice.networkState} seekable ${voice.seekable.length ? voice.seekable.end(0) : 'none'}`,
      bed: bed.currentTime,
      bedPaused: bed.paused,
    };
  });
  if (!read) throw new Error('the preview frame, the voice or the bed is not on the page');
  return { wall: Date.now(), ...read };
}

test('the editor preview keeps picture and sound together on a throttled connection', async ({ page }) => {
  test.setTimeout(120_000);
  const { served, release } = await serveSources(page);
  await throttle(page);
  await page.goto(`/videos/${projectId}`);
  const transport = page.getByTestId('video.editor.transport');
  const play = transport.getByRole('button', { name: 'Play', exact: true });
  await expect(play).toBeEnabled({ timeout: 30_000 });
  await expect(page.getByTestId('video.editor.voice')).toHaveCount(1);
  await expect(page.getByTestId('video.editor.music')).toHaveCount(1);
  await expect.poll(() => page.frames().some((f) => f.url().includes('/video-studio/preview-page'))).toBe(true);

  const pressed = Date.now();
  await play.click();
  release();

  // Nothing plays before the voice and the bed are in: while they are held the picture's clock stays at the start.
  await page.waitForTimeout(SOURCE_DELAY_MS / 2);
  const held = await sample(page);
  expect(served.voice, 'the voice is still held').toBe(0);
  expect(held.picture ?? 0, 'the picture played while its sound was held').toBeLessThanOrEqual(0.05);
  let started = 0;
  await expect
    .poll(
      async () => {
        const s = await sample(page);
        if (!started && (s.picture ?? 0) > 0.05) started = s.wall;
        return started > 0;
      },
      { timeout: 30_000, intervals: [100] },
    )
    .toBe(true);
  expect(served.voice, 'the voice was served').toBeGreaterThan(pressed);
  expect(served.bed, 'the bed was served').toBeGreaterThan(pressed);
  expect(started, 'the picture started before the voice was served').toBeGreaterThanOrEqual(served.voice);
  expect(started, 'the picture started before the bed was served').toBeGreaterThanOrEqual(served.bed);

  // Every SAMPLE_MS while it plays: voice and bed within MAX_DRIFT_S of the picture.
  const samples: Sample[] = [];
  for (;;) {
    const s = await sample(page);
    if (s.picture === null || s.picture >= 3.8) break;
    samples.push(s);
    await page.waitForTimeout(SAMPLE_MS);
  }
  // Every sample of the active window counts: a track that pauses or stops early while the picture runs fails here.
  // A sample taken while the picture itself waits for its frame is a hold of everything (`pictureWaits`), not a run of
  // the picture: the cut check below still fails a hold that lasts.
  const active = samples.filter((s) => !s.pictureWaits && (s.picture as number) > 0.2 && (s.picture as number) < 3.6);
  expect(active.length, 'samples taken while the picture played').toBeGreaterThanOrEqual(4);
  for (const s of active) {
    expect(s.voicePaused, `the voice paused at ${s.picture}`).toBe(false);
    expect(s.bedPaused, `the bed paused at ${s.picture}`).toBe(false);
  }
  for (const s of active) {
    expect(Math.abs(s.voice - (s.picture as number)), `voice ${s.voice} at ${s.picture} (${s.voiceState})`).toBeLessThan(
      MAX_DRIFT_S,
    );
    expect(Math.abs(s.bed - (s.picture as number)), `bed ${s.bed} at ${s.picture}`).toBeLessThan(MAX_DRIFT_S);
  }

  // The cut at 2 s between two scenes of one take: the clock went through it without a stall.
  const around = samples.filter((s) => (s.picture as number) > 1.2 && (s.picture as number) < 3.2);
  for (let i = 1; i < around.length; i++) {
    const advanced = (around[i].picture as number) - (around[i - 1].picture as number);
    const wall = (around[i].wall - around[i - 1].wall) / 1000;
    expect(advanced, `the picture held across the cut (${around[i - 1].picture} -> ${around[i].picture})`).toBeGreaterThan(
      wall * 0.6,
    );
  }
});
