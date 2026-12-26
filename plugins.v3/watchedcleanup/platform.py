"""MoviePilot V3 public plugin hooks."""

from app.api.dependencies.auth import get_current_active_superuser
from app.schemas.types import MessageType
from app.sdk import scheduler
from app.sdk.config import settings
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase
from app.sdk.services import MediaServerHelper

__all__ = [
    "MediaServerHelper",
    "MessageType",
    "_PluginBase",
    "get_current_active_superuser",
    "logger",
    "scheduler",
    "settings",
]
