"""Public tables in private messages: 18+ notice, language lobbies, quick seat, queue, reports.

Callback data (all validated server-side, all private-chat only):

    p:main                      entry: 18+ notice (first time) or lobby choice
    p:ok                        accept the notice (stored with its version)
    p:l:<ru|en>                 lobby screen
    p:q:<ru|en>:<stake>         quick seat
    p:cancel                    stop waiting (no balance change)
    p:leave                     stand up from the public table (or stop waiting)
    p:state                     re-send my cards / turn buttons
    p:rep:<table>               report: choose an opponent
    p:rr:<seat>                 report: choose a reason
    p:rs:<seat>:<reason>        report: submit
"""

from __future__ import annotations

from urllib.parse import quote

from ...services.public import CONSENT_VERSION, LOBBIES, REPORT_REASONS, STAKES, PublicTables
from ...services.tables import UserError
from ..context import App, Ctx, as_uint

LOBBY_LABELS = {"ru": "🇷🇺 Русское лобби", "en": "🇬🇧 English lobby"}


def service(app: App) -> PublicTables:
    svc = app.tables.public
    if svc is None:  # created in post_init; tests and tools may build it lazily
        svc = PublicTables(app.tables, app.store, app.notifier, app.settings)
    return svc


def invite_url(app: App, ctx: Ctx) -> str:
    link = f"https://t.me/{app.bot_username}?start=public"
    return f"url:https://t.me/share/url?url={quote(link, safe='')}&text={quote(ctx.t('public.invite_text'), safe='')}"


def _back(ctx: Ctx, parent: str = "p:main") -> list:
    return [(ctx.t("btn.back"), parent), (ctx.t("btn.menu"), "m:main")]


async def show_main(app: App, ctx: Ctx) -> None:
    if not app.settings.public_tables:
        await ctx.show(ctx.t("public.disabled"), [[(ctx.t("btn.menu"), "m:main")]])
        return
    if not ctx.private:
        await ctx.reply(ctx.t("public.dm_only"),
                        [[(ctx.t("btn.open_dm"), f"url:https://t.me/{app.bot_username}?start=public")]])
        return
    if not await app.store.has_consent(ctx.user_id, CONSENT_VERSION):
        await ctx.show(ctx.t("public.consent", turn=app.settings.turn_seconds),
                       [[(ctx.t("public.btn.accept"), "p:ok", "success")], [(ctx.t("btn.menu"), "m:main")]])
        return
    rows = [[(("✅ " if code == ctx.lang else "") + LOBBY_LABELS[code], f"p:l:{code}")] for code in LOBBIES]
    rows.append([(ctx.t("btn.menu"), "m:main")])
    await ctx.show(ctx.t("public.choose_lobby"), rows)


