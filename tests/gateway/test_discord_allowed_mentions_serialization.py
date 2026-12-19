"""Regression: a host notice's recipient restriction must serialize through real discord.py.

``discord.AllowedMentions.to_dict`` emits ``[x.id for x in users]``. Passing the bound origin's
user id as a plain string therefore failed every Mercury acceptance/completion delivery with
``'str' object has no attribute 'id'``. This exercises the installed library's serializer, not a
mocked adapter argument.
"""

import pytest

discord = pytest.importorskip("discord")

from plugins.platforms.discord import adapter

RECIPIENT_ID = "123456789012345678"


pytestmark = pytest.mark.skipif(
    not adapter.DISCORD_AVAILABLE, reason="discord.py is not importable",
)


def test_recipient_serializes_as_a_snowflake_id():
    allowed = adapter._metadata_allowed_mentions({"allowed_mentions": {
        "users": [RECIPIENT_ID], "roles": [], "everyone": False, "replied_user": False,
    }})

    assert allowed is not None
    payload = allowed.to_dict()
    assert payload["users"] == [int(RECIPIENT_ID)]
    assert payload["parse"] == [], "only the explicit recipient list may mention, not content parsing"
    assert "roles" not in payload
    assert "everyone" not in payload
    assert payload.get("replied_user") is not True


def test_empty_recipient_list_serializes_without_user_parsing():
    allowed = adapter._metadata_allowed_mentions({"allowed_mentions": {
        "users": [], "roles": [], "everyone": False, "replied_user": False,
    }})

    assert allowed is not None
    payload = allowed.to_dict()
    assert "users" not in payload, "an empty list must not fall back to content-based user pings"
    assert payload["parse"] == []


def test_no_override_keeps_the_client_default():
    assert adapter._metadata_allowed_mentions(None) is None
