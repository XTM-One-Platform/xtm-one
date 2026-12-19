// SPDX-License-Identifier: Apache-2.0

/**
 * The Filigran Experience page asked to open the XTM Hub card's Authorize
 * dialog (`?connect=xtm-hub`, where `/redirect/connect-xtm-hub` sends an
 * administrator, #3605). `requested` says so; `consume` removes the parameter
 * (keeping the `#xtm-hub` hash) once the card acted on it, so a refresh does not
 * open the dialog again. Any other value of the parameter asks for nothing and is
 * left alone. The card stays router-free: the page passes it this pair.
 */
import { useCallback } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { XTM_HUB_CONNECT_PARAM, XTM_HUB_CONNECT_VALUE } from "@/lib/xtm-hub";

export interface XtmHubConnectLanding {
  requested: boolean;
  consume: () => void;
}

export function useXtmHubConnectLanding(): XtmHubConnectLanding {
  const { search, hash } = useLocation();
  const navigate = useNavigate();
  const requested = new URLSearchParams(search).get(XTM_HUB_CONNECT_PARAM) === XTM_HUB_CONNECT_VALUE;
  const consume = useCallback(() => {
    const params = new URLSearchParams(search);
    params.delete(XTM_HUB_CONNECT_PARAM);
    const rest = params.toString();
    navigate({ search: rest ? `?${rest}` : "", hash }, { replace: true });
  }, [search, hash, navigate]);
  return { requested, consume };
}
