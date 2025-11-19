import asyncio
import csv
import os
import re
import time
from dataclasses import dataclass
from typing import Optional

from aiogram import Bot, Dispatcher, F, Router, html
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, User,
    ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove,
    InlineKeyboardMarkup, InlineKeyboardButton,
)
from dotenv import load_dotenv
import os

# --- Load env ---
load_dotenv()  # локальный .env для запуска на ПК, переменные Fly это не портит

BOT_TOKEN = os.getenv("BOT_TOKEN")
MANAGER_CHAT_ID_RAW = os.getenv("MANAGER_CHAT_ID")

# Отладка: один раз при старте увидим в логах, что реально прочиталось
print("ENV DEBUG: BOT_TOKEN is set:", bool(BOT_TOKEN), "MANAGER_CHAT_ID_RAW:", repr(MANAGER_CHAT_ID_RAW))

try:
    MANAGER_CHAT_ID = int(MANAGER_CHAT_ID_RAW) if MANAGER_CHAT_ID_RAW else 0
except ValueError:
    print("ENV DEBUG: bad MANAGER_CHAT_ID_RAW:", repr(MANAGER_CHAT_ID_RAW))
    MANAGER_CHAT_ID = 0

RATE_LIMIT_SECONDS = int(os.getenv("RATE_LIMIT_SECONDS", "3"))
STOPWORDS_FILE = os.getenv("STOPWORDS_FILE", "stopwords.txt")
OFFER_URL = os.getenv("OFFER_URL", "https://example.com/offer.html")
PRIVACY_URL = os.getenv("PRIVACY_URL", "https://example.com/privacy.html")

GOOGLE_SHEETS_ENABLED = os.getenv("GOOGLE_SHEETS_ENABLED", "false").lower() == "true"
GS_CREDENTIALS_JSON = os.getenv("GOOGLE_SHEETS_CREDENTIALS_JSON", "./service_account.json")
GS_SPREADSHEET_NAME = os.getenv("GOOGLE_SHEETS_SPREADSHEET_NAME", "HaoCheck Leads")

# ВРЕМЕННО: только логируем проблему, НЕ падаем
if not BOT_TOKEN or MANAGER_CHAT_ID == 0:
    print("ENV ERROR: BOT_TOKEN or MANAGER_CHAT_ID not configured correctly")
    # НИКАКОГО raise здесь нет!


# --- Optional Google Sheets ---
gs = None
if GOOGLE_SHEETS_ENABLED:
    try:
        import gspread
        from oauth2client.service_account import ServiceAccountCredentials
        scope = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
        creds = ServiceAccountCredentials.from_json_keyfile_name(GS_CREDENTIALS_JSON, scope)
        gc = gspread.authorize(creds)
        try:
            sh = gc.open(GS_SPREADSHEET_NAME)
        except Exception:
            sh = gc.create(GS_SPREADSHEET_NAME)
        ws = sh.sheet1
        header = ["Timestamp", "UserID", "Username", "Name", "Phone", "Service", "Channel", "Comment", "ChatLink", "Consent"]
        if ws.row_values(1) != header:
            ws.clear()
            ws.append_row(header)
        gs = ws
    except Exception as e:
        print("Google Sheets disabled due to error:", e)
        gs = None

# --- Stopwords (regex with word boundaries) ---
STOPWORDS = set()
if os.path.exists(STOPWORDS_FILE):
    with open(STOPWORDS_FILE, "r", encoding="utf-8") as f:
        STOPWORDS = {w.strip().lower() for w in f if w.strip()}
STOP_RE = re.compile(r'\b(' + "|".join(map(re.escape, STOPWORDS)) + r')\b', re.I) if STOPWORDS else None

# --- Anti-flood memory (separate for msg/callback) ---
last_msg_at = {}
last_cb_at = {}

def anti_flood(user_id: int, is_callback: bool = False) -> bool:
    now = time.time()
    store = last_cb_at if is_callback else last_msg_at
    last = store.get(user_id, 0)
    if now - last < RATE_LIMIT_SECONDS:
        return False
    store[user_id] = now
    return True

# --- Bot & dispatcher ---
bot = Bot(
    BOT_TOKEN,
    default=DefaultBotProperties(
        parse_mode="HTML",
        link_preview_is_disabled=True
    )
)
dp = Dispatcher()
r = Router()
dp.include_router(r)

# --- Domain buttons ---
SERVICES = [
    "Контроль качества",
    "Маркировка",
    "Доработка упаковки",
    "Возврат брака",
    "Подготовка к отгрузке",
    "Помощь в закупе",
]
CHANNELS = ["Позвонить", "Telegram", "WhatsApp"]

def kb_main():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Получить расчёт")],
            [KeyboardButton(text="Связаться с менеджером")],
        ],
        resize_keyboard=True
    )

def kb_services():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=s)] for s in SERVICES],
        resize_keyboard=True
    )

