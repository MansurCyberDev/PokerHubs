"""Admin panel. Admins can moderate and support players, but cannot see or influence cards.

Every state-changing action is written to ``admin_log``.
"""

from __future__ import annotations

import asyncio
import logging

from ...db.store import InsufficientChips
from ...i18n import t
from ...services.tables import UserError, esc
from ..context import App, Ctx, as_uint

log = logging.getLogger(__name__)
PAGE = 10


def _panel_buttons(ctx: Ctx) -> list:
    return [
        [(ctx.t("admin.btn.stats"), "a:stats"), (ctx.t("admin.btn.users"), "a:users:0")],
        [(ctx.t("admin.btn.tables"), "a:tables"), (ctx.t("admin.btn.issues"), "a:issues")],
        [(ctx.t("admin.btn.errors"), "a:errors"), (ctx.t("admin.btn.log"), "a:log")],
        [(ctx.t("admin.btn.audit"), "a:audit"), (ctx.t("admin.btn.legacy"), "a:legacy")],
        [(ctx.t("admin.btn.reports"), "a:reports")],
    ]


def _back(ctx: Ctx) -> list:
    return [(ctx.t("btn.back"), "a:panel")]


def _require_admin(ctx: Ctx) -> None:
    if not ctx.is_admin:
        raise UserError("admin.denied")


def _player_line(p: dict) -> str:
    name = esc(p.get("first_name") or "")
    user = f" @{esc(p['username'])}" if p.get("username") else ""
    return f"<code>{p['user_id']}</code> {name}{user} · {p['current_balance']} 💰"


async def cmd_admin(app: App, ctx: Ctx, args: list[str]) -> None:
    _require_admin(ctx)
    if not ctx.private:
        raise UserError("admin.dm_only")
    await ctx.show(ctx.t("admin.title"), _panel_buttons(ctx))


