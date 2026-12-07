// The Cryptography section of an asset page (#3976 slice 5): the components the sources stored, the
// quantum-vulnerable first as served, the verdict in words, the key size beside the name, and one empty line.

import { describe, expect, it } from "vitest";
import { screen, within } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import type { AssetCrypto } from "@/hooks/api/useOrganizationAssetsApi";
import { AssetCryptoSection } from "./AssetCryptoSection";
import { componentName } from "./asset-crypto";

const crypto: AssetCrypto = {
  items: [
    { source: "tenable", asset: "shop.example.com", kind: "algorithm", name: "RSA", key_size: 2048, quantum_vulnerable: "yes", location: "443/tcp", read_at: "2026-12-06T07:00:00+00:00" },
    { source: "cloudflare", asset: "shop.example.com", kind: "certificate", name: "ECDSA P-256", certificate: "CN=shop.example.com", quantum_vulnerable: "yes", read_at: null },
    { source: "wiz", asset: "shop.example.com", kind: "protocol", name: "TLS 1.3", quantum_vulnerable: "no", read_at: null },
  ],
  total: 3,
  counts: { components: 3, quantum_vulnerable_yes: 2, quantum_vulnerable_no: 1, quantum_vulnerable_unknown: 0 },
};

describe("AssetCryptoSection", () => {
  it("lists the components as served with their verdict in words", () => {
    renderWithProviders(<AssetCryptoSection crypto={crypto} isLoading={false} />);
    const rows = screen.getAllByTestId("ctem-asset-crypto-row");
    expect(rows).toHaveLength(3);
    expect(within(rows[0]).getByText("RSA (2048)")).toBeInTheDocument();
    expect(within(rows[0]).getByText("Quantum-vulnerable")).toBeInTheDocument();
    expect(within(rows[1]).getByText("CN=shop.example.com")).toBeInTheDocument();
    expect(within(rows[2]).getByText("Quantum-safe")).toBeInTheDocument();
    expect(screen.getByTestId("ctem-asset-crypto-vulnerable")).toHaveTextContent("2 components a quantum computer would break");
    expect(screen.getByRole("region", { name: /Cryptography/ })).toBeInTheDocument();
  });

  it("says when no component is known", () => {
    renderWithProviders(<AssetCryptoSection crypto={{ items: [], total: 0, counts: {} }} isLoading={false} />);
    expect(screen.getByTestId("ctem-asset-section-asset-crypto-empty")).toHaveTextContent("No cryptographic component known on this asset yet.");
    expect(screen.queryByTestId("ctem-asset-crypto-vulnerable")).not.toBeInTheDocument();
  });

  it("names a component with its key size only when the source states one", () => {
    expect(componentName(crypto.items[0])).toBe("RSA (2048)");
    expect(componentName(crypto.items[2])).toBe("TLS 1.3");
  });
});
