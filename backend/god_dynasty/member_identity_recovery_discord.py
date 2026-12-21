"""Private, leader-verified Discord recovery for a disputed GOD application."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import logging
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import discord

from .discord_access import access_versions, can_review_restricted_return, site_role_ids
from .discord_ui import public_site_link
from .majestic_roster_link_evidence import RosterLinkConflict, RosterLinkEvidenceUnavailable, require_roster_character
from .member_identity import MemberIdentityConflict
from .member_identity_transfer import confirm_identity_transfer, identity_transfer_details
from .member_return import ReturnCaseConflict, joined_key, load_open_return
from .member_return_discord import checked_discord_member

if TYPE_CHECKING:
    from .bot import GodDynastyBot


LOG = logging.getLogger(__name__)


async def _check_account(guild, settings, user_id: int, *, former: bool) -> str | None:
    member = await checked_discord_member(guild, user_id)
    if member is None and former:
        return None
    if member is None or member.bot or member.pending or not (visit := joined_key(member.joined_at)):
        raise MemberIdentityConflict("Не удалось подтвердить участника GOD. Проверьте оба аккаунта на сервере.")
    if {role.id for role in member.roles} & (site_role_ids(settings) | settings.majestic_removable_family_role_ids):
        if former:
            raise MemberIdentityConflict(
                "Откройте заявку на сайте GOD. В блоке «Смена Discord» проверьте список ролей "
                "и нажмите «Снять роли и перенести Discord»."
            )
        raise MemberIdentityConflict(
            "У нового Discord уже есть роли GOD. Снимите их в Discord и повторите проверку — "
            "роль выдаст бот после переноса и одобрения заявки."
        )
    return visit


class RecoveryView(discord.ui.View):
    def __init__(self, bot: GodDynastyBot, interaction, claim, version: int, source_message_id: int):
        super().__init__(timeout=600)
        self.bot = bot
        self.actor_id = interaction.user.id
        self.channel_id = interaction.channel_id
        self.claim = claim
        self.version = version
        self.source_message_id = source_message_id

    def matches(self, interaction) -> bool:
        return (interaction.user.id == self.actor_id and interaction.guild_id == self.claim["guild_id"]
                and interaction.channel_id == self.channel_id and self.bot.settings.guild_id == interaction.guild_id)

    @discord.ui.button(label="Сменить Discord", style=discord.ButtonStyle.primary)
    async def recover(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not self.matches(interaction):
            await interaction.response.send_message("Откройте заявку от своего имени.", ephemeral=True)
            return
        await interaction.response.send_modal(RecoveryModal(self))

    async def confirm(self, interaction, static_id: str, reason: str) -> None:
        bot, claim = self.bot, self.claim
        settings, db = bot.settings, bot.services.database
        app_id, guild = claim["application_id"], interaction.guild
        old, new = claim["old_user_id"], claim["new_user_id"]
        if (not self.matches(interaction) or not guild or bot.diagnostic_only or settings.shadow_mode
                or self.actor_id in (old, new) or {old, new} & settings.superadmin_user_ids or claim["old_secondary"]):
            raise MemberIdentityConflict("Этот перенос должен проверить другой руководитель в управлении GOD.")
        if static_id != claim["static_id"] or not 10 <= len(reason) <= 500:
            raise MemberIdentityConflict("Сверьте Static ID в игре и опишите, как проверили владельца.")
        async with bot._application_acceptance_lock(app_id):
            await bot._application_review_source(
                interaction, app_id, self.source_message_id, expected_version=self.version,
            )
            if not await bot._require_application_decision_actor(guild, self.actor_id, app_id):
                raise MemberIdentityConflict("Перенос доступен только руководству GOD.")
            proof = await access_versions(db, guild.id, tuple(map(str, (self.actor_id, old, new))))
            former_visit, candidate_visit, name = await asyncio.gather(
                _check_account(guild, settings, old, former=True),
                _check_account(guild, settings, new, former=False),
                require_roster_character(db, settings, static_id),
            )
            if not await bot._require_application_decision_actor(guild, self.actor_id, app_id):
                raise MemberIdentityConflict("Discord не подтвердил права руководителя.")
            await confirm_identity_transfer(
                db, bot.services.applications.identities, claim=claim, expected_version=self.version,
                actor_id=self.actor_id, evidence_note=reason, candidate_joined_at=candidate_visit,
                old_joined_at=former_visit, verified_character_name=name, access_proof=proof, now=datetime.now(UTC),
                applications=bot.services.applications,
            )


class RecoveryModal(discord.ui.Modal, title="Перенос персонажа GOD"):
    static_id = discord.ui.TextInput(label="Static ID из игры", max_length=20)
    evidence = discord.ui.TextInput(
        label="Как вы проверили владельца в игре?",
        placeholder="Например, игрок показал профиль и выполнил мою просьбу в игре. Без паролей и кодов.",
        style=discord.TextStyle.paragraph, min_length=10, max_length=500,
    )

    def __init__(self, panel: RecoveryView):
        super().__init__(timeout=300)
        self.panel = panel

    async def on_submit(self, interaction: discord.Interaction) -> None:
        panel, bot = self.panel, self.panel.bot
        if not await bot._defer_application_review(interaction):
            return
        try:
            await panel.confirm(interaction, self.static_id.value.strip(), self.evidence.value.strip())
        except (MemberIdentityConflict, ReturnCaseConflict, RosterLinkConflict, RosterLinkEvidenceUnavailable) as exc:
            text = f"**Перенос не выполнен**\n{exc}"
        except PermissionError:
            text = "Откройте свежую карточку заявки под аккаунтом руководителя и повторите проверку."
        except Exception as exc:
            LOG.warning("GOD recovery check failed (%s)", type(exc).__name__)
            text = "Не удалось подтвердить перенос. Откройте заявку заново и проверьте статус привязки."
        else:
            panel.stop()
            text = ("**Персонаж привязан к новому Discord.** Роль ещё не выдана.\n"
                    "Вернитесь в карточку заявки и нажмите **Принять**.")
        await bot._respond(interaction, text, ephemeral=True)


async def recovery_prompt(bot, interaction, application_id: str, source_message_id: int, *, leader: bool) -> bool:
    """Called only after validation of the original ticket, guild and reviewer."""
    settings, db = bot.settings, bot.services.database
    claim = await identity_transfer_details(db, settings.guild_id, application_id)
    if not claim or claim["confirmed_at"] is not None:
        return False
    app = await bot.services.applications.get(application_id)
    if (app is None or app.closed_at or app.redacted_at or app.applicant_user_id != claim["new_user_id"]
            or app.status not in {"new", "in_review", "needs_info", "interview"}):
        return False
    old, new = claim["old_user_id"], claim["new_user_id"]
    view = discord.ui.View(timeout=600)
    link_label = "Открыть заявку"
    origin = public_site_link(settings.public_base_url)
    title = "Роль не выдана · нужна проверка"
    if not leader or not can_review_restricted_return(
        settings, interaction.user.id, frozenset(role.id for role in interaction.user.roles),
    ):
        text = ("Этот Static ID уже связан с другим Discord. **Передайте заявку руководителю GOD**. "
                "Он проверит владельца и сможет перенести персонажа. Новую заявку подавать не нужно.")
    elif claim["old_secondary"]:
        text = "Это дополнительный персонаж. Проверьте его отдельно в составе GOD до переноса основного аккаунта."
    elif settings.shadow_mode or interaction.user.id in (old, new) or {old, new} & settings.superadmin_user_ids:
        text = "Для этих аккаунтов требуется отдельная проверка руководства. Откройте заявку в управлении GOD."
    else:
        view = RecoveryView(bot, interaction, claim, app.version, source_message_id)
        title = f"Смена Discord · Static ID #{claim['static_id']}"
        old_case = await load_open_return(db, settings.guild_id, old)
        text = (f"Старый Discord  `{old}`\nНовый Discord  `{new}`\n\n"
                "**1.** Попросите игрока выполнить вашу просьбу в игре. Сверьте Static ID.\n")
        if old_case is None and origin:
            view.clear_items()
            link_label = "Перейти к переносу"
            text += ("**2.** Откройте заявку по кнопке ниже. Сверьте оба аккаунта и подтвердите перенос. "
                     "Бот сам снимет отмеченные роли со старого Discord.\n")
        else:
            text += "**2.** Нажмите **Сменить Discord** и укажите, как проверили владельца.\n"
        text += "**3.** После переноса нажмите **Принять** в заявке."
    embed = discord.Embed(title=title, description=text, color=0xE9A547)
    embed.set_footer(text="Кнопка действует 10 минут · Обновить через «Принять»"
                     if view.children else "GOD Dynasty · Заявка открыта, роль не выдана")
    if origin:
        url = origin + "staff/applications?" + urlencode({"application": application_id})
        view.add_item(discord.ui.Button(label=link_label, url=url))
    await bot._respond(interaction, embed=embed, view=view if view.children else None, ephemeral=True)
    return True
