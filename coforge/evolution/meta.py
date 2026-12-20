"""Compatibility facade for the Skill trajectory analyst."""
from .analyst import PROMPT, TrajectoryAnalyst


async def analyze(agent, payload):
    return await TrajectoryAnalyst(agent.client, agent.model, agent.usage).analyze(payload)
