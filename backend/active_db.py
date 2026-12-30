"""Compatibility interface for active database selection."""

from backend.db_state import (
    set_active_db,
    get_active_db,
    clear_active_db,
)

__all__ = [
    "set_active_db",
    "get_active_db",
    "clear_active_db",
]
