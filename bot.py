import asyncio
import logging
import os
import math
import re
from collections import OrderedDict
from contextlib import AsyncExitStack
from tariffs import SUBSCRIPTION_DAYS, TARIFFS, matches_upgrade_order, paid_tariff, upgrade_price
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic, time
from urllib.parse import urlencode

import aiosqlite

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.exceptions import TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.filters.command import CommandObject
from aiogram.types import Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardMarkup, InlineKeyboardButton

from database import (
    CONFIGURED_DB_PATH, DB_NAME, init_db, get_subscription, save_subscription, upgrade_subscription_devices,
    profile_was_removed,
    save_payment, get_payment, get_pending_payments, update_payment_status, confirm_payment,
    claim_payment_issuance, finish_payment_issuance, fail_payment_issuance,
    claim_trial, cancel_trial_claim, expiry_target, register_referral, referral_counts,
    pending_referrals, finish_referral, due_notices, record_notice, referral_code, lookup_referral_code
)
from h1_client import (
    H1APIError, H1NotFound, H1_INBOUND_ID, create_vpn_client, get_client,
    get_inbounds, update_client_device_limit, update_client_expiry
)
from platega_client import MERCHANT_ID, PlategaAPIError, create_payment, get_transaction, is_configured as platega_is_configured
from ops.backfill_trial_cohort import run_configured as run_trial_backfill
from ops.sqlite_backup import backup_daily
from ops.cleanup_audit import classify
from ops.health import serve_health
from ops.profile_cleanup import cleanup_expired_profiles, cleanup_incomplete
from lte import (
    Config as LTEConfig,
    admin_report as lte_admin_report,
    monitor_once as check_lte,
    subscription_lines as lte_subscription_lines,
)
import refunds
from vpn_provider import ProviderRouter
from xui_store import init_xui_store
import trial_campaign

PROVIDER = None  # Configured only after the database is initialized.

BOT_TOKEN = os.getenv("BOT_TOKEN")

PAYMENT_CHECK_INTERVAL = max(10, int(os.getenv("PAYMENT_CHECK_INTERVAL", "20")))
SUPPORT_URL = "https://t.me/vozduh_vpn_support"
PRIVACY_URL = "https://telegra.ph/Politika-konfidencialnosti-10-17-72"
OFFER_URL = "https://telegra.ph/Polzovatelskoe-soglashenie-10-17-42"

# Единый источник правды по тарифам
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
dp = Dispatcher()
subscription_locks = [asyncio.Lock() for _ in range(64)]
TRIAL_TARIFF = "Пробный (3 дня)"
POLAND_AVAILABLE = os.getenv("VPN_POLAND_AVAILABLE", "") == "1"
TRIAL_CAMPAIGN_ENABLED = os.getenv("TRIAL_CAMPAIGN_ENABLED") == "1"
try:
    LTE_CONFIG = LTEConfig.from_env()
except (KeyError, ValueError) as exc:
    logger.error("Фоновая сверка LTE отключена: %s", type(exc).__name__)
    LTE_CONFIG = None


class PaymentCallbackLimit(BaseMiddleware):
    def __init__(self):
        self.last_request = OrderedDict()

    async def __call__(self, handler, event, data):
        callback = event.data or ""
        if callback not in TARIFFS and not callback.startswith(("upg:", "paycheck:")):
            return await handler(event, data)
        checking = callback.startswith("paycheck:")
        key = (event.from_user.id, checking)
        now = monotonic()
        if now - self.last_request.get(key, float("-inf")) < (2 if checking else 8):
            return await event.answer("Подожди несколько секунд и попробуй снова.")
        self.last_request[key] = now
        self.last_request.move_to_end(key)
        if len(self.last_request) > 4096:
            self.last_request.popitem(last=False)
        if checking:
            return await handler(event, data)
        async with subscription_locks[event.from_user.id % len(subscription_locks)]:
            if await cleanup_incomplete(Path(DB_NAME), event.from_user.id):
                return await event.answer("VPN-профиль обновляется. Попробуй оформить заказ позже.", show_alert=True)
            return await handler(event, data)


dp.callback_query.outer_middleware(PaymentCallbackLimit())


@dp.errors()
async def log_update_error(event):
    logger.error("Ошибка обработки обновления Telegram: %s", type(event.exception).__name__)
    return True


@dp.message(Command("lte"), F.chat.type == "private")
async def show_lte_admin_report(message: Message):
    if PROVIDER and PROVIDER.config:
        return
    admin = os.getenv("LTE_ADMIN_CHAT_ID", "").strip()
    if message.from_user is None or str(message.from_user.id) != admin or str(message.chat.id) != admin:
        return
    try:
        report = await lte_admin_report(DB_NAME, now=int(time()), config=LTE_CONFIG)
    except Exception as exc:
        logger.warning("Не удалось прочитать сводку LTE: %s", type(exc).__name__)
        report = "Сводка LTE временно недоступна."
    await message.answer(report)


@dp.message(Command("trial_stats"), F.chat.type == "private")
async def show_trial_stats(message: Message):
    admin = os.getenv("LTE_ADMIN_CHAT_ID", "").strip()
    if message.from_user is None or str(message.from_user.id) != admin or str(message.chat.id) != admin:
        return
    participants, activations, buyers = await trial_campaign.stats(DB_NAME)
    audience, opted_out, sent, blocked, unconfirmed = await trial_campaign.mail_stats(DB_NAME)
    conversion = f"{buyers / activations:.1%}" if activations else "—"
    await message.answer(
        f"Участников: {participants}\nАктиваций: {activations}\n"
        f"Купили после активации: {buyers}\nКонверсия среди активировавших: {conversion}\n\n"
        f"Аудитория рассылки: {audience}\nДоставлено в Telegram: {sent}\n"
        f"Заблокировали бота: {blocked}\nОтписались: {opted_out}\nБез подтверждения: {unconfirmed}"
    )


def expiry_seconds(subscription):
    value = subscription.get("expires_at") if subscription else None
    if not value:
        return 0
    if str(value).isdigit():
        return int(value)
    parsed = datetime.fromisoformat(value)
    return int((parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp())


def expiry_iso(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def days_remaining(subscription):
    return math.ceil((expiry_seconds(subscription) - datetime.now(timezone.utc).timestamp()) / 86400)


def paid_active(subscription):
    return bool(subscription and subscription["status"] == "active"
                and paid_tariff(subscription["tariff"], subscription.get("devices"))
                and expiry_seconds(subscription) > datetime.now(timezone.utc).timestamp())

main_keyboard = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="☁️ Купить VPN")],
        [KeyboardButton(text="📱 Моя подписка"), KeyboardButton(text="🎁 Пробный период")],
        [KeyboardButton(text="🌍 Серверы"), KeyboardButton(text="🆘 Помощь")]
    ],
    resize_keyboard=True,
)

