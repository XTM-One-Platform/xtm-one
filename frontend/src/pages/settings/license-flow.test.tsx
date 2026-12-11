// The install, update and remove flow of the Filigran license, as a hook with
// its dialogs (#3595): what it sends, what it shows when the certificate is
// refused, and the semantics of its dialog. Asserted on roles and text.

import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { renderWithProviders } from "@/testing/providers";
import { useLicenseFlow } from "./license-flow";

const { put } = vi.hoisted(() => ({ put: vi.fn() }));
vi.mock("@/lib/api", async (orig) => ({ ...(await orig<object>()), api: { get: vi.fn(), put, post: vi.fn(), delete: vi.fn() } }));

/** The two buttons a card draws around the hook. */
function Harness({ hasLicense = false, hasEnvLicense = false, onSaved }: { hasLicense?: boolean; hasEnvLicense?: boolean; onSaved?: () => void }) {
  const { openInstall, removeLicense, pending, LicenseDialogs } = useLicenseFlow({ hasLicense, hasEnvLicense, onSaved });
  return (
    <div>
      <button type="button" onClick={openInstall}>Open the form</button>
      <button type="button" onClick={removeLicense}>Remove it</button>
      <span>{pending ? "pending" : "idle"}</span>
      {LicenseDialogs}
    </div>
  );
}

const PEM = "-----BEGIN CERTIFICATE-----";

beforeEach(() => {
  put.mockReset().mockResolvedValue({});
});

