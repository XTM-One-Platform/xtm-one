# SPDX-License-Identifier: Apache-2.0

"""CTEM control cases: the devices failing a control, read from its source (#5584 reopen 3).

A control case (``restore_control:control/<control>``) lists every device failing its control as a
member. The readings the loop records on it often carry a count alone ("165 of 165 Macs fail
scid-5091", "health NoSensorData"), and a count names no device: on ctem.one after #5634 the
``scid-5091`` case kept 1 member out of 165 and the silent-sensor case 1 out of 6. When no reading
lists the devices, they are read here from the source that reports the control:

* a Defender configuration assessment (``scid-NNNN``): the devices whose latest assessment of that
  configuration is applicable and not compliant (``DeviceTvmSecureConfigurationAssessment``, the
  Defender for Endpoint advanced query API);
* an EDR sensor health state (``sensor-health-<state>``): the Defender machines in that health
  state (``/machines`` filtered on ``healthStatus``).

Read on the platform's connected Defender integrations, as the scanner sync reads them; nothing is
written to Defender. Each answer is kept :data:`~app.services.ctem.cases.source_control_reads.CACHE_SECONDS` (a failed read :data:`~app.services.ctem.cases.source_control_reads.RETRY_SECONDS`), so
the case sweep, which runs every few minutes, reads the source at most once per control per window.
Never raises: a source that cannot be read answers no device, and the case keeps its members.

#5584 reopen 4: the read answers a :class:`~app.services.ctem.cases.source_control_reads.SourceRead` (devices, the control's name, the error and when it
was tried), so the case shows why its members did not fill (the permission named when Defender refuses
the advanced query) and its title names the control and its failing count. A refused or failed advanced
query falls back on the secure configuration export (``SecureConfigurationsAssessmentByMachine``, the
``Vulnerability.Read.All`` permission the scanner sync already holds), streamed page by page.

#6852: a sensor health read also asks for the last activity of each device, from the tables the sensor fills and
never from a status table: Defender keeps writing status rows for a device whose sensor sends nothing. The answer
kept is the activity alone; the silence threshold belongs to the organization, so the case applies it after the
read (:func:`~app.services.ctem.cases.source_control_reads.within_threshold`).
"""

from __future__ import annotations

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.cases import source_control_reads

logger = logging.getLogger(__name__)




























async def failing_devices(db: AsyncSession, key: str, *, now: float | None = None) -> list[str]:
    """The devices the source reports failing the control of case key *key* (#5584 reopen 3). Never raises.

    ``[]`` for a key with no source read, no connected Defender integration, or a read that failed.
    """
    answer = await source_control_reads.read_source(db, key, now=now)
    return list(answer.devices) if answer is not None and answer.read else []