help_keyboard = InlineKeyboardMarkup(
    inline_keyboard=[
        [InlineKeyboardButton(text="💬 Написать в поддержку", url=SUPPORT_URL)],
        [InlineKeyboardButton(text="🔒 Политика конфиденциальности", url=PRIVACY_URL)],
        [InlineKeyboardButton(text="📄 Публичная оферта", url=OFFER_URL)],
        [InlineKeyboardButton(text="Подписаться на новости", callback_data="campaign:subscribe_ads")],
    ]
)

def payment_keyboard(payment_url: str, transaction_id: str):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💳 Перейти к оплате", url=payment_url)],
        [InlineKeyboardButton(text="✅ Проверить оплату", callback_data=f"paycheck:{transaction_id}")],
    ])

def get_tariffs_keyboard():
    buttons = []
    for key, plan in TARIFFS.items():
        buttons.append([InlineKeyboardButton(text=f"{plan['name']} — {plan['devices']} устр. — {plan['amount']} ₽", callback_data=key)])
    buttons.append([InlineKeyboardButton(text="⬅️ Главное меню", callback_data="back_to_menu")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

def get_tariff_by_devices(devices: int) -> dict | None:
    for plan in TARIFFS.values():
        if plan["devices"] == devices:
            return plan
    return None

# --- ПЛАТЕЖИ И ВЫДАЧА ---
async def create_paid_client(user_id: int, days: int, devices: int):
    try:
        return await create_vpn_client(user_id=user_id, days=days, device_limit=devices), True
    except H1APIError as exc:
        if "уже существует" not in str(exc):
            raise
        client = await get_client(f"tg_{user_id}")
        existing_devices = client.get("device_limit") if client else None
        if existing_devices is None or int(existing_devices) != devices:
            raise
        return client, False


async def issue_subscription_after_verified_payment(*, payment_id: str, user_id: int, username: str | None, tariff: str, devices: int, days: int):
    if not payment_id or not payment_id.strip():
        raise ValueError("Не указан ID подтверждённого платежа")
    if devices not in (3, 5, 7, 10) or days <= 0:
        raise ValueError("Некорректные параметры подписки")
    
    if not await claim_payment_issuance(payment_id.strip(), user_id):
        return {"issued": False, "reason": "duplicate_payment"}
    
    try:
        subscription = await get_subscription(user_id)
        binding = await PROVIDER.binding(user_id) if PROVIDER else None
        had_profile = subscription and subscription.get("vpn_client_id")
        if binding or (PROVIDER and PROVIDER.config and not had_profile):
            now = int(time())
            target = await expiry_target(f"payment:{payment_id}", user_id,
                                         max(expiry_seconds(subscription) if had_profile else 0, now) + days * 86400)
            if had_profile and not await PROVIDER.is_first_operation(user_id, f"payment:{payment_id}"):
                target = await PROVIDER.update(user_id, subscription, f"payment:{payment_id}", target, devices)
                client_id, subscription_key = subscription["vpn_client_id"], subscription["vpn_key"]
            else:
                client_id, subscription_key = await PROVIDER.first(user_id, f"payment:{payment_id}", target, devices)
                if had_profile and subscription["vpn_client_id"] != client_id:
                    raise RuntimeError("3x-ui retry no longer owns the saved profile")
            expires_at = await save_subscription(
                user_id=user_id, username=username, tariff=tariff, devices=devices, days=days,
                vpn_client_id=client_id, vpn_key=subscription_key, expires_at=expiry_iso(target),
            )
            await finish_payment_issuance(payment_id.strip())
            return {"issued": True, "subscription_url": subscription_key, "expires_at": expires_at}
        if had_profile and PROVIDER and PROVIDER.config:
            raise RuntimeError("Старый профиль требует ручного переноса")
        if had_profile:
            previous_expiry = expiry_seconds(subscription)
            now = int(datetime.now(timezone.utc).timestamp())
            removed = await profile_was_removed(user_id, subscription["vpn_client_id"])
            target = await expiry_target(
                f"payment:{payment_id}", user_id,
                max(previous_expiry, now) + days * 86400,
            )
            client_name = f"tg_{user_id}"
            created = False
            try:
                client = await update_client_expiry(client_name, target, devices)
            except H1NotFound as exc:
                if previous_expiry > now and not (removed and exc.client_missing):
                    raise
                provisioned, direct_create = await create_paid_client(user_id, days, devices)
                client = await update_client_expiry(client_name, target, devices)
                created = bool(direct_create and provisioned.get("uuid") and provisioned["uuid"] == client.get("uuid"))

            client_id = subscription["vpn_client_id"]
            subscription_key = subscription["vpn_key"]
            if previous_expiry <= now or removed:
                panel_id = client.get("uuid") or client.get("id")
                subscription_key = client.get("subscription_url") or client.get("sub_url")
                if not panel_id or not isinstance(subscription_key, str) or not subscription_key.startswith("https://"):
                    raise H1APIError("H1 не вернул идентификатор и HTTPS-ссылку продлённой подписки")
                client_id = str(panel_id)
            expires_at = await save_subscription(
                user_id=user_id, username=username, tariff=tariff, devices=devices, days=days,
                vpn_client_id=client_id, vpn_key=subscription_key,
                expires_at=expiry_iso(target), created_by_bot=created,
            )
            await finish_payment_issuance(payment_id)
            return {"issued": True, "subscription_url": subscription_key, "expires_at": expires_at}
        client, created = await create_paid_client(user_id, days, devices)
        
        subscription_key = client.get("subscription_url") or client.get("sub_url")
        client_id = client.get("uuid") or client.get("id") or f"tg_{user_id}"
        if not isinstance(subscription_key, str) or not subscription_key.startswith("https://"):
            raise H1APIError("H1 не вернул корректную HTTPS-ссылку подписки")
        
        expires_at = await save_subscription(user_id=user_id, username=username, tariff=tariff, devices=devices, days=days, vpn_client_id=str(client_id), vpn_key=subscription_key, created_by_bot=bool(created and client.get("uuid")))
        await finish_payment_issuance(payment_id.strip())
        return {"issued": True, "subscription_url": subscription_key, "expires_at": client.get("expires_at") or expires_at}
    except Exception as exc:
        await fail_payment_issuance(payment_id.strip(), type(exc).__name__)
        raise

async def process_upgrade_after_verified_payment(*, payment_id: str, user_id: int, target_devices: int, new_tariff: str, amount: int):
    if not await claim_payment_issuance(payment_id, user_id):
        return {"issued": False, "reason": "duplicate_payment"}
    
    try:
        sub = await get_subscription(user_id)
        bound = bool(PROVIDER and await PROVIDER.binding(user_id))
        if not sub or sub.get("status") != "active" or not sub.get("vpn_client_id"):
            raise H1APIError("Нет активной платной подписки для апгрейда")
        current = paid_tariff(sub["tariff"], sub["devices"])
        expired = expiry_seconds(sub) <= int(time())
        if not current or (expired and not bound):
            raise H1APIError("Нет активной платной подписки для апгрейда")
        target = paid_tariff(new_tariff, target_devices)
        if not target or target["devices"] != target_devices:
            raise H1APIError("В заказе указан несуществующий тариф")
        if not matches_upgrade_order(current, target, amount):
            raise H1APIError("Заказ апгрейда устарел и требует сверки")

        client_name = f"tg_{user_id}"
        if bound:
            if expired:
                await PROVIDER.update(user_id, sub, f"upgrade:{payment_id}", expiry_seconds(sub), target_devices,
                                      already_applied_only=True)
            else:
                await PROVIDER.update(user_id, sub, f"upgrade:{payment_id}", expiry_seconds(sub), target_devices)
        elif PROVIDER and PROVIDER.config:
            raise RuntimeError("Старый профиль требует ручного переноса")
        else:
            await update_client_device_limit(client_name, target_devices)
        await upgrade_subscription_devices(
            user_id, new_tariff=target["name"], new_devices=target_devices, payment_id=payment_id,
        )
        return {"issued": True, "new_tariff": target["name"], "devices": target_devices}
    except Exception as exc:
        await fail_payment_issuance(payment_id, type(exc).__name__)
        raise

async def process_payment(transaction_id: str, expected_user_id: int):
    async with subscription_locks[expected_user_id % len(subscription_locks)]:
        return await process_payment_locked(transaction_id, expected_user_id)


async def process_payment_locked(transaction_id: str, expected_user_id: int):
    payment = await get_payment(transaction_id)
    if not payment or int(payment["user_id"]) != expected_user_id:
        return {"status": "not_found", "issued_now": False}
    if payment["status"] in {"issued", "chargebacked"}:
        return {"status": payment["status"], "issued_now": False}

    transaction = await get_transaction(transaction_id)
    returned_id = transaction.get("id") or transaction.get("transactionId")
    if str(returned_id or "") != transaction_id:
        raise PlategaAPIError("ID транзакции в ответе Platega не совпал")
    response_merchant = transaction.get("merchantId") or transaction.get("mechantId")
    if response_merchant and str(response_merchant) != MERCHANT_ID:
        raise PlategaAPIError("Транзакция принадлежит другому магазину")
    
    status = str(transaction.get("status", "")).upper()
    if status == "CONFIRMED":
        payload = transaction.get("payload")
        expected_payload = f"vozduh:{payment['user_id']}:{payment['devices']}:{payment['days']}"
        if isinstance(payload, str) and payload.startswith("vozduh:") and payload != expected_payload:
            raise PlategaAPIError("Данные подтверждённого платежа не совпадают с заказом")
        details = transaction.get("paymentDetails")
        if not isinstance(details, dict):
            raise PlategaAPIError("В ответе Platega отсутствуют данные суммы платежа")
        try:
            actual_amount = Decimal(str(details.get("amount")))
            expected_amount = Decimal(str(payment["amount"]))
        except (InvalidOperation, TypeError):
            raise PlategaAPIError("Platega вернул некорректную сумму") from None
        if actual_amount != expected_amount or str(details.get("currency", "")).upper() != "RUB":
            raise PlategaAPIError("Сумма или валюта платежа не совпадает с заказом")
        
        await confirm_payment(transaction_id)
        kind = payment.get("kind", "subscription")
        
        if kind == "upgrade":
            result = await process_upgrade_after_verified_payment(
                payment_id=transaction_id,
                user_id=int(payment["user_id"]),
                target_devices=int(payment["target_devices"]),
                new_tariff=payment["tariff"],
                amount=int(payment["amount"]),
            )
        else:
            result = await issue_subscription_after_verified_payment(
                payment_id=transaction_id,
                user_id=int(payment["user_id"]),
                username=payment.get("username"),
                tariff=payment["tariff"],
                devices=int(payment["devices"]),
                days=int(payment["days"]),
            )
            
        if result.get("issued"):
            return {"status": "issued", "issued_now": True, "kind": kind, **result}
        latest = await get_payment(transaction_id)
        return {"status": "issued" if latest and latest.get("status") == "issued" else "processing", "issued_now": False}
    
    if status in {"CANCELED", "EXPIRED", "FAILED"}:
        await update_payment_status(transaction_id, status.lower())
        return {"status": status.lower(), "issued_now": False}
    if status == "CHARGEBACKED":
        await refunds.record_chargeback_before_issuance(DB_NAME, payment, transaction, MERCHANT_ID, now=int(time()))
        return {"status": "chargebacked", "issued_now": False}
    return {"status": "pending", "issued_now": False}

async def notify_issued(bot: Bot, user_id: int, result: dict):
    if result.get("kind") == "upgrade":
        text = (f"✅ Апгрейд подтверждён! «Воздух VPN» обновлён.\n\n"
                f"Твой новый тариф: {result['new_tariff']}\n"
                f"Количество устройств: {result['devices']}\n\n"
                f"Срок действия подписки и ключ остались прежними. Ссылка доступна в разделе «📱 Моя подписка».")
    else:
        text = ("✅ Оплата подтверждена! «Воздух VPN» готов к работе.\n\n"
                f"Ссылка на подключение:\n{result['subscription_url']}\n\n"
                "Сохрани ссылку и не передавай её другим людям. Она доступна также в разделе «📱 Моя подписка».")
    await bot.send_message(user_id, text, reply_markup=main_keyboard)

# --- ХЭНДЛЕРЫ КОМАНД ---
@dp.message(CommandStart())
async def start(message: Message, command: CommandObject | None = None):
    if command and command.args:
        legacy = re.fullmatch(r"ref_([0-9]{1,16})", command.args)
        opaque = re.fullmatch(r"r_([A-Za-z0-9_-]{24})", command.args)
        inviter_id = int(legacy[1]) if legacy else await lookup_referral_code(opaque[1]) if opaque else None
        if inviter_id:
            await register_referral(message.from_user.id, inviter_id)
    await message.answer("☁️ Воздух VPN\n\nВыбери тариф, попробуй VPN на 3 дня или открой свою подписку.", reply_markup=main_keyboard)
    if TRIAL_CAMPAIGN_ENABLED and await trial_campaign.is_available(DB_NAME, message.from_user.id):
        await message.answer("Для тебя доступен повторный пробный период.", reply_markup=campaign_keyboard())


def campaign_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=trial_campaign.TITLE, callback_data=trial_campaign.CALLBACK)
    ]])


