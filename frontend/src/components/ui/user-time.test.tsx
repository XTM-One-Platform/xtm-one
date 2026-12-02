import { afterEach, describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { UserTime } from "@/components/ui/user-time";
import {
  displayTimeZone,
  formatUtcInstant,
  formatUtcOffset,
  setDisplayTimeZone,
  viewerTimeZone,
  zoneOffsetMinutes,
} from "@/lib/display-time-zone";
import { formatDateTime } from "@/lib/utils";
import { renderWithProviders } from "@/testing/providers";

/**
 * Every time on the platform reads in the zone of the viewer's profile, and a
 * time that zone moved away from UTC is marked, with the stored UTC instant
 * in its tooltip: troubleshooting a trace, 03:30 must never be ambiguous.
 */

const WINTER = Date.parse("2026-12-02T02:30:15Z");
const SUMMER = Date.parse("2026-07-02T02:30:15Z");

afterEach(() => setDisplayTimeZone(null));

describe("display time zone", () => {
  it("follows the profile's zone, and the browser's when it is unset or unknown", () => {
    setDisplayTimeZone("Asia/Tokyo");
    expect(displayTimeZone()).toBe("Asia/Tokyo");
    setDisplayTimeZone("Not/AZone");
    expect(displayTimeZone()).toBe(viewerTimeZone(null));
  });

  it("knows the offset of a zone at an instant, daylight saving included", () => {
    expect(zoneOffsetMinutes(WINTER, "Europe/Paris")).toBe(60);
    expect(zoneOffsetMinutes(SUMMER, "Europe/Paris")).toBe(120);
    expect(zoneOffsetMinutes(WINTER, "America/St_Johns")).toBe(-210);
    expect(zoneOffsetMinutes(WINTER, "UTC")).toBe(0);
    expect(formatUtcOffset(60)).toBe("UTC+01:00");
    expect(formatUtcOffset(-210)).toBe("UTC-03:30");
    expect(formatUtcInstant(WINTER)).toBe("2026-12-02 02:30:15 UTC");
  });

  it("drives the shared formatters", () => {
    setDisplayTimeZone("Europe/Paris");
    expect(formatDateTime("2026-12-02T02:30:15Z")).toBe("Dec 2, 2026, 3:30 AM");
    setDisplayTimeZone("UTC");
    expect(formatDateTime("2026-12-02T02:30:15Z")).toBe("Dec 2, 2026, 2:30 AM");
  });
});

describe("UserTime", () => {
  it("marks a time moved from UTC and gives the stored instant on hover", async () => {
    setDisplayTimeZone("Europe/Paris");
    renderWithProviders(<UserTime value="2026-12-02T02:30:15Z" testId="when">03:30</UserTime>);
    const time = screen.getByTestId("when");
    expect(time).toHaveAttribute("data-time-shifted", "true");
    expect(time.className).toContain("text-accent");
    await userEvent.hover(time);
    expect((await screen.findAllByText("UTC time: 2026-12-02 02:30:15 UTC")).length).toBeGreaterThan(0);
    expect(screen.getAllByText("Shown in Europe/Paris (UTC+01:00), the time zone of your profile").length).toBeGreaterThan(0);
  });

  it("leaves a time shown in UTC unmarked", () => {
    setDisplayTimeZone("UTC");
    renderWithProviders(<UserTime value="2026-12-02T02:30:15Z" testId="when">02:30</UserTime>);
    expect(screen.getByTestId("when")).not.toHaveAttribute("data-time-shifted");
  });

  it("reads '-' for no value", () => {
    renderWithProviders(<UserTime value={null} testId="when" />);
    expect(screen.getByTestId("when")).toHaveTextContent("-");
  });
});
