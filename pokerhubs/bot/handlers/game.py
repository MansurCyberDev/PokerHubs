"""Group table commands and in-game buttons."""

from __future__ import annotations

from ...services.tables import UserError
from ..context import App, Ctx, as_uint


async def cmd_game(app: App, ctx: Ctx, args: list[str]) -> None:
    if ctx.private:
        await ctx.reply(ctx.t("game.group_only"),
                        [[(ctx.t("btn.add_to_group"), f"url:https://t.me/{app.bot_username}?startgroup=play")]])
        return
    existing = app.tables.session_for_chat(ctx.chat_id)
    if existing:
        await ctx.reply(ctx.t("table.already_open"))
        return
    await app.tables.create_table(ctx.chat_id, ctx.user, ctx.lang)


async def cmd_leave(app: App, ctx: Ctx, args: list[str]) -> None:
    outcome = await app.tables.leave(ctx.user_id)
    if outcome == "after_hand":
        await ctx.reply(ctx.t("table.leave_after_hand"))


async def cmd_table(app: App, ctx: Ctx, args: list[str]) -> None:
    if not ctx.private:
        session = app.tables.session_for_chat(ctx.chat_id)
        if session is None:
            await ctx.reply(ctx.t("game.no_table"))
            return
        await app.tables.repost_lobby(session.table_id)
        return
    if not await app.tables.show_state(ctx.user_id):
        await ctx.reply(ctx.t("table.not_seated"))


async def cmd_endgame(app: App, ctx: Ctx, args: list[str]) -> None:
    session = app.tables.session_for_chat(ctx.chat_id) if not ctx.private else None
    if session is None:
        await ctx.reply(ctx.t("game.no_table"))
        return
    await app.tables.end_table(session.table_id, ctx.user_id, is_admin=ctx.is_admin)


async def on_table(app: App, ctx: Ctx, parts: list[str]) -> None:
    """t:<table>:<cmd>[:arg] — lobby buttons in the group."""
    table_id = as_uint(parts[1]) if len(parts) >= 3 else None
    if table_id is None:
        raise UserError("error.outdated")
    cmd = parts[2]
    mgr = app.tables
    buyin = as_uint(parts[3]) if cmd == "j" and len(parts) == 4 else None
    if buyin is not None:
        await mgr.join(table_id, ctx.user, buyin)
        await ctx.answer(ctx.t("table.joined_toast"))
    elif cmd == "leave":
        session = mgr.sessions.get(table_id)
        if session is None or ctx.user_id not in session.seats:
            raise UserError("table.not_seated")
        outcome = await mgr.leave(ctx.user_id)
        await ctx.answer(ctx.t("table.leave_after_hand") if outcome == "after_hand" else ctx.t("table.left_toast"))
    elif cmd == "rules":
        await ctx.answer(ctx.t("rules.short", turn=app.settings.turn_seconds), alert=True)
    elif cmd in ("blinds", "seats"):
        await mgr.change_setting(table_id, ctx.user_id, cmd)
    elif cmd == "start":
        await mgr.request_start(table_id, ctx.user_id)
    elif cmd == "go":
        await mgr.confirm_start(table_id, ctx.user_id)
    elif cmd == "no":
        await mgr.cancel_start(table_id, ctx.user_id)
    elif cmd == "end":
        await mgr.end_table(table_id, ctx.user_id, is_admin=ctx.is_admin)
    else:
        raise UserError("error.outdated")


async def on_game(app: App, ctx: Ctx, parts: list[str]) -> None:
    """g:<table>:<hand_no>:<seq>:<code>[:amount] — action buttons in DM."""
    nums = [n for n in (as_uint(p) for p in parts[1:4]) if n is not None]
    if len(parts) < 5 or len(nums) != 3:
        raise UserError("error.outdated")
    amount = (as_uint(parts[5]) or 0) if len(parts) > 5 else 0
    table_id, hand_no, seq = nums
    info = await app.tables.act(ctx.user_id, table_id, hand_no, seq, parts[4], amount)
    await ctx.answer(ctx.t(info) if info else "")


async def on_private_number(app: App, ctx: Ctx, text: str) -> bool:
    """A number typed in DM after "custom amount". Returns True if it was consumed."""
    amount = as_uint(text.strip().replace(" ", ""))
    if amount is None:
        return False
    return await app.tables.custom_amount(ctx.user_id, amount)
