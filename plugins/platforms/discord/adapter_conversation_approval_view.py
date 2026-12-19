"""The Discord Mercury operator card's button view.

Built by ``build_conversation_approval_view`` from ``adapter._define_discord_view_classes``, because
discord.py can be installed lazily after the adapter module is imported. The card carries Mercury's
own actions (conversation approve/deny, YOLO continue/disable/enable); a press is resolved by
Mercury's own resolver (``mercury.buttons.resolve_mercury_action``), which enforces that the actor is
the operator embedded in ``thread_key`` before it touches the host.
"""
import asyncio
import logging
from typing import Optional

from plugins.platforms.discord.adapter_config_readers import _read_discord_prompt_timeout

logger = logging.getLogger(__name__)

# Mercury has no i18n catalog: its command and card text is literal English (see mercury/commands.py).
_ALREADY_ANSWERED = "This card was already answered."
_CLICK_FAILED = "I couldn't action that press. Nothing was changed; try again."


def build_conversation_approval_view(discord, base, *, unauthorized):
    """Return the ``ConversationApprovalView`` class on ``base`` (the adapter's ``_HermesView``)."""
    class ConversationApprovalView(base):
        """Mercury's operator card: one button per ``(label, action, style)`` row. A press is
        resolved by Mercury, which answers the host approval (or the YOLO toggle) itself."""

        def __init__(
            self, *, thread_key: str, text: str, actions, allowed_user_ids: set,
            allowed_role_ids: Optional[set] = None, request_id: Optional[str] = None,
            session_id: Optional[str] = None,
        ):
            super().__init__(allowed_user_ids, allowed_role_ids, timeout=_read_discord_prompt_timeout())
            self.thread_key = thread_key
            self.text = text
            self.request_id = request_id
            self.session_id = session_id
            for index, row in enumerate(actions or ()):
                label, action = row[0], row[1]
                style = row[2] if len(row) > 2 else "primary"
                button = discord.ui.Button(
                    label=label, style=_style(discord, style),
                    custom_id=f"mercury:{action}:{index}")
                button.callback = self._make_callback(action)
                self.add_item(button)

        def _make_callback(self, action: str):
            async def _callback(interaction: discord.Interaction):
                await self._resolve(interaction, action)
            return _callback

        async def _resolve(self, interaction: discord.Interaction, action: str):
            if not await self._gate(
                interaction, resolved_msg=_ALREADY_ANSWERED, unauth_msg=unauthorized(),
            ):
                return
            try:
                from mercury.buttons import resolve_mercury_action
                status, text = await asyncio.to_thread(
                    resolve_mercury_action, thread_key=self.thread_key, action=action,
                    actor_id=getattr(interaction.user, "id", ""),
                    session_id=self.session_id, request_id=self.request_id)
            except Exception as exc:
                logger.error("Discord Mercury card resolve failed: %s", exc, exc_info=True)
                await interaction.response.send_message(_CLICK_FAILED, ephemeral=True)
                return
            if status == "refused":
                # Someone other than the operator (or an unavailable host): say so, keep the card live.
                await interaction.response.send_message(text, ephemeral=True)
                return
            user = getattr(interaction.user, "display_name", "user")
            await self._finalize_embed(
                interaction, _color(discord, status), f"{text} ({user})")
            logger.info(
                "Discord Mercury card resolved (action=%s, status=%s, user=%s)",
                action, status, getattr(interaction.user, "id", "?"))

    return ConversationApprovalView


def _style(discord, style: str):
    return {
        "success": discord.ButtonStyle.green,
        "danger": discord.ButtonStyle.red,
        "secondary": discord.ButtonStyle.grey,
    }.get(style, discord.ButtonStyle.blurple)


def _color(discord, status: str):
    return {
        "approved": discord.Color.green(),
        "denied": discord.Color.red(),
        "gone": discord.Color.greyple(),
    }.get(status, discord.Color.blurple())
