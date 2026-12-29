# SPDX-License-Identifier: Apache-2.0

"""CTEM modules by subject (#6849): neutral code, no vendor named.

One folder per layer, lowest first; a module imports its own layer and the ones before it (dev-docs/ctem-package.md):
``core``, ``assets``, ``signals``, ``risks``, ``scoping``, ``cases``, ``decisions``, ``surface``, ``sources``,
``ticketing``, ``validation``, ``reporting``, ``scheduling``, ``repairs``.

What knows a vendor lives in its package, ``app/integrations/providers/<provider>/`` (``signals.py``,
``retest.py``...), and registers itself.
"""