def kb_channels():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=c)] for c in CHANNELS],
        resize_keyboard=True
    )

def kb_consent(checked=False, submitted=False):
    if submitted:
        return None
    label = "☑ Я даю согласие" if checked else "☐ Я даю согласие"
    rows = [[InlineKeyboardButton(text=label, callback_data="consent_toggle")]]
    if checked:
        rows.append([InlineKeyboardButton(text="Отправить заявку", callback_data="submit_lead")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def kb_contact_inline():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Позвонить", url="tel:+860000000000")],
        [InlineKeyboardButton(text="Telegram", url="https://t.me/your_bot")],
        [InlineKeyboardButton(text="WhatsApp", url="https://wa.me/79937240616")],
    ])

# --- State machine ---
class LeadForm(StatesGroup):
    name = State()
    phone = State()
    service = State()
    channel = State()
    comment = State()
    consent = State()

@dataclass
class LeadData:
    name: str = ""
    phone: str = ""
    service: str = ""
    channel: str = ""
    comment: str = ""
    consent: bool = False
    tg_link: str = ""
    submitted: bool = False  # prevent duplicates

# --- Helpers ---
PHONE_RE = re.compile(r'^\+?\d[\d\s\-\(\)]{6,}$')

def has_bad_words(text: str) -> bool:
    if not text or not STOP_RE:
        return False
    return STOP_RE.search(text) is not None

def user_link(message: Message) -> str:
    uid = message.from_user.id
    return f"tg://user?id={uid}"

async def send_to_managers(data: LeadData, user: User):
    """Отправка карточки лида менеджерам + бэкап (CSV/Sheets)."""
    title = "🆕 Заявка на расчёт"
    lines = [
        f"<b>{title}</b>",
        f"<b>Имя:</b> {html.quote(data.name)}",
        f"<b>Телефон:</b> {html.quote(data.phone)}",
        f"<b>Услуга:</b> {html.quote(data.service)}",
        f"<b>Канал связи:</b> {html.quote(data.channel)}",
        f"<b>Комментарий:</b> {html.quote(data.comment) if data.comment else '—'}",
        f"<b>Согласие ПДн:</b> {'да' if data.consent else 'нет'}",
        f"<b>Ссылка на переписку:</b> {data.tg_link}",
        f"<b>UserID:</b> {user.id}" + (f" | <b>Username:</b> @{user.username}" if user.username else ""),
    ]
    text = "\n".join(lines)
    await bot.send_message(chat_id=MANAGER_CHAT_ID, text=text)

    # Backup row
    try:
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        row = [ts, user.id, user.username or "", data.name, data.phone,
               data.service, data.channel, data.comment, data.tg_link, str(data.consent)]
        if gs:
            gs.append_row(row, value_input_option="RAW")
        else:
            os.makedirs("backups", exist_ok=True)
            fn = os.path.join("backups", "leads.csv")
            create_header = not os.path.exists(fn)
            with open(fn, "a", encoding="utf-8", newline="") as f:
                w = csv.writer(f, delimiter=";")
                if create_header:
                    w.writerow(["Timestamp","UserID","Username","Name","Phone","Service","Channel","Comment","ChatLink","Consent"])
                w.writerow(row)
    except Exception as e:
        await bot.send_message(chat_id=MANAGER_CHAT_ID, text=f"⚠️ Ошибка бэкапа: {e}")

# --- Handlers ---
@r.message(Command("start"))
async def on_start(m: Message, state: FSMContext):
    # антифлуд убран для мгновенной реакции
    await state.clear()
    hello = (
        "Приветствую! Я бот фулфилмента HaoCheck 🤗\n\n"
        "Я помогу быстро оставить заявку на расчёт или связаться с менеджером 👌\n"
        "Хочу напомнить, что <b>мы дарим скидку 15% нашим новым клиентам на проверку первой партии</b> — начнём сотрудничество с выгоды 👐\n\n"
        "Выберите действие:"
    )
    await m.answer(hello, reply_markup=kb_main())

@r.message(Command("help"))
async def on_help(m: Message):
    await m.answer("Команды: /start, /cancel, /health\n"
                   "• «Получить расчёт» — заполнить заявку\n"
                   "• «Связаться с менеджером» — контакты")

@r.message(Command("cancel"))
async def on_cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Анкета сброшена. Чем могу помочь?", reply_markup=kb_main())

@r.message(Command("health"))
async def on_health(m: Message):
    await m.answer("OK")

@r.message(F.text == "Связаться с менеджером")
async def contact_manager(m: Message):
    # антифлуд убран
    await m.answer("Связаться с менеджером:", reply_markup=kb_contact_inline())

@r.message(F.text == "Получить расчёт")
async def start_lead(m: Message, state: FSMContext):
    # антифлуд убран
    await state.set_state(LeadForm.name)
    await state.update_data(lead=LeadData(tg_link=user_link(m)).__dict__)
    await m.answer("Как к Вам обращаться? 😊\n(укажите имя)", reply_markup=ReplyKeyboardRemove())

