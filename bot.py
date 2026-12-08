import asyncio
import logging
import re
import sqlite3
from typing import List, Tuple, Optional

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode, ChatMemberStatus
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message,
    CallbackQuery,
    ChatJoinRequest,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardRemove,
)
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

from config import BOT_TOKEN, ADMINS, STORAGE_CHANNEL_ID, DB_NAME

import os
from aiohttp import web
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# ==================== BAZA (SQLITE) ====================
class Database:
    def __init__(self, db_path: str):
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.cursor = self.conn.cursor()
        self.create_tables()

    def create_tables(self):
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id INTEGER UNIQUE NOT NULL,
                title TEXT NOT NULL,
                invite_link TEXT NOT NULL
            )
        """)
               self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS join_requests (
                channel_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (channel_id, user_id)
            )
        """)
               self.cursor.execute("""
            CREATE TABLE IF NOT EXISTS movies (
                code TEXT PRIMARY KEY,
                file_id TEXT NOT NULL,
                caption TEXT DEFAULT '',
                views INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        self.conn.commit()

    def add_join_request(self, channel_id: int, user_id: int):
        self.cursor.execute(
            "INSERT OR IGNORE INTO join_requests (channel_id, user_id) VALUES (?, ?)",
            (channel_id, user_id),
        )
        self.conn.commit()

    def has_join_request(self, channel_id: int, user_id: int) -> bool:
        self.cursor.execute(
            "SELECT 1 FROM join_requests WHERE channel_id = ? AND user_id = ?",
            (channel_id, user_id),
        )
        return self.cursor.fetchone() is not None
 # --- Users ---
    def add_user(self, user_id: int, username: str, full_name: str):
        self.cursor.execute("""
            INSERT INTO users (user_id, username, full_name)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                full_name = excluded.full_name
        """, (user_id, username or "", full_name or ""))
        self.conn.commit()

    def get_all_users(self) -> List[int]:
        self.cursor.execute("SELECT user_id FROM users")
        return [row[0] for row in self.cursor.fetchall()]

    def users_count(self) -> int:
        self.cursor.execute("SELECT COUNT(*) FROM users")
        return self.cursor.fetchone()[0]

    # --- Channels ---
    def add_channel(self, channel_id: int, title: str, invite_link: str) -> bool:
        try:
            self.cursor.execute("""
                INSERT INTO channels (channel_id, title, invite_link)
                VALUES (?, ?, ?)
                ON CONFLICT(channel_id) DO UPDATE SET
                    title = excluded.title,
                    invite_link = excluded.invite_link
            """, (channel_id, title, invite_link))
            self.conn.commit()
            return True
        except Exception as e:
            logger.error(f"Kanal qo'shishda xato: {e}")
            return False

    def remove_channel(self, channel_id: int) -> bool:
        self.cursor.execute("DELETE FROM channels WHERE channel_id = ?", (channel_id,))
        self.conn.commit()
        return self.cursor.rowcount > 0

    def get_channels(self) -> List[Tuple[int, str, str]]:
        self.cursor.execute("SELECT channel_id, title, invite_link FROM channels ORDER BY id ASC")
        return self.cursor.fetchall()

    # --- Movies ---
    def add_movie(self, code: str, file_id: str, caption: str = "") -> bool:
        clean_code = code.strip().lower()
        try:
            self.cursor.execute("""
                INSERT INTO movies (code, file_id, caption)
                VALUES (?, ?, ?)
                ON CONFLICT(code) DO UPDATE SET
                    file_id = excluded.file_id,
                    caption = excluded.caption
            """, (clean_code, file_id, caption))
            self.conn.commit()
            return True
        except Exception as e:
            logger.error(f"Kino qo'shishda xato: {e}")
            return False

    def get_movie(self, code: str) -> Optional[Tuple[str, str, str, int]]:
        clean_code = code.strip().lower()
        self.cursor.execute(
            "SELECT code, file_id, caption, views FROM movies WHERE code = ?",
            (clean_code,)
        )
        return self.cursor.fetchone()

    def increment_views(self, code: str):
        clean_code = code.strip().lower()
        self.cursor.execute(
            "UPDATE movies SET views = views + 1 WHERE code = ?",
            (clean_code,)
        )
        self.conn.commit()

    def delete_movie(self, code: str) -> bool:
        clean_code = code.strip().lower()
        self.cursor.execute("DELETE FROM movies WHERE code = ?", (clean_code,))
        self.conn.commit()
        return self.cursor.rowcount > 0

    def get_recent_movies(self, limit: int = 20) -> List[Tuple[str, str, int]]:
        self.cursor.execute(
            "SELECT code, caption, views FROM movies ORDER BY created_at DESC LIMIT ?",
            (limit,)
        )
        return self.cursor.fetchall()

    def movies_count(self) -> int:
        self.cursor.execute("SELECT COUNT(*) FROM movies")
        return self.cursor.fetchone()[0]


db = Database(DB_NAME)


# ==================== HOLATLAR (FSM) ====================
class AdminStates(StatesGroup):
    waiting_movie_code = State()
    waiting_movie_video = State()
    waiting_delete_movie_code = State()
    waiting_channel_id = State()
    waiting_channel_link = State()
    waiting_broadcast_msg = State()


# ==================== YORDAMCHI FUNKSIYALAR ====================
def is_admin(user_id: int) -> bool:
    return user_id in ADMINS


def admin_main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="➕ Kino qo'shish"), KeyboardButton(text="🗑 Kino o'chirish")],
            [KeyboardButton(text="📢 Kanal qo'shish"), KeyboardButton(text="📋 Kanallar ro'yxati")],
            [KeyboardButton(text="🎬 Kino kodlari"), KeyboardButton(text="📊 Statistika")],
            [KeyboardButton(text="📨 Xabar yuborish"), KeyboardButton(text="🔙 Foydalanuvchi rejimi")],
        ],
        resize_keyboard=True
    )


def user_main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🔎 Kino kodi bilan izlash")],
        ],
        resize_keyboard=True
    )


def cancel_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="❌ Bekor qilish")]],
        resize_keyboard=True
    )


async def get_unsubscribed_channels(bot: Bot, user_id: int) -> List[Tuple[int, str, str]]:
    """Foydalanuvchi obuna bo'lmagan kanallar ro'yxatini qaytaradi."""
    if is_admin(user_id):
        return []

    channels = db.get_channels()
    not_subscribed = []

    allowed_statuses = {
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.CREATOR,
    }

    for ch_id, title, link in channels:
        try:
            member = await bot.get_chat_member(chat_id=ch_id, user_id=user_id)
            if member.status not in allowed_statuses:
                                       if db.has_join_request(ch_id, user_id):
                        continue

           not_subscribed.append((ch_id, title, link))
        except Exception as e:
            logger.warning(f"Kanalni tekshirishda xato ({ch_id}): {e}")
            # Agar bot kanalda admin bo'lmasa yoki noto'g'ri ID bo'lsa,
            # foydalanuvchi tiqilib qolmasligi uchun logga yozamiz
            continue
    return not_subscribed


def build_sub_keyboard(channels: List[Tuple[int, str, str]], movie_code: str = "") -> InlineKeyboardMarkup:
    buttons = []
    for idx, (_, title, link) in enumerate(channels, start=1):
        buttons.append([InlineKeyboardButton(text=f"📢 {idx}. {title}", url=link)])

    cb_data = f"check_sub:{movie_code}" if movie_code else "check_sub:"
    buttons.append([InlineKeyboardButton(text="✅ Obunani tekshirish", callback_data=cb_data)])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


async def send_movie_to_user(bot: Bot, chat_id: int, code: str) -> bool:
    movie = db.get_movie(code)
    if not movie:
        await bot.send_message(
            chat_id=chat_id,
            text=f"❌ <b>{code}</b> kodli kino topilmadi. Kodni to‘g‘ri kiritganingizni tekshiring."
        )
        return False

    m_code, file_id, caption, _ = movie
    db.increment_views(m_code)

    text_caption = f"🎬 <b>Kino kodi:</b> <code>{m_code}</code>"
    if caption:
        text_caption += f"\n\n{caption}"

    try:
        await bot.send_video(
            chat_id=chat_id,
            video=file_id,
            caption=text_caption,
            supports_streaming=True
        )
        return True
    except TelegramBadRequest:
        # Agar document sifatida yuklangan bo'lsa
        await bot.send_document(
            chat_id=chat_id,
            document=file_id,
            caption=text_caption
        )
        return True


# ==================== ROUTER VA HANDLERLAR ====================
router = Router()

@router.chat_join_request()
async def on_join_request(event: ChatJoinRequest):
    db.add_join_request(event.chat.id, event.from_user.id)

@router.message(CommandStart())
async def cmd_start(message: Message, bot: Bot, state: FSMContext):
    await state.clear()
    user = message.from_user
    db.add_user(user.id, user.username, user.full_name)

    # Deep-link orqali kod bilan kirilgan bo'lsa: /start 123
    args = message.text.split(maxsplit=1)
    pending_code = args[1].strip() if len(args) > 1 else ""

    not_sub = await get_unsubscribed_channels(bot, user.id)
    if not_sub:
        await message.answer(
            "⚠️ Kinoni olish uchun quyidagi kanallarga obuna bo‘ling va <b>«Obunani tekshirish»</b> tugmasini bosing:",
            reply_markup=build_sub_keyboard(not_sub, pending_code)
        )
        return

    if pending_code:
        await send_movie_to_user(bot, message.chat.id, pending_code)
        return

    kb = admin_main_keyboard() if is_admin(user.id) else user_main_keyboard()
    await message.answer(
        f"Assalomu alaykum, <b>{user.full_name}</b>!\n\n"
        "🎬 Kerakli kino kodini yuboring — men sizga o‘sha kinoni topib beraman.",
        reply_markup=kb
    )


@router.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext):
    await state.clear()
    if not is_admin(message.from_user.id):
        await message.answer("⛔️ Bu bo‘lim faqat adminlar uchun.")
        return

    await message.answer(
        "🛠 <b>Admin boshqaruv paneli</b>\nKerakli bo‘limni tanlang:",
        reply_markup=admin_main_keyboard()
    )


@router.message(F.text == "🔙 Foydalanuvchi rejimi")
async def back_to_user_mode(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "👤 Foydalanuvchi rejimiga o‘tdingiz. Kino kodini yuboring:",
        reply_markup=user_main_keyboard()
    )


@router.message(F.text == "🔎 Kino kodi bilan izlash")
async def ask_movie_code_user(message: Message):
    await message.answer("🔢 Kino kodini yozib yuboring (masalan: <code>101</code>):")


@router.message(F.text == "❌ Bekor qilish")
async def cancel_action(message: Message, state: FSMContext):
    await state.clear()
    kb = admin_main_keyboard() if is_admin(message.from_user.id) else user_main_keyboard()
    await message.answer("✅ Amal bekor qilindi.", reply_markup=kb)


# ==================== OBUNANI TEKSHIRISH CALLBACK ====================
@router.callback_query(F.data.startswith("check_sub:"))
async def check_subscription_cb(callback: CallbackQuery, bot: Bot):
    user_id = callback.from_user.id
    movie_code = callback.data.split(":", maxsplit=1)[1].strip()

    not_sub = await get_unsubscribed_channels(bot, user_id)
    if not_sub:
        await callback.answer("❌ Hali barcha kanallarga obuna bo‘lmadingiz!", show_alert=True)
        try:
            await callback.message.edit_reply_markup(
                reply_markup=build_sub_keyboard(not_sub, movie_code)
            )
        except TelegramBadRequest:
            pass
        return

    await callback.answer("✅ Obuna tasdiqlandi!", show_alert=False)
    try:
        await callback.message.delete()
    except TelegramBadRequest:
        pass

    if movie_code:
        await send_movie_to_user(bot, callback.message.chat.id, movie_code)
    else:
        await bot.send_message(
            chat_id=callback.message.chat.id,
            text="🎉 Rahmat! Endi kino kodini yuborishingiz mumkin:"
        )


# ==================== ADMIN: KINO QO'SHISH ====================
@router.message(F.text == "➕ Kino qo'shish")
async def admin_add_movie_start(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AdminStates.waiting_movie_code)
    await message.answer(
        "🔢 Yangi kino uchun <b>kod</b> kiriting (masalan: <code>101</code> yoki <code>venom2</code>):",
        reply_markup=cancel_keyboard()
    )


@router.message(AdminStates.waiting_movie_code)
async def admin_movie_code_received(message: Message, state: FSMContext):
    code = message.text.strip().lower()
    if not code or len(code) > 40:
        await message.answer("❌ Kod noto‘g‘ri. Qaytadan kiriting:")
        return

    await state.update_data(movie_code=code)
    await state.set_state(AdminStates.waiting_movie_video)
    await message.answer(
        f"🎥 Endi <b>{code}</b> kodi uchun <b>video fayl</b> yuboring.\n"
        "<i>(Ixtiyoriy: video tagiga kino nomi, yili yoki tavsifini yozishingiz mumkin)</i>",
        reply_markup=cancel_keyboard()
    )


@router.message(AdminStates.waiting_movie_video, F.video | F.document)
async def admin_movie_video_received(message: Message, state: FSMContext):
    data = await state.get_data()
    code = data["movie_code"]

    if message.video:
        file_id = message.video.file_id
    elif message.document and (message.document.mime_type or "").startswith("video/"):
        file_id = message.document.file_id
    else:
        await message.answer("❌ Iltimos, faqat video fayl yuboring!")
        return

    caption = message.caption or ""
    if db.add_movie(code, file_id, caption):
        await state.clear()
        await message.answer(
            f"✅ Kino muvaffaqiyatli saqlandi!\n\n"
            f"🔑 <b>Kod:</b> <code>{code}</code>\n"
            f"📝 <b>Tavsif:</b> {caption if caption else 'Yo‘q'}",
            reply_markup=admin_main_keyboard()
        )
    else:
        await message.answer("❌ Saqlashda xatolik yuz berdi.", reply_markup=admin_main_keyboard())


@router.message(AdminStates.waiting_movie_video)
async def admin_movie_video_invalid(message: Message):
    await message.answer("⚠️ Iltimos, kino videosini yuboring yoki «❌ Bekor qilish» tugmasini bosing.")


# ==================== ADMIN: KINO O'CHIRISH ====================
@router.message(F.text == "🗑 Kino o'chirish")
async def admin_delete_movie_start(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AdminStates.waiting_delete_movie_code)
    await message.answer(
        "🗑 O‘chirmoqchi bo‘lgan kino <b>kodini</b> kiriting:",
        reply_markup=cancel_keyboard()
    )


@router.message(AdminStates.waiting_delete_movie_code)
async def admin_delete_movie_process(message: Message, state: FSMContext):
    code = message.text.strip().lower()
    await state.clear()
    if db.delete_movie(code):
        await message.answer(f"✅ <code>{code}</code> kodli kino o‘chirildi.", reply_markup=admin_main_keyboard())
    else:
        await message.answer(f"❌ <code>{code}</code> kodli kino topilmadi.", reply_markup=admin_main_keyboard())


# ==================== ADMIN: KANAL QO'SHISH VA RO'YXAT ====================
@router.message(F.text == "📢 Kanal qo'shish")
async def admin_add_channel_start(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AdminStates.waiting_channel_id)
    await message.answer(
        "📢 Kanalni ulash uchun uning <b>ID raqamini</b> yuboring (masalan: <code>-1001234567890</code>)\n"
        "yoki o‘sha kanaldan birorta xabarni <b>forward</b> qiling.\n\n"
        "<i>Muhim: Botni o‘sha kanalga <b>Administrator</b> qilib qo‘shgan bo‘ling!</i>",
        reply_markup=cancel_keyboard()
    )


@router.message(AdminStates.waiting_channel_id)
async def admin_channel_id_received(message: Message, bot: Bot, state: FSMContext):
    channel_id: Optional[int] = None
    channel_title: str = ""

    # Agar kanaldan forward qilingan bo'lsa
    if message.forward_from_chat and message.forward_from_chat.id < 0:
        channel_id = message.forward_from_chat.id
        channel_title = message.forward_from_chat.title or str(channel_id)
    else:
        raw = message.text.strip()
        if re.fullmatch(r"-100\d+", raw):
            channel_id = int(raw)

    if not channel_id:
        await message.answer("❌ Noto‘g‘ri kanal ID. <code>-100...</code> ko‘rinishida yuboring yoki kanaldan post forward qiling:")
        return

    try:
        chat = await bot.get_chat(channel_id)
        member = await bot.get_chat_member(channel_id, bot.id)
        if member.status not in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR}:
            await message.answer(
                "⚠️ Bot bu kanalda <b>Administrator</b> emas! Avval botni kanalga admin qiling, keyin qaytadan urinib ko‘ring."
            )
            return
        channel_title = chat.title or channel_title or str(channel_id)
    except Exception as e:
        await message.answer(f"❌ Kanal topilmadi yoki botda huquq yo‘q.\nXato: <code>{e}</code>")
        return

    await state.update_data(channel_id=channel_id, channel_title=channel_title)
    await state.set_state(AdminStates.waiting_channel_link)
    await message.answer(
        f"✅ Kanal topildi: <b>{channel_title}</b>\n\n"
        "🔗 Endi kanalga kirish havolasini yuboring\n"
        "(masalan: <code>https://t.me/kanal_nomi</code> yoki yopiq kanal uchun <code>https://t.me/+AbCdEfGh</code>):",
        reply_markup=cancel_keyboard()
    )


@router.message(AdminStates.waiting_channel_link)
async def admin_channel_link_received(message: Message, state: FSMContext):
    link = message.text.strip()
    if not (link.startswith("https://t.me/") or link.startswith("http://t.me/") or link.startswith("@")):
        await message.answer("❌ Havola <code>https://t.me/...</code> ko‘rinishida bo‘lishi kerak. Qaytadan kiriting:")
        return

    if link.startswith("@"):
        link = f"https://t.me/{link[1:]}"

    data = await state.get_data()
    channel_id = data["channel_id"]
    channel_title = data["channel_title"]

    if db.add_channel(channel_id, channel_title, link):
        await state.clear()
        total_ch = len(db.get_channels())
        await message.answer(
            f"✅ Kanal majburiy obunaga ulandi!\n\n"
            f"📌 <b>Nomi:</b> {channel_title}\n"
            f"🆔 <b>ID:</b> <code>{channel_id}</code>\n"
            f"🔗 <b>Havola:</b> {link}\n"
            f"📊 <b>Jami ulangan kanallar:</b> {total_ch} ta",
            reply_markup=admin_main_keyboard()
        )
    else:
        await message.answer("❌ Kanalni saqlashda xatolik yuz berdi.", reply_markup=admin_main_keyboard())


@router.message(F.text == "📋 Kanallar ro'yxati")
async def admin_list_channels(message: Message):
    if not is_admin(message.from_user.id):
        return

    channels = db.get_channels()
    if not channels:
        await message.answer("📭 Hozircha birorta ham kanal ulanmagan.")
        return

    text = "📋 <b>Ulangan majburiy obuna kanallari:</b>\n\n"
    buttons = []
    for idx, (ch_id, title, link) in enumerate(channels, start=1):
        text += f"{idx}. <b>{title}</b> (<code>{ch_id}</code>)\n🔗 {link}\n\n"
        buttons.append([InlineKeyboardButton(text=f"🗑 O'chirish: {title[:25]}", callback_data=f"del_ch:{ch_id}")])

    await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons), disable_web_page_preview=True)


@router.callback_query(F.data.startswith("del_ch:"))
async def admin_delete_channel_cb(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Ruxsat yo'q", show_alert=True)
        return

    ch_id = int(callback.data.split(":", maxsplit=1)[1])
    if db.remove_channel(ch_id):
        await callback.answer("✅ Kanal o‘chirildi!", show_alert=True)
        await callback.message.edit_text("✅ Kanal ro‘yxatdan o‘chirildi. Yangilash uchun «📋 Kanallar ro'yxati» ni bosing.")
    else:
        await callback.answer("❌ Topilmadi", show_alert=True)


# ==================== ADMIN: KINOLAR RO'YXATI VA STATISTIKA ====================
@router.message(F.text == "🎬 Kino kodlari")
async def admin_movie_codes(message: Message):
    if not is_admin(message.from_user.id):
        return

    movies = db.get_recent_movies(limit=25)
    if not movies:
        await message.answer("📭 Bazada hali kinolar yo‘q.")
        return

    text = "🎬 <b>Oxirgi qo‘shilgan kinolar:</b>\n\n"
    for code, caption, views in movies:
        short_cap = f" — {caption[:25]}" if caption else ""
        text += f"• Kod: <code>{code}</code>{short_cap} (👁 {views})\n"

    await message.answer(text)


@router.message(F.text == "📊 Statistika")
async def admin_stats(message: Message):
    if not is_admin(message.from_user.id):
        return

    users_cnt = db.users_count()
    movies_cnt = db.movies_count()
    channels_cnt = len(db.get_channels())

    await message.answer(
        "📊 <b>Bot statistikasi:</b>\n\n"
        f"👤 Foydalanuvchilar: <b>{users_cnt}</b> ta\n"
        f"🎬 Kinolar soni: <b>{movies_cnt}</b> ta\n"
        f"📢 Ulangan kanallar: <b>{channels_cnt}</b> ta"
    )


# ==================== ADMIN: UMUMIY XABAR YUBORISH ====================
@router.message(F.text == "📨 Xabar yuborish")
async def admin_broadcast_start(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AdminStates.waiting_broadcast_msg)
    await message.answer(
        "📨 Barcha foydalanuvchilarga yuboriladigan xabarni (matn, rasm yoki video) yuboring:",
        reply_markup=cancel_keyboard()
    )


@router.message(AdminStates.waiting_broadcast_msg)
async def admin_broadcast_send(message: Message, bot: Bot, state: FSMContext):
    await state.clear()
    users = db.get_all_users()
    sent = 0
    failed = 0

    status_msg = await message.answer(f"⏳ Xabar yuborilmoqda... (0/{len(users)})")

    for idx, uid in enumerate(users, start=1):
        try:
            await message.copy_to(chat_id=uid)
            sent += 1
        except (TelegramForbiddenError, TelegramBadRequest):
            failed += 1
        except Exception:
            failed += 1

        if idx % 30 == 0:
            try:
                await status_msg.edit_text(f"⏳ Xabar yuborilmoqda... ({idx}/{len(users)})")
            except TelegramBadRequest:
                pass
        await asyncio.sleep(0.04)

    await status_msg.edit_text(
        f"✅ <b>Xabar yuborish yakunlandi!</b>\n\n"
        f"📤 Yetkazildi: <b>{sent}</b> ta\n"
        f"⚠️ Yetkazilmadi: <b>{failed}</b> ta"
    )
    await message.answer("Admin panel:", reply_markup=admin_main_keyboard())


# ==================== BAZA KANALIDAN AVTOMATIK KINO BIRIKTIRISH ====================
@router.channel_post(F.chat.id == STORAGE_CHANNEL_ID, F.video | F.document)
async def auto_index_from_storage_channel(message: Message):
    """
    Agar config.py da STORAGE_CHANNEL_ID ko'rsatilgan bo'lsa, o'sha kanalga tashlangan
    videoning izohida #kod yoki kod yozilsa, avtomatik bazaga qo'shadi.
    Masalan izoh: #105 Qasoskorlar (2024)
    """
    if not STORAGE_CHANNEL_ID:
        return

    caption = (message.caption or "").strip()
    if not caption:
        return

    first_token = caption.split()[0].lstrip("#").strip().lower()
    if not first_token:
        return

    file_id = message.video.file_id if message.video else message.document.file_id
    db.add_movie(first_token, file_id, caption)
    logger.info(f"Baza kanalidan kino qo'shildi: kod={first_token}")


# ==================== ODDIY FOYDALANUVCHI: KOD YUBORISH ====================
@router.message(F.text)
async def handle_movie_code(message: Message, bot: Bot):
    user = message.from_user
    db.add_user(user.id, user.username, user.full_name)

    code = message.text.strip()
    if code.startswith("/"):
        return

    not_sub = await get_unsubscribed_channels(bot, user.id)
    if not_sub:
        await message.answer(
            "⚠️ Kinoni ko‘rish uchun quyidagi kanallarga obuna bo‘ling va <b>«Obunani tekshirish»</b> tugmasini bosing:",
            reply_markup=build_sub_keyboard(not_sub, code)
        )
        return

    await send_movie_to_user(bot, message.chat.id, code)


# ==================== ISHGA TUSHIRISH ====================
async def health_check(request):
    return web.Response(text="OK")

async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 10000))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
async def main():
    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML)
    )
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    await bot.delete_webhook(drop_pending_updates=True)
    logger.info("Kino bot ishga tushdi...")
    await start_web_server() 
        await dp.start_polling(
        bot,
        allowed_updates=dp.resolve_used_update_types(),
    )


if __name__ == "__main__":
    asyncio.run(main())
