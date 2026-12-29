# SPDX-License-Identifier: Apache-2.0

"""CTEM modules by subject (#6849): neutral code only, no vendor named and no provider package imported.

- ``core``: the small pieces every layer shares;
- ``assets``: the products, versions and devices a signal or a case is about;
- ``scoping``: the rules the scope gate decides a signal on;
- ``sources``: the scheduled reads of the signal sources;
- ``ticketing``: what the ticketing sync does on the tickets of the cases;
- ``validation``: the re-test of what a case holds, on the platform that raised it.

What knows a vendor lives in its package, ``app/integrations/providers/<provider>/`` (``signals.py``,
``retest.py``...), and registers itself. The older ``services/ctem_*.py`` modules are not moved yet.
"""