@dp.message(Command("stop_ads"), F.chat.type == "private")
async def stop_ads(message: Message):
    await trial_campaign.opt_out(DB_NAME, message.from_user.id)
    await message.answer("Вы отписались от рекламных сообщений. Уведомления о подписке останутся.")


@dp.message(Command("subscribe_ads"), F.chat.type == "private")
async def subscribe_ads(message: Message):
    await trial_campaign.opt_in(DB_NAME, message.from_user.id, now=int(time()))
    await message.answer("Вы подписались на рекламные сообщения. Отписаться можно командой /stop_ads.")


@dp.callback_query(F.data == "campaign:subscribe_ads", F.message.chat.type == "private")
async def subscribe_ads_from_help(callback: CallbackQuery):
    await trial_campaign.opt_in(DB_NAME, callback.from_user.id, now=int(time()))
    await callback.answer("Вы подписались на новости. Можно отписаться командой /stop_ads.", show_alert=True)


@dp.callback_query(F.data == "campaign:stop_ads", F.message.chat.type == "private")
async def stop_ads_from_campaign(callback: CallbackQuery):
    await trial_campaign.opt_out(DB_NAME, callback.from_user.id)
    await callback.answer("Вы отписались от рекламных сообщений.", show_alert=True)


@dp.callback_query(F.data == trial_campaign.CALLBACK, F.message.chat.type == "private")
async def renew_trial(callback: CallbackQuery):
    if not TRIAL_CAMPAIGN_ENABLED:
        await callback.answer("Повторный пробный период пока недоступен.", show_alert=True)
        return
    await callback.answer()
    user_id = callback.from_user.id
    async with subscription_locks[user_id % len(subscription_locks)]:
        try:
            sub = await get_subscription(user_id)
            if not sub or not sub.get("vpn_client_id"):
                await activate_trial(callback.message, user=callback.from_user)
                return
            if PROVIDER and (PROVIDER.config or await PROVIDER.binding(user_id)):
                raise RuntimeError("Повторный триал требует сверки старого профиля")
            campaign_lte = LTE_CONFIG if LTE_CONFIG and LTE_CONFIG.replica else None
            if not await cleanup_incomplete(Path(DB_NAME), user_id) and await trial_campaign.issue_replacement(
                DB_NAME, campaign_lte, user_id, sub, now=int(time())
            ):
                message = "Повторный пробный период активирован. Ссылка доступна в разделе «Моя подписка»."
                if not campaign_lte:
                    message += "\nLTE временно недоступен. Пять обычных локаций работают без лимита трафика."
                await callback.message.answer(message)
                return
        except Exception as exc:
            logger.warning("Не удалось активировать повторный триал: %s", type(exc).__name__)
    await callback.message.answer("Повторный пробный период сейчас недоступен. Если он ещё не использован, попробуй позже.")


