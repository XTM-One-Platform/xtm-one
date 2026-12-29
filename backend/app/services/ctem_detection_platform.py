# SPDX-License-Identifier: Apache-2.0

"""The one provider key a deployed detection change is recorded and compared under (#6381).

The ``integration`` of an ``applied_change`` is written by an agent in its own words: ``defender (Microsoft
Defender XDR custom detection rules)`` in one run, ``Microsoft Defender XDR custom detection rules`` in the
next. Compared as written, a rule replaced under another spelling still read as deployed.
"""

from __future__ import annotations
