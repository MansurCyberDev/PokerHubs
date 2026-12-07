"""Private-chat menu: onboarding, profile, history, leaderboard, bonus, shop, settings, support.

Menu map (callback data in brackets):

    Main [m:main]
      ▶️ Play [m:play]                      (green, the one main action)
      🌍 Public tables [m:public]           (matchmaking with strangers in DM, handlers/public.py)
      🎁 Bonus [m:bonus]  · 🛒 Shop [m:shop] (bonus is blue while it can be claimed)
      👤 Profile [m:profile] · 🏆 Top [m:top]  (top of the month; -> all time [m:topall])
      ⚙️ Settings [m:settings] · 🤝 Invite [m:invite] (referral link)

    Profile  -> 📜 History [m:history]
    Shop     -> 💎 Get gold [m:gold] · 🃏 Cards [s:cat:c] · 🟩 Tables [s:cat:t]
    Settings -> language toggle [l:<code>:set] · 📖 Rules · ❓ Help · 🆘 Support · 🔒 Privacy

Old callback data (m:lang, m:rules, m:help, ...) keeps working for buttons
still sitting in users' chats.
"""

from __future__ import annotations

import json
from urllib.parse import quote

from ...core.cards import format_cards, parse_cards
from ...i18n import LANGS
from ...services import rewards as rw
from ...services.tables import esc
from ...skins import BEST_PACK, CARD_SKINS, GOLD_PACKS, TABLE_SKINS, is_exclusive, skin_name
from ..context import App, Ctx, as_uint
from . import public


def back_row(ctx: Ctx, parent: str = "") -> list:
    """Bottom row: ⬅️ back to the parent screen (if any) and 🏠 to the main menu."""
    if parent:
        return [(ctx.t("btn.back"), f"m:{parent}"), (ctx.t("btn.menu"), "m:main")]
    return [(ctx.t("btn.menu"), "m:main")]


def main_buttons(ctx: Ctx, bonus_ready: bool = False, public: bool = True, invite: bool = False) -> list:
    """One coloured main action (+ public tables), the daily bonus (coloured while it waits), then pairs."""
    bonus = (ctx.t("menu.bonus_ready"), "m:bonus", "primary") if bonus_ready else (ctx.t("menu.bonus"), "m:bonus")
    first: list = [(ctx.t("menu.play"), "m:play", "success")]
    if public:
        first.append((ctx.t("menu.public"), "m:public"))
    return [
        first,
        [bonus, (ctx.t("menu.shop"), "m:shop")],
        [(ctx.t("menu.profile"), "m:profile"), (ctx.t("menu.top"), "m:top")],
        [(ctx.t("menu.settings"), "m:settings")] + ([(ctx.t("menu.invite"), "m:invite")] if invite else []),
    ]


async def cmd_start(app: App, ctx: Ctx, args: list[str]) -> None:
    player = await app.store.get_player(ctx.user_id)
    if not ctx.private:
        await ctx.reply(ctx.t("start.group", bot=app.bot_username),
                        [[(ctx.t("btn.open_dm"), f"url:https://t.me/{app.bot_username}?start=menu")]])
        return
    if args and args[0] == "public":  # invite link t.me/<bot>?start=public
        await public.show_main(app, ctx)
        return
    referred = False
    if args and args[0].startswith("ref_") and app.rewards is not None:  # referral link t.me/<bot>?start=ref_<id>
        inviter = as_uint(args[0][4:])
        if inviter is not None:
            referred = await app.rewards.register(ctx.user_id, inviter, ctx.first_name) == "ok"
    if player is not None and player["games_played"] == 0 and not player.get("last_bonus") \
            and (not args or args[0] != "menu"):
        text = ctx.t("start.welcome", name=esc(ctx.first_name), chips=player["current_balance"])
        if referred:
            chips, gold = rw.REFERRAL_INVITEE_REWARD
            text += "\n\n" + ctx.t("ref.welcome", hands=app.settings.referral_hands, chips=chips, gold=gold)
        await ctx.reply(text, [[("🇷🇺 Русский", "l:ru"), ("🇬🇧 English", "l:en")], [(ctx.t("btn.menu"), "m:main")]])
        return
    await show_main(app, ctx)


