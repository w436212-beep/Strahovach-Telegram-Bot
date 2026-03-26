# -*- coding: utf-8 -*-
"""
Telegram-бот «Страховач» (python-telegram-bot v20.5)

Основная UI-парадигма:
- Одно главное сообщение с InlineKeyboardMarkup
- Все пользовательские переходы выполняются через edit_message_text
- Свободный текст пользователя используется только внутри шагов ввода и сразу удаляется
"""

import csv
import json
import logging
import os
import re
import uuid
from datetime import datetime, timedelta, time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from dotenv import load_dotenv
from openai import AsyncOpenAI
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

load_dotenv()

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
OWNER_ID = int(os.getenv("OWNER_ID", 0))
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
AGENT_URL = "https://t.me/Strahova4_agent"
DAILY_CTA_LIMIT = 1

SCRIPT_DIR = Path(__file__).parent
os.chdir(SCRIPT_DIR)

PDF_DIR = SCRIPT_DIR / "PDFki"
IMAGE_DIR = PDF_DIR
CSV_LOG_PATH = SCRIPT_DIR / "cta_stats.csv"
KASKO_INFO_PDF = PDF_DIR / "kasko_info.pdf"
KASKO_ADDITIONAL_PDF = PDF_DIR / "kasko_profi_dop.pdf"

FAQ_PATH = SCRIPT_DIR / "faq.json"
FEEDBACK_PATH = SCRIPT_DIR / "feedback.json"
NAME_HISTORY_PATH = SCRIPT_DIR / "name_history.json"
POLICIES_PATH = SCRIPT_DIR / "policies.json"

NAME_CHOICE, NAME_INPUT = range(2)
POLICY_TITLE, POLICY_DATE, POLICY_DURATION, POLICY_FRANCHISE, POLICY_COMMENT, POLICY_NOTIFY, POLICY_CONFIRM = range(10, 17)
EDIT_POLICY_VALUE = 30
REVIEW_INPUT = 40
DTP_DESCRIPTION = 50
DTP_CONFIRM = 51

TRANSIENT_USER_DATA_KEYS = {"policy_draft", "edit_policy", "dtp_claim", "name_prompt"}
CTA_VARIANTS = [
    "💬 Связаться с агентом",
    "🤝 Бесплатная консультация",
    "📞 Личный эксперт по страхованию",
]

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)


def get_inline_cta(variant_id: int = 0) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(CTA_VARIANTS[variant_id], url=AGENT_URL)]])


async def insert_soft_cta(chat_id: int, bot, context: ContextTypes.DEFAULT_TYPE, context_msg: str):
    if context.user_data.get("muted_promos", False) or context.user_data.get("contacted", False):
        return

    today = datetime.now().strftime("%Y-%m-%d")
    key = f"cta_count_{chat_id}"
    current_count, last_date = context.bot_data.get(key, (0, ""))
    if last_date != today:
        current_count = 0
        last_date = today
    if current_count >= DAILY_CTA_LIMIT:
        return

    variant_id = chat_id % len(CTA_VARIANTS)
    name = context.user_data.get("name", "")
    personalized_msg = context_msg.replace("{name}", name) if name else context_msg

    try:
        await bot.send_message(
            chat_id=chat_id,
            text=f"{personalized_msg}\n\n💡 Агент онлайн — задайте вопрос:",
            reply_markup=get_inline_cta(variant_id),
        )
        context.bot_data[key] = (current_count + 1, today)
        with open(CSV_LOG_PATH, "a", encoding="utf-8", newline="") as f:
            csv.writer(f).writerow([datetime.now(), chat_id, variant_id, context_msg[:30]])
    except Exception as exc:
        logger.error("Ошибка отправки CTA: %s", exc)


def load_json(path: Path, default):
    try:
        if path.exists():
            content = path.read_text("utf-8").strip()
            if not content:
                path.write_text(json.dumps(default, ensure_ascii=False, indent=2), "utf-8")
                return default
            return json.loads(content)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(default, ensure_ascii=False, indent=2), "utf-8")
        return default
    except json.JSONDecodeError:
        logger.error("Ошибка чтения JSON файла %s, восстанавливаю стандартные значения", path)
        path.write_text(json.dumps(default, ensure_ascii=False, indent=2), "utf-8")
        return default
    except Exception as exc:
        logger.error("Неожиданная ошибка при работе с %s: %s", path, exc)
        return default


def save_json(path: Path, data):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as exc:
        logger.error("Ошибка сохранения в %s: %s", path, exc)


def reload_feedback():
    return load_json(FEEDBACK_PATH, [])


def user_has_review(user_id: int) -> bool:
    return any(item.get("user_id") == user_id for item in reload_feedback())


def log_name_change(user, new_name: str):
    history = load_json(NAME_HISTORY_PATH, {})
    uid = str(user.id)
    record = history.get(uid, {"current": None, "previous": []})
    if record["current"] and record["current"] != new_name:
        if not record["previous"] or record["previous"][-1] != record["current"]:
            record["previous"].append(record["current"])
        record["previous"] = record["previous"][-5:]
    record["current"] = new_name
    history[uid] = record
    save_json(NAME_HISTORY_PATH, history)


def get_name_history_and_current(user_id: int):
    history = load_json(NAME_HISTORY_PATH, {})
    record = history.get(str(user_id), {"current": None, "previous": []})
    return record["previous"], record["current"]


def validate_days(days_text: str) -> bool:
    return days_text.isdigit() and int(days_text) > 0


def validate_notify_days(notify_text: str):
    try:
        if "," in notify_text:
            days = [int(part.strip()) for part in notify_text.split(",") if part.strip().isdigit()]
        else:
            days = [int(notify_text)] if notify_text.isdigit() else []
        return days if all(day > 0 for day in days) else False
    except ValueError:
        return False


def format_date_russian(date_str: str) -> str:
    try:
        return datetime.strptime(date_str, "%Y-%m-%d").strftime("%d.%m.%Y")
    except ValueError:
        return date_str


def validate_date_russian(date_text: str) -> bool:
    try:
        datetime.strptime(date_text, "%d.%m.%Y")
        return True
    except ValueError:
        return False


def parse_russian_date(date_text: str) -> str:
    try:
        return datetime.strptime(date_text, "%d.%m.%Y").strftime("%Y-%m-%d")
    except ValueError:
        return date_text


def load_policies() -> Dict:
    return load_json(POLICIES_PATH, {})


def save_policies(data: Dict):
    save_json(POLICIES_PATH, data)


def calculate_policy_end_date(reg_date: str, duration_days: int, franchise_days: int) -> str:
    start_date = datetime.strptime(reg_date, "%Y-%m-%d").date()
    return (start_date + timedelta(days=franchise_days + duration_days)).strftime("%Y-%m-%d")


def ensure_user_policies(policies: Dict, user_id: str, username: str) -> Dict:
    if user_id not in policies:
        policies[user_id] = {"username": username or "", "policies": [], "settings": {"muted_promos": False}}
    else:
        policies[user_id]["username"] = username or policies[user_id]["username"]
        policies[user_id].setdefault("settings", {"muted_promos": False})
    return policies