@r.message(LeadForm.name)
async def step_name(m: Message, state: FSMContext):
    if not m.text or len(m.text.strip()) < 2:
        await m.answer("Пожалуйста, укажите имя (минимум 2 символа).")
        return
    data = await state.get_data()
    lead = LeadData(**data["lead"])
    lead.name = m.text.strip()
    await state.update_data(lead=lead.__dict__)
    await state.set_state(LeadForm.phone)
    await m.answer("Укажите номер телефона 📞\n(начиная с +7 или 8)", reply_markup=ReplyKeyboardRemove())

@r.message(LeadForm.phone)
async def step_phone(m: Message, state: FSMContext):
    phone = (m.text or "").strip()
    if not re.match(r'^(\+7|8)\s*\d[\d\s\-()]{6,}$', phone) and not re.match(r'^\+?\d[\d\s\-()]{6,}$', phone):
        await m.answer("Пожалуйста, укажите корректный телефон (пример: +7 999 123 45 67).")
        return
    data = await state.get_data()
    lead = LeadData(**data["lead"])
    lead.phone = phone
    await state.update_data(lead=lead.__dict__)
    await state.set_state(LeadForm.service)
    await m.answer("Выберите услугу, наиболее интересующую Вас 📔", reply_markup=kb_services())

@r.message(LeadForm.service)
async def step_service(m: Message, state: FSMContext):
    if m.text not in SERVICES:
        await m.answer("Выберите услугу из списка кнопок ниже.", reply_markup=kb_services())
        return
    data = await state.get_data()
    lead = LeadData(**data["lead"])
    lead.service = m.text
    await state.update_data(lead=lead.__dict__)
    await state.set_state(LeadForm.channel)
    await m.answer("Как удобнее связаться с Вами? 😊", reply_markup=kb_channels())

@r.message(LeadForm.channel)
async def step_channel(m: Message, state: FSMContext):
    if m.text not in CHANNELS:
        await m.answer("Выберите вариант связи кнопкой ниже:", reply_markup=kb_channels())
        return
    data = await state.get_data()
    lead = LeadData(**data["lead"])
    lead.channel = m.text
    await state.update_data(lead=lead.__dict__)
    await state.set_state(LeadForm.comment)
    await m.answer(
        "Кратко опишите товар/объём/требования или оставьте комментарий 🖋\n(чтобы пропустить поставьте «-»)",
        reply_markup=ReplyKeyboardRemove()
    )

@r.message(LeadForm.comment)
async def step_comment(m: Message, state: FSMContext):
    comment = (m.text or "").strip()
    if comment != "-" and has_bad_words(comment):
        await m.answer("Похоже, сообщение содержит недопустимое слово. Уточните формулировку.")
        return
    data = await state.get_data()
    lead = LeadData(**data["lead"])
    lead.comment = "" if comment == "-" else comment
    await state.update_data(lead=lead.__dict__)
    await state.set_state(LeadForm.consent)

    consent_text = (
        "Далее простая формальность 😊 :\n"
        f"Я даю согласие на обработку персональных данных и принимаю. "
    )
    await m.answer(consent_text, reply_markup=kb_consent())

@r.callback_query(F.data == "consent_toggle")
async def on_consent(cb, state: FSMContext):
    if not anti_flood(cb.from_user.id, is_callback=True):
        await cb.answer()
        return
    data = await state.get_data()
    lead = LeadData(**data["lead"])
    if lead.submitted:
        await cb.answer("Заявка уже отправлена", show_alert=True)
        return
    lead.consent = not lead.consent
    await state.update_data(lead=lead.__dict__)
    await cb.message.edit_reply_markup(reply_markup=kb_consent(checked=lead.consent))
    await cb.answer()

@r.callback_query(F.data == "submit_lead")
async def on_submit(cb, state: FSMContext):
    if not anti_flood(cb.from_user.id, is_callback=True):
        await cb.answer()
        return
    data = await state.get_data()
    lead = LeadData(**data["lead"])
    if lead.submitted:
        await cb.answer("Заявка уже отправлена", show_alert=True)
        return
    if not lead.consent:
        await cb.answer("Нужно подтвердить согласие", show_alert=True)
        return

    lead.submitted = True
    await state.update_data(lead=lead.__dict__)
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    # ВАЖНО: передаём пользователя, а не сообщение бота
    await send_to_managers(lead, cb.from_user)
    await cb.message.answer(
        "Благодарим Вас за обращение 🤗\n"
        "Я уже передала менеджеру всю информацию 👌\n"
        "С Вами свяжутся в ближайшее время!",
        reply_markup=kb_main()
    )
    await state.clear()
    await cb.answer("Заявка отправлена")

async def main():
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