async def show_lobby(app: App, ctx: Ctx, lobby: str) -> None:
    svc = service(app)
    await svc.check_access(ctx.user_id)
    player = await app.store.get_player(ctx.user_id)
    balance = player["current_balance"] if player else 0
    views = await svc.lobby_view(lobby, balance)
    lines = [ctx.t("public.lobby_title", lobby=LOBBY_LABELS[lobby]), ctx.t("public.lobby_note", balance=balance), ""]
    for v in views:
        lines.append(ctx.t("public.stake_line", sb=v.small_blind, bb=v.big_blind, min=v.min_buyin, max=v.max_buyin))
        if v.tables:
            lines.append(ctx.t("public.stake_tables", tables=v.tables, seated=v.seated, seats=v.seats, waiting=v.waiting))
        elif v.waiting:
            lines.append(ctx.t("public.stake_waiting", waiting=v.waiting))
        else:
            lines.append(ctx.t("public.stake_empty"))
    if not any(v.tables or v.waiting for v in views):
        lines += ["", ctx.t("public.nobody_yet")]

    rows: list = []
    session = app.tables.session_for_user(ctx.user_id)
    entry = await app.store.waiting_entry(ctx.user_id)
    if session is not None and session.public:
        lines += ["", ctx.t("public.you_seated", no=session.table_id, stack=session.seats[ctx.user_id].stack)]
        rows.append([(ctx.t("public.btn.state"), "p:state"), (ctx.t("public.btn.leave"), "p:leave")])
    elif session is not None:
        lines += ["", ctx.t("public.you_in_group")]
    elif entry is not None:
        sb, bb = STAKES.get(entry["stake"], (0, 0))
        lines += ["", ctx.t("public.you_waiting", sb=sb, bb=bb, minutes=app.settings.public_queue_seconds // 60)]
        rows.append([(ctx.t("public.btn.cancel"), "p:cancel", "danger")])
    else:
        for v in views:
            if v.buyin:
                label = ctx.t("public.btn.quick", sb=v.small_blind, bb=v.big_blind, buyin=v.buyin)
                rows.append([(label, f"p:q:{lobby}:{v.code}", "success" if v.tables or v.waiting else "")])
            else:
                rows.append([(ctx.t("public.btn.quick_locked", sb=v.small_blind, bb=v.big_blind), f"p:q:{lobby}:{v.code}")])
    rows.append([(ctx.t("public.btn.refresh"), f"p:l:{lobby}"), (ctx.t("public.btn.invite"), invite_url(app, ctx))])
    rows.append(_back(ctx))
    await ctx.show("\n".join(lines), rows)


async def quick_seat(app: App, ctx: Ctx, lobby: str, stake: str) -> None:
    outcome, value = await service(app).quick_seat(ctx.user, lobby, stake)
    if outcome == "seated":
        await ctx.answer(ctx.t("public.seated_toast"))
        await ctx.show(ctx.t("public.seated", no=value),
                       [[(ctx.t("public.btn.state"), "p:state"), (ctx.t("public.btn.leave"), "p:leave")]])
        return
    await ctx.answer(ctx.t("public.queued_toast"))
    sb, bb = STAKES[stake]
    await ctx.show(ctx.t("public.queued", sb=sb, bb=bb, n=value, minutes=app.settings.public_queue_seconds // 60),
                   [[(ctx.t("public.btn.cancel"), "p:cancel", "danger")],
                    [(ctx.t("public.btn.refresh"), f"p:l:{lobby}"), (ctx.t("public.btn.invite"), invite_url(app, ctx))]])


async def leave(app: App, ctx: Ctx) -> None:
    session = app.tables.session_for_user(ctx.user_id)
    if session is not None and session.public:
        outcome = await app.tables.leave(ctx.user_id)
        await ctx.answer(ctx.t("table.leave_after_hand") if outcome == "after_hand" else ctx.t("table.left_toast"),
                         alert=outcome == "after_hand")
        return
    if session is not None:
        raise UserError("public.you_in_group")
    if await service(app).cancel(ctx.user_id):
        await ctx.show(ctx.t("public.cancelled"), [[(ctx.t("public.btn.lobby_again"), "p:main")], [(ctx.t("btn.menu"), "m:main")]])
        return
    raise UserError("public.not_in_public")


async def report_choose(app: App, ctx: Ctx, table_id: int) -> None:
    targets = await service(app).report_targets(ctx.user_id, table_id)
    if not targets:
        raise UserError("public.report_nobody")
    rows = [[((r["first_name"] or "?")[:24], f"p:rr:{r['seat_id']}")] for r in targets]  # button text: no HTML
    rows.append([(ctx.t("btn.cancel"), "p:x")])
    await ctx.reply(ctx.t("public.report_who"), rows)


async def report_reason(app: App, ctx: Ctx, seat_id: int) -> None:
    rows = [[(ctx.t(f"public.reason.{r}"), f"p:rs:{seat_id}:{r}")] for r in REPORT_REASONS]
    rows.append([(ctx.t("btn.cancel"), "p:x")])
    await ctx.show(ctx.t("public.report_why"), rows)


async def report_submit(app: App, ctx: Ctx, seat_id: int, reason: str) -> None:
    report = await service(app).report(ctx.user_id, seat_id, reason)
    await ctx.show(ctx.t("public.report_sent"))
    # Moderators get a pointer, not the reporter's identity; details are in /admin → Reports.
    for admin_id in app.settings.admin_ids:
        await app.notifier.send(admin_id, f"⚠️ report #{report['id']} · {report['reason']} · table #{report['table_id']}"
                                          " · /admin")


async def cmd_public(app: App, ctx: Ctx, args: list[str]) -> None:
    await show_main(app, ctx)


async def on_public(app: App, ctx: Ctx, parts: list[str]) -> None:
    cmd = parts[1] if len(parts) > 1 else "main"
    if not ctx.private:
        raise UserError("public.dm_only")
    if cmd == "main":
        await show_main(app, ctx)
    elif cmd == "ok":
        if not app.settings.public_tables:
            raise UserError("public.disabled")
        await app.store.give_consent(ctx.user_id, CONSENT_VERSION)
        await ctx.answer(ctx.t("public.consent_saved"))
        await show_main(app, ctx)
    elif cmd == "l" and len(parts) == 3 and parts[2] in LOBBIES:
        await show_lobby(app, ctx, parts[2])
    elif cmd == "q" and len(parts) == 4 and parts[2] in LOBBIES and parts[3] in STAKES:
        await quick_seat(app, ctx, parts[2], parts[3])
    elif cmd == "cancel":
        if await service(app).cancel(ctx.user_id):
            await ctx.show(ctx.t("public.cancelled"), [[(ctx.t("public.btn.lobby_again"), "p:main")]])
        else:
            raise UserError("public.not_waiting")
    elif cmd == "leave":
        await leave(app, ctx)
    elif cmd == "state":
        if not await app.tables.show_state(ctx.user_id):
            raise UserError("table.not_seated")
    elif cmd == "rep" and len(parts) == 3 and as_uint(parts[2]) is not None:
        await report_choose(app, ctx, int(parts[2]))
    elif cmd == "rr" and len(parts) == 3 and as_uint(parts[2]) is not None:
        await report_reason(app, ctx, int(parts[2]))
    elif cmd == "rs" and len(parts) == 4 and as_uint(parts[2]) is not None and parts[3] in REPORT_REASONS:
        await report_submit(app, ctx, int(parts[2]), parts[3])
    elif cmd == "x":
        await ctx.show(ctx.t("public.report_cancelled"))
    else:
        raise UserError("error.outdated")
