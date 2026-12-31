/*
Copyright (c) 2025-2026 Filigran SAS

This file is part of the XTM One Enterprise Edition ("EE") and is
licensed under the XTM One Enterprise Edition License (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
*/

/** The settings of an agent's live A2A exposure: who external work runs as,
 *  and what a partner's task may also read. Both name the same user. */

import type { A2AExposureStatus } from "@/hooks/api/useA2AApi";
import { useUsers } from "@/hooks/api/useAuthApi";
import type { Agent } from "@/types";
import { A2APartnerFleetReads } from "./A2APartnerFleetReads";
import { A2ARunAs } from "./A2ARunAs";
import { a2aUserLabel } from "./a2a-user-label";

export function A2AExposureSettings({ agent, exposure }: { agent: Agent; exposure: A2AExposureStatus }) {
  // /users is admin-only, so only fetch where the run-as line needs a name.
  const { data: users } = useUsers(agent.is_company_managed);
  return (
    <>
      <A2ARunAs agentId={agent.id} exposure={exposure} users={users} />
      <A2APartnerFleetReads agentId={agent.id} exposure={exposure} runner={a2aUserLabel(users, exposure.run_as_user_id)} />
    </>
  );
}
