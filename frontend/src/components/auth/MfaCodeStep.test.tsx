// SPDX-License-Identifier: Apache-2.0

// The second-factor code step: a refusal is said once, in the card, in the user's
// language, and a closed step hands the keyboard focus to the way back to sign in.
// The app MutationCache is mounted, so its global error toast would show if it fired.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { MfaCodeStep } from "@/components/auth/MfaCodeStep";
import { api, BackendUnavailableError } from "@/lib/api";
import { renderWithProviders, testQueryClient } from "@/testing/providers";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

const post = vi.mocked(api.post);
const CLOSED = "Invalid or expired verification session";

function codeStep({ locale = "en", onCancel }: { locale?: string; onCancel?: () => void } = {}) {
  renderWithProviders(
    <MemoryRouter>
      <MfaCodeStep mfaToken="challenge" onVerified={() => {}} onCancel={onCancel} />
    </MemoryRouter>,
    { client: testQueryClient({ appMutationCache: true }), locale },
  );
}

/** Types a code and submits it, as Enter in the field does. */
function submitCode() {
  const field = screen.getByRole("textbox");
  fireEvent.change(field, { target: { value: "123456" } });
  fireEvent.submit(field.closest("form")!);
}

beforeEach(() => {
  post.mockReset();
});

describe("MfaCodeStep", () => {
  it.each([
    [
      "a wrong code",
      new Error("Invalid verification code. Please try again."),
      "Code de vérification invalide. Veuillez réessayer.",
    ],
    [
      "the rate limit",
      new Error("Too many requests. Please slow down and try again shortly."),
      "Trop de requêtes. Veuillez ralentir et réessayer dans un instant.",
    ],
    ["a disabled account", new Error("Invalid credentials"), "Identifiants invalides"],
    [
      "a server that does not answer",
      new BackendUnavailableError("Server unavailable (HTTP 503)"),
      "Le serveur est injoignable. Veuillez réessayer dans un instant.",
    ],
  ])("says %s once, in the user's language, and keeps the code field", async (_case, error, shown) => {
    post.mockRejectedValue(error);
    codeStep({ locale: "fr" });

    submitCode();

    expect((await screen.findByRole("alert")).textContent).toBe(shown);
    expect(screen.queryByText(error.message)).toBeNull();
    expect(screen.getByRole("textbox")).toBeTruthy();
  });

  it("closes once in the user's language, with the focus on the way back", async () => {
    const onCancel = vi.fn();
    post.mockRejectedValue(new Error(CLOSED));
    codeStep({ locale: "ja", onCancel });

    submitCode();

    expect((await screen.findByRole("alert")).textContent).toBe(
      "確認セッションの有効期限が切れました。もう一度サインインしてください。",
    );
    expect(screen.queryByText(CLOSED)).toBeNull();
    expect(screen.queryByRole("textbox")).toBeNull();
    const back = screen.getByRole("button", { name: "サインインに戻る" });
    await waitFor(() => expect(document.activeElement).toBe(back));

    fireEvent.click(back);
    expect(onCancel).toHaveBeenCalledOnce();
  });

  it("takes the focus on the reset page too, which gives no way back of its own", async () => {
    post.mockRejectedValue(new Error(CLOSED));
    codeStep();

    submitCode();

    const back = await screen.findByRole("button", { name: "Back to sign in" });
    await waitFor(() => expect(document.activeElement).toBe(back));
  });
});
