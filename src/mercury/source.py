"""Where a message came from.

Mercury-native replacement for the donor's ``gateway.session.SessionSource``.
The donor class carried dozens of fields because it fed Hermes' system prompt,
cron delivery and multiplex profiles. Mercury only routes replies back to the
originating conversation, so this is the subset Mercury actually reads, kept
wire-compatible with the keys Mercury persists in its own stores
(``platform``/``chat_id``/``thread_id``/``user_id``/``scope_id``/``profile``).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .platform import Platform


@dataclass
class SessionSource:
    """The conversation a message belongs to and where its reply goes."""

    platform: Platform
    chat_id: str
    chat_name: Optional[str] = None
    chat_type: str = "dm"  # "dm", "group", "channel", "thread"
    user_id: Optional[str] = None
    user_name: Optional[str] = None
    thread_id: Optional[str] = None
    message_id: Optional[str] = None  # triggering message (pin/reply/react)
    # Platform-neutral SCOPE discriminator (Discord guild / Slack workspace /
    # Matrix server). ``guild_id`` is a deprecated alias: both are written,
    # ``scope_id`` wins on read.
    scope_id: Optional[str] = None
    guild_id: Optional[str] = None
    # Multiplex profile this message routes to (None => active/default).
    profile: Optional[str] = None
    # The transport adapter that received this message; never serialized.
    _transport_adapter_ref: Any = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        # Mirror scope_id/guild_id so readers of either agree (scope_id wins).
        if self.scope_id is None and self.guild_id is not None:
            self.scope_id = self.guild_id
        elif self.guild_id is None and self.scope_id is not None:
            self.guild_id = self.scope_id

    def to_dict(self) -> dict:
        """The persisted shape Mercury's stores write."""
        return {
            "platform": self.platform.value if isinstance(self.platform, Platform) else str(self.platform),
            "chat_id": self.chat_id,
            "thread_id": self.thread_id,
            "user_id": self.user_id,
            "scope_id": self.scope_id,
            "profile": self.profile,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "SessionSource":
        return cls(
            platform=Platform(str(data.get("platform") or "local")),
            chat_id=str(data.get("chat_id") or ""),
            thread_id=data.get("thread_id") or None,
            user_id=data.get("user_id") or None,
            scope_id=data.get("scope_id") or None,
            profile=data.get("profile") or None,
        )
