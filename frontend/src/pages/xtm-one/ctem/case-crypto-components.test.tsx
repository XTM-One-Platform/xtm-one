// The cryptographic components card of a post-quantum case (#3976 slice 5b): the components the sources stored
// on the case's assets, each with its asset and its verdict in words, the quantum-vulnerable first as served;
// nothing on another case or when no component is stored.

import { describe, expect, it } from "vitest";
import { screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import { renderWithProviders } from "@/testing/providers";
import type { AssetCrypto } from "@/hooks/api/useOrganizationAssetsApi";
import { CaseCryptoComponents } from "./CaseCryptoComponents";

function renderCard(value: AssetCrypto | null) {
  return renderWithProviders(
    <MemoryRouter>
      <CaseCryptoComponents crypto={value} />
    </MemoryRouter>,
  );
}

const crypto: AssetCrypto = {
  items: [
    { source: "tenable", asset: "shop.example.com", kind: "algorithm", name: "RSA", key_size: 2048, quantum_vulnerable: "yes", location: "443/tcp", read_at: null },
    { source: "cloudflare", asset: "api.example.com", kind: "certificate", name: "ECDSA P-256", certificate: "CN=api.example.com", quantum_vulnerable: "yes", read_at: null },
    { source: "wiz", asset: "shop.example.com", kind: "protocol", name: "TLS 1.3", quantum_vulnerable: "no", read_at: null },
  ],
  total: 3,
  counts: { components: 3, quantum_vulnerable_yes: 2, quantum_vulnerable_no: 1, quantum_vulnerable_unknown: 0 },
};

describe("CaseCryptoComponents", () => {
  it("lists each component with its asset and its verdict in words", () => {
    renderCard(crypto);
    expect(screen.getByText("Cryptographic components")).toBeInTheDocument();
    const rows = screen.getAllByTestId("ctem-case-crypto-row");
    expect(rows).toHaveLength(3);
    expect(within(rows[0]).getByText("RSA (2048)")).toBeInTheDocument();
    expect(within(rows[0]).getByText("shop.example.com")).toBeInTheDocument();
    expect(within(rows[0]).getByText("Quantum-vulnerable")).toBeInTheDocument();
    expect(within(rows[1]).getByText("api.example.com")).toBeInTheDocument();
    expect(within(rows[2]).getByText("Quantum-safe")).toBeInTheDocument();
    expect(screen.getByTestId("ctem-case-crypto-summary")).toHaveTextContent("2 components a quantum computer would break");
  });

  it("says when none of the components is quantum-vulnerable", () => {
    const safe: AssetCrypto = { items: [crypto.items[2]], total: 1, counts: { components: 1, quantum_vulnerable_yes: 0, quantum_vulnerable_no: 1 } };
    renderCard(safe);
    expect(screen.getByTestId("ctem-case-crypto-summary")).toHaveTextContent("No component on these assets is known to be quantum-vulnerable.");
  });

  it("renders nothing on another case or when no component is stored", () => {
    renderCard(null);
    expect(screen.queryByTestId("ctem-case-crypto")).not.toBeInTheDocument();
    renderCard({ items: [], total: 0, counts: {} });
    expect(screen.queryByTestId("ctem-case-crypto")).not.toBeInTheDocument();
  });
});
