"""Shared marker for drafts suspended by /menu."""

import json

PAUSED_KEY = "_menu_paused"


def is_menu_parked(raw: str) -> bool:
    """A /menu-suspended section keeps its payload until explicit reentry."""
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return False
    return isinstance(value, dict) and value.get(PAUSED_KEY) is True
