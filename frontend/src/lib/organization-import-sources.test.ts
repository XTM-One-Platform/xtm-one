// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";

import { INTEGRATION_PROVIDER_NAMES, PROVIDER_LOGOS } from "@/lib/constants";
import { filterValueLabel, filtersSummary, keepsSourceOrder } from "@/lib/organization-import-filters";
import { IMPORT_SOURCE_CATEGORY, IMPORT_SOURCE_NAMES, IMPORT_SOURCE_PROVIDER, PLATFORM_NAMES, importSourcesOfProvider } from "@/lib/organization-profile";

const t = (text: string, values?: Record<string, string | number>) =>
  text.includes("plural") ? `within ${values?.count} days` : Object.entries(values ?? {}).reduce((out, [k, v]) => out.replace(`{${k}}`, String(v)), text);

describe("Intune and Defender as import sources (#1251)", () => {
  it("names both sources and reads each through its own integration provider, as the backend does", () => {
    expect(IMPORT_SOURCE_NAMES.intune).toBe("Microsoft Intune");
    expect(IMPORT_SOURCE_NAMES.defender).toBe("Microsoft Defender for Endpoint");
    expect(IMPORT_SOURCE_PROVIDER.intune).toBe("intune");
    expect(IMPORT_SOURCE_PROVIDER.defender).toBe("defender");
  });

  it("keeps the Filigran platforms list unchanged for dashboards and drafts", () => {
    expect(Object.keys(PLATFORM_NAMES)).toEqual(["opencti", "openaev", "opencrq"]);
  });

  it("opens Intune from an Intune integration, Defender from a Defender one, a platform from itself, nothing from others", () => {
    expect(importSourcesOfProvider("intune")).toEqual(["intune"]);
    expect(importSourcesOfProvider("defender")).toEqual(["defender"]);
    // The Outlook and Teams integration carries no device permission: it opens neither.
    expect(importSourcesOfProvider("microsoft")).toEqual([]);
    expect(importSourcesOfProvider("openaev")).toEqual(["openaev"]);
    // GitHub and GitLab integrations open their repositories as a code source.
    expect(importSourcesOfProvider("github")).toEqual(["github"]);
    expect(importSourcesOfProvider("gitlab")).toEqual(["gitlab"]);
    expect(importSourcesOfProvider("slack")).toEqual([]);
  });

  it("words the Microsoft filter values and summarizes a sync's filters", () => {
    expect(filterValueLabel(t, "compliance", "noncompliant")).toBe("Not compliant");
    expect(filterValueLabel(t, "health_status", "ImpairedCommunication")).toBe("Impaired communication");
    expect(filterValueLabel(t, "operating_system", "Windows")).toBe("Windows");
    expect(filterValueLabel(t, "os_platform", "Windows10")).toBe("Windows 10");
    expect(filterValueLabel(t, "os_platform", "WindowsServer2022")).toBe("Windows Server 2022");
    expect(filterValueLabel(t, "os_platform", "macOS")).toBe("macOS");
    expect(filterValueLabel(t, "last_seen_days", "30")).toBe("within 30 days");
    expect(filtersSummary(t, "en", { compliance: ["compliant"], exposure_level: ["High"] })).toBe("Compliance: Compliant; Exposure level: High");
  });

  it("keeps ServiceNow's operational status in its own order, Operational first and Retired last, in every language", () => {
    expect(keepsSourceOrder("operational_status")).toBe(true);
    expect(keepsSourceOrder("criticality")).toBe(true);
    expect(keepsSourceOrder("operating_system")).toBe(false);
    expect(keepsSourceOrder("ci_class")).toBe(false);
    // The backend sends the choice values 1 to 6 (FILTER_VALUES); unsorted, the picker shows them in this order.
    expect(["1", "2", "3", "4", "5", "6"].map((value) => filterValueLabel(t, "operational_status", value))).toEqual([
      "Operational",
      "Non-operational",
      "Repair in progress",
      "DR standby",
      "Ready",
      "Retired (ServiceNow status)",
    ]);
  });

  it("names Wiz, opens it from a Wiz integration and words its resource types (#3925)", () => {
    expect(IMPORT_SOURCE_NAMES.wiz).toBe("Wiz");
    expect(importSourcesOfProvider("wiz")).toEqual(["wiz"]);
    expect(filterValueLabel(t, "entity_type", "VIRTUAL_MACHINE")).toBe("Virtual machines");
    expect(filterValueLabel(t, "entity_type", "BUCKET")).toBe("Storage buckets");
    expect(filterValueLabel(t, "cloud_platform", "AWS")).toBe("AWS");
    expect(filtersSummary(t, "en", { entity_type: ["KUBERNETES_CLUSTER"], cloud_platform: "GCP" })).toBe("Resource type: Kubernetes clusters; Cloud platform: GCP");
  });

  it("names AWS, opens it from the AWS integration and words its resource types (#3928)", () => {
    expect(IMPORT_SOURCE_NAMES.aws).toBe("AWS");
    expect(importSourcesOfProvider("aws_security")).toEqual(["aws"]);
    expect(filterValueLabel(t, "resource_type", "instance")).toBe("EC2 instances");
    expect(filterValueLabel(t, "resource_type", "bucket")).toBe("S3 buckets");
    expect(filtersSummary(t, "en", { resource_type: ["function"], regions: "eu-west-1" })).toBe("Resource type: Lambda functions; Regions: eu-west-1");
  });

  it("names Azure, opens it from the Azure integration and words its resource types (#3928)", () => {
    expect(IMPORT_SOURCE_NAMES.azure).toBe("Microsoft Azure");
    expect(importSourcesOfProvider("azure_cloud")).toEqual(["azure"]);
    expect(filterValueLabel(t, "azure_type", "aks_cluster")).toBe("AKS clusters");
    expect(filterValueLabel(t, "azure_type", "function_app")).toBe("Function apps");
  });

  it("names Google Cloud, opens it from the Google Cloud integration and words its resource types (#3928)", () => {
    expect(IMPORT_SOURCE_NAMES.gcp).toBe("Google Cloud");
    expect(importSourcesOfProvider("gcp_cloud")).toEqual(["gcp"]);
    expect(filterValueLabel(t, "gcp_type", "gke_cluster")).toBe("GKE clusters");
    expect(filterValueLabel(t, "gcp_type", "cloud_run")).toBe("Cloud Run services");
  });

  it("names Tenable as a vulnerability scanner source and words how it sees an asset (#3928)", () => {
    expect(IMPORT_SOURCE_NAMES.tenable).toBe("Tenable");
    expect(importSourcesOfProvider("tenable")).toEqual(["tenable"]);
    expect(IMPORT_SOURCE_CATEGORY.tenable).toBe("vulnerability");
    expect(IMPORT_SOURCE_NAMES.qualys).toBe("Qualys");
    expect(IMPORT_SOURCE_NAMES.rapid7).toBe("Rapid7 InsightVM");
    expect(importSourcesOfProvider("qualys")).toEqual(["qualys"]);
    expect(importSourcesOfProvider("rapid7")).toEqual(["rapid7"]);
    expect(IMPORT_SOURCE_CATEGORY.rapid7).toBe("vulnerability");
    expect(IMPORT_SOURCE_NAMES.kubernetes).toBe("Kubernetes");
    expect(importSourcesOfProvider("kubernetes")).toEqual(["kubernetes"]);
    expect(IMPORT_SOURCE_CATEGORY.kubernetes).toBe("cloud");
    expect(filterValueLabel(t, "k8s_type", "workload")).toBe("Workloads");
    expect(IMPORT_SOURCE_NAMES.entra).toBe("Microsoft Entra ID");
    expect(importSourcesOfProvider("entra")).toEqual(["entra"]);
    expect(IMPORT_SOURCE_CATEGORY.entra).toBe("identity");
    expect(filterValueLabel(t, "entra_type", "service_principal")).toBe("Service principals");
    expect(filterValueLabel(t, "include_disabled", "true")).toBe("Included");
    expect(IMPORT_SOURCE_NAMES.okta).toBe("Okta");
    expect(importSourcesOfProvider("okta")).toEqual(["okta"]);
    expect(IMPORT_SOURCE_CATEGORY.okta).toBe("identity");
    expect(filterValueLabel(t, "okta_type", "application")).toBe("Applications");
    expect(IMPORT_SOURCE_NAMES.sentinelone).toBe("SentinelOne");
    expect(importSourcesOfProvider("sentinelone")).toEqual(["sentinelone"]);
    expect(IMPORT_SOURCE_CATEGORY.sentinelone).toBe("endpoint");
    expect(filterValueLabel(t, "scan_coverage", "unauthenticated")).toBe("Network scan only");
    expect(filterValueLabel(t, "scan_coverage", "agent")).toBe("Scanner agent");
  });

  it("gives every import source provider a vendor name and a logo, so no tile falls back to the plug icon or the raw slug (#3928)", () => {
    for (const provider of Object.values(IMPORT_SOURCE_PROVIDER)) {
      expect(INTEGRATION_PROVIDER_NAMES[provider], provider).toBeTruthy();
      expect(PROVIDER_LOGOS[provider], provider).toBeTruthy();
    }
    expect(INTEGRATION_PROVIDER_NAMES.gcp_cloud).toBe("Google Cloud");
  });
});