@dp.message(F.text == "🌍 Серверы")
async def server_locations(message: Message):
    if PROVIDER and PROVIDER.config:
        countries = await PROVIDER.server_countries()
        names = {"DE": "Германия", "CH": "Швейцария", "NL": "Нидерланды",
                 "US": "США", "FI": "Финляндия"}
        status = " · ".join(names[code] for code in countries) if countries else "Статус серверов временно недоступен."
        await message.answer("🌍 Серверы\n\n" + status, reply_markup=main_keyboard)
        return
    countries = "Германия · Нидерланды · Финляндия · Швеция · США"
    poland = "Польша — Обход БС"
    if not POLAND_AVAILABLE:
        poland += " (подключение проверяется)"
    await message.answer(f"🌍 Серверы\n\n{countries}\n{poland}", reply_markup=main_keyboard)

@dp.message(F.text == "☁️ Купить VPN")
async def buy_vpn(message: Message):
    if PROVIDER and PROVIDER.config:
        await message.answer("В тестовом режиме покупка недоступна.", reply_markup=main_keyboard)
        return
    lines = ["☁️ Тарифы «Воздух VPN»\n"]
    for plan in TARIFFS.values():
        lines.append(f"{plan['name']} — {plan['devices']} устр. — {plan['amount']} ₽ за {SUBSCRIPTION_DAYS} дней")
    lines.append("\nБезлимитный трафик на пяти обычных локациях. Число устройств указано в условиях тарифа. "
                 "Технический лимит физических устройств пока не подтверждён.")
    lines.append("\nВыбери тариф для создания платёжной ссылки.")
    await message.answer("\n".join(lines), reply_markup=get_tariffs_keyboard())


@dp.callback_query(F.data == "plans")
async def open_plans(callback: CallbackQuery):
    await callback.answer()
    await buy_vpn(callback.message)

async def checkout_available(callback: CallbackQuery) -> bool:
    """Reject a new order before contacting Platega if fulfillment is not safe."""
    xui = bool(PROVIDER and PROVIDER.config)
    if not xui and os.getenv("VPN_PROVIDER", "h1") == "h1":
        return True
    closed = "Оплата на время переноса отключена. Деньги не списаны."
    review = "Новый заказ пока недоступен. Проверь предыдущий заказ или напиши в поддержку."
    if not xui or os.getenv("XUI_COMMERCE_READY") != "1":
        await callback.answer(closed, show_alert=True)
        return False
    try:
        user_id = callback.from_user.id
        # The callback middleware serializes checkout and entitlement operations per user.
        # Read a single SQLite snapshot, never create a database if its path is wrong.
        uri = Path(PROVIDER.path).resolve().as_uri() + "?mode=ro"
        async with aiosqlite.connect(uri, uri=True) as db:
            async with db.execute("""
                SELECT
                  EXISTS(SELECT 1 FROM payments WHERE user_id=:u AND status IN ('pending','confirmed','processing'))
                  OR EXISTS(SELECT 1 FROM xui_entitlement_operations WHERE user_id=:u AND completed=0)
                  OR EXISTS(SELECT 1 FROM subscription_expiry_targets WHERE user_id=:u AND applied=0)
                  OR EXISTS(SELECT 1 FROM trial_claims WHERE user_id=:u AND status='processing'),
                  EXISTS(SELECT 1 FROM subscriptions WHERE user_id=:u),
                  EXISTS(SELECT 1 FROM xui_entitlement_bindings WHERE user_id=:u),
                  EXISTS(SELECT 1 FROM subscriptions s
                         JOIN xui_entitlement_bindings b ON b.user_id=s.user_id
                         WHERE s.user_id=:u AND b.deployment_id=:deployment
                           AND s.vpn_client_id=b.client_id AND s.vpn_key=:base || '/' || b.subscription_id
                           AND EXISTS(SELECT 1 FROM xui_entitlement_operations o
                                      WHERE o.user_id=s.user_id AND o.action='ensure' AND o.completed=1))
            """, {"u": user_id, "deployment": PROVIDER._deployment(),
                  "base": PROVIDER.config.subscription_base_url}) as cursor:
                pending, sub, bound, matched = await cursor.fetchone()
        ready = not pending and ((not sub and not bound) or bool(matched))
    except Exception as exc:
        logger.warning("Проверка готовности оплаты отложена: %s", type(exc).__name__)
        ready = False
    if not ready:
        await callback.answer(review, show_alert=True)
    return ready


