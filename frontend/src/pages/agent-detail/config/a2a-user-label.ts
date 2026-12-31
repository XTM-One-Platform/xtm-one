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

import type { UserListItem } from "@/types";

/** A user as the A2A settings name them: "Name (email)", the email alone without a name, null when unknown. */
export function a2aUserLabel(users: UserListItem[] | undefined, id: string | null | undefined): string | null {
  const user = id ? users?.find((u) => u.id === id) : undefined;
  if (!user) return null;
  return user.full_name?.trim() ? `${user.full_name} (${user.email})` : user.email;
}
