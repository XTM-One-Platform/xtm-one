/**
 * Observability > Configure, audit log retention field: a value out of the
 * bounds is kept as typed, marked aria-invalid with an inline error named by
 * the field's description, and Save is refused with the focus moved to the
 * field (never clamped, never sent). `yarn test:unit` (vitest + happy-dom).
 */
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";

const updateObservability = vi.hoisted(() => vi.fn());
const archive = vi.hoisted(() => ({ object_storage_configured: true }));

vi.mock("@/hooks/useAuth", () => ({ useAuth: () => ({ isAdmin: true }) }));
vi.mock("@/hooks/api/useSettingsApi", () => ({
  useObservabilityConfig: () => ({
    data: {
      trace_storage_enabled: true,
      trace_retention_days: 90,
      trace_store_payloads: true,
      trace_archive_enabled: false,
      trace_archive_prefix: "trace-archive/",
      trace_archive_retention_days: 365,
      get object_storage_configured() {
        return archive.object_storage_configured;
      },
      audit_log_retention_days: 90,
      coordination_retention: {
        work_item_resolved_days: 90,
        work_item_abandoned_days: 14,
        shared_state_resolved_days: 0,
        shared_state_archive_days: 14,
        workset_resolved_days: 7,
      },
      trace_store_provider: "postgresql",
      trace_store_health_status: "healthy",
    },
  }),
  useLangfuseConfig: () => ({ data: { enabled: false, host: "", is_from_env: true } }),
  useUpdateObservabilityConfig: () => ({ mutateAsync: updateObservability, isPending: false }),
  useUpdateLangfuseConfig: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useTestLangfuse: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useTraceStoreSize: () => ({
    data: {
      backend: "postgres",
      tables: [
        { store: "postgres", name: "llm_spans", rows_estimate: 4100, bytes: 3 * 1024 ** 3, steady_state_bytes_estimate: null },
      ],
      offloaded_bytes: null,
      offloaded_measured_at: null,
      history_days: 41,
      retention_days: 90,
      steady_state_bytes_estimate: 7 * 1024 ** 3,
    },
    isLoading: false,
    isError: false,
  }),
}));

const { ObservabilitySection } = await import("./ObservabilitySection");

function openConfigure() {
  renderWithProviders(<ObservabilitySection />);
  fireEvent.click(screen.getByRole("button", { name: /Configure/ }));
  return screen.getByRole("spinbutton", { name: "Audit log retention (days)" }) as HTMLInputElement;
}

