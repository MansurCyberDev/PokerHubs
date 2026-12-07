"""Framework-neutral dispatch: commands, callback buttons and private text.

All cross-cutting rules live here so they are tested once:
ban check, rate limiting, player registration, localised refusals,
stale-button handling and error recording.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from ..services.tables import UserError
from .context import App, Ctx
from .handlers import admin, game, menu, public

log = logging.getLogger(__name__)

Command = Callable[[App, Ctx, list[str]], Awaitable[None]]
Callback = Callable[[App, Ctx, list[str]], Awaitable[None]]

COMMANDS: dict[str, Command] = {
    "start": menu.cmd_start,
    "menu": menu.cmd_menu,
    "help": menu.cmd_help,
    "rules": menu.cmd_rules,
    "privacy": menu.cmd_privacy,
    "profile": menu.cmd_profile,
    "bonus": menu.cmd_bonus,
    "top": menu.cmd_top,
    "invite": menu.cmd_invite,
    "history": menu.cmd_history,
    "shop": menu.cmd_shop,
    "settings": menu.cmd_settings,
    "paysupport": menu.cmd_paysupport,
    "language": menu.cmd_language,
    "issue": menu.cmd_issue,
    "game": game.cmd_game,
    "leave": game.cmd_leave,
    "table": game.cmd_table,
    "endgame": game.cmd_endgame,
    "public": public.cmd_public,
    "admin": admin.cmd_admin,
    "find": admin.cmd_find,
    "user": admin.cmd_user,
    "ban": admin.cmd_ban,
    "unban": admin.cmd_unban,
    "grant": admin.cmd_grant,
    "reply": admin.cmd_reply,
    "broadcast": admin.cmd_broadcast,
    "stoptable": admin.cmd_stoptable,
    "restrict": admin.cmd_restrict,
    "unrestrict": admin.cmd_unrestrict,
}

CALLBACKS: dict[str, Callback] = {
    "m": menu.on_menu,
    "s": menu.on_shop,
    "l": menu.on_language,
    "t": game.on_table,
    "g": game.on_game,
    "p": public.on_public,
    "a": admin.on_admin,
}

ADMIN_COMMANDS = frozenset({"admin", "find", "user", "ban", "unban", "grant", "reply", "broadcast", "stoptable",
                            "restrict", "unrestrict"})

# Public command list for BotFather / set_my_commands (admin commands stay hidden).
PUBLIC_COMMANDS = ["start", "menu", "public", "game", "leave", "table", "endgame", "profile", "bonus", "shop", "top",
                   "invite", "history", "settings", "rules", "help", "language", "issue", "privacy", "paysupport"]


async def _prepare(app: App, ctx: Ctx) -> bool:
    """Register the player, load their language and apply ban/rate limits. False = stop."""
    if not ctx.is_admin and await app.store.is_banned(ctx.user_id):
        if ctx.is_callback:
            await ctx.answer(ctx.t("error.banned"), alert=True)
        elif ctx.private:
            await ctx.reply(ctx.t("error.banned"))
        return False
    if not ctx.is_admin and not app.limiter.allow(ctx.user_id):
        if ctx.is_callback:
            await ctx.answer(ctx.t("error.too_fast"))
        return False
    player = await app.store.ensure_player(ctx.user_id, ctx.username, ctx.first_name)
    ctx.lang = player["language"] if player["language"] in ("ru", "en") else "ru"
    return True


async def _run(app: App, ctx: Ctx, coro: Awaitable[None], source: str) -> None:
    try:
        await coro
    except UserError as exc:
        text = ctx.t(exc.key, **exc.params)
        if ctx.is_callback:
            await ctx.answer(text, alert=exc.key not in ("error.outdated", "turn.not_yours"))
        else:
            await ctx.reply(text)
    except Exception as exc:  # never let one update kill the bot
        log.exception("handler failed: %s", source)
        try:
            await app.store.record_error(source, f"{type(exc).__name__}: {exc}")
        except Exception:
            log.exception("could not record error")
        if ctx.is_callback:
            await ctx.answer(ctx.t("error.unknown"), alert=True)
        else:
            await ctx.reply(ctx.t("error.unknown"))


async def dispatch_command(app: App, ctx: Ctx, name: str, args: list[str]) -> None:
    handler = COMMANDS.get(name)
    if handler is None:
        return
    if name in ADMIN_COMMANDS and not ctx.is_admin:
        return  # hidden commands: stay silent for regular users
    if not await _prepare(app, ctx):
        return
    await _run(app, ctx, handler(app, ctx, args), f"cmd:{name}")


async def dispatch_callback(app: App, ctx: Ctx, data: str) -> None:
    parts = (data or "").split(":")
    handler = CALLBACKS.get(parts[0])
    if not await _prepare(app, ctx):
        return
    if handler is None:
        await ctx.answer(ctx.t("error.outdated"))
        return
    await _run(app, ctx, handler(app, ctx, parts), f"cb:{parts[0]}")
    await ctx.answer()  # no-op if the handler already answered


async def dispatch_private_text(app: App, ctx: Ctx, text: str) -> None:
    """Plain text in DM: custom bet amount, a support message, or a hint."""
    if not ctx.private:
        return
    if not await _prepare(app, ctx):
        return

    async def handle() -> None:
        if await game.on_private_number(app, ctx, text):
            return
        if app.pending_input.get(ctx.user_id) == "issue":
            await menu.submit_issue(app, ctx, text)
            return
        await ctx.reply(ctx.t("menu.hint"), [[(ctx.t("btn.menu"), "m:main")]])

    await _run(app, ctx, handle(), "text")
