from __future__ import annotations

import discord

from app.bot.ephemeral import ERROR_DELETE_AFTER, send_temporary_ephemeral
from app.bot.personal_execution_cards import (
    SIZE_OPTIONS,
    event_name,
    help_embed,
    orders_embed,
    positions_embed,
)
from app.services.trading_calendar import ET


class PersonalExecutionControlView(discord.ui.View):
    def __init__(self, controller) -> None:
        super().__init__(timeout=None)
        self.controller = controller
        definitions = (
            ("自动跟随", "auto-follow", discord.ButtonStyle.primary, self.auto_follow, 0),
            ("跟随范围", "scope", discord.ButtonStyle.secondary, self.follow_scope, 0),
            ("自动风控", "auto-risk", discord.ButtonStyle.primary, self.auto_risk, 0),
            ("同步手动仓", "manual-sync", discord.ButtonStyle.secondary, self.manual_sync, 1),
            ("刷新对账", "refresh", discord.ButtonStyle.secondary, self.refresh, 1),
            ("使用说明", "help", discord.ButtonStyle.secondary, self.help, 1),
            ("开仓开关", "pause-entries", discord.ButtonStyle.danger, self.pause_entries, 2),
            (
                "管理开关",
                "pause-management",
                discord.ButtonStyle.danger,
                self.pause_management,
                2,
            ),
            ("持仓", "positions", discord.ButtonStyle.secondary, self.positions, 3),
            ("委托", "orders", discord.ButtonStyle.secondary, self.orders, 3),
            ("待通知事件", "history", discord.ButtonStyle.secondary, self.history, 3),
        )
        for label, action, style, callback, row in definitions:
            if getattr(controller.service, "flow_only", False) is True and action in {
                "scope",
                "manual-sync",
            }:
                continue
            button = discord.ui.Button(
                label=label,
                style=style,
                custom_id=f"axis:personal-execution:{action}:v1",
                row=row,
            )
            button.callback = callback
            self.add_item(button)
        if getattr(controller.service, "flow_only", False) is True:
            menu = discord.ui.Select(
                custom_id="axis:personal-execution:size:v1",
                placeholder="切换仓位 · 持续生效，直到再次修改",
                options=[
                    discord.SelectOption(label=label, value=mode.value, description=detail)
                    for mode, (label, detail) in SIZE_OPTIONS.items()
                ],
                row=4,
            )
            menu.callback = self.choose_size
            self.add_item(menu)

    async def choose_size(self, interaction: discord.Interaction) -> None:
        if not await self._begin(interaction):
            return
        values = (interaction.data or {}).get("values", [])
        if len(values) != 1 or values[0] not in SIZE_OPTIONS:
            await self._reply(interaction, content="请选择面板中的一个仓位档位。")
            return
        value = values[0]
        await self.controller.service.set_flow_size(value, actor_user_id=interaction.user.id)
        await self.controller.refresh_panel()
        await self._reply(
            interaction,
            content=f"已保存。以后开仓一直使用{SIZE_OPTIONS[value][0]}，直到再次修改。已有持仓不变。",
        )

    async def _begin(self, interaction: discord.Interaction) -> bool:
        if not await self.controller.authorize(interaction):
            return False
        await interaction.response.defer(ephemeral=True, thinking=True)
        return await self.controller.authorize(interaction)

    async def _reply(self, interaction: discord.Interaction, **kwargs) -> None:
        if await self.controller.authorize(interaction):
            await interaction.followup.send(
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none(), **kwargs
            )

    async def _toggle(self, interaction: discord.Interaction, name: str) -> None:
        if not await self._begin(interaction):
            return
        await self.controller.service.update_toggle(name, actor_user_id=interaction.user.id)
        await self.controller.refresh_panel()
        await self._reply(interaction, content="设置已更新。")

    async def auto_follow(self, interaction: discord.Interaction) -> None:
        await self._toggle(interaction, "auto_follow_enabled")

    async def follow_scope(self, interaction: discord.Interaction) -> None:
        if not await self._begin(interaction):
            return
        await self.controller.service.cycle_follow_scope(actor_user_id=interaction.user.id)
        await self.controller.refresh_panel()
        await self._reply(interaction, content="跟随范围已更新。")

    async def manual_sync(self, interaction: discord.Interaction) -> None:
        await self._toggle(interaction, "manual_position_sync_enabled")

    async def auto_risk(self, interaction: discord.Interaction) -> None:
        await self._toggle(interaction, "auto_risk_management_enabled")

    async def pause_entries(self, interaction: discord.Interaction) -> None:
        await self._toggle(interaction, "pause_new_entries")

    async def pause_management(self, interaction: discord.Interaction) -> None:
        await self._toggle(interaction, "pause_auto_management")

    async def refresh(self, interaction: discord.Interaction) -> None:
        if not await self._begin(interaction):
            return
        success = await self.controller.reconcile_now()
        await self._reply(interaction, content="对账完成。" if success else "对账未完成。")

    async def positions(self, interaction: discord.Interaction) -> None:
        if not await self._begin(interaction):
            return
        positions = await self.controller.service.positions()
        await self._reply(interaction, embed=positions_embed(positions))

    async def help(self, interaction: discord.Interaction) -> None:
        if await self._begin(interaction):
            await self._reply(interaction, embed=help_embed())

    async def orders(self, interaction: discord.Interaction) -> None:
        if not await self._begin(interaction):
            return
        await self._reply(interaction, embed=orders_embed(await self.controller.service.orders()))

    async def history(self, interaction: discord.Interaction) -> None:
        if not await self._begin(interaction):
            return
        events = await self.controller.service.pending_events()
        lines = [
            f"{item.created_at.astimezone(ET):%m/%d %H:%M} 美东 · {event_name(item.event_type)}"
            for item in events[-20:]
        ]
        await self._reply(interaction, content="\n".join(lines) if lines else "暂无待通知事件。")

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        del item, error
        if not await self.controller.authorize(interaction):
            return
        await send_temporary_ephemeral(
            interaction,
            "操作未完成，请刷新面板核对状态。",
            delete_after=ERROR_DELETE_AFTER,
        )
