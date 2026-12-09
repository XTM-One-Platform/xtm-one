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

"""Sentinel values shared by the evaluation trigger, engine and serialization.

Never inline these literals.
"""

# ``EvaluationRun.model_id`` of a model-independent (``skip_llm``) agent. Its output
# does not depend on the chat model, so it runs once per evaluation, not once per
# selected model. The column is ``NOT NULL``. Must never collide with a real
# provider model id.
MODEL_INDEPENDENT = "model-independent"

# ``EvaluationRun.execution_mode`` of a bare-model subject's run (#2508): one call
# to the model with the entry alone, no persona, autonomous directive or tool.
BARE_MODEL_EXECUTION_MODE = "bare_model"

# ``EvaluationRun.execution_mode`` of an imported-answers subject's run (#2508):
# answers collected outside the platform (a vendor's chat application) and
# imported by hand. Nothing runs; the stored answers are scored.
IMPORTED_ANSWERS_EXECUTION_MODE = "imported"

# Why a run of imported answers is never started, replayed or re-run.
IMPORTED_ANSWERS_NOT_RUN = "Imported answers are not run: import them again to score new ones."

# The temperature a bare model runs at when its subject sets none: the default of
# the vendors' APIs and chat applications, not an agent's 0.7.
BARE_MODEL_DEFAULT_TEMPERATURE = 1.0

# ``EvaluationExternalSubject.output_format`` of a bare model asking for JSON
# (#2508): the provider's JSON mode where it has one, and the answer delivered
# as an agent declared as a JSON producer delivers it. NULL is text.
BARE_MODEL_OUTPUT_FORMAT_JSON = "json"