async def on_admin(app: App, ctx: Ctx, parts: list[str]) -> None:
    _require_admin(ctx)
    screen = parts[1] if len(parts) > 1 else "panel"
    store = app.store
    if screen == "panel":
        await ctx.show(ctx.t("admin.title"), _panel_buttons(ctx))
    elif screen == "stats":
        s = await store.stats()
        await ctx.show(ctx.t("admin.stats", **s), [_back(ctx)])
    elif screen == "users":
        page = min(as_uint(parts[2]) or 0, 10**6) if len(parts) > 2 else 0
        total = await store.count_players()
        rows = await store.list_players(page * PAGE, PAGE)
        lines = [ctx.t("admin.users_title", total=total, page=page + 1)] + [_player_line(p) for p in rows]
        nav = []
        if page > 0:
            nav.append(("⬅️", f"a:users:{page - 1}"))
        if (page + 1) * PAGE < total:
            nav.append(("➡️", f"a:users:{page + 1}"))
        lines.append(ctx.t("admin.users_hint"))
        await ctx.show("\n".join(lines), [nav, _back(ctx)] if nav else [_back(ctx)])
    elif screen == "tables":
        sessions = list(app.tables.sessions.values())
        lines = [ctx.t("admin.tables_title", n=len(sessions))]
        buttons = []
        for sess in sessions:
            lines.append(ctx.t("admin.table_line", id=sess.table_id, chat=sess.chat_id, status=sess.status,
                               players=len(sess.seats), hands=sess.hand_no, sb=sess.small_blind, bb=sess.big_blind))
            buttons.append([(ctx.t("admin.btn.stop_table", id=sess.table_id), f"a:stop:{sess.table_id}")])
        buttons.append(_back(ctx))
        await ctx.show("\n".join(lines), buttons)
    elif screen == "stop" and len(parts) > 2 and as_uint(parts[2]) is not None:
        await ctx.show(ctx.t("admin.stop_confirm", id=parts[2]),
                       [[(ctx.t("btn.confirm"), f"a:stopyes:{parts[2]}"), (ctx.t("btn.back"), "a:tables")]])
    elif screen == "stopyes" and len(parts) > 2 and as_uint(parts[2]) is not None:
        table_id = int(parts[2])
        await app.tables.end_table(table_id, ctx.user_id, is_admin=True)
        await store.admin_log(ctx.user_id, "stop_table", str(table_id))
        await ctx.show(ctx.t("admin.stopped", id=table_id), [_back(ctx)])
    elif screen == "issues":
        rows = await store.pending_issues(10)
        lines = [ctx.t("admin.issues_title", n=len(rows))]
        for r in rows:
            lines.append(f"#{r['id']} · {esc(r['first_name'] or '')} (<code>{r['user_id']}</code>): {esc((r['message'] or '')[:200])}")
        lines.append(ctx.t("admin.issues_hint"))
        await ctx.show("\n".join(lines), [_back(ctx)])
    elif screen == "errors":
        rows = await store.recent_errors(10)
        lines = [ctx.t("admin.errors_title")] + [
            f"• {esc(r['created_at'][:16])} {esc(r['source'])}: {esc((r['message'] or '')[:150])}" for r in rows
        ] if rows else [ctx.t("admin.errors_none")]
        await ctx.show("\n".join(lines), [_back(ctx)])
    elif screen == "log":
        rows = await store.recent_admin_log(15)
        lines = [ctx.t("admin.log_title")] + [
            f"• {esc(r['created_at'][:16])} <code>{r['admin_id']}</code> {esc(r['action'])} {esc(r['target'] or '')} {esc(r['details'] or '')}"
            for r in rows
        ]
        await ctx.show("\n".join(lines), [_back(ctx)])
    elif screen == "audit":
        audit = await store.chip_audit()
        s = await store.stats()
        verdict = ctx.t("admin.audit_ok") if audit["ok"] else ctx.t("admin.audit_bad")
        await ctx.show(ctx.t("admin.audit", verdict=verdict, negative=audit["negative_balances"],
                             negative_seats=audit["negative_seats"], seat_mismatch=audit["seat_mismatch"],
                             wallets=s["wallet_chips"], tables=s["table_chips"], mismatched=len(audit["mismatched"])),
                       [_back(ctx)])
    elif screen == "reports":
        rows = await store.open_reports(10)
        lines = [ctx.t("admin.reports_title", n=len(rows))]
        buttons = []
        for r in rows:
            # Moderators see who was reported and how many different players reported them;
            # the reported player never learns who reported them.
            lines.append(ctx.t("admin.report_line", id=r["id"], name=esc(r["reported_name"] or ""),
                               user=r["reported_id"], reason=ctx.t(f"public.reason.{r['reason']}"),
                               table=r["table_id"], hand=r["hand_no"] or "—", reporters=r["reporters"],
                               when=esc(r["created_at"][:16])))
            buttons.append([(ctx.t("admin.btn.report_dismiss", id=r["id"]), f"a:rd:{r['id']}"),
                            (ctx.t("admin.btn.report_restrict", id=r["id"]), f"a:rx:{r['id']}")])
        lines.append(ctx.t("admin.reports_hint"))
        buttons.append(_back(ctx))
        await ctx.show("\n".join(lines), buttons)
    elif screen in ("rd", "rx") and len(parts) > 2 and as_uint(parts[2]) is not None:
        report = await store.resolve_report(int(parts[2]), ctx.user_id, "dismissed" if screen == "rd" else "actioned")
        if report is None:
            raise UserError("admin.report_missing")
        if screen == "rx":
            await store.restrict_matchmaking(ctx.user_id, report["reported_id"], 24, f"report #{report['id']}")
            await _remove_from_public(app, report["reported_id"])
        await ctx.answer(ctx.t("admin.report_done", id=report["id"]))
        await on_admin(app, ctx, ["a", "reports"])
    elif screen == "legacy":
        summary = await store.legacy_payments_summary()
        lines = [ctx.t("admin.legacy_title")] + [
            ctx.t("admin.legacy_line", status=esc(k), count=v["count"], kzt=v["kzt"]) for k, v in summary.items()
        ]
        await ctx.show("\n".join(lines), [_back(ctx)])
    elif screen == "bc" and len(parts) > 2:
        text = app.pending_broadcast.pop(ctx.user_id, None)
        if parts[2] != "yes" or text is None:
            await ctx.show(ctx.t("admin.broadcast_cancelled"), [_back(ctx)])
            return
        await store.admin_log(ctx.user_id, "broadcast", "", text[:200])
        await ctx.show(ctx.t("admin.broadcast_started"), [_back(ctx)])
        asyncio.create_task(_broadcast(app, ctx.user_id, ctx.lang, text))
    else:
        raise UserError("error.outdated")