@dp.callback_query(F.data.in_(set(TARIFFS.keys())))
async def choose_tariff(callback: CallbackQuery):
    if not await checkout_available(callback):
        return
    if not platega_is_configured():
        await callback.answer("Оплата ещё не настроена. Напиши в поддержку.", show_alert=True)
        return
    try:
        subscription = await get_subscription(callback.from_user.id)
    except Exception as exc:
        logger.warning("Не удалось проверить существующую подписку: %s", type(exc).__name__)
        await callback.answer("Не удалось проверить подписку. Попробуй позже.", show_alert=True)
        return
    plan = TARIFFS[callback.data]
    if paid_active(subscription) and subscription["devices"] != plan["devices"]:
        await callback.answer("Для продления выбери свой тариф. Повысить тариф можно в разделе «Моя подписка».", show_alert=True)
        return
    
    try:
        info = await create_payment(user_id=callback.from_user.id, username=callback.from_user.username, amount=plan["amount"], devices=plan["devices"], days=SUBSCRIPTION_DAYS)
        await save_payment(transaction_id=info["transaction_id"], user_id=callback.from_user.id, username=callback.from_user.username, tariff=plan["name"], devices=plan["devices"], amount=plan["amount"], days=SUBSCRIPTION_DAYS, kind="subscription")
    except Exception as exc:
        logger.warning("Не удалось создать платёж: %s", type(exc).__name__)
        await callback.message.answer("Не удалось создать платёж. Попробуй позже или напиши в поддержку.")
        await callback.answer()
        return
    
    await callback.message.answer(f"🧾 Заказ создан\n\nТариф: {plan['name']}\nУстройства: {plan['devices']}\nСрок: {SUBSCRIPTION_DAYS} дней\nСумма: {plan['amount']} ₽\n\nОплати заказ по кнопке ниже. Бот проверит статус оплаты и выдаст ссылку после подтверждения Platega.", reply_markup=payment_keyboard(info["payment_url"], info["transaction_id"]))
    await callback.answer()

# --- ТРИАЛ ---
@dp.message(F.text == "🎁 Пробный период", F.chat.type == "private")
async def trial_period(message: Message):
    async with subscription_locks[message.from_user.id % len(subscription_locks)]:
        if TRIAL_CAMPAIGN_ENABLED and await trial_campaign.is_available(DB_NAME, message.from_user.id):
            await message.answer("Можно активировать повторный пробный период.", reply_markup=campaign_keyboard())
            return
        await activate_trial(message)


async def activate_trial(message: Message, *, user=None):
    user = user or message.from_user
    user_id = user.id
    if PROVIDER and not PROVIDER.trial_enabled(user_id):
        await message.answer("Пробный период сейчас недоступен.", reply_markup=main_keyboard)
        return
    try:
        sub = await get_subscription(user_id)
        if sub and sub.get("vpn_client_id"):
            await message.answer("Пробный период доступен один раз до покупки подписки.", reply_markup=main_keyboard)
            return
        
        # Атомарно занимаем триал
        if not await claim_trial(user_id):
            await message.answer("Ты уже использовал бесплатный пробный период. Больше он не доступен.", reply_markup=main_keyboard)
            return
        
        try:
            await message.answer("⏳ Активируем твой бесплатный пробный период на 3 дня...")
            binding = await PROVIDER.binding(user_id) if PROVIDER else None
            target = None
            if binding or (PROVIDER and PROVIDER.config):
                target = await expiry_target(f"trial:{user_id}", user_id, int(time()) + 3 * 86400)
                client_id, link = await PROVIDER.first(user_id, f"trial:{user_id}", target, 3)
                client = {"id": client_id, "subscription_url": link}
            else:
                client = await create_vpn_client(user_id=user_id, days=3, device_limit=3)
        except Exception:
            await cancel_trial_claim(user_id)
            raise
        
        subscription_key = client.get("subscription_url") or client.get("sub_url")
        client_id = client.get("uuid") or client.get("id") or f"tg_{user_id}"
        
        if not isinstance(subscription_key, str) or not subscription_key.startswith("https://"):
            raise H1APIError("H1 не вернул корректную HTTPS-ссылку подписки")
            
        await save_subscription(user_id=user_id, username=user.username, tariff=TRIAL_TARIFF, devices=3, days=3, vpn_client_id=str(client_id), vpn_key=subscription_key, created_by_bot=bool(client.get("uuid")), expires_at=expiry_iso(target) if target is not None else None, finalize_trial=True)
        
        network_note = "\nБезлимитный трафик на обычных локациях."
        await message.answer(f"✅ Пробный период активирован на 3 дня!{network_note}\n\n🔑 Ссылка на подключение:\n{subscription_key}\n\nСохрани ссылку, она также доступна в разделе «📱 Моя подписка».", reply_markup=main_keyboard)
    except Exception as exc:
        logger.warning("Ошибка активации триала: %s", type(exc).__name__)
        await message.answer("Не удалось активировать пробный период. Попробуй позже или напиши в поддержку.", reply_markup=main_keyboard)

