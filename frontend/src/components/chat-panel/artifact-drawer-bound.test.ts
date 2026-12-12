// The artifact drawer leaves the chat column its minimum (#5194, UX round 1,
// B1: at 1080 a 560 px drawer left 340 px and the Send button under it).
import { describe, expect, it } from "vitest";

import { CHAT_COLUMN_MIN_WIDTH, artifactDrawerFits, artifactDrawerMaxWidth } from "./artifact-drawer-bound";

describe("artifact drawer bound", () => {
  it("never takes the chat column's minimum at 1080", () => {
    // 1080 viewport minus the conversation sidebar: about 900 px of chat area.
    const available = 900;
    expect(artifactDrawerFits(available)).toBe(true);
    expect(available - artifactDrawerMaxWidth(available)).toBeGreaterThanOrEqual(CHAT_COLUMN_MIN_WIDTH);
  });

  it("keeps the 60% cap on a wide screen", () => {
    expect(artifactDrawerMaxWidth(1600)).toBe(960);
  });

  it("opens in the dialog where the drawer does not fit beside the chat column", () => {
    expect(artifactDrawerFits(800)).toBe(false);
  });
});
