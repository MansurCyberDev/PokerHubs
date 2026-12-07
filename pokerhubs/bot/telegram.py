"""python-telegram-bot glue: turns updates into :class:`Ctx` and sends messages."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice, LinkPreviewOptions, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError
from telegram.ext import (
    AIORateLimiter,
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    PreCheckoutQueryHandler,
    filters,
)

from ..config import Settings
from ..db.database import Database
from ..db.store import Store
from ..i18n import t
from ..rendering import images
from ..services.notifier import Buttons
from ..services.public import PublicTables
from ..services.rewards import Rewards
from ..services.tables import TableManager
from .context import App, Ctx
from .handlers import menu
from .health import HealthServer
from .router import COMMANDS, PUBLIC_COMMANDS, dispatch_callback, dispatch_command, dispatch_private_text

log = logging.getLogger(__name__)
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
BUTTON_STYLES = frozenset({"primary", "success", "danger"})


def markup(buttons: Buttons | None) -> InlineKeyboardMarkup | None:
    if not buttons:
        return None
    rows = []
    for row in buttons:
        out = []
        for button in row:
            label, data = button[0], button[1]
            style = button[2] if len(button) > 2 else ""
            # Bot API 9.4 "style" is newer than PTB 22.2, so it travels as an extra API field.
            extra = {"style": style} if style in BUTTON_STYLES else None
            if data.startswith("url:"):
                out.append(InlineKeyboardButton(label, url=data[4:], api_kwargs=extra))
            else:
                out.append(InlineKeyboardButton(label, callback_data=data[:64], api_kwargs=extra))
        if out:
            rows.append(out)
    return InlineKeyboardMarkup(rows) if rows else None


class TelegramNotifier:
    """Notifier port backed by the Bot API. Never raises on delivery problems."""

    def __init__(self, bot: Any):
        self.bot = bot

    async def _call(self, fn, *args: Any, **kwargs: Any) -> Any:
        for attempt in range(3):
            try:
                return await fn(*args, **kwargs)
            except RetryAfter as exc:  # AIORateLimiter retries too; this is a last resort
                wait = exc.retry_after  # int today, timedelta in a future PTB major version
                seconds = wait.total_seconds() if hasattr(wait, "total_seconds") else float(wait)
                await asyncio.sleep(min(seconds, 60) + 0.5)
            except Forbidden:
                return None  # user blocked the bot or never opened the DM
            except NetworkError as exc:
                if isinstance(exc, BadRequest):
                    raise
                log.warning("telegram network error (attempt %d): %s", attempt + 1, exc)
                await asyncio.sleep(1 + attempt)
        return None

    async def send(self, chat_id: int, text: str, buttons: Buttons | None = None) -> int | None:
        try:
            msg = await self._call(self.bot.send_message, chat_id, text, parse_mode=ParseMode.HTML,
                                   reply_markup=markup(buttons), link_preview_options=NO_PREVIEW)
        except BadRequest as exc:
            log.warning("send to %s failed: %s", chat_id, exc)
            return None
        return msg.message_id if msg else None

    async def edit(self, chat_id: int, message_id: int, text: str, buttons: Buttons | None = None) -> bool:
        try:
            res = await self._call(self.bot.edit_message_text, text, chat_id=chat_id, message_id=message_id,
                                   parse_mode=ParseMode.HTML, reply_markup=markup(buttons),
                                   link_preview_options=NO_PREVIEW)
        except BadRequest as exc:
            if "not modified" in str(exc).lower():
                return True
            return False  # message too old / deleted / is a photo: caller sends a new one
        return res is not None

    async def send_photo(self, chat_id: int, image: bytes, caption: str = "",
                         buttons: Buttons | None = None) -> int | None:
        try:
            msg = await self._call(self.bot.send_photo, chat_id, photo=image, caption=caption[:1024],
                                   parse_mode=ParseMode.HTML, reply_markup=markup(buttons))
        except BadRequest as exc:
            log.warning("photo to %s failed: %s", chat_id, exc)
            return None
        return msg.message_id if msg else None

    async def send_invoice(self, chat_id: int, title: str, description: str, payload: str, stars: int) -> None:
        """Digital goods inside Telegram are paid in Stars: currency XTR and an empty provider token."""
        try:
            await self._call(self.bot.send_invoice, chat_id, title=title[:32], description=description[:255],
                             payload=payload, provider_token="", currency="XTR",
                             prices=[LabeledPrice(title[:32], stars)])
        except BadRequest as exc:
            log.warning("invoice to %s failed: %s", chat_id, exc)

    async def delete(self, chat_id: int, message_id: int) -> None:
        try:
            await self._call(self.bot.delete_message, chat_id, message_id)
        except TelegramError:
            pass


class UpdateResponder:
    """Responder for one update. Answers a callback at most once."""

    def __init__(self, app: App, update: Update):
        self.app = app
        self.update = update
        self._answered = False

    @property
    def _chat_id(self) -> int:
        chat = self.update.effective_chat
        if chat is not None:
            return chat.id
        user = self.update.effective_user
        assert user is not None
        return user.id

    async def reply(self, text: str, buttons: Buttons | None = None) -> int | None:
        return await self.app.notifier.send(self._chat_id, text, buttons)

    async def edit(self, text: str, buttons: Buttons | None = None) -> None:
        query = self.update.callback_query
        if query and query.message:
            if getattr(query.message, "photo", None):
                await self.app.notifier.delete(query.message.chat.id, query.message.message_id)
            elif await self.app.notifier.edit(query.message.chat.id, query.message.message_id, text, buttons):
                return
        await self.reply(text, buttons)

    async def show_photo(self, image: bytes, caption: str = "", buttons: Buttons | None = None) -> int | None:
        query = self.update.callback_query
        if query and query.message:
            await self.app.notifier.delete(query.message.chat.id, query.message.message_id)
        return await self.app.notifier.send_photo(self._chat_id, image, caption, buttons)

    async def answer(self, text: str = "", alert: bool = False) -> None:
        query = self.update.callback_query
        if query is None or self._answered:
            return
        self._answered = True
        try:
            await query.answer(text[:200] or None, show_alert=alert)
        except TelegramError as exc:  # too old query etc. — harmless
            log.debug("answer failed: %s", exc)

    async def invoice(self, title: str, description: str, payload: str, stars: int) -> None:
        await self.app.notifier.send_invoice(self._chat_id, title, description, payload, stars)  # type: ignore[attr-defined]


def build_ctx(app: App, update: Update) -> Ctx | None:
    user = update.effective_user
    chat = update.effective_chat
    if user is None or chat is None or user.is_bot:
        return None
    return Ctx(
        user_id=user.id, username=user.username or "", first_name=user.first_name or "",
        chat_id=chat.id, chat_type=chat.type, chat_title=chat.title or "", lang="ru",
        is_admin=app.settings.is_admin(user.id), responder=UpdateResponder(app, update),
        is_callback=update.callback_query is not None,
    )


def _app(context: ContextTypes.DEFAULT_TYPE) -> App:
    return context.application.bot_data["app"]


async def on_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app = _app(context)
    msg = update.effective_message
    ctx = build_ctx(app, update)
    if ctx is None or msg is None or not msg.text:
        return
    head = msg.text.split()[0][1:]
    name, _, target = head.partition("@")
    if target and app.bot_username and target.lower() != app.bot_username.lower():
        return  # command addressed to another bot in the group
    await dispatch_command(app, ctx, name.lower(), list(context.args or []))


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app = _app(context)
    ctx = build_ctx(app, update)
    if ctx is None:
        return
    query = update.callback_query
    await dispatch_callback(app, ctx, (query.data if query else "") or "")


async def on_private_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app = _app(context)
    ctx = build_ctx(app, update)
    msg = update.effective_message
    if ctx is None or msg is None or not msg.text:
        return
    await dispatch_private_text(app, ctx, msg.text)


async def on_pre_checkout(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Telegram asks us to confirm a Stars payment before charging; we have 10 seconds."""
    app = _app(context)
    query = update.pre_checkout_query
    if query is None:
        return
    lang = "en" if (query.from_user.language_code or "").startswith("en") else "ru"
    try:
        player = await app.store.get_player(query.from_user.id)
        lang = player["language"] if player and player["language"] in ("ru", "en") else lang
        problem = menu.check_stars_payment(app, query.from_user.id, query.invoice_payload, query.currency,
                                           query.total_amount)
    except Exception:
        log.exception("pre-checkout failed")
        problem = "error.unknown"
    if problem:
        await query.answer(ok=False, error_message=t(lang, problem))
    else:
        await query.answer(ok=True)


