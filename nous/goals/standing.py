"""Standing owner authorization for a contained goal."""

from typing import Any


def enabled(settings: Any, goal: Any) -> bool:
    return (
        getattr(settings, "goal_resource_mode", "off") == "on"
        and getattr(goal, "standing_resources", False) is True
        and getattr(goal, "mode", None) == "contained"
        and not goal.mix_private_web
    )
