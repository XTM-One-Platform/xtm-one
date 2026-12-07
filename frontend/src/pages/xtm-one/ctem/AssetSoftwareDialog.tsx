// SPDX-License-Identifier: Apache-2.0

/**
 * Add software of an asset page (#4025): an administrator attaches a software typed by hand to the asset at a
 * version, `unknown` when left empty. The software is picked among the hand-typed ones (a synced software is attached
 * by its sources only), or typed new by vendor and product. The attachment is kept across syncs and rebuilds
 * (dev-docs/asset-model.md, software writes).
 */
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { SearchableSelect } from "@/components/ui/searchable-select";
import { SettingsField, settingsFieldLabelId } from "@/components/ui/settings-form";
import { useToast } from "@/components/ui/toast";
import { useAttachAssetSoftware, useSoftwareList } from "@/hooks/api/useOrganizationAssetsApi";
import { useFormatter } from "@/i18n";

/** The picker's entry that types a new software instead of picking one. */
const NEW_SOFTWARE = "__new__";
/** The hand-typed software the picker offers per search. */
const PICK_LIMIT = 20;

export function AssetSoftwareDialog({ assetId, assetName, onClose }: { assetId: string; assetName: string; onClose: () => void }) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const [query, setQuery] = useState("");
  const [picked, setPicked] = useState("");
  const [vendor, setVendor] = useState("");
  const [product, setProduct] = useState("");
  const [version, setVersion] = useState("");
  const [error, setError] = useState("");
  const [productMissing, setProductMissing] = useState(false);
  // The missing pick is a field error of the picker (UX round 1 B3, #4050); `error` stays for the server's answer.
  const [pickMissing, setPickMissing] = useState(false);
  const list = useSoftwareList({ q: query, offset: 0, limit: PICK_LIMIT, filters: { origin: ["manual"] } });
  // The software a first try created when its attach failed, with the vendor and product it was created for: a retry
  // with the same names attaches it instead of creating it again (409, #4058).
  const [created, setCreated] = useState<{ id: string; vendor: string; product: string } | null>(null);
  const attach = useAttachAssetSoftware(assetId, {
    onSoftwareCreated: (id, names) => setCreated({ id, ...names }),
  });
  const typing = picked === NEW_SOFTWARE;
  const options = (list.data?.items ?? []).map((s) => ({ value: s.id, label: s.name, description: [s.vendor, s.product].filter(Boolean).join(" ") }));

  const onSubmit = () => {
    setError("");
    if (!picked) {
      setPickMissing(true);
      return;
    }
    if (typing && !product.trim()) {
      setProductMissing(true);
      return;
    }
    const reuse = typing && created && created.vendor === vendor.trim() && created.product === product.trim() ? created.id : null;
    const input = reuse
      ? { softwareId: reuse, version: version.trim() }
      : typing
        ? { vendor: vendor.trim(), product: product.trim(), version: version.trim() }
        : { softwareId: picked, version: version.trim() };
    attach.mutate(input, {
      onSuccess: (result) => {
        toast({
          title: result.added ? t_i18n("Software added to {name}", { name: assetName }) : t_i18n("{name} already has this software at this version", { name: assetName }),
          variant: "success",
        });
        onClose();
      },
      onError: (e) => setError(e.message),
    });
  };

  return (
    <DialogContent size="md" data-testid="ctem-asset-software-dialog">
      <DialogHeader>
        <DialogTitle>{t_i18n("Add software")}</DialogTitle>
        <DialogDescription>{t_i18n("Software entered by hand stays on this asset across syncs, until you remove it.")}</DialogDescription>
      </DialogHeader>
      <DialogBody className="space-y-4">
        <SettingsField
          id="asset-software-pick"
          label={t_i18n("Software")}
          required
          helper={t_i18n("A software entered by hand, or a new one.")}
          error={pickMissing ? t_i18n("Pick a software, or type a new one.") : undefined}
          info={t_i18n("A software a source reports comes with that source and cannot be added by hand. Type a new one to add it here.")}
        >
          <SearchableSelect
            id="asset-software-pick"
            aria-labelledby={settingsFieldLabelId("asset-software-pick")}
            aria-invalid={pickMissing}
            options={options}
            pinned={[{ value: NEW_SOFTWARE, label: t_i18n("New software") }]}
            onSearchChange={setQuery}
            value={picked}
            onValueChange={(value) => {
              setPicked(value);
              setPickMissing(false);
              setError("");
            }}
            placeholder={t_i18n("Search a software")}
            emptyMessage={list.isError ? t_i18n("The software could not be loaded.") : t_i18n("No software entered by hand matches.")}
            className="w-full"
          />
        </SettingsField>
        {typing && (
          <>
            <SettingsField
              id="asset-software-vendor"
              label={t_i18n("Vendor")}
              helper={t_i18n("Who publishes it, for example Elastic.")}
              info={t_i18n("The vendor and the product name the software, as in a CPE. Left empty, the software has no vendor.")}
            >
              <Input id="asset-software-vendor" aria-labelledby={settingsFieldLabelId("asset-software-vendor")} value={vendor} onChange={(e) => setVendor(e.target.value)} maxLength={200} />
            </SettingsField>
            <SettingsField
              id="asset-software-product"
              label={t_i18n("Product")}
              required
              helper={t_i18n("The product name, for example Kibana.")}
              error={productMissing ? t_i18n("Give the product a name.") : undefined}
              info={t_i18n("CTEM agents match vulnerabilities on the vendor, the product and the version. Required.")}
            >
              <Input
                id="asset-software-product"
                aria-labelledby={settingsFieldLabelId("asset-software-product")}
                value={product}
                onChange={(e) => {
                  setProduct(e.target.value);
                  setProductMissing(false);
                }}
                maxLength={200}
              />
            </SettingsField>
          </>
        )}
        <SettingsField
          id="asset-software-version"
          label={t_i18n("Version")}
          helper={t_i18n("Left empty, the version is unknown.")}
          info={t_i18n("The version installed on this asset, for example 8.15.0. CTEM agents match vulnerabilities on it; an unknown version is matched on the product alone.")}
        >
          <Input id="asset-software-version" aria-labelledby={settingsFieldLabelId("asset-software-version")} value={version} onChange={(e) => setVersion(e.target.value)} maxLength={100} />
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
        <Button onClick={onSubmit} disabled={attach.isPending} data-testid="ctem-asset-software-save">
          {t_i18n("Add")}
        </Button>
      </DialogFooter>
    </DialogContent>
  );
}