# --- ПРОВЕРКА ОПЛАТЫ ---
@dp.callback_query(F.data.startswith("paycheck:"))
async def check_payment_callback(callback: CallbackQuery, bot: Bot):
    if PROVIDER and PROVIDER.config:
        await callback.answer("Проверка заказов в тестовом режиме отключена.", show_alert=True)
        return
    transaction_id = callback.data.partition(":")[2]
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,55}", transaction_id):
        await callback.answer("Недействительный номер заказа.", show_alert=True)
        return
    try:
        result = await process_payment(transaction_id, callback.from_user.id)
    except (PlategaAPIError, H1APIError) as exc:
        logger.warning("Проверка или выдача платежа не прошла: %s", type(exc).__name__)
        await callback.answer("Не удалось завершить проверку. Попробуй позже.", show_alert=True)
        return
    except Exception as exc:
        logger.warning("Ошибка обработки платежа: %s", type(exc).__name__)
        await callback.answer("Возникла ошибка. Попробуй позже или напиши в поддержку.", show_alert=True)
        return
    
    if result["issued_now"]:
        await notify_issued(bot, callback.from_user.id, result)
        await callback.answer("Оплата подтверждена!")
    elif result["status"] == "issued":
        await callback.answer("VPN уже выдан. Ссылка находится в разделе «📱 Моя подписка».", show_alert=True)
    elif result["status"] == "pending":
        await callback.answer("Оплата пока не подтверждена. Попробуй ещё раз позже.", show_alert=True)
    elif result["status"] in {"canceled", "expired", "failed"}:
        await callback.answer("Платёж отменён или срок оплаты истёк. Создай новый заказ.", show_alert=True)
    elif result["status"] == "chargebacked":
        await callback.answer("Провайдер сообщил о возврате. Напиши в поддержку.", show_alert=True)
    elif result["status"] == "not_found":
        await callback.answer("Платёж не найден для твоего аккаунта.", show_alert=True)
    else:
        await callback.answer("Платёж подтверждён, выдача VPN обрабатывается. Проверь ещё раз через минуту.", show_alert=True)

@dp.callback_query(F.data == "back_to_menu")
async def back_to_menu(callback: CallbackQuery):
    await callback.message.answer("Ты вернулся в главное меню ☁️", reply_markup=main_keyboard)
    await callback.answer()

# --- МОЯ ПОДПИСКА ---
@dp.message(F.text == "📱 Моя подписка")
async def my_subscription(message: Message):
    try:
        subscription = await get_subscription(message.from_user.id)
        xui_mode = bool(PROVIDER and PROVIDER.config)
        binding = await PROVIDER.binding(message.from_user.id) if PROVIDER else None
    except Exception as exc:
        logger.warning("Не удалось прочитать подписку: %s", type(exc).__name__)
        await message.answer("Не удалось проверить подписку. Попробуй немного позже.", reply_markup=main_keyboard)
        return

    if not subscription or subscription.get("status") != "active":
        await message.answer("📱 Моя подписка\n\nАктивная подписка пока не найдена.", reply_markup=main_keyboard)
        return

    is_current = expiry_seconds(subscription) > datetime.now(timezone.utc).timestamp()
    plan = paid_tariff(subscription.get("tariff"), subscription.get("devices"))
    details = [
        "📱 Моя подписка", "",
        f"Статус: {'действует' if is_current else 'истекла'}",
        f"Тариф: {plan['name'] if plan else subscription.get('tariff') or 'не указан'}",
        f"{'Лимит IP (пилот)' if xui_mode else 'Устройства'}: {subscription.get('devices') or 'не указано'}",
        f"Действует до: {expiry_iso(expiry_seconds(subscription))[:10]}"
    ]
    if is_current and not xui_mode and not binding and LTE_CONFIG and LTE_CONFIG.includes(message.from_user.id):
        try:
            details.extend(await lte_subscription_lines(DB_NAME, LTE_CONFIG, message.from_user.id, now=int(time())))
        except Exception as exc:
            logger.warning("Не удалось прочитать данные LTE: %s", type(exc).__name__)
            details.extend(["", "Данные LTE временно недоступны.", "Обычные серверы: безлимитный трафик"])
    link_eligible = (bool(binding and binding[1] == subscription.get("vpn_client_id"))
                     if xui_mode else not binding)
    if is_current and subscription.get("vpn_key") and link_eligible:
        details.extend(["", "🔑 Ссылка на подключение:", subscription["vpn_key"]])
    elif is_current and not link_eligible:
        details.extend(["", "Старая ссылка не доступна. Напиши в поддержку для проверки подписки."])

    # Проверяем возможность апгрейда
    upgrade_kb = None
    current_devices = subscription.get("devices", 0)
    if not xui_mode and current_devices < 10 and paid_active(subscription):
        try:
            remaining_days = days_remaining(subscription)
            if remaining_days >= 1:
                buttons = []
                current_plan = paid_tariff(subscription.get("tariff"), current_devices)
                if current_plan:
                    for plan in TARIFFS.values():
                        if plan["devices"] > current_devices:
                            price = upgrade_price(current_plan, plan)
                            buttons.append([InlineKeyboardButton(
                                text=f"⬆️ {plan['name']} ({plan['devices']} устр.) — {price} ₽",
                                callback_data=f"upg:{plan['devices']}"
                            )])
                if buttons:
                    upgrade_kb = InlineKeyboardMarkup(inline_keyboard=buttons)
        except Exception as exc:
            logger.warning("Ошибка расчёта апгрейда: %s", type(exc).__name__)

    actions = upgrade_kb.inline_keyboard if upgrade_kb else []
    if not xui_mode:
        actions.append([InlineKeyboardButton(text="Выбрать тариф", callback_data="plans")])
        if paid_active(subscription):
            actions.append([InlineKeyboardButton(text="Пригласить друга", callback_data="referrals")])
    await message.answer("\n".join(details), reply_markup=InlineKeyboardMarkup(inline_keyboard=actions) if actions else main_keyboard)


@dp.callback_query(F.data == "referrals")
async def referrals_screen(callback: CallbackQuery, bot: Bot):
    user_id = callback.from_user.id
    if not paid_active(await get_subscription(user_id)):
        await callback.answer("Приглашения доступны с активной платной подпиской.", show_alert=True)
        return
    link = f"https://t.me/{(await bot.me()).username}?start=r_{await referral_code(user_id)}"
    invited, paid, rewarded = await referral_counts(user_id)
    share = "https://t.me/share/url?" + urlencode({"url": link, "text": "Воздух VPN"})
    await callback.message.answer(
        f"Пригласи друга и получи 7 дней VPN\n\n{link}\n\nПриглашено: {invited}\nОплатили: {paid}\nБонусных дней: {rewarded * 7}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Поделиться ссылкой", url=share)]]),
    )
    await callback.answer()

