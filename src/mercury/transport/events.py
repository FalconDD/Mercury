"""The normalized inbound message shape every adapter produces and the dispatcher reads.

Mercury-native replacement for the donor's ``gateway/platforms/event.py``. The
donor event carried dozens of fields because it fed Hermes' routing, muting, voice
mirroring and webhook delivery; Mercury's dispatcher reads only:

``event.text``, ``event.source``, ``event.message_id``, the attachment lists
(``media_urls`` / ``media_types`` / ``media_filenames``) and the two process-local
attributes the durable queue stamps (``_mercury_queue_id`` / ``_mercury_files``).

An adapter builds one of these per inbound message and hands it to
``mercury.transport.inbound.InboundPump``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional


class MessageType(Enum):
    """What kind of message arrived (drives nothing in Mercury's core today, but
    adapters classify attachments with it and a local task's media is typed)."""
    TEXT = "text"
    LOCATION = "location"
    PHOTO = "photo"
    VIDEO = "video"
    AUDIO = "audio"
    VOICE = "voice"
    DOCUMENT = "document"
    STICKER = "sticker"
    COMMAND = "command"


@dataclass
class MessageEvent:
    """One inbound message from a platform."""

    text: str
    message_type: MessageType = MessageType.TEXT
    source: Any = None  # mercury.source.SessionSource; None only in isolated tests
    message_id: Optional[str] = None
    user_id: Optional[str] = None
    user_name: Optional[str] = None
    # Media attachments: local file paths (what Control Room's attachment intake reads).
    media_urls: list[str] = field(default_factory=list)
    media_types: list[str] = field(default_factory=list)
    media_filenames: list[str] = field(default_factory=list)
    reply_to_message_id: Optional[str] = None
    reply_to_text: Optional[str] = None
    # Synthetic events (a host-produced notice) bypass user authorization.
    internal: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    # Process-local, never routing metadata. ``_mercury_queue_id`` is the durable
    # queue row a busy follow-up was recorded as (set by ``persist_busy_input``);
    # ``_mercury_files`` are the parsed attachment entries a rebuilt queue row
    # carries in place of file paths.
    _mercury_queue_id: Optional[int] = field(default=None, init=False, repr=False, compare=False)
    _mercury_files: Optional[list[dict[str, Any]]] = field(default=None, init=False, repr=False,
                                                           compare=False)