def get_policy_by_id(policies: Dict, user_id: str, policy_id: str) -> Optional[Dict]:
    return next((item for item in policies.get(user_id, {}).get("policies", []) if item.get("id") == policy_id), None)


def sort_user_policies(user_policies: List[Dict]) -> List[Dict]:
    return sorted(user_policies, key=lambda item: datetime.strptime(item.get("end_date", "1970-01-01"), "%Y-%m-%d"))


def get_policy_notify_text(notify_days: List[int]) -> str:
    return "отключены" if not notify_days else f"за {', '.join(map(str, notify_days))} дн."


FAQ = load_json(FAQ_PATH, {"осаго": "", "каско": "", "клещ": "", "дмс": ""})


def clear_transient_state(context: ContextTypes.DEFAULT_TYPE):
    for key in TRANSIENT_USER_DATA_KEYS:
        context.user_data.pop(key, None)


def load_user_context_from_storage(user_id: int, context: ContextTypes.DEFAULT_TYPE):
    previous, current = get_name_history_and_current(user_id)
    if current:
        context.user_data["name"] = current
    elif "name" not in context.user_data:
        context.user_data.pop("name", None)
    policies = load_policies()
    settings = policies.get(str(user_id), {}).get("settings", {})
    context.user_data["muted_promos"] = settings.get("muted_promos", False)
    return previous, current


async def safe_delete_user_message(update: Update):
    if not update.message:
        return
    try:
        await update.message.delete()
    except (BadRequest, TelegramError):
        pass


async def ensure_main_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Tuple[int, Optional[int]]:
    chat_id = update.effective_chat.id
    if update.callback_query and update.callback_query.message:
        context.user_data["main_msg_id"] = update.callback_query.message.message_id
        return chat_id, update.callback_query.message.message_id
    return chat_id, context.user_data.get("main_msg_id")


async def render_main_message(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str, reply_markup: Optional[InlineKeyboardMarkup]):
    chat_id, message_id = await ensure_main_message(update, context)
    if update.callback_query:
        try:
            await update.callback_query.answer()
        except Exception:
            pass
    if update.message:
        await safe_delete_user_message(update)

    if not message_id:
        sent = await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup)
        context.user_data["main_msg_id"] = sent.message_id
        return sent.message_id

    try:
        await context.bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text, reply_markup=reply_markup)
        return message_id
    except BadRequest as exc:
        text_msg = str(exc)
        if "Message is not modified" in text_msg:
            return message_id
        if "message to edit not found" in text_msg.lower():
            sent = await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup)
            context.user_data["main_msg_id"] = sent.message_id
            return sent.message_id
        raise


def get_back_to_main_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад в главное меню", callback_data="back_to_main")]])


def get_cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("❌ Отменить и вернуться", callback_data="back_to_main")]])


def get_name_choice_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("📝 Ввести имя", callback_data="name_enter"), InlineKeyboardButton("⏭️ Пропустить", callback_data="name_skip")]])


def get_main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🚨 Заявить о ДТП (ИИ-ассистент)", callback_data="dtp_start")],
            [InlineKeyboardButton("📄 Мои полисы", callback_data="menu_policies"), InlineKeyboardButton("➕ Добавить полис", callback_data="policy_add")],
            [InlineKeyboardButton("ℹ️ Помощь (FAQ)", callback_data="menu_faq"), InlineKeyboardButton("✍️ Отзывы", callback_data="menu_reviews")],
            [InlineKeyboardButton("💬 Связаться с агентом", url=AGENT_URL)],
        ]
    )


def build_main_menu_text(context: ContextTypes.DEFAULT_TYPE, notice: Optional[str] = None) -> str:
    name = context.user_data.get("name")
    lines = []
    if notice:
        lines.extend([notice, ""])
    lines.append(f"👋 {name}, добро пожаловать в панель управления страхованием." if name else "👋 Добро пожаловать в панель управления страхованием.")
    lines.append("Здесь вы можете управлять своими полисами, открыть справку или заявить о страховом случае через ИИ-ассистента.")
    counter = context.bot_data.get("clients_this_week", 0)
    if counter > 0:
        lines.append(f"🙌 На этой неделе агент уже проконсультировал {counter} клиентов.")
    lines.extend(["", "Выберите нужное действие:"])
    return "\n".join(lines)

def get_policies_list_kb(user_policies: List[Dict]) -> InlineKeyboardMarkup:
    rows: List[List[InlineKeyboardButton]] = []
    for policy in sort_user_policies(user_policies):
        rows.append([InlineKeyboardButton(f"🛡 {policy['title']} (до {format_date_russian(policy['end_date'])})", callback_data=f"policy_view_{policy['id']}")])
    rows.append([InlineKeyboardButton("➕ Добавить новый полис", callback_data="policy_add")])
    rows.append([InlineKeyboardButton("⬅️ Назад в главное меню", callback_data="back_to_main")])
    return InlineKeyboardMarkup(rows)


def build_policy_list_text(user_policies: List[Dict], notice: Optional[str] = None) -> str:
    lines = []
    if notice:
        lines.extend([notice, ""])
    if not user_policies:
        lines.extend(["📄 У вас пока нет активных полисов.", "", "Нажмите «Добавить новый полис», чтобы оформить первый."])
        return "\n".join(lines)
    lines.append("📄 Ваши активные полисы. Нажмите на выбранный полис для управления настройками или просмотра детальной информации:")
    return "\n".join(lines)


def build_policy_details_text(policy: Dict, notice: Optional[str] = None) -> str:
    start_date = datetime.strptime(policy["reg_date"], "%Y-%m-%d").date()
    active_from = start_date + timedelta(days=policy["franchise_days"])
    end_date = policy.get("end_date", calculate_policy_end_date(policy["reg_date"], policy["duration_days"], policy["franchise_days"]))
    lines = []
    if notice:
        lines.extend([notice, ""])
    lines.extend([
        f"📋 {policy['title']}",
        "",
        f"📅 Дата регистрации: {format_date_russian(policy['reg_date'])}",
        f"🟢 Действует с: {active_from.strftime('%d.%m.%Y')}",
        f"🔴 Действует до: {format_date_russian(end_date)}",
        f"⏱ Срок действия: {policy['duration_days']} дней",
        f"⏳ Франшиза: {policy['franchise_days']} дней",
        f"🔔 Уведомления: {get_policy_notify_text(policy.get('notif_days', []))}",
    ])
    if policy.get("comment"):
        lines.append(f"💬 Комментарий: {policy['comment']}")
    return "\n".join(lines)


def get_policy_details_kb(policy_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✏️ Редактировать", callback_data=f"policy_edit_{policy_id}")],
        [InlineKeyboardButton("🗑 Удалить", callback_data=f"policy_delete_{policy_id}")],
        [InlineKeyboardButton("⬅️ К списку полисов", callback_data="menu_policies")],
    ])


