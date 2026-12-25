"""The Discord adapter package: ``DiscordAdapter`` plus its registry registration.

Importing this package registers ``DiscordAdapter`` as Mercury's ``discord`` transport
(``mercury.platforms.register``), which is how ``mercury/platforms/__init__.py``'s
built-in loader makes it available. The adapter module imports no discord.py at import
time, so this succeeds whether or not the library is installed.
"""
from __future__ import annotations

from ...platform import Platform
from .. import register
from .adapter import MAX_MESSAGE_LENGTH, DiscordAdapter, require_discord

register(Platform.DISCORD, DiscordAdapter)

__all__ = ["DiscordAdapter", "MAX_MESSAGE_LENGTH", "require_discord"]