@dp.callback_query(F.data.startswith("upg:"))
async def handle_upgrade_click(callback: CallbackQuery):
    if not await checkout_available(callback):
        return
    if not platega_is_configured():
        await callback.answer("Оплата не настроена.", show_alert=True)
        return
    
    raw_target = callback.data.partition(":")[2]
    target_devices = int(raw_target) if raw_target.isascii() and raw_target.isdecimal() else 0
    target_plan = get_tariff_by_devices(target_devices)
    
    sub = await get_subscription(callback.from_user.id)
    if not paid_active(sub):
        await callback.answer("Подписка неактивна.", show_alert=True)
        return
    
    current_plan = paid_tariff(sub.get("tariff"), sub.get("devices"))
    if not current_plan:
        await callback.answer("Текущий тариф не распознан.", show_alert=True)
        return

    remaining_days = days_remaining(sub)
    if remaining_days < 1:
        await callback.answer("До конца подписки меньше дня. Апгрейд недоступен.", show_alert=True)
        return

    if target_plan is None or target_devices <= current_plan["devices"]:
        await callback.answer("Этот переход недоступен.", show_alert=True)
        return
    price = upgrade_price(current_plan, target_plan)

    try:
        info = await create_payment(
            user_id=callback.from_user.id, username=callback.from_user.username,
            amount=price, devices=target_devices, days=remaining_days
        )
        await save_payment(
            transaction_id=info["transaction_id"], user_id=callback.from_user.id,
            username=callback.from_user.username, tariff=target_plan["name"],
            devices=target_devices, amount=price, days=remaining_days,
            kind="upgrade", target_devices=target_devices
        )
    except Exception as exc:
        logger.warning("Ошибка создания платежа на апгрейд: %s", type(exc).__name__)
        await callback.message.answer("Не удалось создать платёж. Попробуй позже.")
        await callback.answer()
        return

    await callback.message.answer(
        f"⬆️ Апгрейд до тарифа «{target_plan['name']}»\n\n"
        f"Устройств по тарифу: {target_devices}\n"
        f"Оставшийся срок: {remaining_days} дней (сохранится)\n"
        f"К доплате: {price} ₽\n\n"
        f"Оплати по кнопке ниже. После подтверждения параметры профиля обновятся автоматически.",
        reply_markup=payment_keyboard(info["payment_url"], info["transaction_id"])
    )
    await callback.answer()

# --- ПОМОЩЬ ---
@dp.message(F.text == "🆘 Помощь")
async def help_command(message: Message):
    await message.answer("🆘 Помощь по «Воздух VPN»\n\nЕсли возник вопрос, напиши в службу поддержки.\n\nПолезные документы доступны по кнопкам ниже.", reply_markup=help_keyboard)

# --- ФОНОВЫЕ ПРОЦЕССЫ ---
async def check_h1_on_startup():
    try:
        inbounds = await get_inbounds()
        if not inbounds:
            logger.warning("H1 API доступен, но список инбаундов пустой")
            return
        matching = any(str(item.get("id", item.get("inbound_id", ""))) == str(H1_INBOUND_ID) for item in inbounds)
        logger.info("H1 API доступен; инбаундов получено: %s", len(inbounds))
        if H1_INBOUND_ID and not matching:
            logger.warning("H1_INBOUND_ID не найден среди инбаундов панели")
    except H1APIError as exc:
        logger.warning("Проверка H1 API не прошла: %s", type(exc).__name__)

async def payment_monitor(bot: Bot):
    while True:
        try:
            for payment in await get_pending_payments():
                try:
                    result = await process_payment(payment["transaction_id"], int(payment["user_id"]))
                    if result.get("issued_now"):
                        await notify_issued(bot, int(payment["user_id"]), result)
                except (PlategaAPIError, H1APIError) as exc:
                    logger.warning("Платёж пока не обработан: %s", type(exc).__name__)
                except Exception as exc:
                    logger.warning("Ошибка фоновой обработки платежа: %s", type(exc).__name__)
        except Exception as exc:
            logger.warning("Ошибка списка ожидающих платежей: %s", type(exc).__name__)
        await asyncio.sleep(PAYMENT_CHECK_INTERVAL)


async def refund_monitor(bot, admin):
    while True:
        try:
            now = int(time())
            for payment in await refunds.due_payments(DB_NAME, now=now, interval=3600):
                try:
                    observation = refunds.verified_observation(
                        payment, await get_transaction(payment["transaction_id"]), MERCHANT_ID
                    )
                    async with subscription_locks[payment["user_id"] % len(subscription_locks)]:
                        await refunds.record_observation(DB_NAME, payment, observation, now=now)
                except (PlategaAPIError, H1APIError) as exc:
                    logger.warning("Сверка возврата отложена: %s", type(exc).__name__)
            await refunds.send_notifications(DB_NAME, bot, admin)
            if os.getenv("PLATEGA_REFUND_REVOKE") == "1":
                for user_id in await refunds.refund_users(DB_NAME):
                    async with subscription_locks[user_id % len(subscription_locks)]:
                        try:
                            if not await refunds.adjust_latest_refunded_change(DB_NAME, user_id, now=now):
                                await refunds.revoke_if_no_rights_remain(DB_NAME, user_id, now=now)
                        except H1APIError as exc:
                            logger.warning("Отзыв доступа отложен: %s", type(exc).__name__)
        except Exception as exc:
            logger.warning("Ошибка сверки возвратов: %s", type(exc).__name__)
        await asyncio.sleep(60)


async def campaign_mail(bot):
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        *campaign_keyboard().inline_keyboard,
        [InlineKeyboardButton(text="Отписаться от рассылки", callback_data="campaign:stop_ads")],
    ])
    while True:
        try:
            while user_id := await trial_campaign.claim_mail(DB_NAME, now=int(time())):
                try:
                    await bot.send_message(user_id, trial_campaign.NOTICE, reply_markup=keyboard)
                except TelegramForbiddenError:
                    outcome = "blocked"
                except Exception as exc:
                    logger.warning("Сообщение кампании не подтверждено Telegram: %s", type(exc).__name__)
                    outcome = "unconfirmed"
                else:
                    outcome = "sent"
                await trial_campaign.record_mail_outcome(DB_NAME, user_id, outcome)
                await asyncio.sleep(0.1)
        except Exception as exc:
            logger.warning("Ошибка очереди рассылки: %s", type(exc).__name__)
        await asyncio.sleep(60)


async def process_referrals(bot: Bot):
    for friend_id, inviter_id in await pending_referrals():
        lock_indices = sorted({user_id % len(subscription_locks) for user_id in (friend_id, inviter_id)})
        async with AsyncExitStack() as locks:
            for index in lock_indices:
                await locks.enter_async_context(subscription_locks[index])
            try:
                if not await pending_referrals(friend_id=friend_id):
                    continue
                subscription = await get_subscription(inviter_id)
                target = await expiry_target(
                    f"referral:{friend_id}", inviter_id, expiry_seconds(subscription) + 7 * 86400,
                )
                if PROVIDER and await PROVIDER.binding(inviter_id):
                    target = await PROVIDER.update(inviter_id, subscription, f"referral:{friend_id}", target, subscription["devices"])
                elif PROVIDER and PROVIDER.config:
                    raise RuntimeError("Старый профиль требует ручного переноса")
                else:
                    await update_client_expiry(f"tg_{inviter_id}", target)
                if await finish_referral(friend_id, inviter_id, expiry_iso(target)):
                    await bot.send_message(
                        inviter_id, "🎉 Твой друг подключился к Воздух VPN! Мы добавили 7 бесплатных дней к твоей подписке. Спасибо, что рекомендуешь нас!",
                    )
            except Exception as exc:
                logger.warning("Ошибка обработки реферального бонуса: %s", type(exc).__name__)


