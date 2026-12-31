"""Shared master-name normalization helper for duplicate detection."""

from __future__ import annotations


def normalize_master_name(name: object) -> str:
    """Trim leading/trailing whitespace, collapse internal runs, and uppercase."""
    return " ".join(str(name or "").split()).upper()
