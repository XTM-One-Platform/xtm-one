# SPDX-License-Identifier: Apache-2.0

"""The Picus paths used in more than one place: the agent tools, the CTEM read and the re-test (#6849)."""

from __future__ import annotations

SIMULATIONS = "/v1/simulations"
AGENTS = "/v1/agents"


def simulation(simulation_id: object) -> str:
    return f"{SIMULATIONS}/{simulation_id}"


def run(simulation_id: object, run_id: object) -> str:
    """*run_id*: a run, or ``latest``."""
    return f"{simulation(simulation_id)}/run/{run_id}"


def threats(simulation_id: object, run_id: object) -> str:
    return f"{run(simulation_id, run_id)}/threats"


def launch(simulation_id: object) -> str:
    return f"{simulation(simulation_id)}/simulate-now"


def agent(agent_id: object) -> str:
    return f"{AGENTS}/{agent_id}"