async def send_subscription_notices(bot: Bot):
    for user_id, expiry, kind in await due_notices():
        async with subscription_locks[user_id % len(subscription_locks)]:
            subscription = await get_subscription(user_id)
            if not subscription or subscription["expires_at"] != expiry:
                continue
            expired = expiry_seconds(subscription) <= datetime.now(timezone.utc).timestamp()
            if expired != (kind == "expired"):
                continue
            if expired:
                text = "☁️ Твоя подписка на Воздух VPN закончилась. Возвращайся — мы уже скучаем! Продли подписку и продолжай пользоваться VPN."
                label = "Оплатить подписку"
            else:
                text = "⏳ Твоя подписка на Воздух VPN скоро закончится. Продли её заранее, чтобы оставаться на связи!"
                label = "Продлить подписку"
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=label, callback_data="plans")]])
            try:
                await bot.send_message(user_id, text, reply_markup=keyboard)
            except TelegramForbiddenError:
                pass
            except Exception as exc:
                logger.warning("Ошибка доставки напоминания: %s", type(exc).__name__)
                continue
            await record_notice(user_id, expiry, kind)


async def subscription_monitor(bot: Bot):
    while True:
        try:
            await process_referrals(bot)
            await send_subscription_notices(bot)
        except Exception as exc:
            logger.warning("Ошибка фоновой проверки подписок: %s", type(exc).__name__)
        await asyncio.sleep(60)


async def database_backup_monitor(path: Path):
    while True:
        day = datetime.now(timezone.utc).date()
        try:
            if await asyncio.to_thread(backup_daily, path, day):
                logger.info("Проверенная резервная копия SQLite сохранена за %s", day)
        except Exception as exc:
            logger.error("Ошибка резервного копирования SQLite: %s", type(exc).__name__)
        await asyncio.sleep(3600)


async def lte_monitor(bot: Bot, config: LTEConfig):
    while True:
        try:
            await check_lte(DB_NAME, config, bot)
        except Exception as exc:
            logger.warning("Ошибка фоновой проверки LTE: %s", type(exc).__name__)
        await asyncio.sleep(config.interval)


async def database_cleanup_audit(path: Path):
    while True:
        try:
            counts = await asyncio.to_thread(classify, path)
            logger.info("Проверка срока VPN-профилей, dry-run: %s", counts)
        except Exception as exc:
            logger.error("Ошибка проверки срока VPN-профилей: %s", type(exc).__name__)
        await asyncio.sleep(1800)


async def database_cleanup_monitor(bot: Bot, path: Path):
    while True:
        try:
            await cleanup_expired_profiles(bot, path, subscription_locks)
        except Exception as exc:
            logger.error("Ошибка проверки реплик VPN: %s", type(exc).__name__)
        await asyncio.sleep(1800)


async def main():
    global PROVIDER
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN. Добавь токен в переменные окружения Bothost.")
    verifier = None
    if os.getenv("VPN_PROVIDER", "h1") == "xui":
        from xui_readiness import SubscriptionReadiness
        verifier = SubscriptionReadiness.from_env()
    PROVIDER = ProviderRouter.from_env(Path(DB_NAME), verifier=verifier)
    await init_db()
    await init_xui_store(Path(DB_NAME))
    if not PROVIDER.config:
        if await PROVIDER.has_xui_bindings():
            raise RuntimeError("Откат к H1 с активной базой 3x-ui требует отдельной сверки.")
        await check_h1_on_startup()
    if not PROVIDER.config and TRIAL_CAMPAIGN_ENABLED and CONFIGURED_DB_PATH:
        try:
            added = await asyncio.to_thread(run_trial_backfill, Path(CONFIGURED_DB_PATH), now=int(time()))
            if added:
                logger.info("Добавлено пропущенных участников повторного триала: %d", added)
        except Exception as exc:
            logger.warning("Дополнение списка повторного триала не применено: %s", type(exc).__name__)
    bot = Bot(token=BOT_TOKEN)
    # The 3x-ui pilot must not fulfill existing real orders, notify real users
    # or process refunds against a new provider. Production still uses H1.
    monitors = [] if PROVIDER.config else [
        asyncio.create_task(payment_monitor(bot)), asyncio.create_task(subscription_monitor(bot)),
    ]
    refund_admin = os.getenv("LTE_ADMIN_CHAT_ID", "").strip()
    if not PROVIDER.config and os.getenv("PLATEGA_REFUND_MONITOR") == "1" and refund_admin.isdecimal() and int(refund_admin) > 0 and platega_is_configured():
        monitors.append(asyncio.create_task(refund_monitor(bot, int(refund_admin))))
    if not PROVIDER.config and TRIAL_CAMPAIGN_ENABLED and os.getenv("TRIAL_CAMPAIGN_MAIL_APPROVED") == "1":
        monitors.append(asyncio.create_task(campaign_mail(bot)))
    if LTE_CONFIG and not PROVIDER.config:
        monitors.append(asyncio.create_task(lte_monitor(bot, LTE_CONFIG)))
    if CONFIGURED_DB_PATH:
        monitors.append(asyncio.create_task(database_backup_monitor(Path(CONFIGURED_DB_PATH))))
        cleanup_mode = os.getenv("VPN_CLEANUP_MODE")
        if cleanup_mode == "dry-run":
            monitors.append(asyncio.create_task(database_cleanup_audit(Path(CONFIGURED_DB_PATH))))
        elif cleanup_mode == "enabled":
            monitors.append(asyncio.create_task(database_cleanup_monitor(bot, Path(CONFIGURED_DB_PATH))))
        if os.getenv("VPN_HEALTH_ENABLED") == "1":
            port = int(os.environ["PORT"])
            check_panel = PROVIDER.check_live if PROVIDER.config else get_inbounds
            monitors.append(asyncio.create_task(serve_health(bot, check_panel, Path(CONFIGURED_DB_PATH), port)))
    try:
        logger.info("Бот запускается")
        await dp.start_polling(bot)
    finally:
        for monitor in monitors:
            monitor.cancel()
        await asyncio.gather(*monitors, return_exceptions=True)
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