describe("useLicenseFlow, install", () => {
  it("sends the certificate to the platform settings, closes the form and calls onSaved", async () => {
    const onSaved = vi.fn();
    const user = userEvent.setup();
    const { client } = renderWithProviders(<Harness onSaved={onSaved} />);
    const invalidate = vi.spyOn(client, "invalidateQueries");
    await user.click(screen.getByRole("button", { name: "Open the form" }));
    await user.type(await screen.findByLabelText(/License certificate \(PEM\)/), PEM);
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Install License" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(put).toHaveBeenCalledWith("/settings/platform", { enterprise_license: PEM });
    expect(onSaved).toHaveBeenCalledTimes(1);
    const keys = invalidate.mock.calls.map(([filters]) => JSON.stringify(filters?.queryKey));
    expect(keys).toContain(JSON.stringify(["platform-settings"]));
    expect(keys).toContain(JSON.stringify(["platform-config"]));
  });

  it("refuses an empty certificate inline and keeps the focus in the field", async () => {
    const user = userEvent.setup();
    renderWithProviders(<Harness />);
    await user.click(screen.getByRole("button", { name: "Open the form" }));
    const field = await screen.findByLabelText(/License certificate \(PEM\)/);
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Install License" }));
    expect(await screen.findByText("Paste the license certificate.")).toBeInTheDocument();
    expect(field).toHaveFocus();
    expect(put).not.toHaveBeenCalled();
  });

  it("shows the backend's message inline when the certificate is refused, and reports no success", async () => {
    put.mockRejectedValue(new Error("The license has expired."));
    const onSaved = vi.fn();
    const user = userEvent.setup();
    renderWithProviders(<Harness onSaved={onSaved} />);
    await user.click(screen.getByRole("button", { name: "Open the form" }));
    await user.type(await screen.findByLabelText(/License certificate \(PEM\)/), PEM);
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Install License" }));
    expect(await screen.findByText("The license has expired.")).toBeInTheDocument();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(onSaved).not.toHaveBeenCalled();
  });

  it("falls back to a generic message when the refusal carries none", async () => {
    put.mockRejectedValue(new Error(""));
    const user = userEvent.setup();
    renderWithProviders(<Harness />);
    await user.click(screen.getByRole("button", { name: "Open the form" }));
    await user.type(await screen.findByLabelText(/License certificate \(PEM\)/), PEM);
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Install License" }));
    expect(await screen.findByText("Failed to save license")).toBeInTheDocument();
  });

  it("reports pending while the certificate is checked", async () => {
    put.mockReturnValue(new Promise(() => {}));
    const user = userEvent.setup();
    renderWithProviders(<Harness />);
    await user.click(screen.getByRole("button", { name: "Open the form" }));
    await user.type(await screen.findByLabelText(/License certificate \(PEM\)/), PEM);
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Install License" }));
    await waitFor(() => expect(screen.getByText("pending")).toBeInTheDocument());
    expect(within(screen.getByRole("dialog")).getByRole("button", { name: "Validating..." })).toBeDisabled();
  });

  it("titles the form Update when a license is in force, and warns of an environment license", async () => {
    const user = userEvent.setup();
    renderWithProviders(<Harness hasLicense hasEnvLicense />);
    await user.click(screen.getByRole("button", { name: "Open the form" }));
    const dialog = await screen.findByRole("dialog", { name: "Update Enterprise License" });
    expect(within(dialog).getByRole("button", { name: "Update License" })).toBeInTheDocument();
    expect(within(dialog).getByText(/environment variable is set and will take priority/)).toBeInTheDocument();
  });

  it("opens empty each time, with the previous error cleared", async () => {
    const user = userEvent.setup();
    renderWithProviders(<Harness />);
    await user.click(screen.getByRole("button", { name: "Open the form" }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Install License" }));
    expect(await screen.findByText("Paste the license certificate.")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    await user.click(screen.getByRole("button", { name: "Open the form" }));
    expect(await screen.findByLabelText(/License certificate \(PEM\)/)).toHaveValue("");
    expect(screen.queryByText("Paste the license certificate.")).not.toBeInTheDocument();
  });
});

describe("useLicenseFlow, dialog", () => {
  it("is a modal dialog named by its title, with the certificate field labelled", async () => {
    const user = userEvent.setup();
    renderWithProviders(<Harness />);
    await user.click(screen.getByRole("button", { name: "Open the form" }));
    const dialog = await screen.findByRole("dialog", { name: "Install Enterprise License" });
    expect(dialog).toHaveAttribute("aria-modal", "true");
    expect(within(dialog).getByRole("textbox", { name: /License certificate \(PEM\)/ })).toBeInTheDocument();
  });

  it("closes on Escape without sending anything, and gives the focus back to the button that opened it", async () => {
    const user = userEvent.setup();
    renderWithProviders(<Harness />);
    const opener = screen.getByRole("button", { name: "Open the form" });
    await user.click(opener);
    await screen.findByRole("dialog");
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(put).not.toHaveBeenCalled();
    expect(opener).toHaveFocus();
  });
});

describe("useLicenseFlow, closing the form", () => {
  it("stays open with the typed certificate when the click lands outside it", async () => {
    const user = userEvent.setup({ pointerEventsCheck: 0 });
    renderWithProviders(<Harness />);
    await user.click(screen.getByRole("button", { name: "Open the form" }));
    await user.type(await screen.findByLabelText(/License certificate \(PEM\)/), PEM);
    await user.click(document.body);
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.getByLabelText(/License certificate \(PEM\)/)).toHaveValue(PEM);
  });

  it("ignores a close request while the certificate is checked, then shows the refusal inline", async () => {
    let refuse: (error: Error) => void = () => {};
    put.mockReturnValue(new Promise((_, reject) => { refuse = reject; }));
    const user = userEvent.setup({ pointerEventsCheck: 0 });
    renderWithProviders(<Harness />);
    await user.click(screen.getByRole("button", { name: "Open the form" }));
    await user.type(await screen.findByLabelText(/License certificate \(PEM\)/), PEM);
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Install License" }));
    await waitFor(() => expect(screen.getByText("pending")).toBeInTheDocument());
    await user.keyboard("{Escape}");
    await user.click(document.body);
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(within(screen.getByRole("dialog")).getByRole("button", { name: "Cancel" })).toBeDisabled();
    refuse(new Error("The license has expired."));
    expect(await screen.findByText("The license has expired.")).toBeInTheDocument();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("closes on Escape and on Cancel once idle", async () => {
    const user = userEvent.setup();
    renderWithProviders(<Harness />);
    await user.click(screen.getByRole("button", { name: "Open the form" }));
    await screen.findByRole("dialog");
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    await user.click(screen.getByRole("button", { name: "Open the form" }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  });
});

describe("useLicenseFlow, remove", () => {
  it("asks for a confirmation first, and removes the license only once it is given", async () => {
    const onSaved = vi.fn();
    const user = userEvent.setup();
    renderWithProviders(<Harness onSaved={onSaved} />);
    await user.click(screen.getByRole("button", { name: "Remove it" }));
    const dialog = await screen.findByRole("dialog", { name: "Remove Enterprise License" });
    expect(put).not.toHaveBeenCalled();
    await user.click(within(dialog).getByRole("button", { name: "Remove License" }));
    await waitFor(() => expect(put).toHaveBeenCalledWith("/settings/platform", { enterprise_license: "" }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
  });

  it("tells the administrator when the removal is refused, and does not report success", async () => {
    put.mockRejectedValue(new Error("The platform refused the removal"));
    const onSaved = vi.fn();
    const user = userEvent.setup();
    renderWithProviders(<Harness onSaved={onSaved} />);
    await user.click(screen.getByRole("button", { name: "Remove it" }));
    const dialog = await screen.findByRole("dialog", { name: "Remove Enterprise License" });
    await user.click(within(dialog).getByRole("button", { name: "Remove License" }));
    expect(await screen.findByText("Failed to remove license")).toBeInTheDocument();
    expect(screen.getByText("The platform refused the removal")).toBeInTheDocument();
    expect(onSaved).not.toHaveBeenCalled();
  });

  it("removes nothing when the confirmation is declined", async () => {
    const onSaved = vi.fn();
    const user = userEvent.setup();
    renderWithProviders(<Harness onSaved={onSaved} />);
    await user.click(screen.getByRole("button", { name: "Remove it" }));
    const dialog = await screen.findByRole("dialog", { name: "Remove Enterprise License" });
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(put).not.toHaveBeenCalled();
    expect(onSaved).not.toHaveBeenCalled();
  });
});
