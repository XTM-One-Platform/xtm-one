// SPDX-License-Identifier: Apache-2.0

import { escapeRegExp } from "@/lib/utils";

/**
 * The path of a detail page without its tab segment: the LAST `/<tab>`
 * segment of `pathname` and anything after it (nested sub-params such as
 * `/agents/123/config/tooling`) are stripped.
 *
 * The last occurrence matters: a tab key can repeat an earlier segment of the
 * route (the "relays" tab of `/connections/relays/:id/:tab?`), and stripping
 * from the first one would send every tab to `/connections/<tab>`.
 *
 * `tab` comes from the URL, so it is regex-escaped: an unescaped metacharacter
 * (e.g. `/flows/foo(`) would make `new RegExp` throw and crash the page.
 */
export function tabBasePath(pathname: string, tab: string | undefined): string {
  if (!tab) return pathname;
  const match = new RegExp(`^(.*)/${escapeRegExp(tab)}(?:/.*)?$`).exec(pathname);
  return match ? match[1] : pathname;
}