async def _broadcast(app: App, admin_id: int, lang: str, text: str) -> None:
    sent = failed = 0
    for uid in await app.store.all_user_ids():
        ok = await app.notifier.send(uid, text)
        if ok is None:
            failed += 1
        else:
            sent += 1
        await asyncio.sleep(0.05)  # stay well below Telegram's 30 msg/s limit
    await app.notifier.send(admin_id, t(lang, "admin.broadcast_done", sent=sent, failed=failed))


# ------------------------------------------------------------- commands
def _int_arg(args: list[str], i: int) -> int:
    try:
        value = int(args[i])
    except (IndexError, ValueError):
        raise UserError("admin.usage")
    if abs(value) >= 2**62:  # would not fit an SQLite integer
        raise UserError("admin.usage")
    return value


async def cmd_find(app: App, ctx: Ctx, args: list[str]) -> None:
    _require_admin(ctx)
    if not args:
        raise UserError("admin.usage")
    rows = await app.store.find_player(" ".join(args))
    lines = [ctx.t("admin.found", n=len(rows))]
    for p in rows:
        banned = " ⛔" if await app.store.is_banned(p["user_id"]) else ""
        lines.append(_player_line(p) + banned)
    await ctx.reply("\n".join(lines))


async def cmd_user(app: App, ctx: Ctx, args: list[str]) -> None:
    _require_admin(ctx)
    uid = _int_arg(args, 0)
    p = await app.store.get_player(uid)
    if p is None:
        raise UserError("admin.no_user")
    banned = await app.store.is_banned(uid)
    seat = app.tables.session_for_user(uid)
    await ctx.reply(ctx.t("admin.user_card", line=_player_line(p), gold=p["gold"], played=p["games_played"],
                          won=p["games_won"], banned=ctx.t("admin.yes") if banned else ctx.t("admin.no"),
                          table=seat.table_id if seat else "—", created=(p.get("created_at") or "")[:10]))


async def cmd_ban(app: App, ctx: Ctx, args: list[str]) -> None:
    _require_admin(ctx)
    uid = _int_arg(args, 0)
    if uid in app.settings.admin_ids:
        raise UserError("admin.cannot_ban_admin")
    reason = " ".join(args[1:]) or "-"
    done = await app.store.ban(uid, reason, ctx.user_id)
    if app.tables.session_for_user(uid):
        try:
            await app.tables.leave(uid)
        except UserError:
            pass
    await ctx.reply(ctx.t("admin.banned" if done else "admin.already_banned", id=uid))


async def cmd_unban(app: App, ctx: Ctx, args: list[str]) -> None:
    _require_admin(ctx)
    uid = _int_arg(args, 0)
    done = await app.store.unban(uid, ctx.user_id)
    await ctx.reply(ctx.t("admin.unbanned" if done else "admin.not_banned", id=uid))


