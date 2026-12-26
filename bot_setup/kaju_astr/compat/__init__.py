"""Isolated AstrBot host compatibility patches with startup contract self-checks."""

from .registry import CompatPatch, CompatRegistry, default_registry

__all__ = ["CompatPatch", "CompatRegistry", "default_registry"]
