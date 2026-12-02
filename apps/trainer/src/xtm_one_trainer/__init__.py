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

"""XTM One trainer: the fine-tuning engine a runner installs and drives.

The version is the image's: ``XTM_TRAINER_VERSION`` is baked in at build time
(``Dockerfile``) and read here, so the runner, the image label and the events
all report the same string.
"""

import os

__version__ = os.environ.get("XTM_TRAINER_VERSION", "0.0.0-dev")
