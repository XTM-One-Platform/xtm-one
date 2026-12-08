// SPDX-License-Identifier: Apache-2.0

/**
 * The pointer gestures of a row or card that opens a page (#4319): a plain
 * click navigates in the app, Ctrl+click (Cmd+click on macOS), Shift+click and
 * a middle click open the page in a new tab and leave the list where it is.
 * Pure helpers, so the decision is unit-tested without a DOM.
 */

/** The modifier and button fields a mouse event carries. */
interface RouteClickGesture {
  button: number;
  ctrlKey: boolean;
  metaKey: boolean;
  shiftKey: boolean;
}

/** Whether this click asks for a new tab instead of in-app navigation. */
export function opensInNewTab(gesture: RouteClickGesture): boolean {
  return gesture.button === 1 || gesture.ctrlKey || gesture.metaKey || gesture.shiftKey;
}

/**
 * Whether the click ends a text selection (the user dragged over a cell to
 * copy it): such a click opens nothing.
 */
export function endsTextSelection(selection: Pick<Selection, "type" | "toString"> | null | undefined): boolean {
  return Boolean(selection && selection.type === "Range" && selection.toString().length > 0);
}
