// SPDX-License-Identifier: Apache-2.0

/**
 * Land the page on the element with id `anchor` when the URL hash is `#anchor`
 * (a link from another page, the ⌘K palette or the product switcher), through
 * `landOnCard`: the element is scrolled into place and kept there while the page
 * settles, so cards that load late above it do not leave the scroll short. `ready`
 * is false until the element is drawn (a page that shows a spinner first): the
 * landing starts once it turns true, and ends with the effect.
 */
import { useEffect } from "react";
import { useLocation } from "react-router-dom";
import { landOnCard } from "@/lib/land-on-card";

export function useScrollToHash(anchor: string, ready = true) {
  const { hash } = useLocation();
  useEffect(() => {
    if (!ready || hash !== `#${anchor}`) return;
    const element = document.getElementById(anchor);
    return element ? landOnCard(element) : undefined;
  }, [anchor, hash, ready]);
}
