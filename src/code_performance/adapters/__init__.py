"""Language adapters (detection, default commands, warmup policy)."""

from .base import LanguageAdapter
from .registry import (
    ADAPTERS,
    detect_adapter,
    get_adapter,
    resolve_adapter,
)

__all__ = [
    "ADAPTERS",
    "LanguageAdapter",
    "detect_adapter",
    "get_adapter",
    "resolve_adapter",
]
