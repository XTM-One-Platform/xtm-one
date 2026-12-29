/**
 * Unit tests for the activity stream reader - `yarn test:unit`.
 *
 * The stream authenticates with the `Authorization` header, like every other
 * API request, at the URL it is given; the events are read as an
 * `EventSource` reads them; a handler that throws leaves the stream open, one
 * that closes it stops the dispatch; a refused response (an error status or
 * another content type), a failed, oversized or ended stream reports one
 * error, a closed one none.
 */

import { test } from "node:test";
import assert from "node:assert/strict";

import { ActivityStream, MAX_EVENT_CHARS, type ActivityStreamEvent } from "./activity-stream.ts";

const URL = "/api/v1/activity/stream";

/**
 * A response with `status` and `contentType` streaming `chunks`, then ending
 * unless `ends` is false; `cancelled` once its body is cancelled.
 */
function serving(
  chunks: string[],
  { status = 200, contentType = "text/event-stream; charset=utf-8", ends = true } = {},
) {
  const calls: { url: string; init: RequestInit | undefined }[] = [];
  const state = { cancelled: false };
  const fetchImpl = (async (input: RequestInfo | URL, init?: RequestInit) => {
    calls.push({ url: String(input), init });
    const encoder = new TextEncoder();
    const body = new ReadableStream<Uint8Array>({
      pull(controller) {
        const chunk = chunks.shift();
        if (chunk !== undefined) controller.enqueue(encoder.encode(chunk));
        else if (ends) controller.close();
      },
      cancel() {
        state.cancelled = true;
      },
    });
    return new Response(body, { status, headers: { "content-type": contentType } });
  }) as typeof fetch;
  return { calls, fetchImpl, state };
}

/** Opens a stream and waits until it reports its end. */
function opened(fetchImpl: typeof fetch) {
  const seen: string[] = [];
  const stream = new ActivityStream(URL, "session-token", fetchImpl);
  stream.onopen = () => seen.push("open");
  stream.onmessage = (event: ActivityStreamEvent) => seen.push(`message:${event.data}`);
  stream.addEventListener("session_expired", (event) => seen.push(`session_expired:${event.data}`));
  const ended = new Promise<void>((resolve) => {
    stream.onerror = () => {
      seen.push("error");
      resolve();
    };
  });
  return { seen, ended };
}

test("sends the session token in the Authorization header", async () => {
  const { calls, fetchImpl } = serving([]);
  await opened(fetchImpl).ended;

  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, URL);
  const headers = new Headers(calls[0].init?.headers);
  assert.equal(headers.get("Authorization"), "Bearer session-token");
  assert.equal(headers.get("Accept"), "text/event-stream");
});

test("events are read as an EventSource reads them, across chunk boundaries", async () => {
  const { fetchImpl } = serving([
    ': heartbeat\n\ndata: {"type":"a"}\n',
    "\ndata: one\r\ndata: two\r\n\r\nevent: session_expired\ndata: {\"reason\":\"idle\"}\n\n",
    "data: unterminated",
  ]);
  const { seen, ended } = opened(fetchImpl);
  await ended;

  assert.deepEqual(seen, [
    "open",
    'message:{"type":"a"}',
    "message:one\ntwo",
    'session_expired:{"reason":"idle"}',
    "error",
  ]);
});

test("a handler that throws is reported and the stream goes on", async () => {
  const { fetchImpl } = serving(["data: first\n\n", "data: second\n\n"]);
  const seen: string[] = [];
  const reported: unknown[] = [];
  const consoleError = console.error;
  console.error = (error: unknown) => reported.push(error);
  try {
    const stream = new ActivityStream(URL, "session-token", fetchImpl);
    stream.onmessage = (event) => {
      seen.push(event.data);
      if (event.data === "first") throw new Error("handler failed");
    };
    await new Promise<void>((resolve) => {
      stream.onerror = () => resolve();
    });
  } finally {
    console.error = consoleError;
  }

  assert.deepEqual(seen, ["first", "second"]);
  assert.equal(reported.length, 1);
});

test("a refused stream reports an error, never opens and releases its body", async () => {
  const { fetchImpl, state } = serving(["data: refused\n\n"], { status: 401, contentType: "application/json" });
  const { seen, ended } = opened(fetchImpl);
  await ended;

  assert.deepEqual(seen, ["error"]);
  assert.equal(state.cancelled, true);
});

test("a response that is not an event stream reports an error and never opens", async () => {
  const { fetchImpl, state } = serving(["<!doctype html>\n\n"], { contentType: "text/html" });
  const { seen, ended } = opened(fetchImpl);
  await ended;

  assert.deepEqual(seen, ["error"]);
  assert.equal(state.cancelled, true);
});

test("a handler that closes the stream stops the dispatch", async () => {
  const { fetchImpl } = serving(["event: session_expired\ndata: x\n\ndata: after\n\n"]);
  const seen: string[] = [];
  const stream = new ActivityStream(URL, "session-token", fetchImpl);
  stream.addEventListener("session_expired", () => {
    seen.push("first");
    stream.close();
  });
  stream.addEventListener("session_expired", () => seen.push("second"));
  stream.onmessage = (event) => seen.push(event.data);
  let errors = 0;
  stream.onerror = () => {
    errors += 1;
  };
  await new Promise((resolve) => setTimeout(resolve, 20));

  assert.deepEqual(seen, ["first"]);
  assert.equal(errors, 0);
});

test("an error handler that throws is reported", async () => {
  const { fetchImpl } = serving([]);
  const reported: unknown[] = [];
  const consoleError = console.error;
  console.error = (error: unknown) => reported.push(error);
  try {
    const stream = new ActivityStream(URL, "session-token", fetchImpl);
    stream.onerror = () => {
      throw new Error("handler failed");
    };
    await new Promise((resolve) => setTimeout(resolve, 20));
  } finally {
    console.error = consoleError;
  }

  assert.equal(reported.length, 1);
});

test("a line or an event over the limit ends the stream with an error", async () => {
  for (const chunks of [
    ["data: " + "x".repeat(MAX_EVENT_CHARS + 1)],
    ["data: " + "x".repeat(MAX_EVENT_CHARS / 2) + "\n", "data: " + "x".repeat(MAX_EVENT_CHARS / 2) + "\n"],
  ]) {
    const { fetchImpl, state } = serving(chunks, { ends: false });
    const { seen, ended } = opened(fetchImpl);
    await ended;
    await new Promise((resolve) => setTimeout(resolve, 0));

    assert.deepEqual(seen, ["open", "error"]);
    assert.equal(state.cancelled, true);
  }
});

test("a closed stream reports nothing more", async () => {
  let aborted = false;
  const fetchImpl = ((_input: RequestInfo | URL, init?: RequestInit) =>
    new Promise<Response>((_resolve, reject) => {
      init?.signal?.addEventListener("abort", () => {
        aborted = true;
        reject(new DOMException("aborted", "AbortError"));
      });
    })) as typeof fetch;
  const stream = new ActivityStream(URL, "session-token", fetchImpl);
  let errors = 0;
  stream.onerror = () => {
    errors += 1;
  };

  stream.close();
  await new Promise((resolve) => setTimeout(resolve, 0));

  assert.equal(aborted, true);
  assert.equal(errors, 0);
});
