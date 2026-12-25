"""The messenger platforms Mercury can carry a conversation on.

Mercury-native replacement for the donor's ``gateway.config.Platform``. The
donor enum resolved unknown plugin-platform names dynamically because Hermes
loads adapters from a runtime registry; Mercury ships its adapters with the
application, so the supported set is a plain static enum and no ``_missing_``
magic is needed.
"""
from __future__ import annotations

from enum import Enum


class Platform(str, Enum):
    """A supported messaging platform.

    String-valued so ``Platform("discord")`` round-trips a stored thread key and
    ``Platform.DISCORD == "discord"`` holds for serialization.
    """

    # Mercury's own pseudo-platform for host-generated notices with no messenger.
    LOCAL = "local"

    # Messenger platforms.
    DISCORD = "discord"
    TELEGRAM = "telegram"
    SLACK = "slack"
    MATRIX = "matrix"
    SIGNAL = "signal"
    WHATSAPP = "whatsapp"
    WHATSAPP_CLOUD = "whatsapp_cloud"
    MATTERMOST = "mattermost"
    EMAIL = "email"
    SMS = "sms"
    BLUEBUBBLES = "bluebubbles"
    GOOGLE_CHAT = "google_chat"
    TEAMS = "teams"
    LINE = "line"
    SIMPLEX = "simplex"
    IRC = "irc"
    NTFY = "ntfy"
    BUZZ = "buzz"
    PHOTON = "photon"
    RAFT = "raft"

    def __str__(self) -> str:  # stable text in logs and stored keys
        return self.value
