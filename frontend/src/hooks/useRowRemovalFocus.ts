// SPDX-License-Identifier: Apache-2.0

import { useEffect, useRef, useState } from "react";

/** The removal buttons of the rows on screen, in the order they show. */
const removalButtonsIn = (card: HTMLElement | null) => [...(card?.querySelectorAll<HTMLButtonElement>("button[data-row-removal]") ?? [])];

/**
 * Where focus goes once a card's row is removed. The row leaves the list with
 * the button that held focus: focus goes to the row that took its place, else
 * the previous one, else the search field, else the card's title.
 *
 * Each row's button carries its id in `data-row-removal`. Read `neighboursOf`
 * before the removal, and hand its answer to `focusFirstOf` once it settled.
 */
export function useRowRemovalFocus(removing: boolean) {
  const cardRef = useRef<HTMLDivElement>(null);
  const titleRef = useRef<HTMLHeadingElement>(null);
  /** The rows whose button may take focus once the list is read again, in order. */
  const [candidates, setCandidates] = useState<string[] | null>(null);

  useEffect(() => {
    if (!candidates || removing) return;
    const buttons = removalButtonsIn(cardRef.current);
    const target =
      candidates.map((id) => buttons.find((button) => button.dataset.rowRemoval === id)).find(Boolean) ??
      cardRef.current?.querySelector<HTMLInputElement>("input") ??
      titleRef.current;
    target?.focus();
    setCandidates(null);
  }, [candidates, removing]);

  /** The row itself first: it is still there when it could not be removed. */
  const neighboursOf = (id: string): string[] => {
    const shown = removalButtonsIn(cardRef.current).map((button) => button.dataset.rowRemoval ?? "");
    const at = shown.indexOf(id);
    return [id, shown[at + 1], shown[at - 1]].filter(Boolean);
  };

  return { cardRef, titleRef, neighboursOf, focusFirstOf: setCandidates };
}
