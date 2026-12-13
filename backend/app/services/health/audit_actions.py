# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""The audit actions Platform Health writes (#101 S1).

The rows written under the former ``concierge.*`` names were moved to these by
migration ``n5257legacy01`` (#5257): a reader filters on the action alone.
"""

from __future__ import annotations

DATASET_BUILD = "health.dataset_build"
EVALUATION_LAUNCH = "health.evaluation_launch"
DRY_RUN_WRITE = "health.dry_run_write"
SANDBOX_RUN = "health.sandbox_run"
