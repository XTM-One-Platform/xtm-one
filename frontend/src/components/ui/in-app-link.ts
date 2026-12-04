// SPDX-License-Identifier: Apache-2.0

/**
 * The visited colour of an in-app design-system `Link` (#3021, Sam 29 Nov 2026:
 * "should stay purple"). The design-system Link turns `tonic-accent` once
 * visited, which suits a page of external references but not a link to a
 * screen of the app the reader comes back to: there the link keeps the brand
 * colour in every state, its hover colour included (Tailwind orders `visited:`
 * before `hover:`). Pass it in the Link's `className`.
 */
export const IN_APP_LINK_CLASS = "visited:text-filigran-brand-primary";