async def on_successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    app = _app(context)
    ctx = build_ctx(app, update)
    msg = update.effective_message
    if ctx is None or msg is None or msg.successful_payment is None:
        return
    pay = msg.successful_payment
    player = await app.store.ensure_player(ctx.user_id, ctx.username, ctx.first_name)
    ctx.lang = player["language"] if player["language"] in ("ru", "en") else "ru"
    try:
        await menu.on_stars_paid(app, ctx, pay.invoice_payload, pay.telegram_payment_charge_id,
                                 pay.currency, pay.total_amount)
    except Exception as exc:  # the money is taken: make sure an admin sees it
        log.exception("stars payment not credited: %s", pay.telegram_payment_charge_id)
        await app.store.record_error("stars", f"{ctx.user_id} {pay.telegram_payment_charge_id}: {exc}")
        await ctx.reply(t(ctx.lang, "error.unknown"))


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("unhandled telegram error", exc_info=context.error)
    app: App | None = context.application.bot_data.get("app")
    if app is not None:
        try:
            await app.store.record_error("telegram", f"{type(context.error).__name__}: {context.error}")
        except Exception:
            log.exception("could not record error")


async def render(kind: str, **kwargs: Any) -> bytes | None:
    """Pillow rendering runs in a worker thread so it never blocks the event loop."""
    if kind == "table":
        return await asyncio.to_thread(images.render_table, **kwargs)
    return await asyncio.to_thread(images.render_hand, **kwargs)


