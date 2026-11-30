"""Private-chat menu: onboarding, profile, history, leaderboard, bonus, shop, language, help, support."""

from __future__ import annotations

import asyncio
import json

from ...core.cards import format_cards, parse_cards
from ...i18n import LANGS
from ...rendering.images import render_menu
from ...services.tables import esc
from ...skins import CARD_SKINS, TABLE_SKINS, skin_name
from ..context import App, Ctx


def back_row(ctx: Ctx) -> list:
    return [(ctx.t("btn.menu"), "m:main")]


def main_buttons(ctx: Ctx) -> list:
    """Arrange the Telegram keyboard like the reference menu: one primary action, then paired tiles."""
    return [
        [(ctx.t("menu.play"), "m:play")],
        [(ctx.t("menu.profile"), "m:profile"), (ctx.t("menu.top"), "m:top")],
        [(ctx.t("menu.bonus"), "m:bonus"), (ctx.t("menu.shop"), "m:shop")],
        [(ctx.t("menu.history"), "m:history"), (ctx.t("menu.rules"), "m:rules")],
        [(ctx.t("menu.language"), "m:lang"), (ctx.t("menu.help"), "m:help")],
        [(ctx.t("menu.support"), "m:support")],
    ]


async def cmd_start(app: App, ctx: Ctx, args: list[str]) -> None:
    player = await app.store.get_player(ctx.user_id)
    if not ctx.private:
        await ctx.reply(ctx.t("start.group", bot=app.bot_username),
                        [[(ctx.t("btn.open_dm"), f"url:https://t.me/{app.bot_username}?start=menu")]])
        return
    if player is not None and player["games_played"] == 0 and not player.get("last_bonus") \
            and (not args or args[0] != "menu"):
        await ctx.reply(ctx.t("start.welcome", name=esc(ctx.first_name), chips=player["current_balance"]),
                        [[("🇷🇺 Русский", "l:ru"), ("🇬🇧 English", "l:en")], [(ctx.t("btn.menu"), "m:main")]])
        return
    await show_main(app, ctx)


async def show_main(app: App, ctx: Ctx) -> None:
    player = await app.store.get_player(ctx.user_id)
    balance = player["current_balance"] if player else 0
    gold = player["gold"] if player else 0
    seat = app.tables.session_for_user(ctx.user_id)
    subtitle = ctx.t("menu.subtitle")
    chip_label, gold_label = (("Фишки", "Золото") if ctx.lang == "ru" else ("Chips", "Gold"))
    note = ctx.t("menu.virtual_note").replace("<i>", "").replace("</i>", "")
    seated = ctx.t("menu.seated", stack=seat.seats[ctx.user_id].stack) if seat else ""
    image = await asyncio.to_thread(
        render_menu, chips=balance, gold=gold, subtitle=subtitle,
        chips_label=chip_label, gold_label=gold_label, note=note, seated=seated,
    )
    caption = f'{ctx.t("menu.title")} · {ctx.t("menu.balance", chips=balance, gold=gold)}'
    await ctx.show_photo(image, caption, main_buttons(ctx))


async def cmd_menu(app: App, ctx: Ctx, args: list[str]) -> None:
    if not ctx.private:
        await ctx.reply(ctx.t("start.group", bot=app.bot_username),
                        [[(ctx.t("btn.open_dm"), f"url:https://t.me/{app.bot_username}?start=menu")]])
        return
    await show_main(app, ctx)


async def show_play(app: App, ctx: Ctx) -> None:
    await ctx.show(ctx.t("play.howto", bot=app.bot_username),
                   [[(ctx.t("btn.add_to_group"), f"url:https://t.me/{app.bot_username}?startgroup=play")], back_row(ctx)])


async def show_profile(app: App, ctx: Ctx) -> None:
    p = await app.store.get_player(ctx.user_id)
    if p is None:
        return
    played, won = p["games_played"] or 0, p["games_won"] or 0
    rate = f"{100 * won / played:.0f}%" if played else "—"
    await ctx.show(ctx.t("profile.text", name=esc(p["first_name"] or str(ctx.user_id)), chips=p["current_balance"],
                         gold=p["gold"], played=played, won=won, rate=rate, winnings=p["total_winnings"] or 0,
                         biggest=p["biggest_win"] or 0, card=skin_name("card", p["card_skin"], ctx.lang),
                         table=skin_name("table", p["table_skin"], ctx.lang)),
                   [back_row(ctx)])


def _history_line(ctx: Ctx, row: dict) -> str:
    try:
        data = json.loads(row["hand_data"] or "{}")
    except ValueError:
        data = {}
    cards = format_cards(parse_cards(" ".join(data.get("hole", [])))) if data.get("hole") else "—"
    hand = ctx.t(data["hand"]) if data.get("hand") else ctx.t("history.folded")
    when = (row["timestamp"] or "")[:16].replace("T", " ")
    amount = row["amount"] or 0
    return ctx.t("history.line", when=when, cards=cards, hand=hand, delta=f"{amount:+d}")