def get_policy_edit_kb(policy_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✏️ Название", callback_data=f"policy_edit_field_{policy_id}_title")],
        [InlineKeyboardButton("📅 Дата регистрации", callback_data=f"policy_edit_field_{policy_id}_reg_date")],
        [InlineKeyboardButton("⏱ Срок действия", callback_data=f"policy_edit_field_{policy_id}_duration_days")],
        [InlineKeyboardButton("⏳ Франшиза", callback_data=f"policy_edit_field_{policy_id}_franchise_days")],
        [InlineKeyboardButton("💬 Комментарий", callback_data=f"policy_edit_field_{policy_id}_comment")],
        [InlineKeyboardButton("🔔 Уведомления", callback_data=f"policy_edit_field_{policy_id}_notif_days")],
        [InlineKeyboardButton("⬅️ Назад к полису", callback_data=f"policy_view_{policy_id}")],
    ])


def get_policy_delete_kb(policy_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("❌ Да, удалить", callback_data=f"policy_delete_confirm_{policy_id}")],
        [InlineKeyboardButton("✅ Отмена", callback_data=f"policy_view_{policy_id}")],
    ])


def get_policy_franchise_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("0 дней", callback_data="policy_franchise_0"), InlineKeyboardButton("5 дней", callback_data="policy_franchise_5"), InlineKeyboardButton("15 дней", callback_data="policy_franchise_15")],
        [InlineKeyboardButton("❌ Отменить и вернуться", callback_data="back_to_main")],
    ])


def get_policy_notify_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔔 Стандартно (7 и 3 дня)", callback_data="policy_notify_standard")],
        [InlineKeyboardButton("⏰ Свой срок", callback_data="policy_notify_custom")],
        [InlineKeyboardButton("🔕 Без уведомлений", callback_data="policy_notify_none")],
        [InlineKeyboardButton("❌ Отменить и вернуться", callback_data="back_to_main")],
    ])


def get_policy_preview_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("✅ Сохранить", callback_data="policy_save"), InlineKeyboardButton("❌ Отменить", callback_data="policy_cancel")]])


def build_policy_preview_text(policy_data: Dict) -> str:
    end_date = calculate_policy_end_date(policy_data["reg_date"], policy_data["duration_days"], policy_data["franchise_days"])
    policy_data["end_date"] = end_date
    lines = [
        "📋 Предпросмотр полиса",
        "",
        f"🔹 Название: {policy_data['title']}",
        f"📅 Дата регистрации: {format_date_russian(policy_data['reg_date'])}",
        f"⏱ Срок действия: {policy_data['duration_days']} дней",
        f"⏳ Франшиза: {policy_data['franchise_days']} дней",
        f"🔔 Уведомления: {get_policy_notify_text(policy_data['notif_days'])}",
        f"📅 Истекает: {format_date_russian(end_date)}",
    ]
    if policy_data.get("comment"):
        lines.append(f"💬 Комментарий: {policy_data['comment']}")
    lines.extend(["", "Подтверждаете сохранение полиса?"])
    return "\n".join(lines)


def get_faq_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🚗 ОСАГО", callback_data="faq_осаго"), InlineKeyboardButton("🛡 КАСКО", callback_data="faq_каско")],
        [InlineKeyboardButton("🕷 Клещ", callback_data="faq_клещ"), InlineKeyboardButton("🏥 ДМС", callback_data="faq_дмс")],
        [InlineKeyboardButton("⬅️ Назад в главное меню", callback_data="back_to_main")],
    ])


def get_faq_item_kb(key: str) -> InlineKeyboardMarkup:
    rows: List[List[InlineKeyboardButton]] = []
    if key == "каско":
        if KASKO_INFO_PDF.exists():
            rows.append([InlineKeyboardButton("📄 Инфо-лист (PDF)", callback_data="faq_doc_kasko_info")])
        if KASKO_ADDITIONAL_PDF.exists():
            rows.append([InlineKeyboardButton("📎 Доп. материалы (PDF)", callback_data="faq_doc_kasko_additional")])
    rows.append([InlineKeyboardButton("⬅️ К разделам FAQ", callback_data="menu_faq")])
    rows.append([InlineKeyboardButton("⬅️ В главное меню", callback_data="back_to_main")])
    return InlineKeyboardMarkup(rows)


def build_reviews_text(public_reviews: List[Dict], page: int) -> str:
    if not public_reviews:
        return "👥 Пока нет опубликованных отзывов.\n\nВы можете оставить первый отзыв."
    per_page = 3
    total_pages = (len(public_reviews) + per_page - 1) // per_page
    page = max(0, min(page, total_pages - 1))
    items = public_reviews[page * per_page : page * per_page + per_page]
    lines = [f"👥 Отзывы клиентов · страница {page + 1} из {total_pages}", ""]
    for item in items:
        lines.extend([f"• {item.get('name') or 'Аноним'}", item.get("text", "")])
        if item.get("timestamp"):
            lines.append(f"Дата: {item['timestamp']}")
        lines.append("")
    return "\n".join(lines).strip()


def get_reviews_kb(public_reviews: List[Dict], page: int) -> InlineKeyboardMarkup:
    rows: List[List[InlineKeyboardButton]] = []
    per_page = 3
    total_pages = max(1, (len(public_reviews) + per_page - 1) // per_page)
    nav_row: List[InlineKeyboardButton] = []
    if page > 0:
        nav_row.append(InlineKeyboardButton("⬅️", callback_data=f"reviews_page_{page - 1}"))
    if page < total_pages - 1:
        nav_row.append(InlineKeyboardButton("➡️", callback_data=f"reviews_page_{page + 1}"))
    if nav_row:
        rows.append(nav_row)
    rows.append([InlineKeyboardButton("✍️ Оставить отзыв", callback_data="review_add")])
    rows.append([InlineKeyboardButton("⬅️ Назад в главное меню", callback_data="back_to_main")])
    return InlineKeyboardMarkup(rows)


def get_dtp_confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Подтвердить данные", callback_data="dtp_confirm")],
        [InlineKeyboardButton("❌ Отклонить", callback_data="dtp_cancel")],
    ])


async def route_to_main(update: Update, context: ContextTypes.DEFAULT_TYPE, notice: Optional[str] = None):
    load_user_context_from_storage(update.effective_user.id, context)
    clear_transient_state(context)
    await render_main_message(update, context, build_main_menu_text(context, notice=notice), get_main_menu_kb())
    return ConversationHandler.END


async def cancel_and_back(update: Update, context: ContextTypes.DEFAULT_TYPE):
    return await route_to_main(update, context, notice="❌ Текущее действие отменено.")


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    return await route_to_main(update, context, notice="❌ Текущее действие отменено.")


async def menu_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    return await route_to_main(update, context)


async def show_name_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE, notice: Optional[str] = None):
    lines = []
    if notice:
        lines.extend([notice, ""])
    lines.extend([
        "👋 Привет! Я бот «Страховач».",
        "",
        "Чтобы персонализировать отзывы и приветствие, вы можете указать имя. Это необязательно.",
        "",
        "Выберите действие:",
    ])
    context.user_data["name_prompt"] = True
    await render_main_message(update, context, "\n".join(lines), get_name_choice_kb())


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _, current_name = load_user_context_from_storage(update.effective_user.id, context)
    if current_name:
        return await route_to_main(update, context)
    await show_name_prompt(update, context)
    return NAME_CHOICE