describe("ObservabilitySection audit log retention field", () => {
  it("keeps an out-of-bounds value as typed, marks it invalid and refuses Save", () => {
    const field = openConfigure();
    expect(field.getAttribute("aria-invalid")).toBeNull();

    fireEvent.change(field, { target: { value: "29" } });
    fireEvent.blur(field);

    expect(field.value).toBe("29");
    expect(field.getAttribute("aria-invalid")).toBe("true");
    const error = screen.getByText("Enter a number of days from 30 to 3650.");
    expect(field.getAttribute("aria-describedby")?.split(" ")).toContain(error.id);

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(updateObservability).not.toHaveBeenCalled();
    expect(document.activeElement).toBe(field);
  });

  it("clears the error once the value is back within the bounds", () => {
    const field = openConfigure();
    fireEvent.change(field, { target: { value: "3651" } });
    expect(field.getAttribute("aria-invalid")).toBe("true");

    fireEvent.change(field, { target: { value: "365" } });
    expect(field.getAttribute("aria-invalid")).toBeNull();
    expect(screen.queryByText("Enter a number of days from 30 to 3650.")).toBeNull();
  });

  it("labels each field at body size with its help line tied to the field", () => {
    openConfigure();
    for (const [name, help] of [
      ["Audit log retention (days)", /Audit log entries and webhook calls older than this/],
      ["Trace retention (days)", /Traces older than this are deleted automatically/],
    ] as const) {
      const input = screen.getByRole("spinbutton", { name });
      const hint = screen.getByText(help);
      expect(input.getAttribute("aria-describedby")?.split(" ")).toContain(hint.id);
    }
    for (const name of ["Enable local trace storage", "Store full payloads"]) {
      expect(screen.getByRole("switch", { name })).toBeInTheDocument();
    }
  });

  it("groups the fields under titled groups and gives every field an info bubble", () => {
    openConfigure();
    for (const name of ["Local tracing", "Audit log"]) {
      expect(screen.getByRole("heading", { level: 4, name })).toBeInTheDocument();
    }
    expect(screen.getByText("What the platform stores of each run, and for how long.")).toBeInTheDocument();
    expect(screen.getByText("How long the record of user and administrator actions and of webhook calls is kept.")).toBeInTheDocument();
    expect(screen.getAllByRole("img", { name: "About this field" }).length).toBeGreaterThanOrEqual(4);
  });

  it("puts Cancel before Save in the action row", () => {
    openConfigure();
    const cancel = screen.getByRole("button", { name: "Cancel" });
    const save = screen.getByRole("button", { name: "Save" });
    expect(cancel.compareDocumentPosition(save) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });
});

describe("ObservabilitySection trace retention field", () => {
  it("keeps an out-of-bounds value as typed instead of clamping it, and refuses Save", () => {
    openConfigure();
    const field = screen.getByRole("spinbutton", { name: "Trace retention (days)" }) as HTMLInputElement;
    fireEvent.change(field, { target: { value: "400" } });

    expect(field.value).toBe("400");
    expect(field.getAttribute("aria-invalid")).toBe("true");
    const error = screen.getByText("Enter a number of days from 1 to 365.");
    expect(field.getAttribute("aria-describedby")?.split(" ")).toContain(error.id);

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(updateObservability).not.toHaveBeenCalled();
    expect(document.activeElement).toBe(field);
  });

  it("lets the field be emptied while typing, without snapping to 1", () => {
    openConfigure();
    const field = screen.getByRole("spinbutton", { name: "Trace retention (days)" }) as HTMLInputElement;
    fireEvent.change(field, { target: { value: "" } });
    expect(field.value).toBe("");
    expect(field.getAttribute("aria-invalid")).toBeNull();
  });
});

describe("ObservabilitySection coordination retention", () => {
  it("reads the stored windows, 0 shown as kept forever", () => {
    renderWithProviders(<ObservabilitySection />);
    const panel = screen.getByTestId("observability-coordination-retention");
    expect(panel.textContent).toContain("90 days");
    expect(panel.textContent).toContain("Kept forever");
  });

  it("marks a value past 3650 invalid and refuses Save with the focus on it", () => {
    updateObservability.mockClear();
    openConfigure();
    const field = screen.getByRole("spinbutton", { name: "Closed work items (days)" }) as HTMLInputElement;
    expect(field.value).toBe("90");
    fireEvent.change(field, { target: { value: "3651" } });
    expect(field.getAttribute("aria-invalid")).toBe("true");

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(updateObservability).not.toHaveBeenCalled();
    expect(document.activeElement).toBe(field);
  });

  it("sends every window with Save, 0 included", () => {
    updateObservability.mockClear();
    openConfigure();
    const field = screen.getByRole("spinbutton", { name: "Closed work items (days)" });
    fireEvent.change(field, { target: { value: "0" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(updateObservability).toHaveBeenCalledWith(
      expect.objectContaining({
        coordination_retention: {
          work_item_resolved_days: 0,
          shared_state_resolved_days: 0,
          work_item_abandoned_days: 14,
          shared_state_archive_days: 14,
          workset_resolved_days: 7,
          assignment_run_days: 90,
          ctem_signal_discarded_days: 30,
          ctem_signal_watchlist_days: 90,
          ctem_signal_unmatched_days: 30,
        },
      }),
    );
  });

  it("edits the unmatched CTEM signal retention, 30 days by default, and sends it with Save (#2726)", () => {
    updateObservability.mockClear();
    openConfigure();
    const field = screen.getByRole("spinbutton", { name: "Unmatched CTEM signals (days)" }) as HTMLInputElement;
    expect(field.value).toBe("30");
    fireEvent.change(field, { target: { value: "0" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(updateObservability).toHaveBeenCalledWith(
      expect.objectContaining({
        coordination_retention: expect.objectContaining({ ctem_signal_unmatched_days: 0 }),
      }),
    );
  });

  it("edits the run retention, 90 days by default, and sends it with Save", () => {
    updateObservability.mockClear();
    openConfigure();
    const field = screen.getByRole("spinbutton", { name: "Runs (days)" }) as HTMLInputElement;
    expect(field.value).toBe("90");
    fireEvent.change(field, { target: { value: "30" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(updateObservability).toHaveBeenCalledWith(
      expect.objectContaining({
        coordination_retention: expect.objectContaining({ assignment_run_days: 30 }),
      }),
    );
  });
});

describe("ObservabilitySection store size (#1535)", () => {
  it("shows each table's size, the unmeasured offload and the steady-state estimate", () => {
    renderWithProviders(<ObservabilitySection />);
    const block = screen.getByTestId("observability-store-size");
    expect(block).toHaveTextContent("llm_spans (PostgreSQL): 4.1K rows, 3.0 GB");
    expect(block).toHaveTextContent("Offloaded payloads: not measured");
    expect(block).toHaveTextContent("Estimated size at 90 days of retention: 7.0 GB");
  });
});

describe("ObservabilitySection trace archive (#1535)", () => {
  it("turns archiving on and sends the prefix and retention with Save", () => {
    archive.object_storage_configured = true;
    updateObservability.mockClear();
    openConfigure();
    fireEvent.click(screen.getByRole("switch", { name: "Archive expired traces" }));
    expect(screen.getByTestId("observability-trace-archive-note")).toBeTruthy();
    fireEvent.change(screen.getByRole("spinbutton", { name: "Archive retention (days)" }), { target: { value: "730" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(updateObservability).toHaveBeenCalledWith(
      expect.objectContaining({
        trace_archive_enabled: true,
        trace_archive_prefix: "trace-archive/",
        trace_archive_retention_days: 730,
      }),
    );
  });

  it("refuses a prefix under traces/ and keeps Save from sending it", () => {
    archive.object_storage_configured = true;
    updateObservability.mockClear();
    openConfigure();
    fireEvent.click(screen.getByRole("switch", { name: "Archive expired traces" }));
    const prefix = screen.getByRole("textbox", { name: "Archive prefix" });
    fireEvent.change(prefix, { target: { value: "traces/old/" } });
    expect(prefix.getAttribute("aria-invalid")).toBe("true");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(updateObservability).not.toHaveBeenCalled();
    expect(document.activeElement).toBe(prefix);
  });

  it("disables the switch without object storage and says why", () => {
    archive.object_storage_configured = false;
    openConfigure();
    expect((screen.getByRole("switch", { name: "Archive expired traces" }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText("Needs object storage: set the S3 settings to turn this on.")).toBeTruthy();
    archive.object_storage_configured = true;
  });
});