async def show_history(app: App, ctx: Ctx) -> None:
    rows = await app.store.recent_hands(ctx.user_id, limit=10)
    if not rows:
        text = ctx.t("history.empty")
    else:
        text = "\n".join([ctx.t("history.title")] + [_history_line(ctx, r) for r in rows])
    await ctx.show(text, [back_row(ctx)])


async def show_top(app: App, ctx: Ctx) -> None:
    rows = await app.store.leaderboard(10)
    lines = [ctx.t("top.title")]
    medals = ["🥇", "🥈", "🥉"]
    for i, r in enumerate(rows):
        mark = medals[i] if i < 3 else f"{i + 1}."
        lines.append(ctx.t("top.line", mark=mark, name=esc(r["first_name"] or r["username"] or "?"),
                           winnings=r["total_winnings"] or 0, won=r["games_won"] or 0))
    if not rows:
        lines.append(ctx.t("top.empty"))
    await ctx.show("\n".join(lines), [back_row(ctx)])


def _duration(ctx: Ctx, seconds: int) -> str:
    hours, rest = divmod(max(0, seconds), 3600)
    return ctx.t("time.hm", h=hours, m=max(1, rest // 60) if hours == 0 else rest // 60)


async def claim_bonus(app: App, ctx: Ctx) -> None:
    granted, value = await app.store.claim_daily_bonus(ctx.user_id)
    p = await app.store.get_player(ctx.user_id)
    if granted:
        text = ctx.t("bonus.granted", chips=value, balance=p["current_balance"] if p else 0)
    else:
        text = ctx.t("bonus.wait", left=_duration(ctx, value))
    await ctx.show(text, [back_row(ctx)])


# ------------------------------------------------------------------ shop
def _shop_buttons(ctx: Ctx, p: dict) -> list:
    owned_cards = json.loads(p["owned_skins"] or '["classic"]')
    owned_tables = json.loads(p["owned_table_skins"] or '["classic"]')
    rows = []
    for kind, catalog, owned, active in (("c", CARD_SKINS, owned_cards, p["card_skin"]),
                                         ("t", TABLE_SKINS, owned_tables, p["table_skin"])):
        for item_id, item in catalog.items():
            name = item["name"].get(ctx.lang, item["name"]["ru"])
            if item_id == active:
                label = f"✅ {name}"
            elif item_id in owned:
                label = f"▫️ {name}"
            else:
                label = f"{name} · {item['price']} 🪙"
            rows.append([(label, f"s:{kind}:{item_id}")])
    rows.append(back_row(ctx))
    return rows


async def show_shop(app: App, ctx: Ctx) -> None:
    p = await app.store.get_player(ctx.user_id)
    if p is None:
        return
    await ctx.show(ctx.t("shop.title", gold=p["gold"], per_win=app.store.win_gold), _shop_buttons(ctx, p))


async def on_shop(app: App, ctx: Ctx, parts: list[str]) -> None:
    # s:<c|t>:<id>  -> equip if owned, otherwise confirm purchase
    # s:buy:<c|t>:<id> -> buy
    if len(parts) >= 4 and parts[1] == "buy":
        kind, item_id = parts[2], parts[3]
        buy = True
    elif len(parts) >= 3:
        kind, item_id = parts[1], parts[2]
        buy = False
    else:
        await ctx.answer(ctx.t("error.outdated"))
        return
    catalog = CARD_SKINS if kind == "c" else TABLE_SKINS if kind == "t" else None
    if catalog is None or item_id not in catalog:
        await ctx.answer(ctx.t("error.outdated"))
        return
    full_kind = "card" if kind == "c" else "table"
    p = await app.store.get_player(ctx.user_id)
    if p is None:
        return
    owned = json.loads((p["owned_skins"] if kind == "c" else p["owned_table_skins"]) or '["classic"]')
    name = skin_name(full_kind, item_id, ctx.lang)
    if item_id in owned:
        await app.store.equip_cosmetic(ctx.user_id, full_kind, item_id)
        await ctx.answer(ctx.t("shop.equipped", item=name))
        await show_shop(app, ctx)
        return
    price = catalog[item_id]["price"]
    if not buy:
        await ctx.show(ctx.t("shop.confirm", item=name, price=price, gold=p["gold"]),
                       [[(ctx.t("btn.buy"), f"s:buy:{kind}:{item_id}"), (ctx.t("btn.back"), "m:shop")]])
        return
    outcome = await app.store.buy_cosmetic(ctx.user_id, full_kind, item_id, price)
    if outcome == "no_gold":
        await ctx.answer(ctx.t("shop.no_gold", price=price, gold=p["gold"]), alert=True)
    else:
        await ctx.answer(ctx.t("shop.bought", item=name))
    await show_shop(app, ctx)


# ------------------------------------------------------------- language
async def show_language(app: App, ctx: Ctx) -> None:
    await ctx.show(ctx.t("lang.choose"), [[("🇷🇺 Русский", "l:ru"), ("🇬🇧 English", "l:en")], back_row(ctx)])


async def on_language(app: App, ctx: Ctx, parts: list[str]) -> None:
    lang = parts[1] if len(parts) > 1 else ""
    if lang not in LANGS:
        await ctx.answer(ctx.t("error.outdated"))
        return
    await app.store.set_language(ctx.user_id, lang)
    ctx.lang = lang
    await ctx.answer(ctx.t("lang.saved"))
    await show_main(app, ctx)


async def cmd_language(app: App, ctx: Ctx, args: list[str]) -> None:
    if args and args[0] in LANGS:
        await on_language(app, ctx, ["l", args[0]])
        return
    await show_language(app, ctx)


# ---------------------------------------------------------- static text
async def show_rules(app: App, ctx: Ctx) -> None:
    await ctx.show(ctx.t("rules.text", turn=app.settings.turn_seconds), [back_row(ctx)])


async def show_help(app: App, ctx: Ctx) -> None:
    await ctx.show(ctx.t("help.text", bot=app.bot_username), [back_row(ctx)])


async def show_privacy(app: App, ctx: Ctx) -> None:
    await ctx.show(ctx.t("privacy.text"), [back_row(ctx)])


async def cmd_help(app: App, ctx: Ctx, args: list[str]) -> None:
    await show_help(app, ctx)


async def cmd_rules(app: App, ctx: Ctx, args: list[str]) -> None:
    await show_rules(app, ctx)


async def cmd_privacy(app: App, ctx: Ctx, args: list[str]) -> None:
    await show_privacy(app, ctx)


async def cmd_profile(app: App, ctx: Ctx, args: list[str]) -> None:
    await show_profile(app, ctx)


async def cmd_bonus(app: App, ctx: Ctx, args: list[str]) -> None:
    await claim_bonus(app, ctx)


async def cmd_top(app: App, ctx: Ctx, args: list[str]) -> None:
    await show_top(app, ctx)


async def cmd_history(app: App, ctx: Ctx, args: list[str]) -> None:
    await show_history(app, ctx)


async def cmd_shop(app: App, ctx: Ctx, args: list[str]) -> None:
    await show_shop(app, ctx)


# -------------------------------------------------------------- support
async def show_support(app: App, ctx: Ctx) -> None:
    app.pending_input[ctx.user_id] = "issue"
    await ctx.show(ctx.t("support.prompt"), [[(ctx.t("btn.cancel"), "m:cancel")]])


async def cmd_issue(app: App, ctx: Ctx, args: list[str]) -> None:
    if not ctx.private:
        await ctx.reply(ctx.t("support.dm_only"),
                        [[(ctx.t("btn.open_dm"), f"url:https://t.me/{app.bot_username}?start=menu")]])
        return
    if args:
        await submit_issue(app, ctx, " ".join(args))
        return
    await show_support(app, ctx)


async def submit_issue(app: App, ctx: Ctx, text: str) -> None:
    text = text.strip()
    if len(text) < 5:
        await ctx.reply(ctx.t("support.too_short"))
        return
    issue_id = await app.store.create_issue(ctx.user_id, ctx.username, ctx.first_name, text)
    app.pending_input.pop(ctx.user_id, None)
    await ctx.reply(ctx.t("support.sent", id=issue_id), [back_row(ctx)])
    for admin_id in app.settings.admin_ids:
        await app.notifier.send(admin_id, f"🆘 #{issue_id} · {esc(ctx.first_name)} (<code>{ctx.user_id}</code>)\n"
                                          f"{esc(text[:500])}\n/reply {issue_id} …")


SCREENS = {
    "main": show_main, "play": show_play, "profile": show_profile, "history": show_history, "top": show_top,
    "bonus": claim_bonus, "shop": show_shop, "lang": show_language, "rules": show_rules, "help": show_help,
    "support": show_support, "privacy": show_privacy,
}


async def on_menu(app: App, ctx: Ctx, parts: list[str]) -> None:
    screen = parts[1] if len(parts) > 1 else "main"
    if screen == "cancel":
        app.pending_input.pop(ctx.user_id, None)
        screen = "main"
    handler = SCREENS.get(screen)
    if handler is None:
        await ctx.answer(ctx.t("error.outdated"))
        return
    await handler(app, ctx)
