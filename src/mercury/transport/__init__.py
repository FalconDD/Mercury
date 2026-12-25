"""Mercury's messenger transport.

The seam the ported integration core is written against, in one small package:

- ``base``        — ``SendResult`` and ``BaseAdapter``, the ABC every messenger
                    adapter implements (send / edit / typing / evidence), with the
                    delivery ledger wired into ``send`` for a turn's final reply.
- ``delivery``    — the durable delivery ledger: record the obligation before a
                    notify send, settle it from the result, so a reply lost to a
                    dead process is retried and a delivered one is not re-sent.
- ``attachments`` — inbound download and outbound upload helpers (size cap, mime
                    and filename normalization) shared by every adapter.
- ``events``      — the normalized inbound shape (``MessageEvent``/``MessageType``)
                    adapters produce and the dispatcher reads.
- ``inbound``     — the pump that hands one platform event to
                    ``mercury.gateway.handle_mercury_inbound`` and nothing else.

The concrete adapters live in ``mercury.platforms`` and register into its static
registry; this package carries no platform.
"""
from __future__ import annotations

from .attachments import (MAX_ATTACHMENT_BYTES, DownloadedAttachment, classify_attachment,
                          download_attachment, guess_mime, is_image_mime, is_text_like,
                          sanitize_filename)
from .base import BaseAdapter, SendResult
from .delivery import DeliveryLedger
from .events import MessageEvent, MessageType
from .inbound import InboundPump

__all__ = [
    "BaseAdapter",
    "SendResult",
    "DeliveryLedger",
    "MessageEvent",
    "MessageType",
    "InboundPump",
    "MAX_ATTACHMENT_BYTES",
    "DownloadedAttachment",
    "classify_attachment",
    "download_attachment",
    "guess_mime",
    "is_image_mime",
    "is_text_like",
    "sanitize_filename",
]
