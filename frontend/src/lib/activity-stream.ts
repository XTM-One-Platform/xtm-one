// SPDX-License-Identifier: Apache-2.0

/**
 * The activity stream read over `fetch`: it authenticates with the
 * `Authorization` header, like every other API request.
 *
 * It keeps the part of the `EventSource` interface the app uses: `onopen`
 * once the server accepted the stream, `onmessage` for unnamed events,
 * `addEventListener` for named ones, `onerror` once when the stream is
 * refused (an error status or a body that is not `text/event-stream`), fails
 * or ends, and `close`. A line or an event longer than `MAX_EVENT_CHARS` ends
 * the stream with an error. Reconnecting stays with the caller
 * (`activity-stream-retry.ts`).
 *
 * No imports on purpose: `yarn test:unit` runs this module under plain
 * `node --test`, which resolves no `@/` alias.
 */

/** The longest line, and the most `data` one event gathers, the reader holds. */
export const MAX_EVENT_CHARS = 1_000_000;

/** An event of the stream: its `data` lines joined by newlines. */
export type ActivityStreamEvent = { data: string };

type Listener = (event: ActivityStreamEvent) => void;

export class ActivityStream {
  onopen: (() => void) | null = null;
  onmessage: Listener | null = null;
  onerror: (() => void) | null = null;

  private readonly listeners = new Map<string, Listener[]>();
  private readonly controller = new AbortController();
  private closed = false;

  constructor(
    url: string,
    token: string,
    fetchImpl: typeof fetch = (input, init) => fetch(input, init),
  ) {
    void this.run(url, token, fetchImpl);
  }

  addEventListener(type: string, listener: Listener): void {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), listener]);
  }

  close(): void {
    this.closed = true;
    this.controller.abort();
  }

  private async run(url: string, token: string, fetchImpl: typeof fetch): Promise<void> {
    try {
      const response = await fetchImpl(url, {
        headers: { Accept: "text/event-stream", Authorization: `Bearer ${token}` },
        cache: "no-store",
        signal: this.controller.signal,
      });
      if (!response.ok || !response.body || !isEventStream(response)) {
        response.body?.cancel().catch(() => {});
        throw new Error(`Activity stream refused (HTTP ${response.status})`);
      }
      if (this.closed) return;
      this.onopen?.();
      await this.read(response.body);
    } catch {
      // Refused, failed or aborted: reported below unless closed.
    }
    if (this.closed) return;
    this.close();
    try {
      this.onerror?.();
    } catch (error) {
      console.error(error);
    }
  }

  /** Dispatches the events of `body` until it ends or the stream is closed. */
  private async read(body: ReadableStream<Uint8Array>): Promise<void> {
    const reader = body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let type = "";
    let data: string[] = [];
    let dataChars = 0;
    try {
      while (!this.closed) {
        const { done, value } = await reader.read();
        if (done) return;
        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split("\n");
        buffer = lines.pop() ?? "";
        if (buffer.length > MAX_EVENT_CHARS) throw new Error("Activity stream line too long");
        for (const raw of lines) {
          const line = raw.endsWith("\r") ? raw.slice(0, -1) : raw;
          if (line === "") {
            if (data.length > 0) this.dispatch(type || "message", { data: data.join("\n") });
            type = "";
            data = [];
            dataChars = 0;
            continue;
          }
          if (line.startsWith(":")) continue;
          const colon = line.indexOf(":");
          const field = colon === -1 ? line : line.slice(0, colon);
          let fieldValue = colon === -1 ? "" : line.slice(colon + 1);
          if (fieldValue.startsWith(" ")) fieldValue = fieldValue.slice(1);
          if (field === "event") type = fieldValue;
          else if (field === "data") {
            dataChars += fieldValue.length + 1;
            if (dataChars > MAX_EVENT_CHARS) throw new Error("Activity stream event too long");
            data.push(fieldValue);
          }
        }
      }
    } finally {
      // Released whichever way the reading stops: ended, closed, oversized.
      reader.cancel().catch(() => {});
    }
  }

  private dispatch(type: string, event: ActivityStreamEvent): void {
    const named = this.listeners.get(type) ?? [];
    const handlers = type === "message" && this.onmessage ? [this.onmessage, ...named] : named;
    for (const handler of handlers) {
      // A handler that closes the stream stops the dispatch, as `EventSource.close()` does.
      if (this.closed) return;
      // A handler that throws is reported, as an `EventSource` reports it: the stream goes on.
      try {
        handler(event);
      } catch (error) {
        console.error(error);
      }
    }
  }
}

/** Whether `response` carries an event stream (`text/event-stream`, any parameters). */
function isEventStream(response: Response): boolean {
  const type = response.headers.get("content-type") ?? "";
  return type.split(";")[0].trim().toLowerCase() === "text/event-stream";
}
