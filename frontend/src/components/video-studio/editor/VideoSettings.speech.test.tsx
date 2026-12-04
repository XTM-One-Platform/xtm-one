// The editor's speech model picker (#3014): a video speaks with the platform
// default unless it names a model this person may use; the first option names
// that default and clears the video's own choice; the voices are those of the
// model that speaks.

import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import { VideoSettings } from "./VideoSettings";
import type { EditorSpec } from "./video-editor-model";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

/** Radix positions the panel with floating-ui, which happy-dom does not lay out. */
beforeAll(() => {
  if (!("ResizeObserver" in globalThis)) {
    globalThis.ResizeObserver = class {
      observe() {}
      unobserve() {}
      disconnect() {}
    } as unknown as typeof ResizeObserver;
  }
  if (!Element.prototype.scrollIntoView) {
    Element.prototype.scrollIntoView = vi.fn();
  }
});

const USABLE = [
  { model: "gpt-4o-mini-tts", provider: "openai", provider_id: "p-openai" },
  { model: "eleven_v3", provider: "elevenlabs", provider_id: "p-eleven" },
];

function voicesOf(path: string) {
  if (path.includes("model=eleven_v3")) {
    return { provider: "elevenlabs", provider_id: "p-eleven", model: "eleven_v3", voices: [{ id: "v-sarah", name: "Sarah", category: "", description: "" }], message: null };
  }
  return { provider: "openai", provider_id: "p-openai", model: "gpt-4o-mini-tts", voices: [{ id: "alloy", name: "Alloy", category: "", description: "" }], message: null };
}

beforeEach(() => {
  vi.mocked(api.get).mockReset();
  vi.mocked(api.get).mockImplementation(((path: string) => {
    if (path.startsWith("/settings/available-speech-models")) return Promise.resolve(USABLE);
    if (path.startsWith("/settings/speech-voices")) return Promise.resolve(voicesOf(path));
    if (path.startsWith("/video-studio/templates")) return Promise.resolve({ items: [] });
    return Promise.resolve({});
  }) as typeof api.get);
});

function render(voiceover: Record<string, unknown>, onChange = vi.fn()) {
  const draft: EditorSpec = { title: "Launch", scenes: [], voiceover };
  renderWithProviders(<VideoSettings draft={draft} template={null} canEdit onChange={onChange} />);
  return onChange;
}

async function openVoiceOver(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole("button", { name: /Voice-over/ }));
}

describe("VideoSettings speech model", () => {
  it("asks only for the models this person may use", async () => {
    const user = userEvent.setup();
    render({});
    await openVoiceOver(user);
    await waitFor(() => expect(api.get).toHaveBeenCalledWith("/settings/available-speech-models?usable_only=true"));
    expect(api.get).not.toHaveBeenCalledWith("/settings/available-speech-models");
  });

  it("names the platform default when the video names no model, and drops the old hint", async () => {
    const user = userEvent.setup();
    render({});
    await openVoiceOver(user);
    const picker = await screen.findByRole("combobox", { name: "Speech model" });
    await waitFor(() => expect(picker).toHaveTextContent("Platform default (gpt-4o-mini-tts)"));
    expect(screen.queryByText(/keeps its own speech model/)).toBeNull();
  });

  it("clears the video's model when the platform default is picked", async () => {
    const user = userEvent.setup();
    const onChange = render({ provider_id: "p-eleven", model: "eleven_v3", voice: "v-sarah" });
    await openVoiceOver(user);
    const picker = await screen.findByRole("combobox", { name: "Speech model" });
    await waitFor(() => expect(picker).toHaveTextContent("eleven_v3 - elevenlabs"));
    await user.click(picker);
    await user.click(await screen.findByRole("option", { name: /^Platform default/ }));
    expect(onChange).toHaveBeenCalledWith({ voiceover: { provider_id: null, model: null, voice: null } });
  });

  it("lists the voices of the model the video names", async () => {
    const user = userEvent.setup();
    render({ provider_id: "p-eleven", model: "eleven_v3" });
    await openVoiceOver(user);
    await waitFor(() => expect(api.get).toHaveBeenCalledWith("/settings/speech-voices?provider_id=p-eleven&model=eleven_v3"));
    await user.click(await screen.findByRole("combobox", { name: "Voice" }));
    expect(await screen.findByRole("option", { name: "Sarah" })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: "Alloy" })).toBeNull();
  });

  it("lists the platform default's voices when the video names no model", async () => {
    const user = userEvent.setup();
    render({});
    await openVoiceOver(user);
    await user.click(await screen.findByRole("combobox", { name: "Voice" }));
    expect(await screen.findByRole("option", { name: "Alloy" })).toBeInTheDocument();
  });
});
