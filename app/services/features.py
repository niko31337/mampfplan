"""Feature flags per household: optional areas the admin household switches on for individual households."""

from app.i18n import N_
from app.models import Space

PANTRY = "pantry"
MCP = "mcp"

# key -> name (German source text, translated when displayed)
FEATURES = {
    PANTRY: N_("Vorrat & Notvorrat"),
    MCP: N_("KI-Assistent (MCP-Server, z. B. für Claude)"),
}


def enabled(space: Space | None) -> set[str]:
    if space is None:
        return set()
    return {f for f in (space.features or "").split(",") if f in FEATURES}


def has(space: Space | None, feature: str) -> bool:
    return feature in enabled(space)


def set_enabled(space: Space, wanted: set[str]) -> None:
    space.features = ",".join(sorted(f for f in wanted if f in FEATURES))