async def show_main(app: App, ctx: Ctx) -> None:
    """Plain-text main menu: title, balance and the buttons (no picture, so it opens instantly)."""
    player = await app.store.get_player(ctx.user_id)
    balance = player["current_balance"] if player else 0
    gold = player["gold"] if player else 0
    seat = app.tables.session_for_user(ctx.user_id)
    lines = [f'{ctx.t("menu.title")} · {ctx.t("menu.subtitle")}', "", ctx.t("menu.balance", chips=balance, gold=gold)]
    if seat:
        lines += ["", ctx.t("menu.seated", stack=seat.seats[ctx.user_id].stack)]
    elif await app.store.waiting_entry(ctx.user_id):
        lines += ["", ctx.t("menu.waiting_public")]
    lines += ["", ctx.t("menu.virtual_note")]
    await ctx.show("\n".join(lines), main_buttons(ctx, player is not None and app.store.bonus_ready(player),
                                                   public=app.settings.public_tables,
                                                   invite=app.rewards is not None and app.settings.referrals))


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
    text = ctx.t("profile.text", name=esc(p["first_name"] or str(ctx.user_id)), chips=p["current_balance"],
                 gold=p["gold"], played=played, won=won, rate=rate, winnings=p["total_winnings"] or 0,
                 biggest=p["biggest_win"] or 0, card=skin_name("card", p["card_skin"], ctx.lang),
                 table=skin_name("table", p["table_skin"], ctx.lang))
    awards = await app.store.awards_of(ctx.user_id)
    if awards:
        marks = " ".join(f"{rw.place_mark(place)}×{n}" for place, n in sorted(awards.items()))
        text += "\n" + ctx.t("profile.awards", marks=marks)
        if awards.get(1):
            text += "\n" + ctx.t("profile.champion")
    await ctx.show(text, [[(ctx.t("menu.history"), "m:history")], back_row(ctx)])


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
    await ctx.show(text, [back_row(ctx, "profile")])


