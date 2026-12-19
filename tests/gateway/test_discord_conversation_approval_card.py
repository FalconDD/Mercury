"""The Discord Mercury operator card: Mercury's own actions as buttons, resolved by Mercury.

The card is a thin renderer. Its buttons carry Mercury's action keys, and a press is handed to
``mercury.buttons.resolve_mercury_action`` — which enforces that the actor is the operator embedded
in the card's thread key. A refused press says so ephemerally and leaves the card live; a settled
one stamps the embed and releases the view.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from plugins.platforms.discord.adapter import ConversationApprovalView
from plugins.platforms.discord.adapter_conversation_approval_view import (
    _ALREADY_ANSWERED, _CLICK_FAILED)

ACTIONS = (("Approve", "approve", "success"), ("Deny", "deny", "danger"))


@pytest.fixture(autouse=True)
def _hermetic_allowlist(monkeypatch):
    import hermes_cli.config
    for name in ("DISCORD_ALLOW_ALL_USERS", "GATEWAY_ALLOW_ALL_USERS", "GATEWAY_ALLOWED_USERS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(hermes_cli.config, "read_raw_config", dict)
    pairing = MagicMock()
    pairing.is_approved.return_value = False
    with patch("gateway.pairing.PairingStore", return_value=pairing):
        yield


def _view(*, allowed_user_ids, thread_key="discord|chan-1||7", actions=ACTIONS):
    return ConversationApprovalView(
        thread_key=thread_key, text="Approve this?", actions=actions,
        allowed_user_ids=allowed_user_ids, request_id="r" * 32, session_id="t1")


def _interaction(user_id):
    embed = SimpleNamespace(color=None, footer=None, set_footer=MagicMock())
    return SimpleNamespace(
        user=SimpleNamespace(id=user_id, display_name="nine", roles=[]),
        response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()),
        message=SimpleNamespace(embeds=[embed]))


def test_the_card_renders_mercury_buttons_with_their_actions_and_styles():
    view = _view(allowed_user_ids={"7"})

    buttons = list(view.children)

    assert [button.label for button in buttons] == ["Approve", "Deny"]
    assert [button.custom_id for button in buttons] == ["mercury:approve:0", "mercury:deny:1"]
    assert [button.style for button in buttons] == [1, 3]  # green, red


@pytest.mark.asyncio
async def test_an_operator_press_settles_the_card_through_mercury():
    view = _view(allowed_user_ids={"7"})
    interaction = _interaction("7")
    with patch("mercury.buttons.resolve_mercury_action",
               return_value=("approved", "Approval request approved.")) as resolve:
        await view.children[0].callback(interaction)

    resolve.assert_called_once_with(thread_key="discord|chan-1||7", action="approve",
                                    actor_id="7", session_id="t1", request_id="r" * 32)
    interaction.response.edit_message.assert_awaited_once()
    assert view.resolved is True
    assert view.is_finished() is True
    interaction.message.embeds[0].set_footer.assert_called_once_with(
        text="Approval request approved. (nine)")


@pytest.mark.asyncio
async def test_a_press_from_a_non_operator_is_refused_and_keeps_the_card_live():
    view = _view(allowed_user_ids={"7", "8"})  # both allowed by the platform gate
    interaction = _interaction("8")
    refused = "Only the operator who owns this conversation may answer this card."
    with patch("mercury.buttons.resolve_mercury_action", return_value=("refused", refused)):
        await view.children[0].callback(interaction)

    interaction.response.send_message.assert_awaited_once_with(refused, ephemeral=True)
    interaction.response.edit_message.assert_not_awaited()
    assert view.resolved is False


@pytest.mark.asyncio
async def test_a_resolve_failure_stays_open():
    view = _view(allowed_user_ids={"7"})
    interaction = _interaction("7")
    with patch("mercury.buttons.resolve_mercury_action", side_effect=RuntimeError("host down")):
        await view.children[0].callback(interaction)

    interaction.response.send_message.assert_awaited_once_with(_CLICK_FAILED, ephemeral=True)
    assert view.resolved is False


@pytest.mark.asyncio
async def test_an_unlisted_presser_is_rejected_before_mercury_is_asked():
    view = _view(allowed_user_ids={"7"})
    interaction = _interaction("9")
    with patch("mercury.buttons.resolve_mercury_action") as resolve:
        await view.children[0].callback(interaction)

    resolve.assert_not_called()
    interaction.response.edit_message.assert_not_awaited()
    assert view.resolved is False


@pytest.mark.asyncio
async def test_an_already_resolved_card_refuses_a_second_press():
    view = _view(allowed_user_ids={"7"})
    view.resolved = True
    interaction = _interaction("7")
    with patch("mercury.buttons.resolve_mercury_action") as resolve:
        await view.children[0].callback(interaction)

    interaction.response.send_message.assert_awaited_once_with(_ALREADY_ANSWERED, ephemeral=True)
    resolve.assert_not_called()