def build_application(settings: Settings) -> Application:
    async def post_init(application: Application) -> None:
        db = await Database(settings.db_path).connect()
        store = Store(db, starting_balance=settings.starting_balance, daily_bonus=settings.daily_bonus,
                      daily_gold=settings.daily_gold)
        notifier = TelegramNotifier(application.bot)
        me = await application.bot.get_me()
        tables = TableManager(store, notifier, settings, bot_username=me.username or "", render=render)
        app = App(settings=settings, store=store, tables=tables, notifier=notifier, bot_username=me.username or "")
        application.bot_data["app"] = app
        application.bot_data["db"] = db
        public = PublicTables(tables, store, notifier, settings)
        if settings.referrals or settings.monthly_top:
            app.rewards = Rewards(store, notifier, settings, manager=tables)
        recovered = await tables.recover()
        if recovered:
            log.warning("recovered %d interrupted table(s) after restart; stacks refunded", len(recovered))
        reset = await public.recover()
        if reset:
            log.warning("ended %d public wait(s) left from before the restart", reset)
        public.start()
        if app.rewards is not None:
            app.rewards.start()
        try:
            for lang in ("ru", "en"):
                await application.bot.set_my_commands(
                    [BotCommand(c, t(lang, f"cmd.{c}")) for c in PUBLIC_COMMANDS],
                    language_code=None if lang == "ru" else lang,
                )
        except TelegramError as exc:
            log.warning("set_my_commands failed: %s", exc)
        if settings.health_port:
            async def probe() -> dict:
                await store.db.scalar("SELECT 1")
                return {"ok": True, "tables": len(tables.sessions), **public.stats()}

            health = HealthServer(probe, port=settings.health_port)
            try:
                await health.start()
                application.bot_data["health"] = health
            except OSError as exc:
                log.error("health endpoint disabled: %s", exc)
        log.info("bot @%s ready", me.username)

    async def post_shutdown(application: Application) -> None:
        app: App | None = application.bot_data.get("app")
        if app is not None:
            if app.tables.public is not None:
                await app.tables.public.stop()
            if app.rewards is not None:
                await app.rewards.stop()
            await app.tables.shutdown()
        health: HealthServer | None = application.bot_data.get("health")
        if health is not None:
            await health.stop()
        db: Database | None = application.bot_data.get("db")
        if db is not None:
            await db.close()
        log.info("shutdown complete")

    application = (
        ApplicationBuilder()
        .token(settings.token)
        .rate_limiter(AIORateLimiter(max_retries=3))
        .concurrent_updates(True)
        .post_init(post_init)
        .post_stop(post_shutdown)
        .build()
    )
    application.add_handler(CommandHandler(list(COMMANDS), on_command))
    application.add_handler(CallbackQueryHandler(on_callback))
    application.add_handler(PreCheckoutQueryHandler(on_pre_checkout))
    application.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, on_successful_payment))
    application.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND, on_private_text))
    application.add_error_handler(on_error)
    return application