async def begin_name_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await render_main_message(update, context, "✏️ Введите имя, которое будет использоваться в приветствии и отзывах.\n\nОграничение: от 1 до 50 символов.", get_cancel_kb())
    return NAME_INPUT


async def skip_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    return await route_to_main(update, context)


async def handle_name_choice_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await show_name_prompt(update, context, notice="Используйте кнопки ниже, чтобы выбрать действие.")
    return NAME_CHOICE


async def handle_name_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name = update.message.text.strip()
    if not name or len(name) > 50:
        await render_main_message(update, context, "⚠️ Имя должно содержать от 1 до 50 символов.\n\nВведите имя заново:", get_cancel_kb())
        return NAME_INPUT
    context.user_data["name"] = name
    log_name_change(update.effective_user, name)
    return await route_to_main(update, context, notice=f"✅ Имя сохранено: {name}")


async def setname(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await safe_delete_user_message(update)
        await render_main_message(update, context, "ℹ️ Использование команды: /setname ВашеИмя", get_back_to_main_kb())
        return
    new_name = " ".join(context.args).strip()
    if not new_name:
        await safe_delete_user_message(update)
        await render_main_message(update, context, "⚠️ Имя не может быть пустым.", get_back_to_main_kb())
        return
    context.user_data["name"] = new_name
    log_name_change(update.effective_user, new_name)
    await route_to_main(update, context, notice=f"✅ Имя сохранено: {new_name}")


async def namehistory(update: Update, context: ContextTypes.DEFAULT_TYPE):
    previous, current = get_name_history_and_current(update.effective_user.id)
    if not current:
        await safe_delete_user_message(update)
        await render_main_message(update, context, "ℹ️ Вы ещё не устанавливали имя.", get_back_to_main_kb())
        return
    lines = ["📜 История ваших имён", ""]
    if previous:
        lines.append("Прошлые имена:")
        lines.extend(f"• {item}" for item in previous)
        lines.append("")
    lines.append(f"Текущее имя: {current}")
    await safe_delete_user_message(update)
    await render_main_message(update, context, "\n".join(lines), get_back_to_main_kb())


async def show_faq_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = "ℹ️ Справочник по страховым продуктам.\n\nЗдесь собрана актуальная информация по условиям и тарифам. Выберите интересующую категорию:"
    await render_main_message(update, context, text, get_faq_menu_kb())


async def faq_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data
    if data == "menu_faq":
        await show_faq_menu(update, context)
        return
    if data == "faq_doc_kasko_info":
        if KASKO_INFO_PDF.exists():
            with open(KASKO_INFO_PDF, "rb") as file_obj:
                await context.bot.send_document(chat_id=query.message.chat_id, document=file_obj, caption="📄 КАСКО — инфо-лист")
        else:
            await query.answer("PDF отсутствует", show_alert=True)
        return
    if data == "faq_doc_kasko_additional":
        if KASKO_ADDITIONAL_PDF.exists():
            with open(KASKO_ADDITIONAL_PDF, "rb") as file_obj:
                await context.bot.send_document(chat_id=query.message.chat_id, document=file_obj, caption="📎 КАСКО — дополнительные материалы")
        else:
            await query.answer("PDF отсутствует", show_alert=True)
        return
    key = data.replace("faq_", "", 1)
    labels = {"осаго": "🚗 ОСАГО", "каско": "🛡 КАСКО", "клещ": "🕷 Клещ", "дмс": "🏥 ДМС"}
    text = FAQ.get(key, "").strip() or "ℹ️ Для этого раздела информация пока не заполнена."
    await render_main_message(update, context, f"{labels.get(key, 'ℹ️ Раздел')}\n\n{text}", get_faq_item_kb(key))


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await show_faq_menu(update, context)


async def show_policies(update: Update, context: ContextTypes.DEFAULT_TYPE, notice: Optional[str] = None):
    policies = load_policies()
    uid = str(update.effective_user.id)
    user_policies = sort_user_policies(policies.get(uid, {}).get("policies", []))
    if not user_policies:
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Добавить новый полис", callback_data="policy_add")],
            [InlineKeyboardButton("⬅️ Назад в главное меню", callback_data="back_to_main")],
        ])
        await render_main_message(update, context, build_policy_list_text(user_policies, notice=notice), keyboard)
        return
    await render_main_message(update, context, build_policy_list_text(user_policies, notice=notice), get_policies_list_kb(user_policies))