async def show_top(app: App, ctx: Ctx) -> None:
    """Top of the current month: live standings, the player's own place, prizes and last month's champion."""
    if app.rewards is None or not app.settings.monthly_top:
        await show_top_all(app, ctx)
        return
    r = app.rewards
    key = r.month_key()
    start, end = r.month_bounds(key)
    standings = await app.store.month_standings(start, end, rw.MONTHLY_MIN_HANDS)
    left = int((end - rw.utcnow()).total_seconds())
    days, rest = divmod(max(0, left), 86400)
    lines = [ctx.t("top.month_title", month=r.month_label(key)),
             ctx.t("top.month_left", d=days, h=rest // 3600),
             ctx.t("top.month_rule", hands=rw.MONTHLY_MIN_HANDS), ""]
    for i, row in enumerate(standings[:len(rw.MONTHLY_PRIZES)], start=1):
        lines.append(ctx.t("top.line_month", mark=rw.place_mark(i), name=rw.player_name(row),
                           score=row["score"], hands=row["hands"]))
    if not standings:
        lines.append(ctx.t("top.month_empty"))
    mine = next((i for i, row in enumerate(standings, start=1) if row["user_id"] == ctx.user_id), None)
    me = await app.store.month_result_of(ctx.user_id, start, end)
    lines.append("")
    if mine:
        lines.append(ctx.t("top.you_place", place=mine, score=me["score"], hands=me["hands"]))
    elif me["hands"] < rw.MONTHLY_MIN_HANDS:
        lines.append(ctx.t("top.you_need", hands=me["hands"], need=rw.MONTHLY_MIN_HANDS))
    else:
        lines.append(ctx.t("top.you_minus", score=me["score"], hands=me["hands"]))
    lines += ["", ctx.t("top.prizes_title"),
              f"🥇 {r.prize_text(ctx.lang, rw.MONTHLY_PRIZES[0])}",
              f"🥈 {r.prize_text(ctx.lang, rw.MONTHLY_PRIZES[1])}",
              f"🥉 {r.prize_text(ctx.lang, rw.MONTHLY_PRIZES[2])}",
              f"4–{len(rw.MONTHLY_PRIZES)}. {r.prize_text(ctx.lang, rw.MONTHLY_PRIZES[3])}"]
    last = await app.store.month_awards(r.previous_month(key))
    if last:
        lines += ["", ctx.t("top.last_champion", month=r.month_label(r.previous_month(key)),
                            name=rw.player_name(last[0]), score=last[0]["score"])]
    rows: list = [[(ctx.t("top.all_time"), "m:topall")]]
    if app.settings.referrals:
        rows.append([(ctx.t("menu.invite"), "m:invite")])
    rows.append(back_row(ctx))
    await ctx.show("\n".join(lines), rows)


async def show_top_all(app: App, ctx: Ctx) -> None:
    rows = await app.store.leaderboard(10)
    lines = [ctx.t("top.title")]
    medals = ["🥇", "🥈", "🥉"]
    for i, r in enumerate(rows):
        mark = medals[i] if i < 3 else f"{i + 1}."
        lines.append(ctx.t("top.line", mark=mark, name=esc(r["first_name"] or r["username"] or "?"),
                           winnings=r["total_winnings"] or 0, won=r["games_won"] or 0))
    if not rows:
        lines.append(ctx.t("top.empty"))
    nav = [back_row(ctx, "top")] if app.rewards is not None and app.settings.monthly_top else [back_row(ctx)]
    await ctx.show("\n".join(lines), nav)


# ------------------------------------------------------------ referrals
def invite_link(app: App, user_id: int) -> str:
    return f"https://t.me/{app.bot_username}?start=ref_{user_id}"


async def show_invite(app: App, ctx: Ctx) -> None:
    if app.rewards is None or not app.settings.referrals:
        await ctx.answer(ctx.t("error.outdated"))
        await show_main(app, ctx)
        return
    link = invite_link(app, ctx.user_id)
    stats = await app.store.referral_stats(ctx.user_id)
    my_chips, my_gold = rw.REFERRAL_INVITER_REWARD
    friend_chips, friend_gold = rw.REFERRAL_INVITEE_REWARD
    text = "\n".join([
        ctx.t("ref.title"),
        ctx.t("ref.how", hands=app.settings.referral_hands, chips=my_chips, gold=my_gold,
              friend_chips=friend_chips, friend_gold=friend_gold),
        "",
        ctx.t("ref.link", link=link),
        "",
        ctx.t("ref.stats", invited=stats["invited"], rewarded=stats["rewarded"], pending=stats["pending"]),
        ctx.t("ref.rules", cap=rw.REFERRAL_MONTHLY_CAP),
    ])
    share = f"https://t.me/share/url?url={quote(link, safe='')}&text={quote(ctx.t('ref.share_text'), safe='')}"
    await ctx.show(text, [[(ctx.t("ref.share"), f"url:{share}", "success")], back_row(ctx)])


async def cmd_invite(app: App, ctx: Ctx, args: list[str]) -> None:
    if not ctx.private:
        await ctx.reply(ctx.t("start.group", bot=app.bot_username),
                        [[(ctx.t("btn.open_dm"), f"url:https://t.me/{app.bot_username}?start=menu")]])
        return
    await show_invite(app, ctx)


def _duration(ctx: Ctx, seconds: int) -> str:
    hours, rest = divmod(max(0, seconds), 3600)
    return ctx.t("time.hm", h=hours, m=max(1, rest // 60) if hours == 0 else rest // 60)


async def claim_bonus(app: App, ctx: Ctx) -> None:
    granted, value = await app.store.claim_daily_bonus(ctx.user_id)
    p = await app.store.get_player(ctx.user_id)
    if granted:
        text = ctx.t("bonus.granted", chips=value, balance=p["current_balance"] if p else 0)
        if app.store.daily_gold:
            text += "\n" + ctx.t("bonus.gold", gold=app.store.daily_gold, total=p["gold"] if p else 0)
    else:
        text = ctx.t("bonus.wait", left=_duration(ctx, value))
    await ctx.show(text, [[(ctx.t("menu.play"), "m:play", "success")], back_row(ctx)])


# ------------------------------------------------------------------ shop
def _owned(p: dict, kind: str) -> list:
    return json.loads((p["owned_skins"] if kind == "c" else p["owned_table_skins"]) or '["classic"]')


def _catalog_buttons(ctx: Ctx, p: dict, kind: str) -> list:
    catalog, active = (CARD_SKINS, p["card_skin"]) if kind == "c" else (TABLE_SKINS, p["table_skin"])
    owned = _owned(p, kind)
    rows = []
    for item_id, item in catalog.items():
        if item.get("exclusive") and item_id not in owned:
            continue  # awards (monthly top) are shown only to their owners
        name = item["name"].get(ctx.lang, item["name"]["ru"])
        if item_id == active:
            label = f"✅ {name}"
        elif item_id in owned:
            label = f"▫️ {name}"
        else:
            label = f"{name} · {item['price']} 🪙"
        rows.append([(label, f"s:{kind}:{item_id}")])
    rows.append(back_row(ctx, "shop"))
    return rows


async def show_shop(app: App, ctx: Ctx) -> None:
    p = await app.store.get_player(ctx.user_id)
    if p is None:
        return
    await ctx.show(ctx.t("shop.title", gold=p["gold"], card=skin_name("card", p["card_skin"], ctx.lang),
                         table=skin_name("table", p["table_skin"], ctx.lang)),
                   [[(ctx.t("shop.get_gold"), "m:gold", "success")],
                    [(ctx.t("shop.cards"), "s:cat:c"), (ctx.t("shop.tables"), "s:cat:t")],
                    back_row(ctx)])


async def show_catalog(app: App, ctx: Ctx, kind: str) -> None:
    p = await app.store.get_player(ctx.user_id)
    if p is None:
        return
    title = ctx.t("shop.cards_title" if kind == "c" else "shop.tables_title", gold=p["gold"])
    await ctx.show(title, _catalog_buttons(ctx, p, kind))


async def show_gold(app: App, ctx: Ctx) -> None:
    """How to get gold: free ways first, Telegram Stars packs only if the owner enabled them."""
    p = await app.store.get_player(ctx.user_id)
    if p is None:
        return
    lines = [ctx.t("gold.title", gold=p["gold"]),
             ctx.t("gold.free", per_win=app.store.win_gold, daily=app.store.daily_gold)]
    rows: list = []
    if app.settings.stars_gold:
        lines.append(ctx.t("gold.stars"))
        for pack_id, pack in GOLD_PACKS.items():
            label = ctx.t("gold.pack", gold=pack["gold"], stars=pack["stars"])
            rows.append([(label + (" 🔥" if pack_id == BEST_PACK else ""), f"s:stars:{pack_id}",
                          "primary" if pack_id == BEST_PACK else "")])
    else:
        lines.append(ctx.t("gold.no_sale"))
    rows.append([(ctx.t("btn.back"), "m:shop")])
    await ctx.show("\n\n".join(lines), rows)


def _stars_payload(user_id: int, pack_id: str) -> str:
    return f"gold:{pack_id}:{user_id}"


def check_stars_payment(app: App, user_id: int, payload: str, currency: str, amount: int) -> str:
    """Validate a Stars payment before Telegram charges it. Returns '' if fine, else an i18n key."""
    if not app.settings.stars_gold:
        return "gold.sale_off"
    parts = payload.split(":")
    if len(parts) != 3 or parts[0] != "gold" or parts[1] not in GOLD_PACKS or parts[2] != str(user_id):
        return "error.outdated"
    if currency != "XTR" or amount != GOLD_PACKS[parts[1]]["stars"]:
        return "error.outdated"
    return ""


async def on_stars_paid(app: App, ctx: Ctx, payload: str, charge_id: str, currency: str, amount: int) -> None:
    """Credit gold after a successful Stars payment (Telegram may resend the update: idempotent)."""
    parts = payload.split(":")
    pack = GOLD_PACKS.get(parts[1]) if len(parts) == 3 and parts[0] == "gold" else None
    if pack is None or currency != "XTR" or amount != pack["stars"] or parts[2] != str(ctx.user_id):
        # Paid, but not for something we sell at this price: never keep the money silently.
        await app.store.record_error("stars", f"unexpected payment {ctx.user_id} {payload} {amount} {charge_id}")
        await ctx.reply(ctx.t("gold.paid_unknown"), [back_row(ctx)])
        return
    await app.store.credit_stars_gold(ctx.user_id, pack["gold"], charge_id)
    p = await app.store.get_player(ctx.user_id)
    await ctx.reply(ctx.t("gold.paid", gold=pack["gold"], total=p["gold"] if p else pack["gold"]),
                    [[(ctx.t("shop.title_btn"), "m:shop", "success")], back_row(ctx)])


async def on_shop(app: App, ctx: Ctx, parts: list[str]) -> None:
    # s:cat:<c|t>      -> list cards or tables
    # s:stars:<pack>   -> send a Telegram Stars invoice for a gold pack
    # s:<c|t>:<id>     -> equip if owned, otherwise confirm purchase
    # s:buy:<c|t>:<id> -> buy
    if len(parts) >= 3 and parts[1] == "cat" and parts[2] in ("c", "t"):
        await show_catalog(app, ctx, parts[2])
        return
    if len(parts) >= 3 and parts[1] == "stars":
        pack = GOLD_PACKS.get(parts[2])
        if not app.settings.stars_gold or pack is None or not ctx.private:
            await ctx.answer(ctx.t("gold.sale_off"), alert=True)
            return
        await ctx.answer()
        await ctx.invoice(ctx.t("gold.invoice_title", gold=pack["gold"]), ctx.t("gold.invoice_text"),
                          _stars_payload(ctx.user_id, parts[2]), pack["stars"])
        return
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
    if is_exclusive(full_kind, item_id) and item_id not in _owned(p, kind):
        await ctx.answer(ctx.t("shop.exclusive"), alert=True)  # awarded, never sold
        return
    name = skin_name(full_kind, item_id, ctx.lang)
    if item_id in _owned(p, kind):
        await app.store.equip_cosmetic(ctx.user_id, full_kind, item_id)
        await ctx.answer(ctx.t("shop.equipped", item=name))
        await show_catalog(app, ctx, kind)
        return
    price = catalog[item_id]["price"]
    if not buy:
        if p["gold"] < price:
            await ctx.show(ctx.t("shop.need_gold", item=name, price=price, gold=p["gold"], missing=price - p["gold"]),
                           [[(ctx.t("shop.get_gold"), "m:gold", "success")],
                            [(ctx.t("btn.back"), f"s:cat:{kind}"), (ctx.t("btn.menu"), "m:main")]])
            return
        await ctx.show(ctx.t("shop.confirm", item=name, price=price, gold=p["gold"]),
                       [[(ctx.t("btn.buy"), f"s:buy:{kind}:{item_id}", "success"), (ctx.t("btn.back"), f"s:cat:{kind}")]])
        return
    outcome = await app.store.buy_cosmetic(ctx.user_id, full_kind, item_id, price)
    if outcome == "no_gold":
        await ctx.answer(ctx.t("shop.no_gold", price=price, gold=p["gold"]), alert=True)
    else:
        await ctx.answer(ctx.t("shop.bought", item=name))
    await show_catalog(app, ctx, kind)


# ------------------------------------------------------------- settings
LANG_LABELS = {"ru": "🇷🇺 Русский", "en": "🇬🇧 English"}


def _lang_row(ctx: Ctx, suffix: str = "") -> list:
    return [((f"✅ {label}" if code == ctx.lang else label), f"l:{code}{suffix}") for code, label in LANG_LABELS.items()]


async def show_settings(app: App, ctx: Ctx) -> None:
    """Language, rules, help, support and privacy in one place instead of five main-menu buttons."""
    await ctx.show(ctx.t("settings.title"), [
        _lang_row(ctx, ":set"),
        [(ctx.t("menu.rules"), "m:rules"), (ctx.t("menu.help"), "m:help")],
        [(ctx.t("menu.support"), "m:support"), (ctx.t("menu.privacy"), "m:privacy")],
        back_row(ctx),
    ])


async def show_language(app: App, ctx: Ctx) -> None:
    await ctx.show(ctx.t("lang.choose"), [_lang_row(ctx, ":set"), back_row(ctx, "settings")])


async def on_language(app: App, ctx: Ctx, parts: list[str]) -> None:
    lang = parts[1] if len(parts) > 1 else ""
    if lang not in LANGS:
        await ctx.answer(ctx.t("error.outdated"))
        return
    await app.store.set_language(ctx.user_id, lang)
    ctx.lang = lang
    await ctx.answer(ctx.t("lang.saved"))
    if len(parts) > 2 and parts[2] == "set":
        await show_settings(app, ctx)  # chosen in Settings: stay there
    else:
        await show_main(app, ctx)  # chosen on the welcome screen: go to the menu


async def cmd_language(app: App, ctx: Ctx, args: list[str]) -> None:
    if args and args[0] in LANGS:
        await on_language(app, ctx, ["l", args[0]])
        return
    await show_language(app, ctx)


# ---------------------------------------------------------- static text
async def show_rules(app: App, ctx: Ctx) -> None:
    await ctx.show(ctx.t("rules.text", turn=app.settings.turn_seconds), [back_row(ctx, "settings")])


async def show_help(app: App, ctx: Ctx) -> None:
    await ctx.show(ctx.t("help.text", bot=app.bot_username), [back_row(ctx, "settings")])


async def show_privacy(app: App, ctx: Ctx) -> None:
    await ctx.show(ctx.t("privacy.text"), [back_row(ctx, "settings")])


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


async def cmd_settings(app: App, ctx: Ctx, args: list[str]) -> None:
    await show_settings(app, ctx)


async def cmd_paysupport(app: App, ctx: Ctx, args: list[str]) -> None:
    """Required by Telegram for bots that accept Stars: how to get help with a payment."""
    if not ctx.private:
        await ctx.reply(ctx.t("support.dm_only"),
                        [[(ctx.t("btn.open_dm"), f"url:https://t.me/{app.bot_username}?start=menu")]])
        return
    app.pending_input[ctx.user_id] = "issue"
    await ctx.show(ctx.t("paysupport.text"), [[(ctx.t("btn.cancel"), "m:cancel")]])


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
    "support": show_support, "privacy": show_privacy, "settings": show_settings, "gold": show_gold,
    "public": public.show_main, "topall": show_top_all, "invite": show_invite,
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
