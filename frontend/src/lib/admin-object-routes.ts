// SPDX-License-Identifier: Apache-2.0

/**
 * Where an administrator opens an object of the platform, by type: the one rule of the Objects
 * page and of every other list that names a colleague's object (the webhook calls).
 *
 * Every route (`:id` replaced by the object's id) is a page whose loader keeps the admin bypass, so
 * the link always opens. `null` is a type with no page an admin can open another person's object
 * on: its name is shown and opens nothing. Pinned by `backend/tests/test_admin_objects.py`.
 */
import type { PlatformObjectType } from "@/types";

const OBJECT_TYPE_ROUTES: Record<PlatformObjectType, string | null> = {
  agent: "/agents/:id",
  knowledge_base: "/knowledge/:id",
  prompt: "/prompts/:id",
  skill: "/skills/:id",
  mcp_server: "/mcp-servers/:id",
  custom_tool: "/tools/:id",
  integration: "/integrations/:id",
  presentation: "/presentations/:id",
  video: "/videos/:id",
  template_container: "/templates/:id",
  runner: "/desktop/runners/:id",
  flow: "/flows/library/:id",
  dataset: "/evaluations/datasets/:id",
  evaluation: "/evaluations/:id",
  variable: "/connections/variables/:id",
  // Channel bots are configured on one Settings tab, which scrolls to this one.
  channel_bot: "/settings/integrations/channels?bot=:id",
  assignment: "/agents/assignments/:id",
  assignment_run: "/operations/executions/:id",
  report: "/reports/:id",
  conversation: null,
  file: null,
  workspace: null,
  workset: null,
  work_item: null,
  flow_run: null,
  browser_profile: null,
  fleet: "/fleets/:id",
};

/** The page of the object *id* of *type*, or `null` for a type with no admin page. */
export function adminObjectRoute(type: PlatformObjectType, id: string): string | null {
  return OBJECT_TYPE_ROUTES[type]?.replace(":id", encodeURIComponent(id)) ?? null;
}
