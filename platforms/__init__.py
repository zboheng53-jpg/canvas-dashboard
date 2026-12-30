"""Unified platform adapter abstractions and retention helpers."""
from platforms.base import (
    DEFAULT_RETENTION_DAYS,
    ITEM_TYPES,
    NormalizedPlatformItem,
    PlatformAdapter,
    PlatformCapabilities,
    merge_platform_items_with_retention,
    normalize_item_type,
)

__all__ = [
    "DEFAULT_RETENTION_DAYS",
    "ITEM_TYPES",
    "NormalizedPlatformItem",
    "PlatformAdapter",
    "PlatformCapabilities",
    "merge_platform_items_with_retention",
    "normalize_item_type",
]
