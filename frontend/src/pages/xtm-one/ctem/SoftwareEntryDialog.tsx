// SPDX-License-Identifier: Apache-2.0

/**
 * Add a software of the Software tab (#5261, Sam 13 Dec 2026: "should be possible to add a software by hand as it's
 * possible for assets and asset groups"): an administrator types a software, origin "Entered by hand", the same store
 * and origin the hand rows of the profile moved into, so the Origin facet counts it. A vendor and product already held
 * is never a second software: the existing one opens instead.
 */
import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { Button } from "@/components/ui/button";
import { DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { SearchableSelect } from "@/components/ui/searchable-select";
import { SettingsField, settingsFieldLabelId } from "@/components/ui/settings-form";
import { useToast } from "@/components/ui/toast";
import { type SoftwareType, useCreateSoftware } from "@/hooks/api/useInventoryApi";
import { useFormatter } from "@/i18n";
import { SOFTWARE_TYPE_LABELS, softwarePath } from "./inventory";

/** A CPE 2.3 formatted string, the shape the server validates (cpe:2.3:part:vendor:product:...). */
const CPE_23 = /^cpe:2\.3:[aho*-](:[^:\s]*){10}$/;

/** One short meaning under each Type option (UX r1 B1, #5269). @i18n-keys */
const SOFTWARE_TYPE_MEANINGS = {
  application: "A program people or services run, for example Kibana.",
  operating_system: "The system a host runs, for example Ubuntu 22.04.",
  library: "Code other software embeds, for example log4j.",
  firmware: "Software built into a device, for example a router's firmware.",
  container_image: "An image containers start from, for example nginx:1.27.",
  saas: "A service used online, run by its vendor, for example Salesforce.",
} as const satisfies Record<SoftwareType, string>;

export function SoftwareEntryDialog({ onClose }: { onClose: () => void }) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const navigate = useNavigate();
  const create = useCreateSoftware();
  const [product, setProduct] = useState("");
  const [vendor, setVendor] = useState("");
  const [name, setName] = useState("");
  const [type, setType] = useState<SoftwareType>("application");
  const [version, setVersion] = useState("");
  const [cpe, setCpe] = useState("");
  const [productMissing, setProductMissing] = useState(false);
  const [cpeInvalid, setCpeInvalid] = useState(false);
  const [error, setError] = useState("");

  const onSubmit = () => {
    setError("");
    const input = { vendor: vendor.trim(), product: product.trim(), name: name.trim(), type, version: version.trim(), cpe: cpe.trim() };
    const missing = !input.product;
    const badCpe = input.cpe !== "" && !CPE_23.test(input.cpe);
    setProductMissing(missing);
    setCpeInvalid(badCpe);
    if (missing || badCpe) return;
    create.mutate(input, {
      onSuccess: (outcome) => {
        if (outcome.created) {
          toast({ title: t_i18n("Software added"), variant: "success" });
          onClose();
          return;
        }
        if (outcome.id) {
          toast({ title: t_i18n("This software exists already: it opens instead") });
          onClose();
          navigate(softwarePath(outcome.id));
          return;
        }
        setError(t_i18n("A software with this vendor and product exists already."));
      },
      onError: (e) => setError(e.message),
    });
  };

  return (
    <DialogContent size="md" data-testid="ctem-inventory-software-dialog">
      <DialogHeader>
        <DialogTitle>{t_i18n("Add a software")}</DialogTitle>
        <DialogDescription>{t_i18n("A software entered by hand stays in the inventory across syncs, until you delete it.")}</DialogDescription>
      </DialogHeader>
      <DialogBody className="space-y-4">
        <SettingsField
          id="software-entry-product"
          label={t_i18n("Product")}
          required
          helper={t_i18n("The product name, for example Kibana.")}
          error={productMissing ? t_i18n("Give the product a name.") : undefined}
          info={t_i18n("CTEM agents match vulnerabilities on the vendor, the product and the version. Required.")}
        >
          <Input
            id="software-entry-product"
            aria-labelledby={settingsFieldLabelId("software-entry-product")}
            aria-invalid={productMissing}
            value={product}
            onChange={(e) => {
              setProduct(e.target.value);
              setProductMissing(false);
            }}
            maxLength={200}
          />
        </SettingsField>
        <SettingsField
          id="software-entry-vendor"
          label={t_i18n("Vendor")}
          helper={t_i18n("Who publishes it, for example Elastic.")}
          info={t_i18n("The vendor and the product name the software, as in a CPE. Left empty, the software has no vendor.")}
        >
          <Input id="software-entry-vendor" aria-labelledby={settingsFieldLabelId("software-entry-vendor")} value={vendor} onChange={(e) => setVendor(e.target.value)} maxLength={200} />
        </SettingsField>
        <SettingsField
          id="software-entry-name"
          label={t_i18n("Display name")}
          helper={t_i18n("Left empty, the vendor and the product.")}
          info={t_i18n("Shown in the Software tab and on the assets that run it. Left empty, the vendor and the product name it.")}
        >
          <Input id="software-entry-name" aria-labelledby={settingsFieldLabelId("software-entry-name")} value={name} onChange={(e) => setName(e.target.value)} maxLength={300} />
        </SettingsField>
        <SettingsField
          id="software-entry-type"
          label={t_i18n("Type")}
          helper={t_i18n("What kind of software this is, for example Library.")}
          info={t_i18n("CTEM agents read the type to match vulnerabilities to the right kind of software, and to tell a library from a host's operating system. Left as Application, the software is matched as an application.")}
        >
          <SearchableSelect
            id="software-entry-type"
            aria-labelledby={settingsFieldLabelId("software-entry-type")}
            options={(Object.keys(SOFTWARE_TYPE_LABELS) as SoftwareType[]).map((value) => ({
              value,
              label: t_i18n(SOFTWARE_TYPE_LABELS[value]),
              description: t_i18n(SOFTWARE_TYPE_MEANINGS[value]),
            }))}
            sort={false}
            value={type}
            onValueChange={(value) => setType(value as SoftwareType)}
            className="w-full"
          />
        </SettingsField>
        <SettingsField
          id="software-entry-version"
          label={t_i18n("Version")}
          helper={t_i18n("The version you run, for example 8.15.0. Left empty, none is recorded.")}
          info={t_i18n("CTEM agents match vulnerabilities on the version. Left empty, no version is matched: every known vulnerability of the product may apply.")}
        >
          <Input id="software-entry-version" aria-labelledby={settingsFieldLabelId("software-entry-version")} value={version} onChange={(e) => setVersion(e.target.value)} maxLength={100} />
        </SettingsField>
        <SettingsField
          id="software-entry-cpe"
          label={t_i18n("CPE")}
          helper={t_i18n("Optional. A CPE 2.3 name, for example cpe:2.3:a:elastic:kibana:*:*:*:*:*:*:*:*.")}
          error={cpeInvalid ? t_i18n("Enter a CPE 2.3 name: cpe:2.3: then 11 parts separated by colons.") : undefined}
          info={t_i18n("A CPE set by hand wins over every source when vulnerabilities are matched.")}
        >
          <Input
            id="software-entry-cpe"
            aria-labelledby={settingsFieldLabelId("software-entry-cpe")}
            aria-invalid={cpeInvalid}
            value={cpe}
            onChange={(e) => {
              setCpe(e.target.value);
              setCpeInvalid(false);
            }}
            maxLength={300}
          />
        </SettingsField>
        {error && (
          <p className="whitespace-pre-line content-compact text-feedback-error-tertiary" role="alert">
            {error}
          </p>
        )}
      </DialogBody>
      <DialogFooter>
        <Button variant="outline" onClick={onClose}>
          {t_i18n("Cancel")}
        </Button>
        <Button onClick={onSubmit} disabled={create.isPending} data-testid="ctem-inventory-software-save">
          {t_i18n("Add")}
        </Button>
      </DialogFooter>
    </DialogContent>
  );
}