async def mypolicies(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await show_policies(update, context)


async def show_policy_details(update: Update, context: ContextTypes.DEFAULT_TYPE, policy_id: str, notice: Optional[str] = None):
    policies = load_policies()
    uid = str(update.effective_user.id)
    policy = get_policy_by_id(policies, uid, policy_id)
    if not policy:
        await render_main_message(update, context, "❌ Полис не найден.", get_back_to_main_kb())
        return
    await render_main_message(update, context, build_policy_details_text(policy, notice=notice), get_policy_details_kb(policy_id))


async def show_edit_policy_menu(update: Update, context: ContextTypes.DEFAULT_TYPE, policy_id: str):
    policies = load_policies()
    uid = str(update.effective_user.id)
    policy = get_policy_by_id(policies, uid, policy_id)
    if not policy:
        await render_main_message(update, context, "❌ Полис не найден.", get_back_to_main_kb())
        return
    await render_main_message(update, context, f"✏️ Редактирование полиса: {policy['title']}\n\nВыберите поле, которое хотите изменить.", get_policy_edit_kb(policy_id))


async def confirm_delete_policy(update: Update, context: ContextTypes.DEFAULT_TYPE, policy_id: str):
    await render_main_message(update, context, "🗑 Удаление полиса\n\nВы уверены, что хотите удалить этот полис?\nЭто действие нельзя отменить.", get_policy_delete_kb(policy_id))


async def delete_policy(update: Update, context: ContextTypes.DEFAULT_TYPE, policy_id: str):
    policies = load_policies()
    uid = str(update.effective_user.id)
    if uid in policies:
        policies[uid]["policies"] = [item for item in policies[uid]["policies"] if item.get("id") != policy_id]
        save_policies(policies)
    await show_policies(update, context, notice="✅ Полис удалён.")


async def handle_policy_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    data = update.callback_query.data
    if data == "menu_policies":
        await show_policies(update, context)
        return
    if data.startswith("policy_view_"):
        await show_policy_details(update, context, data.replace("policy_view_", "", 1))
        return
    if data.startswith("policy_edit_") and not data.startswith("policy_edit_field_"):
        await show_edit_policy_menu(update, context, data.replace("policy_edit_", "", 1))
        return
    if data.startswith("policy_delete_confirm_"):
        await delete_policy(update, context, data.replace("policy_delete_confirm_", "", 1))
        return
    if data.startswith("policy_delete_"):
        await confirm_delete_policy(update, context, data.replace("policy_delete_", "", 1))
        return

async def start_add_policy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    clear_transient_state(context)
    context.user_data["policy_draft"] = {"notif_days": []}
    text = "➕ Добавление полиса\n\nШаг 1/7: Укажите понятное название для нового полиса.\nНапример: «ОСАГО на Мазду» или «Моё КАСКО»."
    await render_main_message(update, context, text, get_cancel_kb())
    return POLICY_TITLE


async def handle_policy_title(update: Update, context: ContextTypes.DEFAULT_TYPE):
    title = update.message.text.strip()
    if not title or len(title) > 100:
        await render_main_message(update, context, "⚠️ Название должно содержать от 1 до 100 символов.\n\nШаг 1/7: Введите название полиса заново.", get_cancel_kb())
        return POLICY_TITLE
    context.user_data["policy_draft"]["title"] = title
    await render_main_message(update, context, "➕ Добавление полиса\n\nШаг 2/7: Введите дату регистрации в формате ДД.ММ.ГГГГ.\nНапример: 20.07.2025", get_cancel_kb())
    return POLICY_DATE


async def handle_policy_date(update: Update, context: ContextTypes.DEFAULT_TYPE):
    date_text = update.message.text.strip()
    if not validate_date_russian(date_text):
        await render_main_message(update, context, "⚠️ Неверный формат даты.\n\nШаг 2/7: Используйте формат ДД.ММ.ГГГГ.", get_cancel_kb())
        return POLICY_DATE
    context.user_data["policy_draft"]["reg_date"] = parse_russian_date(date_text)
    await render_main_message(update, context, "➕ Добавление полиса\n\nШаг 3/7: Введите срок действия полиса в днях.\nНапример: 365", get_cancel_kb())
    return POLICY_DURATION


async def handle_policy_duration(update: Update, context: ContextTypes.DEFAULT_TYPE):
    duration_text = update.message.text.strip()
    if not validate_days(duration_text):
        await render_main_message(update, context, "⚠️ Нужно указать положительное число дней.\n\nШаг 3/7: Введите срок действия полиса заново.", get_cancel_kb())
        return POLICY_DURATION
    context.user_data["policy_draft"]["duration_days"] = int(duration_text)
    await render_main_message(update, context, "➕ Добавление полиса\n\nШаг 4/7: Выберите период франшизы в днях.\nОтсутствие франшизы означает выплаты с первого дня.", get_policy_franchise_kb())
    return POLICY_FRANCHISE


async def handle_policy_franchise_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["policy_draft"]["franchise_days"] = int(update.callback_query.data.replace("policy_franchise_", "", 1))
    await render_main_message(update, context, "➕ Добавление полиса\n\nШаг 5/7: Добавьте комментарий к полису.\nЕсли комментарий не нужен, отправьте «-».", get_cancel_kb())
    return POLICY_COMMENT


async def handle_policy_franchise_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await render_main_message(update, context, "⚠️ На этом шаге используется выбор кнопкой.\n\nШаг 4/7: Выберите период франшизы в днях.", get_policy_franchise_kb())
    return POLICY_FRANCHISE


async def handle_policy_comment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    comment = update.message.text.strip()
    context.user_data["policy_draft"]["comment"] = "" if comment == "-" else comment
    context.user_data["policy_draft"]["awaiting_custom_notify"] = False
    await render_main_message(update, context, "➕ Добавление полиса\n\nШаг 6/7: Выберите, когда напомнить об окончании полиса.", get_policy_notify_kb())
    return POLICY_NOTIFY


async def handle_policy_notify_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    data = update.callback_query.data
    draft = context.user_data["policy_draft"]
    draft["awaiting_custom_notify"] = False
    if data == "policy_notify_standard":
        draft["notif_days"] = [7, 3]
        await render_main_message(update, context, build_policy_preview_text(draft), get_policy_preview_kb())
        return POLICY_CONFIRM
    if data == "policy_notify_none":
        draft["notif_days"] = []
        await render_main_message(update, context, build_policy_preview_text(draft), get_policy_preview_kb())
        return POLICY_CONFIRM
    draft["awaiting_custom_notify"] = True
    await render_main_message(update, context, "➕ Добавление полиса\n\nШаг 6/7: Введите дни уведомлений через запятую.\nНапример: 14,7,3", get_cancel_kb())
    return POLICY_NOTIFY


async def handle_policy_notify_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    draft = context.user_data.get("policy_draft", {})
    notify_text = update.message.text.strip()
    if not draft.get("awaiting_custom_notify"):
        await render_main_message(update, context, "⚠️ На этом шаге сначала выберите вариант уведомлений кнопкой ниже.", get_policy_notify_kb())
        return POLICY_NOTIFY
    notify_days = validate_notify_days(notify_text)
    if not notify_days:
        await render_main_message(update, context, "⚠️ Укажите корректные числа через запятую.\n\nПример: 14,7,3", get_cancel_kb())
        return POLICY_NOTIFY
    draft["notif_days"] = notify_days
    draft["awaiting_custom_notify"] = False
    await render_main_message(update, context, build_policy_preview_text(draft), get_policy_preview_kb())
    return POLICY_CONFIRM


async def save_policy_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    data = update.callback_query.data
    if data == "policy_cancel":
        clear_transient_state(context)
        return await route_to_main(update, context, notice="❌ Добавление полиса отменено.")
    policy_data = context.user_data.get("policy_draft")
    if not policy_data:
        return await route_to_main(update, context, notice="⚠️ Данные полиса не найдены. Начните заново.")
    policies = load_policies()
    uid = str(update.effective_user.id)
    username = update.effective_user.username or ""
    policies = ensure_user_policies(policies, uid, username)
    new_policy = {
        "id": uuid.uuid4().hex[:8],
        "title": policy_data["title"],
        "reg_date": policy_data["reg_date"],
        "duration_days": policy_data["duration_days"],
        "franchise_days": policy_data["franchise_days"],
        "comment": policy_data.get("comment", ""),
        "notif_days": policy_data["notif_days"],
        "notif_sent": [],
        "end_date": policy_data["end_date"],
    }
    policies[uid]["policies"].append(new_policy)
    save_policies(policies)
    clear_transient_state(context)
    await show_policy_details(update, context, new_policy["id"], notice="✅ Полис успешно сохранён.")
    return ConversationHandler.END


def parse_edit_field_callback(data: str) -> Optional[Tuple[str, str]]:
    match = re.match(r"^policy_edit_field_([^_]+)_(.+)$", data)
    return (match.group(1), match.group(2)) if match else None


def get_edit_prompt(field: str) -> str:
    labels = {
        "title": "новое название полиса",
        "reg_date": "новую дату регистрации в формате ДД.ММ.ГГГГ",
        "duration_days": "новый срок действия в днях",
        "franchise_days": "новую франшизу в днях",
        "comment": "новый комментарий или «-», чтобы очистить поле",
        "notif_days": "дни уведомлений через запятую или «0», чтобы отключить уведомления",
    }
    return f"✏️ Редактирование полиса\n\nВведите {labels.get(field, 'новое значение')}."


async def start_edit_field(update: Update, context: ContextTypes.DEFAULT_TYPE):
    parsed = parse_edit_field_callback(update.callback_query.data)
    if not parsed:
        await render_main_message(update, context, "⚠️ Некорректная команда редактирования.", get_back_to_main_kb())
        return ConversationHandler.END
    policy_id, field = parsed
    context.user_data["edit_policy"] = {"policy_id": policy_id, "field": field}
    await render_main_message(update, context, get_edit_prompt(field), get_cancel_kb())
    return EDIT_POLICY_VALUE


async def handle_edit_field_value(update: Update, context: ContextTypes.DEFAULT_TYPE):
    edit_state = context.user_data.get("edit_policy")
    if not edit_state:
        return await route_to_main(update, context, notice="⚠️ Сессия редактирования истекла.")
    policy_id = edit_state["policy_id"]
    field = edit_state["field"]
    new_value = update.message.text.strip()

    if field == "reg_date":
        if not validate_date_russian(new_value):
            await render_main_message(update, context, "⚠️ Неверный формат даты. Используйте ДД.ММ.ГГГГ.", get_cancel_kb())
            return EDIT_POLICY_VALUE
        new_value = parse_russian_date(new_value)
    elif field in {"duration_days", "franchise_days"}:
        if not validate_days(new_value):
            await render_main_message(update, context, "⚠️ Нужно ввести положительное число дней.", get_cancel_kb())
            return EDIT_POLICY_VALUE
        new_value = int(new_value)
    elif field == "notif_days":
        if new_value in {"0", "-", "нет", "Нет"}:
            new_value = []
        else:
            notify_days = validate_notify_days(new_value)
            if not notify_days:
                await render_main_message(update, context, "⚠️ Введите числа через запятую или «0», чтобы отключить уведомления.", get_cancel_kb())
                return EDIT_POLICY_VALUE
            new_value = notify_days
    elif field == "comment":
        new_value = "" if new_value == "-" else new_value

    policies = load_policies()
    uid = str(update.effective_user.id)
    policy = get_policy_by_id(policies, uid, policy_id)
    if not policy:
        clear_transient_state(context)
        return await route_to_main(update, context, notice="❌ Полис не найден.")

    policy[field] = new_value
    if field in {"reg_date", "duration_days", "franchise_days"}:
        policy["end_date"] = calculate_policy_end_date(policy["reg_date"], policy["duration_days"], policy["franchise_days"])
    if field in {"reg_date", "duration_days", "franchise_days", "notif_days"}:
        policy["notif_sent"] = []
    save_policies(policies)
    clear_transient_state(context)
    await show_policy_details(update, context, policy_id, notice="✅ Полис обновлён.")
    return ConversationHandler.END


async def show_reviews(update: Update, context: ContextTypes.DEFAULT_TYPE, page: int = 0):
    public_reviews = list(reversed([item for item in reload_feedback() if item.get("public")]))
    await render_main_message(update, context, build_reviews_text(public_reviews, page), get_reviews_kb(public_reviews, page))


async def reviews(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await show_reviews(update, context, page=0)


async def reviews_pagination(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await show_reviews(update, context, page=int(update.callback_query.data.replace("reviews_page_", "", 1)))


async def start_review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await render_main_message(update, context, "✍️ Оставьте отзыв о боте.\n\nВаше сообщение будет сохранено и отправлено владельцу на модерацию.", get_cancel_kb())
    return REVIEW_INPUT


async def capture_review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if user_has_review(uid):
        await render_main_message(update, context, "ℹ️ Вы уже оставляли отзыв. Спасибо!", get_back_to_main_kb())
        return ConversationHandler.END
    review_text = update.message.text.strip()
    if len(review_text) < 3:
        await render_main_message(update, context, "⚠️ Отзыв слишком короткий. Напишите чуть подробнее.", get_cancel_kb())
        return REVIEW_INPUT
    feedback = reload_feedback()
    entry = {
        "user_id": uid,
        "name": context.user_data.get("name"),
        "text": review_text,
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "public": False,
    }
    feedback.append(entry)
    save_json(FEEDBACK_PATH, feedback)
    try:
        await context.bot.send_message(chat_id=OWNER_ID, text=("📥 Новый отзыв\n" f"От: {entry['name'] or 'Аноним'} (ID: {uid})\n\n" f"{entry['text']}\n\n" "Чтобы опубликовать отзыв, установите public=true в feedback.json."))
    except Exception as exc:
        logger.error("Ошибка отправки отзыва владельцу: %s", exc)
    await render_main_message(update, context, "✅ Спасибо за ваш отзыв! Он отправлен владельцу на модерацию.", get_back_to_main_kb())
    return ConversationHandler.END


async def analyze_incident_with_ai(description: str) -> dict:
    client = AsyncOpenAI(api_key=OPENAI_API_KEY)
    system_prompt = """You are a professional insurance claim analyst. Your task is to extract structured data from an unstructured Russian-language incident description provided by a policyholder.

Analyze the text and output ONLY a valid JSON object with EXACTLY these four keys:
- \"incident_type\": string — the type of incident (e.g., \"ДТП\", \"Угон\", \"Стихийное бедствие\", \"Повреждение имущества\", \"Другое\").
- \"incident_date\": string — the date of the incident if mentioned (format DD.MM.YYYY), or \"Не указана\" if absent.
- \"damage_details\": string — a concise, professional summary (1-3 sentences) of the damages described.
- \"urgency_level\": string — urgency level based on the description: \"Критический\" (total loss, injuries, vehicle undrivable), \"Высокий\" (significant damage, needs towing), \"Средний\" (moderate damage, drivable), or \"Низкий\" (minor cosmetic damage).

IMPORTANT: Output ONLY the raw JSON object. No markdown, no code blocks, no explanations."""
    response = await client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": description}],
        temperature=0.1,
        max_tokens=300,
        response_format={"type": "json_object"},
    )
    return json.loads(response.choices[0].message.content)


async def dtp_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    clear_transient_state(context)
    text = "🚨 ИИ-ассистент для регистрации ДТП\n\nОпишите инцидент в свободной форме. Укажите:\n• что произошло и где\n• когда это случилось\n• какие повреждения получены\n\nПосле этого я превращу описание в структурированную заявку."
    await render_main_message(update, context, text, get_cancel_kb())
    return DTP_DESCRIPTION


async def dtp_process_description(update: Update, context: ContextTypes.DEFAULT_TYPE):
    description = update.message.text.strip()
    if len(description) < 10:
        await render_main_message(update, context, "⚠️ Описание слишком короткое.\n\nОпишите инцидент подробнее, чтобы ИИ смог корректно его разобрать.", get_cancel_kb())
        return DTP_DESCRIPTION
    await render_main_message(update, context, "⏳ ИИ-ассистент анализирует ваше описание. Пожалуйста, подождите.", None)
    try:
        claim_data = await analyze_incident_with_ai(description)
    except json.JSONDecodeError as exc:
        logger.error("AI вернул невалидный JSON: %s", exc)
        await render_main_message(update, context, "⚠️ ИИ вернул некорректный ответ. Попробуйте описать ситуацию заново.", get_cancel_kb())
        return DTP_DESCRIPTION
    except Exception as exc:
        logger.error("Ошибка запроса к OpenAI API: %s", exc)
        await render_main_message(update, context, "⚠️ Не удалось связаться с AI-сервисом. Попробуйте позже или свяжитесь с агентом напрямую.", get_back_to_main_kb())
        return ConversationHandler.END
    context.user_data["dtp_claim"] = {
        "original_text": description,
        "parsed": claim_data,
        "user_id": update.effective_user.id,
        "username": update.effective_user.username or update.effective_user.first_name or "Аноним",
        "timestamp": datetime.now().strftime("%d.%m.%Y %H:%M"),
    }
    urgency_emoji = {"Критический": "🔴", "Высокий": "🟠", "Средний": "🟡", "Низкий": "🟢"}.get(claim_data.get("urgency_level", ""), "⚪")
    summary = (
        "📋 Черновик заявки о ДТП\n\n"
        f"Тип инцидента: {claim_data.get('incident_type', 'Не определён')}\n"
        f"Дата инцидента: {claim_data.get('incident_date', 'Не указана')}\n"
        f"Срочность: {urgency_emoji} {claim_data.get('urgency_level', 'Не определена')}\n"
        f"Повреждения: {claim_data.get('damage_details', 'Нет данных')}\n\n"
        "Подтверждаете отправку заявки агенту?"
    )
    await render_main_message(update, context, summary, get_dtp_confirm_kb())
    return DTP_CONFIRM


async def dtp_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    data = update.callback_query.data
    if data == "dtp_cancel":
        clear_transient_state(context)
        return await route_to_main(update, context, notice="❌ Заявка отменена.")
    claim = context.user_data.get("dtp_claim")
    if not claim:
        return await route_to_main(update, context, notice="⚠️ Данные заявки не найдены. Начните заново.")
    parsed = claim["parsed"]
    urgency_emoji = {"Критический": "🔴", "Высокий": "🟠", "Средний": "🟡", "Низкий": "🟢"}.get(parsed.get("urgency_level", ""), "⚪")
    owner_msg = (
        "🚨 Новая заявка о ДТП (AI Claim)\n\n"
        f"Пользователь: @{claim['username']} (ID: {claim['user_id']})\n"
        f"Время подачи: {claim['timestamp']}\n\n"
        f"Тип: {parsed.get('incident_type', 'Н/Д')}\n"
        f"Дата ДТП: {parsed.get('incident_date', 'Н/Д')}\n"
        f"Срочность: {urgency_emoji} {parsed.get('urgency_level', 'Н/Д')}\n"
        f"Повреждения: {parsed.get('damage_details', 'Н/Д')}\n\n"
        "Оригинальное описание:\n"
        f"{claim['original_text']}"
    )
    try:
        await context.bot.send_message(chat_id=OWNER_ID, text=owner_msg)
        await render_main_message(update, context, "✅ Заявка успешно отправлена.\n\nАгент свяжется с вами в ближайшее время.", get_back_to_main_kb())
    except Exception as exc:
        logger.error("Ошибка отправки заявки ДТП владельцу: %s", exc)
        await render_main_message(update, context, "⚠️ Не удалось отправить заявку. Свяжитесь с агентом напрямую.", get_back_to_main_kb())
    clear_transient_state(context)
    return ConversationHandler.END

async def mute_promotions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = str(update.effective_user.id)
    context.user_data["muted_promos"] = True
    policies = load_policies()
    if user_id in policies:
        policies[user_id].setdefault("settings", {})["muted_promos"] = True
        save_policies(policies)
    await safe_delete_user_message(update)
    await render_main_message(update, context, "✅ Промо-сообщения отключены.", get_back_to_main_kb())


async def unmute_promotions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = str(update.effective_user.id)
    context.user_data["muted_promos"] = False
    policies = load_policies()
    if user_id in policies:
        policies[user_id].setdefault("settings", {})["muted_promos"] = False
        save_policies(policies)
    await safe_delete_user_message(update)
    await render_main_message(update, context, "✅ Промо-сообщения снова включены.", get_back_to_main_kb())


async def edit_faq(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != OWNER_ID:
        await safe_delete_user_message(update)
        await render_main_message(update, context, "⚠️ Эта команда доступна только владельцу бота.", get_back_to_main_kb())
        return
    try:
        _, key, *text_parts = update.message.text.split(maxsplit=2)
        if key not in FAQ:
            await safe_delete_user_message(update)
            await render_main_message(update, context, f"⚠️ Ключ «{key}» не найден.\n\nДоступные ключи: {', '.join(FAQ.keys())}", get_back_to_main_kb())
            return
        FAQ[key] = " ".join(text_parts) if text_parts else ""
        save_json(FAQ_PATH, FAQ)
        await safe_delete_user_message(update)
        await render_main_message(update, context, f"✅ FAQ обновлён: {key}", get_back_to_main_kb())
    except Exception as exc:
        logger.error("Ошибка при редактировании FAQ: %s", exc)
        await safe_delete_user_message(update)
        await render_main_message(update, context, "ℹ️ Использование: /edit ключ текст", get_back_to_main_kb())


async def check_notifications(context: ContextTypes.DEFAULT_TYPE):
    try:
        policies = load_policies()
        today = datetime.now().date()
        notified_users = set()
        for uid, user_data in policies.items():
            if not user_data.get("policies"):
                continue
            for policy in user_data["policies"]:
                try:
                    end_date = datetime.strptime(policy.get("end_date", calculate_policy_end_date(policy["reg_date"], policy["duration_days"], policy["franchise_days"])), "%Y-%m-%d").date()
                    for notify_days in policy.get("notif_days", []):
                        notify_date = end_date - timedelta(days=notify_days)
                        if notify_date == today and str(notify_days) not in policy.get("notif_sent", []) and uid not in notified_users:
                            try:
                                text = (
                                    "⏰ Напоминание о полисе\n\n"
                                    f"Полис «{policy['title']}» истекает через {notify_days} дн.\n"
                                    f"Дата окончания: {format_date_russian(end_date.strftime('%Y-%m-%d'))}\n\n"
                                    "Обсудите продление с агентом:"
                                )
                                await context.bot.send_message(chat_id=int(uid), text=text, reply_markup=get_inline_cta(0))
                                policy.setdefault("notif_sent", []).append(str(notify_days))
                                notified_users.add(uid)
                            except Exception as exc:
                                logger.error("Ошибка отправки уведомления пользователю %s: %s", uid, exc)
                except Exception as exc:
                    logger.error("Ошибка обработки полиса %s пользователя %s: %s", policy.get("id"), uid, exc)
        save_policies(policies)
    except Exception as exc:
        logger.error("Ошибка в проверке уведомлений: %s", exc)


async def weekly_fomo_broadcast(context: ContextTypes.DEFAULT_TYPE):
    try:
        policies = load_policies()
        for uid_str in policies:
            try:
                uid = int(uid_str)
                if policies[uid_str].get("settings", {}).get("muted_promos", False):
                    continue
                await context.bot.send_message(
                    uid,
                    "🚀 ТОП-5 случаев выплат по КАСКО за неделю:\n\n"
                    "1. ДТП с оленем — 340 000 ₽\n"
                    "2. Град размером с яйцо — 210 000 ₽\n"
                    "3. Угон ночью — 1 200 000 ₽\n\n"
                    "Подробности и персональная защита у агента:",
                    reply_markup=get_inline_cta(0),
                )
            except Exception as exc:
                logger.error("Ошибка отправки FOMO-рассылки пользователю %s: %s", uid_str, exc)
    except Exception as exc:
        logger.error("Ошибка в FOMO-рассылке: %s", exc)


async def generate_daily_report(context: ContextTypes.DEFAULT_TYPE):
    try:
        if not CSV_LOG_PATH.exists():
            return
        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        count = 0
        unique_users = set()
        variants = []
        with open(CSV_LOG_PATH, "r", encoding="utf-8") as f:
            reader = csv.reader(f)
            for row in reader:
                if not row:
                    continue
                timestamp, chat_id, variant_id, _message = row
                if timestamp.startswith(yesterday):
                    count += 1
                    unique_users.add(chat_id)
                    variants.append(variant_id)
        most_common = "N/A"
        if variants:
            counts = {}
            for value in variants:
                counts[value] = counts.get(value, 0) + 1
            most_common = max(counts, key=counts.get)
        report = f"📊 Отчёт по CTA за {yesterday}\nПоказов: {count}\nУникальных пользователей: {len(unique_users)}\nСамый популярный вариант: {most_common}"
        await context.bot.send_message(OWNER_ID, report)
    except Exception as exc:
        logger.error("Ошибка генерации отчёта: %s", exc)
        await context.bot.send_message(OWNER_ID, f"⚠️ Ошибка генерации отчёта: {exc}")


async def handle_unexpected_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await route_to_main(update, context, notice="ℹ️ Используйте кнопки в главном сообщении для навигации.")


def main():
    PDF_DIR.mkdir(exist_ok=True)
    if not CSV_LOG_PATH.exists():
        with open(CSV_LOG_PATH, "w", encoding="utf-8", newline="") as f:
            csv.writer(f).writerow(["timestamp", "chat_id", "variant_id", "message"])

    load_json(FAQ_PATH, {"осаго": "", "каско": "", "клещ": "", "дмс": ""})
    load_json(FEEDBACK_PATH, [])
    load_json(NAME_HISTORY_PATH, {})
    load_json(POLICIES_PATH, {})

    if not TOKEN:
        logger.error("Токен бота не найден. Убедитесь, что TELEGRAM_BOT_TOKEN установлен.")
        return

    app = ApplicationBuilder().token(TOKEN).build()
    app.bot_data["clients_this_week"] = 0

    jq = app.job_queue
    jq.run_repeating(check_notifications, interval=3600, first=10)
    jq.run_daily(weekly_fomo_broadcast, time=time(hour=10, minute=0), days=(0,))
    jq.run_daily(generate_daily_report, time=time(hour=23, minute=59))

    base_fallbacks = [
        CommandHandler("cancel", cancel_command),
        CommandHandler("menu", menu_command),
        CallbackQueryHandler(cancel_and_back, pattern=r"^back_to_main$"),
    ]

    app.add_handler(
        ConversationHandler(
            entry_points=[CommandHandler("start", start)],
            states={
                NAME_CHOICE: [
                    CallbackQueryHandler(begin_name_input, pattern=r"^name_enter$"),
                    CallbackQueryHandler(skip_name, pattern=r"^name_skip$"),
                    MessageHandler(filters.TEXT & ~filters.COMMAND, handle_name_choice_text),
                ],
                NAME_INPUT: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_name_input)],
            },
            fallbacks=base_fallbacks,
            allow_reentry=True,
        )
    )

    app.add_handler(
        ConversationHandler(
            entry_points=[CommandHandler("addpolicy", start_add_policy), CallbackQueryHandler(start_add_policy, pattern=r"^policy_add$")],
            states={
                POLICY_TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_policy_title)],
                POLICY_DATE: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_policy_date)],
                POLICY_DURATION: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_policy_duration)],
                POLICY_FRANCHISE: [
                    CallbackQueryHandler(handle_policy_franchise_choice, pattern=r"^policy_franchise_(0|5|15)$"),
                    MessageHandler(filters.TEXT & ~filters.COMMAND, handle_policy_franchise_text),
                ],
                POLICY_COMMENT: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_policy_comment)],
                POLICY_NOTIFY: [
                    CallbackQueryHandler(handle_policy_notify_choice, pattern=r"^policy_notify_(standard|none|custom)$"),
                    MessageHandler(filters.TEXT & ~filters.COMMAND, handle_policy_notify_text),
                ],
                POLICY_CONFIRM: [CallbackQueryHandler(save_policy_callback, pattern=r"^(policy_save|policy_cancel)$")],
            },
            fallbacks=base_fallbacks,
            allow_reentry=True,
        )
    )

    app.add_handler(
        ConversationHandler(
            entry_points=[CallbackQueryHandler(start_edit_field, pattern=r"^policy_edit_field_")],
            states={EDIT_POLICY_VALUE: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_edit_field_value)]},
            fallbacks=base_fallbacks,
            allow_reentry=True,
        )
    )

    app.add_handler(
        ConversationHandler(
            entry_points=[CallbackQueryHandler(start_review, pattern=r"^review_add$")],
            states={REVIEW_INPUT: [MessageHandler(filters.TEXT & ~filters.COMMAND, capture_review)]},
            fallbacks=base_fallbacks,
            allow_reentry=True,
        )
    )

    app.add_handler(
        ConversationHandler(
            entry_points=[CommandHandler("dtp", dtp_start), CallbackQueryHandler(dtp_start, pattern=r"^dtp_start$")],
            states={
                DTP_DESCRIPTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, dtp_process_description)],
                DTP_CONFIRM: [CallbackQueryHandler(dtp_confirm_callback, pattern=r"^dtp_(confirm|cancel)$")],
            },
            fallbacks=base_fallbacks,
            allow_reentry=True,
        )
    )

    app.add_handler(CommandHandler("menu", menu_command))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("setname", setname))
    app.add_handler(CommandHandler("namehistory", namehistory))
    app.add_handler(CommandHandler("reviews", reviews))
    app.add_handler(CommandHandler("mypolicies", mypolicies))
    app.add_handler(CommandHandler("edit", edit_faq))
    app.add_handler(CommandHandler("mute_promotions", mute_promotions))
    app.add_handler(CommandHandler("unmute_promotions", unmute_promotions))
    app.add_handler(CommandHandler("cancel", cancel_command))

    app.add_handler(CallbackQueryHandler(route_to_main, pattern=r"^back_to_main$"))
    app.add_handler(CallbackQueryHandler(handle_policy_callbacks, pattern=r"^(menu_policies|policy_view_|policy_edit_|policy_delete_|policy_delete_confirm_)"))
    app.add_handler(CallbackQueryHandler(faq_button, pattern=r"^(menu_faq|faq_осаго|faq_каско|faq_клещ|faq_дмс|faq_doc_kasko_info|faq_doc_kasko_additional)$"))
    app.add_handler(CallbackQueryHandler(reviews, pattern=r"^menu_reviews$"))
    app.add_handler(CallbackQueryHandler(reviews_pagination, pattern=r"^reviews_page_\d+$"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_unexpected_text))

    logger.info("Бот запущен в single-message inline-режиме.")
    app.run_polling()


if __name__ == "__main__":
    main()
