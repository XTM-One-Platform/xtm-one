// With no image or speech model saved, the cards name the model generation
// really runs on (a built-in or AI Gateway default, #1816), marked automatic.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import type { AvailableModel, GeneralAssistantConfig } from "@/types";
import { ImageModelSummary } from "./ImageModelSummary";
import { SpeechGenerationSection } from "./SpeechGenerationSection";

const state = vi.hoisted(() => ({
  inUse: { image: null, speech: null } as {
    image: AvailableModel | null;
    speech: AvailableModel | null;
    speech_fallback?: AvailableModel | null;
  },
  enabled: [] as boolean[],
  listed: [{ model: "tts-1-hd", provider: "filigran_gateway", provider_id: "gw" }] as AvailableModel[],
}));

vi.mock("@/hooks/api/useSettingsApi", () => ({
  useAvailableSpeechModels: () => ({
    data: state.listed,
    isFetching: false,
    refetch: vi.fn(),
  }),
  useMediaModelsInUse: (enabled: boolean) => {
    state.enabled.push(enabled);
    return { data: enabled ? state.inUse : undefined };
  },
  useSpeechVoices: () => ({ data: { voices: [] }, isLoading: false }),
  useUpdateGeneralAssistantConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));

const GATEWAY_TTS = { model: "tts-1-hd", provider: "filigran_gateway", provider_id: "gw" };
const GATEWAY_IMAGE = { model: "gemini-3-pro-image-preview", provider: "filigran_gateway", provider_id: "gw" };

const speech = (config: Partial<GeneralAssistantConfig>) =>
  renderWithProviders(
    <SpeechGenerationSection
      gaConfig={config as GeneralAssistantConfig}
      providers={[]}
      isAdmin
      canAddProviders
      envLocked={false}
    />,
  );

describe("the speech card", () => {
  beforeEach(() => {
    state.inUse = { image: null, speech: GATEWAY_TTS };
    state.enabled = [];
    state.listed = [GATEWAY_TTS];
  });

  it("names the model in use while none is saved", () => {
    speech({});
    expect(screen.getByText("tts-1-hd")).toBeTruthy();
    expect(screen.getByText("Speech Provider: Filigran AI Gateway")).toBeTruthy();
    expect(screen.getByText("Automatic")).toBeTruthy();
    expect(screen.queryByText("Auto (provider default)")).toBeNull();
  });

  it("keeps the saved model and asks for nothing else", () => {
    speech({ speech_model: "gpt-4o-mini-tts", speech_provider: "openai", speech_fallback_model: "tts-1" });
    expect(screen.getByText("gpt-4o-mini-tts")).toBeTruthy();
    expect(screen.queryByText("Automatic")).toBeNull();
    expect(state.enabled.every((e) => e === false)).toBe(true);
  });

  it("shows the model in use even when no speech model is listed", () => {
    state.listed = [];
    speech({});
    expect(screen.getByText("tts-1-hd")).toBeTruthy();
    expect(screen.getByText("Automatic")).toBeTruthy();
  });

  it("flags a retiring model in use (#3624)", () => {
    state.inUse = { image: null, speech: { ...GATEWAY_TTS, deprecated: true, retires_at: "2027-01-06T00:00:00Z" } };
    speech({});
    expect(screen.getByText("Retires on Jan 6, 2027")).toBeTruthy();
  });

  it("names the AI Gateway's marked fallback while none is saved (#3627)", () => {
    state.inUse = { image: null, speech: GATEWAY_TTS, speech_fallback: { ...GATEWAY_TTS, model: "tts-1" } };
    speech({ speech_model: "gpt-4o-mini-tts", speech_provider: "openai" });
    expect(screen.getByTestId("settings.media-fallback-summary").textContent).toBe(
      "Fallback: tts-1 (Filigran AI Gateway)",
    );
  });

  it("a saved fallback wins over the marked one", () => {
    state.inUse = { image: null, speech: GATEWAY_TTS, speech_fallback: { ...GATEWAY_TTS, model: "tts-1" } };
    speech({ speech_fallback_model: "tts-1-hd", speech_fallback_provider_id: "gw" });
    expect(screen.getByTestId("settings.media-fallback-summary").textContent).toContain("Fallback: tts-1-hd");
  });

  it("flags a retiring saved model from its listing (#3766)", () => {
    state.listed = [{ ...GATEWAY_TTS, deprecated: true, retires_at: "2027-01-06T00:00:00Z" }];
    speech({ speech_model: "tts-1-hd", speech_provider: "filigran_gateway", speech_provider_id: "gw" });
    expect(screen.getByText("Active")).toBeTruthy();
    expect(screen.getByText("Retires on Jan 6, 2027")).toBeTruthy();
  });

  it("flags a retiring saved fallback from its listing (#3766)", () => {
    state.listed = [
      { model: "gpt-4o-mini-tts", provider: "openai", provider_id: "oa" },
      { ...GATEWAY_TTS, deprecated: true, retires_at: "2027-01-06T00:00:00Z" },
    ];
    speech({
      speech_model: "gpt-4o-mini-tts",
      speech_provider: "openai",
      speech_provider_id: "oa",
      speech_fallback_model: "tts-1-hd",
      speech_fallback_provider_id: "gw",
    });
    expect(screen.getByText("Fallback retires on Jan 6, 2027")).toBeTruthy();
  });

  it("flags a retiring marked fallback (#3766)", () => {
    state.inUse = {
      image: null,
      speech: GATEWAY_TTS,
      speech_fallback: { ...GATEWAY_TTS, model: "tts-1", deprecated: true, retires_at: "2027-01-06T00:00:00Z" },
    };
    speech({ speech_model: "gpt-4o-mini-tts", speech_provider: "openai" });
    expect(screen.getByText("Fallback retires on Jan 6, 2027")).toBeTruthy();
  });

  it("without a saved provider id, reads the saved provider's entry only (#3766)", () => {
    state.listed = [
      { ...GATEWAY_TTS, deprecated: true, retires_at: "2027-01-06T00:00:00Z" },
      { model: "tts-1-hd", provider: "openai", provider_id: "oa" },
    ];
    const { unmount } = speech({ speech_model: "tts-1-hd", speech_provider: "openai", speech_provider_id: null });
    expect(screen.queryByText(/Retires on/)).toBeNull();
    unmount();
    // Two OpenAI configs list it: which one serves is not known here, in either order.
    const openai = state.listed[1];
    for (const listed of [
      [openai, { ...openai, provider_id: "oa2", deprecated: true }],
      [{ ...openai, provider_id: "oa2", deprecated: true }, openai],
    ]) {
      state.listed = listed;
      const view = speech({ speech_model: "tts-1-hd", speech_provider: "openai", speech_provider_id: null });
      expect(screen.queryByText(/Retires on|Being retired/)).toBeNull();
      view.unmount();
    }
  });

  it("reads a saved fallback's provider and retirement from one entry (#3766)", () => {
    state.listed = [{ ...GATEWAY_TTS, deprecated: true, retires_at: "2027-01-06T00:00:00Z" }];
    speech({ speech_model: "gpt-4o-mini-tts", speech_provider: "openai", speech_fallback_model: "tts-1-hd" });
    expect(screen.getByTestId("settings.media-fallback-summary").textContent).toBe("Fallback: tts-1-hd");
    expect(screen.queryByText(/retires on/i)).toBeNull();
  });

  it("says auto when nothing can speak", () => {
    state.inUse = { image: null, speech: null };
    speech({});
    expect(screen.getByText("Auto (provider default)")).toBeTruthy();
    expect(screen.queryByText("Automatic")).toBeNull();
  });
});

describe("the image card", () => {
  it("names the model in use while none is saved", () => {
    renderWithProviders(<ImageModelSummary model={null} providerName={null} inUse={GATEWAY_IMAGE} providers={[]} />);
    expect(screen.getByText("gemini-3-pro-image-preview")).toBeTruthy();
    expect(screen.getByText("Image Provider: Filigran AI Gateway")).toBeTruthy();
    expect(screen.getByText("Automatic")).toBeTruthy();
  });

  it("keeps the saved model, active", () => {
    renderWithProviders(
      <ImageModelSummary model="gpt-image-2" providerName="OpenAI" inUse={GATEWAY_IMAGE} providers={[]} />,
    );
    expect(screen.getByText("gpt-image-2")).toBeTruthy();
    expect(screen.getByText("Image Provider: OpenAI")).toBeTruthy();
    expect(screen.getByText("Active")).toBeTruthy();
    expect(screen.queryByText("gemini-3-pro-image-preview")).toBeNull();
  });

  it("flags a retiring model in use, never the saved one (#3624)", () => {
    const retiring = { ...GATEWAY_IMAGE, deprecated: true, retires_at: "2027-01-06T00:00:00Z", replacement: "gpt-image-3" };
    const { unmount } = renderWithProviders(
      <ImageModelSummary model={null} providerName={null} inUse={retiring} providers={[]} />,
    );
    expect(screen.getByText("Retires on Jan 6, 2027, replaced by gpt-image-3")).toBeTruthy();
    unmount();
    renderWithProviders(<ImageModelSummary model="gpt-image-2" providerName="OpenAI" inUse={retiring} providers={[]} />);
    expect(screen.queryByText(/Retires on/)).toBeNull();
  });

  it("flags a retiring saved model from its listing (#3766)", () => {
    const listing = [
      { model: "gpt-image-2", provider: "openai", provider_id: "other" },
      { model: "gpt-image-2", provider: "openai", provider_id: "oa", deprecated: true, retires_at: "2027-01-06T00:00:00Z" },
    ];
    const { unmount } = renderWithProviders(
      <ImageModelSummary model="gpt-image-2" providerId="oa" models={listing} providerName="OpenAI" inUse={null} providers={[]} />,
    );
    expect(screen.getByText("Retires on Jan 6, 2027")).toBeTruthy();
    unmount();
    renderWithProviders(
      <ImageModelSummary model="gpt-image-2" providerId="other" models={listing} providerName="OpenAI" inUse={null} providers={[]} />,
    );
    expect(screen.queryByText(/Retires on/)).toBeNull();
  });

  it("says none is selected when nothing can make images", () => {
    renderWithProviders(<ImageModelSummary model={null} providerName={null} inUse={null} providers={[]} />);
    expect(screen.getByText("No image model selected")).toBeTruthy();
    expect(screen.getByText('Click "Configure" to pick a default image model')).toBeTruthy();
  });

  it("draws the fallback line inside the tile, under the provider line", () => {
    renderWithProviders(
      <ImageModelSummary model="gpt-image-2" providerName="OpenAI" inUse={null} providers={[]}>
        <p data-testid="settings.media-fallback-summary">Fallback: imagen-4.0-generate-001</p>
      </ImageModelSummary>,
    );
    const provider = screen.getByText("Image Provider: OpenAI");
    const fallback = screen.getByTestId("settings.media-fallback-summary");
    expect(provider.parentElement?.contains(fallback)).toBe(true);
    expect(provider.compareDocumentPosition(fallback) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });
});