async def cmd_grant(app: App, ctx: Ctx, args: list[str]) -> None:
    """/grant <user_id> <amount> <reason> — audited support correction (may be negative)."""
    _require_admin(ctx)
    uid, amount = _int_arg(args, 0), _int_arg(args, 1)
    reason = " ".join(args[2:]).strip()
    if not reason or amount == 0 or abs(amount) > 1_000_000:
        raise UserError("admin.usage")
    if await app.store.get_player(uid) is None:
        raise UserError("admin.no_user")
    try:
        balance = await app.store.admin_grant_chips(ctx.user_id, uid, amount, reason)
    except InsufficientChips:
        raise UserError("admin.grant_negative")
    await ctx.reply(ctx.t("admin.granted", id=uid, amount=f"{amount:+d}", balance=balance))


async def cmd_reply(app: App, ctx: Ctx, args: list[str]) -> None:
    _require_admin(ctx)
    issue_id = _int_arg(args, 0)
    text = " ".join(args[1:]).strip()
    if not text:
        raise UserError("admin.usage")
    issue = await app.store.reply_issue(issue_id, ctx.user_id, text)
    if issue is None:
        raise UserError("admin.issue_missing")
    ulang = await app.store.get_language(issue["user_id"])
    delivered = await app.notifier.send(issue["user_id"], t(ulang, "support.answer", id=issue_id, text=esc(text)))
    await ctx.reply(ctx.t("admin.replied", id=issue_id) + ("" if delivered else " " + ctx.t("admin.not_delivered")))


async def cmd_broadcast(app: App, ctx: Ctx, args: list[str]) -> None:
    _require_admin(ctx)
    text = " ".join(args).strip()
    if not text:
        raise UserError("admin.usage")
    app.pending_broadcast[ctx.user_id] = esc(text)
    n = await app.store.count_players()
    await ctx.reply(ctx.t("admin.broadcast_confirm", n=n, text=esc(text)),
                    [[(ctx.t("btn.confirm"), "a:bc:yes"), (ctx.t("btn.cancel"), "a:bc:no")]])


async def _remove_from_public(app: App, user_id: int) -> None:
    """A matchmaking restriction also ends a current public wait or seat (stack returned as usual)."""
    await app.store.cancel_queue(user_id, "cancelled", "restricted")
    session = app.tables.session_for_user(user_id)
    if session is not None and session.public:
        try:
            await app.tables.leave(user_id)
        except UserError:
            pass


async def cmd_restrict(app: App, ctx: Ctx, args: list[str]) -> None:
    """/restrict <user_id> <hours> <reason> — keep a player out of public tables only (not a ban)."""
    _require_admin(ctx)
    uid, hours = _int_arg(args, 0), _int_arg(args, 1)
    reason = " ".join(args[2:]).strip()
    if not reason or not 1 <= hours <= 24 * 365:
        raise UserError("admin.usage")
    if await app.store.get_player(uid) is None:
        raise UserError("admin.no_user")
    if uid in app.settings.admin_ids:
        raise UserError("admin.cannot_ban_admin")
    until = await app.store.restrict_matchmaking(ctx.user_id, uid, hours, reason)
    await _remove_from_public(app, uid)
    await ctx.reply(ctx.t("admin.restricted", id=uid, until=until[:16].replace("T", " ")))


async def cmd_unrestrict(app: App, ctx: Ctx, args: list[str]) -> None:
    _require_admin(ctx)
    uid = _int_arg(args, 0)
    done = await app.store.lift_restriction(ctx.user_id, uid)
    await ctx.reply(ctx.t("admin.unrestricted" if done else "admin.not_restricted", id=uid))


async def cmd_stoptable(app: App, ctx: Ctx, args: list[str]) -> None:
    _require_admin(ctx)
    table_id = _int_arg(args, 0)
    await app.tables.end_table(table_id, ctx.user_id, is_admin=True)
    await app.store.admin_log(ctx.user_id, "stop_table", str(table_id))
    await ctx.reply(ctx.t("admin.stopped", id=table_id))
