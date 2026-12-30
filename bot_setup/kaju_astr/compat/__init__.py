"""Isolated AstrBot host compatibility patches with startup contract self-checks."""

from .registry import ORIG, CompatPatch, CompatRegistry, RouterHooks, compat_status, router_registry

__all__ = ["ORIG", "CompatPatch", "CompatRegistry", "RouterHooks", "compat_status", "router_registry"]
