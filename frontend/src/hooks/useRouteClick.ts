// SPDX-License-Identifier: Apache-2.0

import { useCallback, type MouseEvent } from "react";
import { useNavigate, type NavigateOptions } from "react-router-dom";
import { withBasePath } from "@/lib/base-path";
import { endsTextSelection, opensInNewTab } from "@/lib/route-click";

/** The handlers a row or card that opens `href` spreads on its element. */
export interface RouteClickHandlers {
  onClick: (event: MouseEvent<HTMLElement>) => void;
  onAuxClick: (event: MouseEvent<HTMLElement>) => void;
}

/**
 * A link inside the row or card opens its own target, the browser handling its modifiers; a
 * control inside it (a selection box, a copy or favourite button, a switch, a field) keeps its
 * own click, a middle click included, and never opens the row.
 */
const INNER_CONTROL = [
  "a[href]",
  "button",
  "input",
  "select",
  "textarea",
  "label",
  "[role='button']",
  "[role='checkbox']",
  "[role='switch']",
  "[role='menuitem']",
  "[role='option']",
].join(", ");

function fromInnerControl(event: MouseEvent<HTMLElement>): boolean {
  const target = event.target;
  if (!(target instanceof Element)) return false;
  const control = target.closest(INNER_CONTROL);
  return Boolean(control && control !== event.currentTarget && event.currentTarget.contains(control));
}

/** Opens a route of this app in a new tab, under the base path the router carries. */
function openRouteInNewTab(href: string): void {
  window.open(withBasePath(href), "_blank", "noopener");
}

/**
 * The handlers of a control inside a routed row that opens the row's route itself (its title,
 * its "+N" token): the row's own handlers never see the click, and the control opens the route
 * with the same gestures, Ctrl/Cmd, Shift and middle click opening a new tab (#4319). Without a
 * route, a plain click runs `fallback` (a drawer, an expand).
 */
export function controlRouteClick(route: RouteClickHandlers | undefined, fallback?: () => void): RouteClickHandlers {
  return {
    onClick: (event) => {
      event.stopPropagation();
      if (route) route.onClick(event);
      else fallback?.();
    },
    onAuxClick: (event) => {
      event.stopPropagation();
      route?.onAuxClick(event);
    },
  };
}

/**
 * `routeClick(href)`: the click handlers of a whole row or card that opens a
 * page (#4319). Plain click navigates in the app; Ctrl/Cmd, Shift and middle
 * click open a new tab and keep the list; a click that ends a text selection,
 * or lands on a link or a control inside the element, opens nothing here.
 */
export function useRouteClick(): (href: string, options?: NavigateOptions) => RouteClickHandlers {
  const navigate = useNavigate();
  return useCallback(
    (href: string, options?: NavigateOptions) => ({
      onClick: (event: MouseEvent<HTMLElement>) => {
        if (event.defaultPrevented || fromInnerControl(event)) return;
        if (endsTextSelection(window.getSelection?.())) return;
        if (opensInNewTab(event)) {
          event.preventDefault();
          openRouteInNewTab(href);
          return;
        }
        navigate(href, options);
      },
      onAuxClick: (event: MouseEvent<HTMLElement>) => {
        if (event.button !== 1 || event.defaultPrevented || fromInnerControl(event)) return;
        event.preventDefault();
        openRouteInNewTab(href);
      },
    }),
    [navigate],
  );
}
