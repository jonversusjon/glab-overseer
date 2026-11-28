"""Approved model routing table for glab-overseer roles."""

from types import MappingProxyType
from typing import Mapping, NamedTuple

__all__ = ("Route", "resolve")


class Route(NamedTuple):
    """Immutable harness, model, and effort routing tuple."""

    harness: str
    model: str
    effort: str


_ROUTES: Mapping[str, Route] = MappingProxyType(
    {
        "orchestrate": Route("codex", "gpt-6.2-astra", "high"),
        "architecture": Route("agy", "gemini-4-carbon-high", "high"),
        "feature": Route("agy", "gemini-4-neon-high", "high"),
        "routine-medium": Route("agy", "gemini-4-hydrogen-medium", "medium"),
        "routine-high": Route("agy", "gemini-4-hydrogen-high", "high"),
        "review": Route("agy", "claude-sonnet-5-5-high", "high"),
        "audit": Route("agy", "claude-opus-5-5-high", "high"),
        "reserve": Route("codex", "gpt-6.2-sol", "high"),
    }
)


def resolve(role: str) -> Route:
    """Resolve an exact, case-sensitive role name to its approved Route."""
    if not isinstance(role, str):
        raise ValueError(f"role must be a str, got {type(role).__name__}")
    route = _ROUTES.get(role)
    if route is None:
        raise ValueError(f"unknown role: {role!r}")
    return route
