// SPDX-License-Identifier: Apache-2.0

/**
 * Bring the element with id `anchor` into view when the URL hash is `#anchor`
 * (a link from another page, the ⌘K palette or the product switcher). `ready`
 * is false until the element is drawn (a page that shows a spinner first): the
 * scroll runs once it turns true.
 */
import { useEffect } from "react";
import { useLocation } from "react-router-dom";

export function useScrollToHash(anchor: string, ready = true) {
  const { hash } = useLocation();
  useEffect(() => {
    if (!ready || hash !== `#${anchor}`) return;
    document.getElementById(anchor)?.scrollIntoView({ behavior: "auto", block: "start" });
  }, [anchor, hash, ready]);
}
