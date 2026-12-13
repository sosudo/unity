"""Read the Codex reasoning effort from a value or an agent map."""

from __future__ import annotations

import json


def codex_reasoning_effort(setting: str, agent_name: str, value: str | None) -> str | None:
    """Check all entries. Use the default entry if the map omits the agent."""
    if value is None or not value.strip():
        return None
    from openai_codex.types import ReasoningEffort

    allowed = {effort.value for effort in ReasoningEffort}
    value = value.strip()
    if value.startswith("{"):
        try:
            mapping = json.loads(value)
        except ValueError as exc:
            raise ValueError(f"{setting} must be an effort or JSON map") from exc
        if not isinstance(mapping, dict) or any(
            not isinstance(name, str) or not name or not isinstance(effort, str)
            or effort not in allowed for name, effort in mapping.items()
        ):
            raise ValueError(f"{setting} contains an invalid agent or effort")
        return mapping.get(agent_name, mapping.get("*"))
    if value not in allowed:
        raise ValueError(f"{setting} contains an invalid effort")
    return value
