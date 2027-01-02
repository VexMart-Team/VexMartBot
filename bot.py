import os
import re
import asyncio
import hashlib
import hmac
import secrets
from collections import defaultdict, deque
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

from aiohttp import web
from supabase import create_client, Client

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    WebAppInfo,
)

from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)


# ============================================================
# CONFIG
# ============================================================

VERSION = "0.49.0"

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_IDS = {
    int(admin_id.strip())
    for admin_id in os.getenv("ADMIN_IDS", "").split(",")
    if admin_id.strip()
}
SUPERADMIN_ID = int(os.getenv("SUPERADMIN_ID", "0") or 0)
MINI_APP_URL = "https://was-dot520.github.io/VexMartMiniApp/?v=3"

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is not set")

if not SUPABASE_URL:
    raise RuntimeError("SUPABASE_URL is not set")

if not SUPABASE_KEY:
    raise RuntimeError("SUPABASE_KEY is not set")

supabase: Client = create_client(
    SUPABASE_URL,
    SUPABASE_KEY,
)

# ============================================================
# DATABASE HELPERS
# ============================================================

def db_select(
    table,
    columns="*",
    filters_dict=None,
    limit=None,
    order_by=None,
    ascending=False,
):
    try:
        query = supabase.table(table).select(columns)

        if filters_dict:
            for key, value in filters_dict.items():
                query = query.eq(key, value)

        if order_by:
            query = query.order(
                order_by,
                desc=not ascending,
            )

        if limit:
            query = query.limit(limit)

        result = query.execute()
        return result.data or []

    except Exception as e:
        print(f"[DB SELECT ERROR] {table}: {e}")
        return []


def db_insert(table, data):
    try:
        result = supabase.table(table).insert(data).execute()
        return result.data or []

    except Exception as e:
        print(f"[DB INSERT ERROR] {table}: {e}")
        return []


def db_update(table, data, filters_dict):
    try:
        query = supabase.table(table).update(data)

        for key, value in filters_dict.items():
            query = query.eq(key, value)

        result = query.execute()
        return result.data or []

    except Exception as e:
        print(f"[DB UPDATE ERROR] {table}: {e}")
        return []


def db_delete(table, filters_dict):
    try:
        query = supabase.table(table).delete()

        for key, value in filters_dict.items():
            query = query.eq(key, value)

        result = query.execute()
        return result.data or []

    except Exception as e:
        print(f"[DB DELETE ERROR] {table}: {e}")
        return []


def db_rpc(function_name, params):
    """Вызов PostgreSQL RPC-функции Supabase."""
    try:
        result = supabase.rpc(function_name, params).execute()
        return result.data
    except Exception as e:
        print(f"[DB RPC ERROR] {function_name}: {e}")
        return None


def rpc_result_dict(result):
    """Нормализует JSONB-ответ Supabase RPC к словарю."""
    if isinstance(result, list):
        result = result[0] if result else None
    return result if isinstance(result, dict) else None

async def safe_query_answer(
    query,
    text=None,
    show_alert=False,
):
    try:
        await query.answer(
            text=text,
            show_alert=show_alert,
        )

    except Exception as e:
        error_text = str(e).lower()

        if (
            "query is too old" not in error_text
            and "query id is invalid" not in error_text
            and "already answered" not in error_text
        ):
            print(f"[QUERY ANSWER ERROR] {e}")

def get_user(user_id):
    users = db_select(
        "users",
        filters_dict={"id": user_id},
        limit=1,
    )

    return users[0] if users else None

def ensure_user(tg_user):
    user = get_user(tg_user.id)

    if user:
        updates = {}

        if user.get("username") != tg_user.username:
            updates["username"] = tg_user.username

        if user.get("first_name") != tg_user.first_name:
            updates["first_name"] = tg_user.first_name

        if updates:
            db_update(
                "users",
                updates,
                {"id": tg_user.id},
            )

        return get_user(tg_user.id)

    created = db_insert(
        "users",
        {
            "id": tg_user.id,
            "username": tg_user.username,
            "first_name": tg_user.first_name,
            "role": "buyer",
            "balance": 100,
        },
    )

    return created[0] if created else None

def set_role(user_id, role):
    db_update(
        "users",
        {"role": role},
        {"id": user_id},
    )

def add_balance(user_id, amount):
    return db_rpc("add_balance_atomic", {"p_user_id": user_id, "p_amount": amount}) is True

async def start_vxc_transfer(update, context):
    query = update.callback_query
    context.user_data["vxc_transfer_stage"] = "recipient"
    context.user_data.pop("vxc_transfer_recipient_id", None)
    await query.edit_message_text(
        "💸 Перевод VXC\n\n"
        "Отправь username получателя (с @ или без него) "
        "либо его Telegram ID. Получатель должен быть зарегистрирован в VexMart.\n\n"
        "Для отмены напиши «отмена»."
    )
    await safe_query_answer(query)

async def process_vxc_transfer_text(update, context):
    stage = context.user_data.get("vxc_transfer_stage")
    if not stage:
        return False

    raw = (update.message.text or "").strip()
    if raw.casefold() in {"отмена", "cancel", "/cancel"}:
        context.user_data.pop("vxc_transfer_stage", None)
        context.user_data.pop("vxc_transfer_recipient_id", None)
        await update.message.reply_text("Перевод отменён.", reply_markup=buyer_menu(update.effective_user.id))
        return True

    if stage == "recipient":
        candidate = raw.lstrip("@").strip()
        recipient = None
        if candidate.isdigit():
            recipient = await asyncio.to_thread(get_user, int(candidate))
        else:
            wanted = candidate.casefold()
            recipient = next(
                (u for u in await asyncio.to_thread(db_select, 'users') if str(u.get("username") or "").casefold() == wanted),
                None,
            )
        if not recipient:
            await update.message.reply_text("❌ Пользователь не найден. Проверь username или Telegram ID и попробуй ещё раз.")
            return True
        if int(recipient.get("id")) == update.effective_user.id:
            await update.message.reply_text("Нельзя переводить VXC самому себе. Введи другого получателя.")
            return True
        context.user_data["vxc_transfer_recipient_id"] = int(recipient["id"])
        context.user_data["vxc_transfer_stage"] = "amount"
        name = recipient.get("first_name") or recipient.get("username") or str(recipient["id"])
        await update.message.reply_text(f"Получатель: {name}\nТеперь введи сумму перевода в VXC (целое число больше нуля).")
        return True

    if stage == "amount":
        try:
            amount = int(raw)
        except ValueError:
            amount = 0
        if not 1 <= amount <= 1_000_000:
            await update.message.reply_text("Введи целое число от 1 до 1 000 000 VXC.")
            return True
        recipient_id = context.user_data.get("vxc_transfer_recipient_id")
        result = await asyncio.to_thread(db_rpc, 'transfer_vxc', {'p_sender_id': update.effective_user.id, 'p_recipient_id': recipient_id, 'p_amount': amount})
        if isinstance(result, list):
            result = result[0] if result else None
        if not isinstance(result, dict):
            await update.message.reply_text("❌ Перевод не выполнен. Проверь баланс и попробуй ещё раз либо напиши «отмена».")
            return True

        context.user_data.pop("vxc_transfer_stage", None)
        context.user_data.pop("vxc_transfer_recipient_id", None)
        recipient = await asyncio.to_thread(get_user, recipient_id)
        sender = await asyncio.to_thread(get_user, update.effective_user.id)
        recipient_name = (sender or {}).get("first_name") or (sender or {}).get("username") or "Пользователь"
        await notify_user(
            context.bot,
            recipient_id,
            f"💸 Тебе перевели {amount} VXC в VexMart!\nОтправитель: {recipient_name}\nID перевода: #{result.get('transfer_id', '—')}",
        )
        await update.message.reply_text(
            f"✅ Перевод выполнен!\n\nПолучатель: {(recipient or {}).get('first_name') or (recipient or {}).get('username') or recipient_id}\nСумма: {amount} VXC\nТвой новый баланс: {result.get('sender_balance', '—')} VXC",
            reply_markup=buyer_menu(update.effective_user.id),
        )
        return True

    context.user_data.pop("vxc_transfer_stage", None)
    context.user_data.pop("vxc_transfer_recipient_id", None)
    return False

XP_DAILY_BONUS = 10

XP_PURCHASE = 50

XP_SALE = 50

XP_REVIEW = 15

XP_STORE_CREATE = 100

XP_TASK = 20

XP_PER_LEVEL = 100

def get_user_xp(user_id):
    user = get_user(user_id)
    return int(user.get("xp", 0) or 0) if user else 0

def get_user_level(user_id):
    return (get_user_xp(user_id) // XP_PER_LEVEL) + 1

def get_level_progress(user_id):
    xp = get_user_xp(user_id)
    return {"level": get_user_level(user_id), "xp": xp, "current": xp % XP_PER_LEVEL, "needed": XP_PER_LEVEL}

async def add_xp(bot, user_id, amount, reason=None):
    if amount <= 0: return False
    user = await asyncio.to_thread(get_user, user_id)
    if not user: return False
    old_xp = int(user.get("xp", 0) or 0)
    old_level = (old_xp // XP_PER_LEVEL) + 1
    new_xp = old_xp + amount
    new_level = (new_xp // XP_PER_LEVEL) + 1
    await asyncio.to_thread(db_update, 'users', {'xp': new_xp}, {'id': user_id})
    if new_level > old_level:
        await notify_user(bot, user_id, f"🆙 Новый уровень!\n\n⭐ Уровень: {new_level}\n✨ XP: {new_xp}")
    return True

def increment_user_counter(user_id, field, amount=1):
    user = get_user(user_id)
    if not user: return False
    value = int(user.get(field, 0) or 0) + amount
    db_update("users", {field: value}, {"id": user_id})
    return True

def get_store_status(store):
    return (store.get("status", "open") or "open") if store else "open"

def store_is_open(store):
    return get_store_status(store) == "open"

def store_status_text(store):
    return "🟢 Открыт" if store_is_open(store) else "🔴 Закрыт"

def get_leaderboard(field, limit=10):
    # Администраторы не участвуют в публичном лидерборде.
    users = [u for u in db_select("users") if not is_admin(int(u.get("id", 0) or 0))]
    users.sort(key=lambda u: int(u.get(field, 0) or 0), reverse=True)
    return users[:limit]

def leaderboard_name(user):
    return str(user.get("first_name") or user.get("username") or user.get("id"))[:30]

async def show_leaderboard(update, context, category="xp"):
    query = update.callback_query
    configs = {
        "xp": ("⭐ Лидерборд по XP", "xp", "XP"),
        "purchases": ("🛒 Лидерборд по покупкам", "purchase_count", "покупок"),
        "sales": ("💰 Лидерборд по продажам", "sales_count", "продаж"),
    }
    title, field, unit = configs.get(category, configs["xp"])
    users = await asyncio.to_thread(get_leaderboard, field)
    text = f"{title}\n\n"
    if not users: text += "Пока никого нет."
    else:
        for i, user in enumerate(users, 1):
            place = {1:"🥇",2:"🥈",3:"🥉"}.get(i, f"{i}.")
            text += f"{place} {leaderboard_name(user)} — {int(user.get(field,0) or 0)} {unit}\n"
    keyboard = [[InlineKeyboardButton("⭐ XP", callback_data="leaderboard_xp"), InlineKeyboardButton("🛒 Покупки", callback_data="leaderboard_purchases")], [InlineKeyboardButton("💰 Продажи", callback_data="leaderboard_sales")], [InlineKeyboardButton("⬅️ Назад", callback_data="profile")]]
    await query.edit_message_text(text[:4000], reply_markup=InlineKeyboardMarkup(keyboard))
    await safe_query_answer(query)

async def open_store(update, context, store_id):
    query = update.callback_query
    store = await asyncio.to_thread(get_owned_store, query.from_user.id)
    if not store or store.get("id") != store_id:
        await safe_query_answer(query, "Только владелец может открыть магазин.", show_alert=True)
        return
    if store_is_open(store):
        await safe_query_answer(query, "Магазин уже открыт.")
        return

    updated = await asyncio.to_thread(db_update, 'stores', {'status': 'open'}, {'id': store_id})
    refreshed_store = await asyncio.to_thread(get_store, store_id)
    if not refreshed_store or not store_is_open(refreshed_store):
        await safe_query_answer(query, "Не удалось открыть магазин. Попробуй ещё раз.", show_alert=True)
        return

    queued = await asyncio.to_thread(db_select, 'orders', filters_dict={'store_id': store_id, 'status': 'queued'})
    result = rpc_result_dict(await asyncio.to_thread(db_rpc, 'activate_queued_orders', {'p_store_id': store_id, 'p_seller_id': query.from_user.id}))
    if result is None:
        # Не оставляем магазин в открытом состоянии с неактивированной очередью.
        await asyncio.to_thread(db_update, 'stores', {'status': 'closed'}, {'id': store_id})
        await safe_query_answer(
            query,
            "Не удалось активировать очередь заказов. Магазин оставлен закрытым — попробуй ещё раз.",
            show_alert=True,
        )
        await my_store(update, context)
        return

    members = await asyncio.to_thread(get_store_member_ids, store_id)
    for order in queued:
        buyer_id = order.get("buyer_id") or order.get("user_id")
        await notify_user(
            context.bot,
            buyer_id,
            f"🟢 Магазин снова открыт!\n\n📦 Заказ #{order.get('id')} снова передан продавцам.",
        )
        item_text = await asyncio.to_thread(order_items_text, order)
        for member_id in members:
            await notify_user(
                context.bot,
                member_id,
                f"🛒 Появился отложенный заказ!\n\n📦 Заказ #{order.get('id')}\n{item_text}",
            )

    activated = int(result.get("activated_orders", 0) or 0)
    await safe_query_answer(
        query,
        f"🟢 Магазин открыт! Заказов выпущено: {activated}",
        show_alert=True,
    )
    await my_store(update, context)

async def close_store(update, context, store_id):
    query = update.callback_query
    store = await asyncio.to_thread(get_owned_store, query.from_user.id)
    if not store or store.get("id") != store_id:
        await safe_query_answer(query, "Только владелец может закрыть магазин.", show_alert=True); return
    if not store_is_open(store):
        await safe_query_answer(query, "Магазин уже закрыт."); return
    await asyncio.to_thread(db_update, 'stores', {'status': 'closed'}, {'id': store_id})
    await safe_query_answer(query, "🔴 Магазин закрыт. Новые заказы будут ждать открытия.", show_alert=True)
    await my_store(update, context)

def task_condition(user_id, task):
    name = str(task.get("task", "")).lower()
    if "посетить vexmart" in name:
        return bool(db_select("bot_visits", filters_dict={"user_id":user_id}, limit=1))
    if "открыть магазин" in name:
        return bool(db_select("stores", filters_dict={"owner_id":user_id}, limit=1))
    if "совершить покупку" in name:
        return bool(db_select("orders", filters_dict={"buyer_id":user_id,"status":"completed"}, limit=1))
    if "оставить отзыв" in name:
        return bool(db_select("product_reviews", filters_dict={"user_id":user_id}, limit=1))
    return False

async def claim_task(update, context, task_id):
    query = update.callback_query; user_id = query.from_user.id
    tasks = await asyncio.to_thread(db_select, 'tasks', filters_dict={'id': task_id, 'user_id': user_id}, limit=1)
    if not tasks:
        await safe_query_answer(query,"Задание не найдено.",show_alert=True); return
    task = tasks[0]
    if task.get("completed"):
        await safe_query_answer(query,"Задание уже выполнено.",show_alert=True); return
    if not await asyncio.to_thread(task_condition, user_id, task):
        await safe_query_answer(query,"❌ Условие задания ещё не выполнено.",show_alert=True); return
    await asyncio.to_thread(db_update, 'tasks', {'completed': True}, {'id': task_id})
    reward = int(task.get("reward",0) or 0)
    if reward: await asyncio.to_thread(add_balance, user_id, reward)
    await add_xp(context.bot,user_id,XP_TASK,"task")
    await safe_query_answer(query,f"🎉 Задание выполнено! +{reward} VXC",show_alert=True)
    await show_tasks(update,context)

def get_store(store_id):
    stores = db_select(
        "stores",
        filters_dict={"id": store_id},
        limit=1,
    )

    return stores[0] if stores else None

def get_owned_store(user_id):
    stores = db_select(
        "stores",
        filters_dict={"owner_id": user_id},
        limit=1,
    )

    return stores[0] if stores else None

def get_store_seller_rows(store_id):
    return db_select(
        "store_sellers",
        filters_dict={"store_id": store_id},
    )

def get_store_member_ids(store_id):
    store = get_store(store_id)

    if not store:
        return []

    ids = []

    owner_id = store.get("owner_id")

    if owner_id:
        ids.append(owner_id)

    for row in get_store_seller_rows(store_id):
        user_id = row.get("user_id")

        if user_id and user_id not in ids:
            ids.append(user_id)

    return ids

def is_store_member(user_id, store_id):
    store = get_store(store_id)

    if not store:
        return False

    if store.get("owner_id") == user_id:
        return True

    rows = db_select(
        "store_sellers",
        filters_dict={
            "store_id": store_id,
            "user_id": user_id,
        },
        limit=1,
    )

    return bool(rows)

def get_user_stores(user_id):
    result = []

    owned = db_select(
        "stores",
        filters_dict={"owner_id": user_id},
    )

    for store in owned:
        if store["id"] not in [x["id"] for x in result]:
            result.append(store)

    seller_rows = db_select(
        "store_sellers",
        filters_dict={"user_id": user_id},
    )

    for row in seller_rows:
        store = get_store(row.get("store_id"))

        if store and store["id"] not in [
            x["id"] for x in result
        ]:
            result.append(store)

    return result

def get_user_store(user_id):
    stores = get_user_stores(user_id)
    return stores[0] if stores else None

def get_product(product_id):
    products = db_select(
        "products",
        filters_dict={"id": product_id},
        limit=1,
    )

    return products[0] if products else None

def is_new_product(product):
    created_at = product.get("created_at")

    if not created_at:
        return False

    try:
        created = datetime.fromisoformat(
            str(created_at).replace("Z", "+00:00")
        )

        if created.tzinfo is None:
            created = created.replace(
                tzinfo=timezone.utc
            )

        return (
            datetime.now(timezone.utc) - created
            < timedelta(days=5)
        )

    except Exception:
        return False

def product_title(product):
    title = product.get(
        "name",
        "Без названия",
    )

    if is_new_product(product):
        title = f"🆕 {title}"

    return title

def get_categories():
    return db_select(
        "categories",
        order_by="id",
        ascending=True,
    )

def get_category(category_id):
    rows = db_select(
        "categories",
        filters_dict={"id": category_id},
        limit=1,
    )
    return rows[0] if rows else None

def get_product_category(product):
    category_id = product.get("category_id")
    if not category_id:
        return None
    return get_category(category_id)

def category_name(product):
    category = get_product_category(product)
    return category.get("name") if category else None

def _normalize_search_text(value):
    """Нормализует текст для поиска: регистр, ё/е и пунктуацию."""
    text = str(value or "").casefold().replace("ё", "е")
    text = re.sub(r"[^\wа-я0-9]+", " ", text, flags=re.IGNORECASE)
    return " ".join(text.split())

def _parse_search_budget(text):
    """Извлекает максимальную цену из запроса."""
    patterns = (
        r"(?:до|<=|не\s+дороже|максимум|max)\s*(\d+)",
        r"(\d+)\s*(?:vxc\b|₽|руб(?:ль|ля|лей)?\b)",
    )
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            try:
                return int(match.group(1))
            except (TypeError, ValueError):
                pass
    return None

def product_search_score(product, query_words, query_text=""):
    """Оценивает совпадение товара с текстом запроса."""
    name = _normalize_search_text(product.get("name"))
    description = _normalize_search_text(product.get("description"))
    category = _normalize_search_text(category_name(product))
    normalized_query = _normalize_search_text(query_text)

    score = 0
    if normalized_query and normalized_query == name:
        score += 100
    elif normalized_query and normalized_query in name:
        score += 30

    for word in query_words:
        if word in name.split():
            score += 10
        elif word in name:
            score += 6
        elif word in category:
            score += 4
        elif word in description:
            score += 2

    return score

def smart_search_products(query_text):
    raw_text = str(query_text or "").strip()
    text = _normalize_search_text(raw_text)
    max_price = _parse_search_budget(raw_text)

    # Убираем из поисковых слов фрагмент бюджета и валюту.
    cleaned = re.sub(
        r"(?:до|<=|не\s+дороже|максимум|max)\s*\d+",
        " ",
        text,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"\b\d+\s*(?:vxc|руб(?:ль|ля|лей)?)\b|₽",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )

    stop_words = {
        "мне", "надо", "нужен", "нужна", "нужно", "хочу",
        "что", "то", "чтобы", "какой", "какая", "какое",
        "какие", "товар", "товары", "купить", "есть",
        "до", "руб", "рублей", "рубля", "рубль", "р", "vxc",
    }
    words = [
        word for word in cleaned.split()
        if len(word) >= 2 and word not in stop_words
        and not word.isdigit()
    ]

    products = db_select("products")
    # Учёт остатков отключён: все товары остаются доступными для поиска.
    available_products = products

    print(
        f"[SMART SEARCH] query={raw_text!r}; "
        f"products={len(products)}; budget={max_price}; words={words}"
    )

    scored = []
    normalized_query = " ".join(words)
    for product in available_products:
        try:
            price = int(product.get("price", 0) or 0)
        except (TypeError, ValueError):
            price = 0

        # Бюджет — настоящий фильтр, а не просто бонус к рейтингу.
        if max_price is not None and price > max_price:
            continue

        if not words and max_price is None:
            continue

        score = product_search_score(
            product,
            words,
            normalized_query,
        )
        if words and score <= 0:
            continue

        scored.append((score, product))

    scored.sort(
        key=lambda item: (
            item[0],
            -int(item[1].get("price", 0) or 0),
        ),
        reverse=True,
    )

    print(f"[SMART SEARCH] matches={len(scored)}")
    return [product for _, product in scored[:20]]

def product_button_text(product):
    category = category_name(product)
    suffix = f" · {category}" if category else ""
    return (
        f"{product_title(product)} — "
        f"{product.get('price', 0)} VXC"
        f"{suffix}"
    )

async def show_categories(update, context):
    query = update.callback_query
    categories = await asyncio.to_thread(get_categories)

    if not categories:
        await query.edit_message_text(
            "🗂 Категорий пока нет.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    "⬅️ Назад",
                    callback_data="back_menu",
                )]
            ]),
        )
        await safe_query_answer(query)
        return

    buttons = [
        [
            InlineKeyboardButton(
                f"🗂 {category.get('name')}",
                callback_data=f"category_{category.get('id')}",
            )
        ]
        for category in categories
    ]

    buttons.append([
        InlineKeyboardButton(
            "⬅️ Назад",
            callback_data="back_menu",
        )
    ])

    await query.edit_message_text(
        "🗂 Категории товаров\n\nВыбери категорию:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )
    await safe_query_answer(query)

async def show_category_products(update, context, category_id):
    query = update.callback_query
    category = await asyncio.to_thread(get_category, category_id)

    if not category:
        await safe_query_answer(query, "Категория не найдена.")
        return

    products = await asyncio.to_thread(db_select, 'products', filters_dict={'category_id': category_id})
    if not products:
        await query.edit_message_text(
            f"🗂 {category.get('name')}\n\n"
            "В этой категории пока нет товаров.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    "⬅️ К категориям",
                    callback_data="categories",
                )]
            ]),
        )
        await safe_query_answer(query)
        return

    buttons = [
        [
            InlineKeyboardButton(
                await asyncio.to_thread(product_button_text, product),
                callback_data=f"product_{product.get('id')}",
            )
        ]
        for product in products
    ]

    buttons.append([
        InlineKeyboardButton(
            "⬅️ К категориям",
            callback_data="categories",
        )
    ])

    await query.edit_message_text(
        f"🗂 {category.get('name')}\n\n"
        "Товары в этой категории:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )
    await safe_query_answer(query)

async def smart_search_start(update, context):
    query = update.callback_query
    context.user_data["awaiting_smart_search"] = True

    await query.edit_message_text(
        "🧠 Умный поиск\n\n"
        "Напиши, что тебе нужно.\n"
        "Например:\n"
        "«мне надо что-то деревянное до 100 VXC»\n\n"
        "Я попробую найти подходящие товары.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(
                "⬅️ Назад",
                callback_data="back_menu",
            )]
        ]),
    )
    await safe_query_answer(query)

async def process_smart_search(update, context):
    if not context.user_data.get("awaiting_smart_search"):
        return False

    context.user_data.pop("awaiting_smart_search", None)

    query_text = update.message.text.strip()
    products = await asyncio.to_thread(smart_search_products, query_text)

    if not products:
        await update.message.reply_text(
            "🔎 Подходящих товаров не нашёл.\n\n"
            "Попробуй изменить описание или указать другой бюджет.",
            reply_markup=buyer_menu(update.effective_user.id),
        )
        return True

    buttons = [
        [
            InlineKeyboardButton(
                await asyncio.to_thread(product_button_text, product),
                callback_data=f"product_{product.get('id')}",
            )
        ]
        for product in products
    ]

    await update.message.reply_text(
        "🧠 Результаты умного поиска:\n\n"
        f"Запрос: «{query_text}»\n\n"
        "Найденные товары:",
        reply_markup=InlineKeyboardMarkup(
            buttons + [[InlineKeyboardButton(
                "⬅️ В меню",
                callback_data="back_menu",
            )]]
        ),
    )
    return True

async def show_store_map(update, context):
    query = update.callback_query
    stores = await asyncio.to_thread(db_select, 'stores')

    stores_with_location = [
        store for store in stores
        if store.get("latitude") is not None
        and store.get("longitude") is not None
    ]

    if not stores_with_location:
        await query.edit_message_text(
            "🗺 Карта магазинов\n\n"
            "Пока ни у одного магазина не указаны координаты.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    "⬅️ Назад",
                    callback_data="back_menu",
                )]
            ]),
        )
        await safe_query_answer(query)
        return

    buttons = []
    for store in stores_with_location:
        lat = float(store["latitude"])
        lon = float(store["longitude"])

        buttons.append([
            InlineKeyboardButton(
                f"📍 {store.get('name', 'Магазин')}",
                url=f"https://yandex.ru/maps/?pt={lon},{lat}&z=16&l=map",
            )
        ])

    await query.edit_message_text(
        "🗺 Магазины на карте\n\n"
        "Нажми на магазин, чтобы открыть его расположение:",
        reply_markup=InlineKeyboardMarkup(
            buttons + [[InlineKeyboardButton(
                "⬅️ Назад",
                callback_data="back_menu",
            )]]
        ),
    )
    await safe_query_answer(query)

async def choose_product_category(update, context, product_id):
    query = update.callback_query
    product = await asyncio.to_thread(get_product, product_id)

    if not product:
        await safe_query_answer(query, "Товар не найден.")
        return

    if not await asyncio.to_thread(is_store_member, query.from_user.id, product.get('store_id')):
        await safe_query_answer(query, "Нет доступа.", show_alert=True)
        return

    categories = await asyncio.to_thread(get_categories)
    buttons = []

    for category in categories:
        buttons.append([
            InlineKeyboardButton(
                f"🗂 {category.get('name')}",
                callback_data=(
                    f"set_product_category_"
                    f"{product_id}_{category.get('id')}"
                ),
            )
        ])

    buttons.append([
        InlineKeyboardButton(
            "🚫 Без категории",
            callback_data=f"set_product_category_{product_id}_0",
        )
    ])
    buttons.append([
        InlineKeyboardButton(
            "⬅️ Назад",
            callback_data=f"edit_product_{product_id}",
        )
    ])

    await query.edit_message_text(
        "🗂 Выбор категории\n\n"
        f"📦 {product.get('name')}\n\n"
        "Выбери категорию:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )
    await safe_query_answer(query)

async def set_product_category(update, context, product_id, category_id):
    query = update.callback_query
    product = await asyncio.to_thread(get_product, product_id)

    if not product:
        await safe_query_answer(query, "Товар не найден.")
        return

    if not await asyncio.to_thread(is_store_member, query.from_user.id, product.get('store_id')):
        await safe_query_answer(query, "Нет доступа.", show_alert=True)
        return

    if category_id == 0:
        await asyncio.to_thread(db_update, 'products', {'category_id': None}, {'id': product_id})
        message = "🚫 Категория товара сброшена."
    else:
        category = await asyncio.to_thread(get_category, category_id)
        if not category:
            await safe_query_answer(query, "Категория не найдена.", show_alert=True)
            return

        await asyncio.to_thread(db_update, 'products', {'category_id': category_id}, {'id': product_id})
        message = f"🗂 Категория: {category.get('name')}"

    await safe_query_answer(query, message, show_alert=True)
    await edit_product_menu(update, context, product_id)

async def show_favorites(update, context):
    query = update.callback_query
    rows = await asyncio.to_thread(db_select, 'favorites', filters_dict={'user_id': query.from_user.id}, order_by='created_at', ascending=False)
    buttons = []
    lines = ["❤️ Избранное:\n"]
    for row in rows:
        product = await asyncio.to_thread(get_product, row.get('product_id'))
        if not product:
            continue
        lines.append(f"• {product.get('name')} — {product.get('price', 0)} VXC")
        buttons.append([InlineKeyboardButton(await asyncio.to_thread(product_button_text, product), callback_data=f"product_{product['id']}")])
    if not buttons:
        lines.append("Здесь пока пусто. Добавляй товары в избранное на их странице.")
    buttons.append([InlineKeyboardButton("⬅️ Назад", callback_data="back_menu")])
    await query.edit_message_text("\n".join(lines)[:3900], reply_markup=InlineKeyboardMarkup(buttons))
    await safe_query_answer(query)

async def toggle_favorite(update, context, product_id):
    query = update.callback_query
    product = await asyncio.to_thread(get_product, product_id)
    if not product:
        await safe_query_answer(query, "Товар не найден.", show_alert=True)
        return
    filters = {"user_id": query.from_user.id, "product_id": product_id}
    existing = await asyncio.to_thread(db_select, 'favorites', filters_dict=filters, limit=1)
    if existing:
        await asyncio.to_thread(db_delete, 'favorites', filters)
        await safe_query_answer(query, "Убрано из избранного.")
    else:
        created = await asyncio.to_thread(db_insert, 'favorites', filters)
        if not created:
            await safe_query_answer(query, "Не удалось добавить товар. Возможно, он уже в избранном.", show_alert=True)
            return
        await safe_query_answer(query, "Добавлено в избранное!")
    await show_product(update, context, product_id)

async def ask_seller_start(update, context, product_id):
    query = update.callback_query
    product = await asyncio.to_thread(get_product, product_id)
    if not product or not product.get("store_id"):
        await safe_query_answer(query, "У этого товара нет доступного продавца.", show_alert=True)
        return
    if await asyncio.to_thread(is_store_member, query.from_user.id, product.get('store_id')):
        await safe_query_answer(query, "Нельзя задавать вопрос самому себе как продавцу.", show_alert=True)
        return
    store = await asyncio.to_thread(get_store, product.get('store_id'))
    if not store:
        await safe_query_answer(query, "Магазин не найден.", show_alert=True)
        return
    context.user_data["seller_question_product_id"] = product_id
    await query.edit_message_text(
        f"💬 Вопрос продавцу\n\nТовар: {product.get('name')}\nМагазин: {store.get('name')}\n\nНапиши свой вопрос одним сообщением (до 2000 символов).\nДля отмены напиши «отмена»."
    )
    await safe_query_answer(query)

async def process_seller_question_text(update, context):
    product_id = context.user_data.get("seller_question_product_id")
    if product_id is None:
        return False
    question = (update.message.text or "").strip()
    if question.casefold() in {"отмена", "cancel"}:
        context.user_data.pop("seller_question_product_id", None)
        await update.message.reply_text("Отправка вопроса отменена.", reply_markup=buyer_menu(update.effective_user.id))
        return True
    if not question or len(question) > 2000:
        await update.message.reply_text("Вопрос должен содержать от 1 до 2000 символов.")
        return True
    product = await asyncio.to_thread(get_product, product_id)
    if not product or not product.get("store_id"):
        context.user_data.pop("seller_question_product_id", None)
        await update.message.reply_text("Товар или магазин больше не доступны.")
        return True
    store = await asyncio.to_thread(get_store, product.get('store_id'))
    if not store:
        context.user_data.pop("seller_question_product_id", None)
        await update.message.reply_text("Магазин больше не существует.")
        return True
    buyer_id = update.effective_user.id
    if await asyncio.to_thread(is_store_member, buyer_id, store['id']):
        context.user_data.pop("seller_question_product_id", None)
        await update.message.reply_text("Продавец не может отправлять вопрос самому себе.")
        return True
    seller_id = int(store["owner_id"])
    created = await asyncio.to_thread(db_insert, 'seller_questions', {'product_id': product_id, 'store_id': store['id'], 'buyer_id': buyer_id, 'seller_id': seller_id, 'question': question, 'status': 'open'})
    if not created:
        await update.message.reply_text("❌ Не удалось отправить вопрос. Попробуй позже.")
        return True
    question_id = created[0].get("id")
    buyer = await asyncio.to_thread(get_user, buyer_id)
    buyer_name = (buyer or {}).get("first_name") or "Покупатель"
    if (buyer or {}).get("username"):
        buyer_name += f" (@{buyer['username']})"
    message = (
        "💬 Новый вопрос о товаре!\n\n"
        f"📦 Товар: {product.get('name')}\n"
        f"👤 Покупатель: {buyer_name}\n"
        f"📝 Вопрос: {question}\n\n"
        f"Вопрос #{question_id}"
    )
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("↩️ Ответить", callback_data=f"answer_question_{question_id}")]])
    for member_id in await asyncio.to_thread(get_store_member_ids, store['id']):
        await notify_user(context.bot, member_id, message, reply_markup=markup)
    context.user_data.pop("seller_question_product_id", None)
    await update.message.reply_text("✅ Вопрос отправлен продавцам магазина!", reply_markup=buyer_menu(buyer_id))
    return True

async def show_seller_questions(update, context):
    query = update.callback_query
    stores = await asyncio.to_thread(get_user_stores, query.from_user.id)
    store_ids = {int(store["id"]) for store in stores}
    if not store_ids:
        await safe_query_answer(query, "У тебя нет магазина.", show_alert=True)
        return
    rows = await asyncio.to_thread(db_select, 'seller_questions', order_by='created_at', ascending=False, limit=30)
    questions = [row for row in rows if row.get("store_id") in store_ids]
    lines = ["💬 Вопросы покупателей:\n"]
    buttons = []
    for row in questions[:20]:
        product = await asyncio.to_thread(get_product, row.get('product_id'))
        product_name = product.get("name") if product else "Товар удалён"
        status = "🟢 Ответ дан" if row.get("status") == "answered" else "🟡 Ожидает ответа"
        lines.append(f"#{row.get('id')} · {product_name} · {status}")
        if row.get("status") == "open":
            buttons.append([InlineKeyboardButton(f"↩️ Ответить #{row.get('id')}", callback_data=f"answer_question_{row.get('id')}")])
    if not questions:
        lines.append("Вопросов пока нет.")
    buttons.append([InlineKeyboardButton("⬅️ В мой магазин", callback_data="my_store")])
    await query.edit_message_text("\n".join(lines)[:3900], reply_markup=InlineKeyboardMarkup(buttons))
    await safe_query_answer(query)

async def answer_seller_question_start(update, context, question_id):
    query = update.callback_query
    rows = await asyncio.to_thread(db_select, 'seller_questions', filters_dict={'id': question_id}, limit=1)
    if not rows:
        await safe_query_answer(query, "Вопрос не найден.", show_alert=True)
        return
    question = rows[0]
    if not question.get("store_id") or not await asyncio.to_thread(is_store_member, query.from_user.id, question.get('store_id')):
        await safe_query_answer(query, "Нет доступа к этому вопросу.", show_alert=True)
        return
    if question.get("status") != "open":
        await safe_query_answer(query, "На этот вопрос уже ответили.", show_alert=True)
        return
    context.user_data["seller_question_reply_id"] = question_id
    await query.edit_message_text(
        f"↩️ Ответ на вопрос #{question_id}\n\n{question.get('question')}\n\nНапиши ответ одним сообщением."
    )
    await safe_query_answer(query)

async def process_seller_question_reply(update, context):
    question_id = context.user_data.get("seller_question_reply_id")
    if question_id is None:
        return False
    answer = (update.message.text or "").strip()
    if not answer or len(answer) > 2000:
        await update.message.reply_text("Ответ должен содержать от 1 до 2000 символов.")
        return True
    rows = await asyncio.to_thread(db_select, 'seller_questions', filters_dict={'id': question_id}, limit=1)
    if not rows:
        context.user_data.pop("seller_question_reply_id", None)
        await update.message.reply_text("Вопрос больше не найден.")
        return True
    question = rows[0]
    if not question.get("store_id") or not await asyncio.to_thread(is_store_member, update.effective_user.id, question.get('store_id')):
        context.user_data.pop("seller_question_reply_id", None)
        await update.message.reply_text("Нет доступа к этому вопросу.")
        return True
    if question.get("status") != "open":
        context.user_data.pop("seller_question_reply_id", None)
        await update.message.reply_text("На этот вопрос уже ответили.")
        return True
    updated = await asyncio.to_thread(db_update, 'seller_questions', {'answer': answer, 'status': 'answered', 'answered_at': datetime.now(timezone.utc).isoformat()}, {'id': question_id, 'status': 'open'})
    if not updated:
        await update.message.reply_text("Не удалось сохранить ответ. Возможно, на вопрос уже ответили.")
        return True
    context.user_data.pop("seller_question_reply_id", None)
    product = await asyncio.to_thread(get_product, question.get('product_id'))
    await notify_user(
        context.bot,
        question.get("buyer_id"),
        "💬 Продавец ответил на твой вопрос!\n\n"
        f"📦 Товар: {(product or {}).get('name', 'Товар')}\n"
        f"📝 Вопрос: {question.get('question')}\n"
        f"↩️ Ответ: {answer}",
    )
    await update.message.reply_text("✅ Ответ отправлен покупателю!", reply_markup=seller_menu(update.effective_user.id))
    return True

async def notify_user(
    bot,
    user_id,
    text,
    reply_markup=None,
):
    try:
        await bot.send_message(
            chat_id=user_id,
            text=text,
            reply_markup=reply_markup,
        )

    except Exception as e:
        print(
            f"[NOTIFY ERROR] user={user_id}: {e}"
        )

def buyer_menu(user_id=None):
    buttons = [
        [
            InlineKeyboardButton(
                "🏪 Магазины",
                callback_data="stores",
            ),
            InlineKeyboardButton(
                "🛒 Корзина",
                callback_data="cart",
            ),
        ],
        [
            InlineKeyboardButton(
                "📦 Мои заказы",
                callback_data="buyer_orders",
            ),
            InlineKeyboardButton(
                "📋 Задания",
                callback_data="tasks",
            ),
        ],
        [
            InlineKeyboardButton(
                "❤️ Избранное",
                callback_data="favorites",
            ),
        ],
        [
            InlineKeyboardButton(
                "🎁 Ежедневный бонус",
                callback_data="daily_bonus",
            ),
        ],
        [
            InlineKeyboardButton(
                "🧠 Умный поиск",
                callback_data="smart_search",
            ),
            InlineKeyboardButton(
                "🗂 Категории",
                callback_data="categories",
            ),
        ],
        [
            InlineKeyboardButton(
                "📍 Магазины рядом",
                callback_data="nearby_stores",
            ),
            InlineKeyboardButton(
                "🗺 Карта магазинов",
                callback_data="store_map",
            ),
        ],
        [
            InlineKeyboardButton(
                "👤 Профиль",
                callback_data="profile",
            ),
        ],
        [
            InlineKeyboardButton(
                "💼 Стать продавцом",
                callback_data="become_seller",
            ),
        ],
    ]

    if is_admin(user_id):
        buttons.append(
            [
                InlineKeyboardButton(
                    "🛠 Админ-панель",
                    callback_data="admin",
                )
            ]
        )

    buttons.insert(0, [InlineKeyboardButton("🛍 Открыть приложение", web_app=WebAppInfo(url=MINI_APP_URL))])

    return InlineKeyboardMarkup(buttons)

def seller_menu(user_id):
    buttons = [
        [
            InlineKeyboardButton(
                "🏪 Мой магазин",
                callback_data="my_store",
            ),
        ],
        [
            InlineKeyboardButton(
                "➕ Добавить продавца",
                callback_data="add_seller",
            ),
            InlineKeyboardButton(
                "📨 Запросы",
                callback_data="seller_requests",
            ),
        ],
        [
            InlineKeyboardButton(
                "📦 Мои товары",
                callback_data="my_products",
            ),
            InlineKeyboardButton(
                "🛒 Заказы",
                callback_data="seller_orders",
            ),
        ],
        [
            InlineKeyboardButton(
                "👤 Профиль",
                callback_data="profile",
            ),
        ],
        [
            InlineKeyboardButton(
                "🛍 Стать покупателем",
                callback_data="switch_buyer",
            ),
        ],
    ]

    if is_admin(user_id):
        buttons.append(
            [
                InlineKeyboardButton(
                    "🛠 Админ-панель",
                    callback_data="admin",
                )
            ]
        )

    buttons.insert(0, [InlineKeyboardButton("🛍 Открыть приложение", web_app=WebAppInfo(url=MINI_APP_URL))])

    return InlineKeyboardMarkup(buttons)

def get_achievement(code):
    rows = db_select(
        "achievements",
        filters_dict={"code": code},
        limit=1,
    )

    return rows[0] if rows else None

def has_achievement(user_id, achievement_id):
    rows = db_select(
        "user_achievements",
        filters_dict={
            "user_id": user_id,
            "achievement_id": achievement_id,
        },
        limit=1,
    )

    return bool(rows)

async def award_achievement(
    bot,
    user_id,
    code,
):
    achievement = await asyncio.to_thread(get_achievement, code)

    if not achievement:
        return False

    achievement_id = achievement["id"]

    if await asyncio.to_thread(has_achievement, user_id, achievement_id):
        return False

    created = await asyncio.to_thread(db_insert, 'user_achievements', {'user_id': user_id, 'achievement_id': achievement_id})

    if not created:
        return False

    reward = achievement.get("reward", 0) or 0

    if reward:
        await asyncio.to_thread(add_balance, user_id, reward)

    await notify_user(
        bot,
        user_id,
        (
            "🏆 Новое достижение!\n\n"
            f"{achievement.get('icon', '🏆')} "
            f"{achievement.get('name')}\n"
            f"{achievement.get('description')}\n\n"
            f"💰 Награда: +{reward} VXC"
        ),
    )

    return True

async def check_basic_achievements(
    bot,
    user_id,
):
    visits = await asyncio.to_thread(db_select, 'bot_visits', filters_dict={'user_id': user_id}, limit=1)

    if visits:
        await award_achievement(
            bot,
            user_id,
            "first_visit",
        )

    stores = await asyncio.to_thread(db_select, 'stores', filters_dict={'owner_id': user_id}, limit=1)

    if stores:
        await award_achievement(
            bot,
            user_id,
            "first_store",
        )

    user_stores = await asyncio.to_thread(get_user_stores, user_id)

    if user_stores:
        store_ids = {
            store["id"]
            for store in user_stores
        }

        products = await asyncio.to_thread(db_select, 'products')

        if any(
            p.get("store_id") in store_ids
            for p in products
        ):
            await award_achievement(
                bot,
                user_id,
                "first_product",
            )

    orders = await asyncio.to_thread(db_select, 'orders', filters_dict={'buyer_id': user_id}, limit=1)

    if orders:
        await award_achievement(
            bot,
            user_id,
            "first_purchase",
        )

    ratings = await asyncio.to_thread(db_select, 'store_ratings', filters_dict={'user_id': user_id}, limit=1)

    if ratings:
        await award_achievement(
            bot,
            user_id,
            "first_rating",
        )

    reviews = await asyncio.to_thread(db_select, 'product_reviews', filters_dict={'user_id': user_id}, limit=1)

    if reviews:
        await award_achievement(
            bot,
            user_id,
            "first_review",
        )

async def show_achievements(
    update,
    context,
):
    query = update.callback_query
    user_id = query.from_user.id

    achievements = await asyncio.to_thread(db_select, 'achievements', order_by='id', ascending=True)

    earned = await asyncio.to_thread(db_select, 'user_achievements', filters_dict={'user_id': user_id})

    earned_ids = {
        row.get("achievement_id")
        for row in earned
    }

    text = "🏆 Достижения\n\n"

    for achievement in achievements:
        if achievement["id"] in earned_ids:
            mark = "✅"
        else:
            mark = "🔒"

        text += (
            f"{mark} "
            f"{achievement.get('icon', '🏆')} "
            f"{achievement.get('name')}\n"
            f"{achievement.get('description')}\n"
            f"💰 Награда: "
            f"{achievement.get('reward', 0)} VXC\n\n"
        )

    keyboard = [
        [
            InlineKeyboardButton(
                "⬅️ Назад",
                callback_data="profile",
            )
        ]
    ]

    await query.edit_message_text(
        text[:4000],
        reply_markup=InlineKeyboardMarkup(
            keyboard
        ),
    )

    await safe_query_answer(query)

def get_daily_bonus(user_id):
    rows = db_select(
        "daily_bonuses",
        filters_dict={"user_id": user_id},
        limit=1,
    )

    return rows[0] if rows else None


async def claim_daily_bonus(
    update,
    context,
):
    query = update.callback_query
    user_id = query.from_user.id

    result = rpc_result_dict(await asyncio.to_thread(db_rpc, "claim_daily_bonus", {"p_user_id": user_id}))
    if not result:
        await safe_query_answer(query, "❌ Не удалось получить бонус.")
        return
    if not result.get("claimed"):
        left = _parse_datetime(result["next_at"]) - datetime.now(timezone.utc)
        minutes = max(1, int(left.total_seconds() // 60))
        await safe_query_answer(query, f"🎁 Бонус уже получен!\nСледующий через {minutes // 60} ч. {minutes % 60} мин.", show_alert=True)
        return
    reward = result["reward"]

    await add_xp(
        context.bot,
        user_id,
        XP_DAILY_BONUS,
        "daily_bonus",
    )

    bonus = await asyncio.to_thread(get_daily_bonus, user_id)

    streak = (
        bonus.get("streak", 1)
        if bonus
        else 1
    )

    if streak >= 7:
        await award_achievement(
            context.bot,
            user_id,
            "daily_7",
        )

    if streak >= 30:
        await award_achievement(
            context.bot,
            user_id,
            "daily_30",
        )

    await safe_query_answer(
        query,
        f"🎁 Получено +{reward} VXC!",
        show_alert=True,
    )

    await query.edit_message_text(
        "🎁 Ежедневный бонус получен!\n\n"
        f"💰 Награда: +{reward} VXC\n"
        f"🔥 Серия: {streak} дн.",
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "👤 Профиль",
                        callback_data="profile",
                    )
                ],
                [
                    InlineKeyboardButton(
                        "⬅️ Назад",
                        callback_data="back_menu",
                    )
                ],
            ]
        ),
    )

async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    user = update.effective_user

    if context.args and context.args[0].startswith("auth_"):
        handled = await confirm_telegram_auth_start(
            update, context, context.args[0]
        )
        if handled:
            return

    await asyncio.to_thread(ensure_user, user)

    await asyncio.to_thread(db_insert, 'bot_visits', {'user_id': user.id})

    await check_basic_achievements(
        context.bot,
        user.id,
    )

    await update.message.reply_text(
        "🛍 Добро пожаловать в VexMart!\n\n"
        f"Версия: {VERSION}",
        reply_markup=buyer_menu(
            user.id
        ),
    )

async def show_profile(
    update,
    context,
):
    query = update.callback_query

    user_id = query.from_user.id
    user = await asyncio.to_thread(get_user, user_id)

    if not user:
        await safe_query_answer(
            query,
            "Профиль не найден.",
        )
        return

    role = user.get(
        "role",
        "buyer",
    )

    role_text = (
        "🛍 Покупатель"
        if role == "buyer"
        else "💼 Продавец"
    )

    balance = user.get(
        "balance",
        0,
    ) or 0

    bonus = await asyncio.to_thread(get_daily_bonus, user_id)

    streak = (
        bonus.get("streak", 0)
        if bonus
        else 0
    )

    earned = await asyncio.to_thread(db_select, 'user_achievements', filters_dict={'user_id': user_id})

    text = (
        "👤 Профиль\n\n"
        f"Имя: "
        f"{user.get('first_name') or '—'}\n"
        f"Username: "
        f"@{user.get('username') or '—'}\n"
        f"ID: {user_id}\n"
        f"Роль: {role_text}\n"
        f"💰 Баланс: {balance} VXC\n\n"
        f"⭐ Уровень: {await asyncio.to_thread(get_user_level, user_id)}\n"
        f"✨ XP: {user.get('xp', 0) or 0}\n"
        f"🛒 Покупок: {user.get('purchase_count', 0) or 0}\n"
        f"💰 Продаж: {user.get('sales_count', 0) or 0}\n\n"
        f"🔥 Серия бонуса: {streak} дн.\n"
        f"🏆 Достижений: {len(earned)}"
    )

    keyboard = [
        [
            InlineKeyboardButton(
                "💸 Перевести VXC",
                callback_data="transfer_vxc",
            )
        ],
        [
            InlineKeyboardButton(
                "🎁 Ежедневный бонус",
                callback_data="daily_bonus",
            )
        ],
        [
            InlineKeyboardButton(
                "🏆 Достижения",
                callback_data="achievements",
            ),
            InlineKeyboardButton(
                "📊 Лидерборды",
                callback_data="leaderboard_xp",
            )
        ],
        [
            InlineKeyboardButton(
                "⬅️ Назад",
                callback_data="back_menu",
            )
        ],
    ]

    await query.edit_message_text(
        text,
        reply_markup=InlineKeyboardMarkup(
            keyboard
        ),
    )

    await safe_query_answer(query)

def get_store_rating(store_id):
    ratings = db_select(
        "store_ratings",
        filters_dict={"store_id": store_id},
    )

    if not ratings:
        return None, 0

    total = sum(
        r.get("rating", 0)
        for r in ratings
    )

    return total / len(ratings), len(ratings)

async def show_stores(
    update,
    context,
):
    query = update.callback_query

    stores = await asyncio.to_thread(db_select, 'stores', order_by='created_at', ascending=False)

    if not stores:
        await query.edit_message_text(
            "🏪 Магазинов пока нет.",
            reply_markup=InlineKeyboardMarkup(
                [[
                    InlineKeyboardButton(
                        "⬅️ Назад",
                        callback_data="back_menu",
                    )
                ]]
            ),
        )

        await safe_query_answer(query)
        return

    buttons = []

    for store in stores:
        rating, count = await asyncio.to_thread(get_store_rating, store['id'])

        rating_text = ""

        if rating is not None:
            rating_text = (
                f" ⭐ {rating:.1f}"
            )

        buttons.append(
            [
                InlineKeyboardButton(
                    f"🏪 {store.get('name', 'Магазин')}"
                    f" {store_status_text(store)}"
                    f"{rating_text}",
                    callback_data=(
                        f"store_{store['id']}"
                    ),
                )
            ]
        )

    buttons.append(
        [
            InlineKeyboardButton(
                "⬅️ Назад",
                callback_data="back_menu",
            )
        ]
    )

    await query.edit_message_text(
        "🏪 Магазины:",
        reply_markup=InlineKeyboardMarkup(
            buttons
        ),
    )

    await safe_query_answer(query)

async def show_store(
    update,
    context,
    store_id,
):
    query = update.callback_query

    store = await asyncio.to_thread(get_store, store_id)

    if not store:
        await safe_query_answer(
            query,
            "Магазин не найден.",
        )
        return

    user_id = query.from_user.id

    products = await asyncio.to_thread(db_select, 'products', filters_dict={'store_id': store_id})

    member = await asyncio.to_thread(is_store_member, user_id, store_id)

    seller_rows = await asyncio.to_thread(get_store_seller_rows, store_id)

    seller_count = 1 + len(seller_rows)

    owner = await asyncio.to_thread(get_user, store.get('owner_id'))

    seller_names = []

    if owner:
        seller_names.append(
            owner.get("first_name")
            or owner.get("username")
            or "Продавец"
        )

    for row in seller_rows:
        seller = await asyncio.to_thread(get_user, row.get('user_id'))

        if seller:
            seller_names.append(
                seller.get("first_name")
                or seller.get("username")
                or "Продавец"
            )

    rating, rating_count = await asyncio.to_thread(get_store_rating, store_id)

    rating_text = (
        f"⭐ Рейтинг: {rating:.1f}/5 "
        f"({rating_count})"
        if rating is not None
        else "⭐ Рейтинг: пока нет оценок"
    )

    text = (
        f"🏪 {store.get('name', 'Магазин')}\n\n"
        f"{store.get('description') or 'Описание отсутствует.'}\n\n"
        f"{rating_text}\n"
        f"Статус: {store_status_text(store)}\n"
        f"👥 Продавцов: {seller_count}\n"
        f"👤 {', '.join(seller_names) or '—'}"
    )

    if store.get("address"):
        text += (
            f"\n📍 {store['address']}"
        )

    buttons = []

    for product in products:
        buttons.append(
            [
                InlineKeyboardButton(
                    await asyncio.to_thread(product_button_text, product),
                    callback_data=(
                        f"product_{product['id']}"
                    ),
                )
            ]
        )

    if not products:
        text += "\n\n📦 Товаров пока нет."

    buttons.append(
        [
            InlineKeyboardButton(
                "⭐ Оценить магазин",
                callback_data=(
                    f"rate_store_{store_id}"
                ),
            )
        ]
    )

    if not member:
        buttons.append(
            [
                InlineKeyboardButton(
                    "🙋 Запроситься в продавцы",
                    callback_data=(
                        f"join_store_{store_id}"
                    ),
                )
            ]
        )

    buttons.append(
        [
            InlineKeyboardButton(
                "⬅️ К магазинам",
                callback_data="stores",
            )
        ]
    )

    await query.edit_message_text(
        text,
        reply_markup=InlineKeyboardMarkup(
            buttons
        ),
    )

    await safe_query_answer(query)

async def rate_store_menu(
    update,
    context,
    store_id,
):
    query = update.callback_query

    store = await asyncio.to_thread(get_store, store_id)

    if not store:
        await safe_query_answer(
            query,
            "Магазин не найден.",
        )
        return

    keyboard = []

    row = []

    for rating in range(1, 6):
        row.append(
            InlineKeyboardButton(
                "⭐" * rating,
                callback_data=(
                    f"set_store_rating_"
                    f"{store_id}_{rating}"
                ),
            )
        )

    keyboard.append(row)

    keyboard.append(
        [
            InlineKeyboardButton(
                "⬅️ Назад",
                callback_data=(
                    f"store_{store_id}"
                ),
            )
        ]
    )

    await query.edit_message_text(
        f"⭐ Оцени магазин "
        f"«{store.get('name')}»\n\n"
        "Выбери оценку от 1 до 5:",
        reply_markup=InlineKeyboardMarkup(
            keyboard
        ),
    )

    await safe_query_answer(query)

async def set_store_rating(
    update,
    context,
    store_id,
    rating,
):
    if rating not in range(1, 6):
        await safe_query_answer(update.callback_query, "Оценка должна быть от 1 до 5.", show_alert=True)
        return

    query = update.callback_query
    user_id = query.from_user.id

    store = await asyncio.to_thread(get_store, store_id)

    if not store:
        await safe_query_answer(
            query,
            "Магазин не найден.",
        )
        return

    if await asyncio.to_thread(is_store_member, user_id, store_id):
        await safe_query_answer(query, "Свой магазин оценить нельзя.", show_alert=True)
        return

    existing = await asyncio.to_thread(db_select, 'store_ratings', filters_dict={'store_id': store_id, 'user_id': user_id}, limit=1)

    if existing:
        await asyncio.to_thread(db_update, 'store_ratings', {'rating': rating, 'updated_at': datetime.now(timezone.utc).isoformat()}, {'id': existing[0]['id']})

        message = "⭐ Оценка магазина обновлена!"

    else:
        created = await asyncio.to_thread(db_insert, 'store_ratings', {'store_id': store_id, 'user_id': user_id, 'rating': rating})

        if not created:
            await safe_query_answer(
                query,
                "❌ Не удалось сохранить оценку.",
            )
            return

        message = "⭐ Магазин оценён!"

    await award_achievement(
        context.bot,
        user_id,
        "first_rating",
    )

    await safe_query_answer(
        query,
        message,
    )

    await show_store(
        update,
        context,
        store_id,
    )

async def join_store(
    update,
    context,
    store_id,
):
    query = update.callback_query

    user_id = query.from_user.id
    store = await asyncio.to_thread(get_store, store_id)

    if not store:
        await safe_query_answer(
            query,
            "Магазин не найден.",
        )
        return

    if await asyncio.to_thread(is_store_member, user_id, store_id):
        await safe_query_answer(
            query,
            "Ты уже продавец этого магазина.",
        )
        return

    existing = await asyncio.to_thread(db_select, 'store_seller_requests', filters_dict={'store_id': store_id, 'sender_id': user_id, 'status': 'pending'})

    if existing:
        await safe_query_answer(
            query,
            "Запрос уже отправлен.",
        )
        return

    request = await asyncio.to_thread(db_insert, 'store_seller_requests', {'store_id': store_id, 'sender_id': user_id, 'receiver_id': store.get('owner_id'), 'status': 'pending'})

    if not request:
        await safe_query_answer(
            query,
            "Не удалось отправить запрос.",
        )
        return

    request_id = request[0]["id"]

    buttons = InlineKeyboardMarkup(
        [[
            InlineKeyboardButton(
                "✅ Одобрить",
                callback_data=(
                    f"approve_request_{request_id}"
                ),
            ),
            InlineKeyboardButton(
                "❌ Отклонить",
                callback_data=(
                    f"reject_request_{request_id}"
                ),
            ),
        ]]
    )

    await notify_user(
        context.bot,
        store.get("owner_id"),
        (
            "📨 Новый запрос в магазин!\n\n"
            f"🏪 Магазин: {store.get('name')}\n"
            f"👤 Пользователь: "
            f"{query.from_user.first_name or 'Без имени'}\n"
            f"🆔 ID: {user_id}"
        ),
        buttons,
    )

    await safe_query_answer(
        query,
        "Запрос отправлен владельцу магазина!",
    )

async def show_seller_requests(
    update,
    context,
):
    query = update.callback_query

    user_id = query.from_user.id

    stores = await asyncio.to_thread(get_user_stores, user_id)

    if not stores:
        await safe_query_answer(
            query,
            "У тебя нет магазина.",
        )
        return

    store_ids = [
        store["id"]
        for store in stores
    ]

    requests = await asyncio.to_thread(db_select, 'store_seller_requests')

    requests = [
        r
        for r in requests
        if (
            r.get("store_id") in store_ids
            and r.get("status") == "pending"
            and r.get("receiver_id") == user_id
        )
    ]

    if not requests:
        await query.edit_message_text(
            "📨 Новых запросов нет.",
            reply_markup=InlineKeyboardMarkup(
                [[
                    InlineKeyboardButton(
                        "⬅️ Назад",
                        callback_data="seller_menu",
                    )
                ]]
            ),
        )

        await safe_query_answer(query)
        return

    text = "📨 Запросы в магазин:\n\n"
    buttons = []

    for request in requests:
        sender = await asyncio.to_thread(get_user, request.get('sender_id'))

        store = await asyncio.to_thread(get_store, request.get('store_id'))

        sender_name = (
            sender.get("first_name")
            if sender
            else "Пользователь"
        )

        store_name = (
            store.get("name")
            if store
            else "Магазин"
        )

        text += (
            f"👤 {sender_name}\n"
            f"🏪 {store_name}\n\n"
        )

        buttons.append(
            [
                InlineKeyboardButton(
                    f"👤 {sender_name}",
                    callback_data=(
                        f"request_info_{request['id']}"
                    ),
                )
            ]
        )

    buttons.append(
        [
            InlineKeyboardButton(
                "⬅️ Назад",
                callback_data="seller_menu",
            )
        ]
    )

    await query.edit_message_text(
        text,
        reply_markup=InlineKeyboardMarkup(
            buttons
        ),
    )

    await safe_query_answer(query)

async def approve_request(
    update,
    context,
    request_id,
):
    query = update.callback_query
    user_id = query.from_user.id

    requests = await asyncio.to_thread(db_select, 'store_seller_requests', filters_dict={'id': request_id}, limit=1)

    if not requests:
        await safe_query_answer(
            query,
            "Запрос не найден.",
        )
        return

    request = requests[0]

    if request.get("status") != "pending":
        await safe_query_answer(
            query,
            "Этот запрос уже обработан.",
        )
        return

    if request.get("receiver_id") != user_id:
        await safe_query_answer(
            query,
            "Одобрить запрос может только владелец.",
        )
        return

    store_id = request.get("store_id")

    store = await asyncio.to_thread(get_store, store_id)

    if not store or store.get("owner_id") != user_id:
        await safe_query_answer(
            query,
            "Только владелец может одобрить запрос.",
        )
        return

    requester_id = request.get(
        "sender_id"
    )

    if not await asyncio.to_thread(is_store_member, requester_id, store_id):
        await asyncio.to_thread(db_insert, 'store_sellers', {'store_id': store_id, 'user_id': requester_id})

    await asyncio.to_thread(db_update, 'store_seller_requests', {'status': 'accepted'}, {'id': request_id})

    await asyncio.to_thread(set_role, requester_id, 'seller')

    await query.edit_message_text(
        "✅ Запрос одобрен.\n\n"
        "Пользователь теперь продавец этого магазина."
    )

    await safe_query_answer(query)

    await notify_user(
        context.bot,
        requester_id,
        (
            "🎉 Твой запрос одобрен!\n\n"
            f"🏪 Теперь ты продавец магазина "
            f"«{store.get('name')}»."
        ),
    )

async def reject_request(
    update,
    context,
    request_id,
):
    query = update.callback_query
    user_id = query.from_user.id

    requests = await asyncio.to_thread(db_select, 'store_seller_requests', filters_dict={'id': request_id}, limit=1)

    if not requests:
        await safe_query_answer(
            query,
            "Запрос не найден.",
        )
        return

    request = requests[0]

    if request.get("status") != "pending":
        await safe_query_answer(
            query,
            "Этот запрос уже обработан.",
        )
        return

    if request.get("receiver_id") != user_id:
        await safe_query_answer(
            query,
            "Отклонить запрос может только владелец.",
        )
        return

    store_id = request.get("store_id")
    store = await asyncio.to_thread(get_store, store_id)

    if not store or store.get("owner_id") != user_id:
        await safe_query_answer(
            query,
            "Нет доступа.",
        )
        return

    requester_id = request.get(
        "sender_id"
    )

    await asyncio.to_thread(db_update, 'store_seller_requests', {'status': 'rejected'}, {'id': request_id})

    await query.edit_message_text(
        "❌ Запрос отклонён."
    )

    await safe_query_answer(query)

    await notify_user(
        context.bot,
        requester_id,
        (
            "❌ Твой запрос в магазин отклонён.\n\n"
            f"🏪 {store.get('name')}"
        ),
    )

async def add_seller(
    update,
    context,
):
    query = update.callback_query

    user_id = query.from_user.id

    store = await asyncio.to_thread(get_owned_store, user_id)

    if not store:
        await safe_query_answer(
            query,
            "Добавлять продавцов может владелец магазина.",
        )
        return

    context.user_data[
        "awaiting_seller_username"
    ] = True

    await query.edit_message_text(
        "➕ Добавить продавца\n\n"
        "Отправь username друга в Telegram.\n"
        "Например: @username\n\n"
        "Друг должен сначала открыть VexMart "
        "и нажать /start."
    )

    await safe_query_answer(query)

async def process_seller_username(
    update,
    context,
):
    if not context.user_data.get(
        "awaiting_seller_username"
    ):
        return False

    context.user_data[
        "awaiting_seller_username"
    ] = False

    username = update.message.text.strip()

    if username.startswith("@"):
        username = username[1:]

    if not username:
        await update.message.reply_text(
            "❌ Username пустой."
        )
        return True

    current_user_id = (
        update.effective_user.id
    )

    store = await asyncio.to_thread(get_owned_store, current_user_id)

    if not store:
        await update.message.reply_text(
            "❌ Только владелец магазина "
            "может добавлять продавцов."
        )
        return True

    users = await asyncio.to_thread(db_select, 'users', filters_dict={'username': username}, limit=1)

    if not users:
        await update.message.reply_text(
            "❌ Пользователь не найден в VexMart."
        )
        return True

    friend = users[0]
    friend_id = friend["id"]

    if friend_id == current_user_id:
        await update.message.reply_text(
            "😄 Нельзя добавить самого себя."
        )
        return True

    if await asyncio.to_thread(is_store_member, friend_id, store['id']):
        await update.message.reply_text(
            "ℹ️ Этот пользователь уже продавец."
        )
        return True

    existing = await asyncio.to_thread(db_select, 'store_seller_requests', filters_dict={'store_id': store['id'], 'sender_id': current_user_id, 'receiver_id': friend_id, 'status': 'pending'})

    if existing:
        await update.message.reply_text(
            "📨 Приглашение уже отправлено."
        )
        return True

    created = await asyncio.to_thread(db_insert, 'store_seller_requests', {'store_id': store['id'], 'sender_id': current_user_id, 'receiver_id': friend_id, 'status': 'pending'})

    if not created:
        await update.message.reply_text(
            "❌ Не удалось создать приглашение."
        )
        return True

    request_id = created[0]["id"]

    keyboard = InlineKeyboardMarkup(
        [[
            InlineKeyboardButton(
                "✅ Принять",
                callback_data=(
                    f"approve_invite_{request_id}"
                ),
            ),
            InlineKeyboardButton(
                "❌ Отклонить",
                callback_data=(
                    f"reject_invite_{request_id}"
                ),
            ),
        ]]
    )

    await notify_user(
        context.bot,
        friend_id,
        (
            "📨 Тебя приглашают стать продавцом!\n\n"
            f"🏪 Магазин: {store.get('name')}\n"
            f"👤 Пригласил: "
            f"{update.effective_user.first_name or 'Продавец'}"
        ),
        keyboard,
    )

    await update.message.reply_text(
        "✅ Приглашение отправлено другу!"
    )

    return True

async def approve_invite(
    update,
    context,
    request_id,
):
    query = update.callback_query
    user_id = query.from_user.id

    requests = await asyncio.to_thread(db_select, 'store_seller_requests', filters_dict={'id': request_id}, limit=1)

    if not requests:
        await safe_query_answer(
            query,
            "Приглашение не найдено.",
        )
        return

    request = requests[0]

    if request.get("receiver_id") != user_id:
        await safe_query_answer(
            query,
            "Это приглашение не тебе.",
        )
        return

    if request.get("status") != "pending":
        await safe_query_answer(
            query,
            "Приглашение уже обработано.",
        )
        return

    store_id = request["store_id"]

    if not await asyncio.to_thread(is_store_member, user_id, store_id):
        await asyncio.to_thread(db_insert, 'store_sellers', {'store_id': store_id, 'user_id': user_id})

    await asyncio.to_thread(db_update, 'store_seller_requests', {'status': 'accepted'}, {'id': request_id})

    await asyncio.to_thread(set_role, user_id, 'seller')

    store = await asyncio.to_thread(get_store, store_id)

    await query.edit_message_text(
        "🎉 Ты принял приглашение!\n\n"
        f"Теперь ты продавец магазина "
        f"«{store.get('name') if store else 'Магазин'}»."
    )

    await safe_query_answer(query)

async def reject_invite(
    update,
    context,
    request_id,
):
    query = update.callback_query
    user_id = query.from_user.id

    requests = await asyncio.to_thread(db_select, 'store_seller_requests', filters_dict={'id': request_id}, limit=1)

    if not requests:
        await safe_query_answer(
            query,
            "Приглашение не найдено.",
        )
        return

    request = requests[0]

    if request.get("receiver_id") != user_id:
        await safe_query_answer(
            query,
            "Это приглашение не для тебя.",
        )
        return

    if request.get("status") != "pending":
        await safe_query_answer(
            query,
            "Приглашение уже обработано.",
        )
        return

    await asyncio.to_thread(db_update, 'store_seller_requests', {'status': 'rejected'}, {'id': request_id})

    await query.edit_message_text(
        "❌ Ты отклонил приглашение."
    )

    await safe_query_answer(query)

async def edit_store_menu(
    update,
    context,
):
    query = update.callback_query
    user_id = query.from_user.id

    store = await asyncio.to_thread(get_owned_store, user_id)

    if not store:
        await safe_query_answer(
            query,
            "У тебя нет собственного магазина.",
        )
        return

    keyboard = [
        [
            InlineKeyboardButton(
                "🏪 Название",
                callback_data=(
                    f"edit_store_field_{store['id']}_name"
                ),
            )
        ],
        [
            InlineKeyboardButton(
                "📝 Описание",
                callback_data=(
                    f"edit_store_field_{store['id']}_description"
                ),
            )
        ],
        [
            InlineKeyboardButton(
                "📍 Адрес",
                callback_data=(
                    f"edit_store_field_{store['id']}_address"
                ),
            )
        ],
        [
            InlineKeyboardButton(
                "⬅️ Назад",
                callback_data="my_store",
            )
        ],
    ]

    await query.edit_message_text(
        "✏️ Редактирование магазина\n\n"
        f"🏪 {store.get('name')}\n"
        f"📝 {store.get('description') or '—'}\n"
        f"📍 {store.get('address') or '—'}\n\n"
        "Что изменить?",
        reply_markup=InlineKeyboardMarkup(
            keyboard
        ),
    )

    await safe_query_answer(query)

async def edit_store_field(
    update,
    context,
    store_id,
    field,
):
    query = update.callback_query

    user_id = query.from_user.id

    store = await asyncio.to_thread(get_owned_store, user_id)

    if not store or store["id"] != store_id:
        await safe_query_answer(
            query,
            "Только владелец может редактировать магазин.",
        )
        return

    context.user_data[
        "editing_store"
    ] = {
        "store_id": store_id,
        "field": field,
    }

    names = {
        "name": "название",
        "description": "описание",
        "address": "адрес",
    }

    await query.edit_message_text(
        f"✏️ Введи новое {names.get(field, field)}:"
    )

    await safe_query_answer(query)

async def process_store_edit(
    update,
    context,
):
    data = context.user_data.get(
        "editing_store"
    )

    if not data:
        return False

    context.user_data.pop(
        "editing_store",
        None,
    )

    value = update.message.text.strip()

    if not value:
        await update.message.reply_text(
            "❌ Значение не может быть пустым."
        )
        return True

    store_id = data["store_id"]
    field = data["field"]

    store = await asyncio.to_thread(get_owned_store, update.effective_user.id)

    if not store or store["id"] != store_id:
        await update.message.reply_text(
            "❌ Нет доступа."
        )
        return True

    await asyncio.to_thread(db_update, 'stores', {field: value}, {'id': store_id})

    await update.message.reply_text(
        "✅ Магазин обновлён!",
        reply_markup=seller_menu(
            update.effective_user.id
        ),
    )

    return True

async def delete_store_confirm(
    update,
    context,
):
    query = update.callback_query

    store = await asyncio.to_thread(get_owned_store, query.from_user.id)

    if not store:
        await safe_query_answer(
            query,
            "У тебя нет собственного магазина.",
        )
        return

    keyboard = [
        [
            InlineKeyboardButton(
                "❌ Да, удалить",
                callback_data=(
                    f"delete_store_yes_{store['id']}"
                ),
            ),
            InlineKeyboardButton(
                "↩️ Отмена",
                callback_data="my_store",
            ),
        ]
    ]

    await query.edit_message_text(
        "⚠️ Удаление магазина\n\n"
        f"Ты действительно хочешь удалить "
        f"«{store.get('name')}»?\n\n"
        "Будут удалены его товары и продавцы.",
        reply_markup=InlineKeyboardMarkup(
            keyboard
        ),
    )

    await safe_query_answer(query)

async def delete_store(
    update,
    context,
    store_id,
):
    query = update.callback_query

    store = await asyncio.to_thread(get_owned_store, query.from_user.id)

    if not store or store["id"] != store_id:
        await safe_query_answer(
            query,
            "Только владелец может удалить магазин.",
        )
        return

    orders = await asyncio.to_thread(lambda: supabase.table("orders").select("id").eq("store_id", store_id).in_("status", ["queued", "pending", "accepted", "delivered"]).limit(1).execute().data)
    if orders:
        await safe_query_answer(query, "Нельзя удалить магазин: есть незавершённые заказы.", show_alert=True)
        return

    products = await asyncio.to_thread(db_select, 'products', filters_dict={'store_id': store_id})

    for product in products:
        product_id = product["id"]

        await asyncio.to_thread(db_delete, 'cart', {'product_id': product_id})

        await asyncio.to_thread(db_delete, 'product_reviews', {'product_id': product_id})

    await asyncio.to_thread(db_delete, 'products', {'store_id': store_id})

    await asyncio.to_thread(db_delete, 'store_sellers', {'store_id': store_id})

    await asyncio.to_thread(db_delete, 'store_seller_requests', {'store_id': store_id})

    await asyncio.to_thread(db_delete, 'store_ratings', {'store_id': store_id})

    await asyncio.to_thread(db_delete, 'stores', {'id': store_id})

    await asyncio.to_thread(set_role, query.from_user.id, 'buyer')

    await query.edit_message_text(
        "🗑️ Магазин удалён.",
        reply_markup=buyer_menu(
            query.from_user.id
        ),
    )

    await safe_query_answer(query)

async def show_product(
    update,
    context,
    product_id,
):
    query = update.callback_query

    product = await asyncio.to_thread(get_product, product_id)

    if not product:
        await safe_query_answer(
            query,
            "Товар не найден.",
        )
        return

    title = product_title(product)

    reviews = await asyncio.to_thread(db_select, 'product_reviews', filters_dict={'product_id': product_id})

    if reviews:
        average = sum(
            r.get("rating", 0)
            for r in reviews
        ) / len(reviews)

        rating_text = (
            f"⭐ {average:.1f}/5 "
            f"({len(reviews)})"
        )
    else:
        rating_text = (
            "⭐ Пока нет оценок"
        )

    category = await asyncio.to_thread(category_name, product)
    category_text = f"🗂 Категория: {category}\n" if category else ""

    text = (
        f"📦 {title}\n\n"
        f"{product.get('description') or 'Описание отсутствует.'}\n\n"
        f"💰 Цена: {product.get('price', 0)} VXC\n"
        f"{category_text}"
        f"{rating_text}"
    )

    if product.get("cashback"):
        text += (
            f"\n💸 Кэшбэк: "
            f"{product.get('cashback')} VXC"
        )

    buttons = []

    favorite_rows = await asyncio.to_thread(db_select, 'favorites', filters_dict={'user_id': query.from_user.id, 'product_id': product_id}, limit=1)
    favorite_label = "❤️ Убрать из избранного" if favorite_rows else "🤍 В избранное"
    buttons.append(
        [
            InlineKeyboardButton("🛒 Купить", callback_data=f"buy_{product_id}"),
            InlineKeyboardButton("➕ В корзину", callback_data=f"addcart_{product_id}"),
        ]
    )
    buttons.append([
        InlineKeyboardButton(favorite_label, callback_data=f"favorite_toggle_{product_id}")
    ])

    buttons.append(
        [
            InlineKeyboardButton(
                "⭐ Оценить / оставить отзыв",
                callback_data=(
                    f"review_product_{product_id}"
                ),
            )
        ]
    )

    store_id = product.get("store_id")

    if store_id:
        buttons.append([
            InlineKeyboardButton("💬 Спросить продавца", callback_data=f"ask_seller_{product_id}")
        ])
        buttons.append(
            [
                InlineKeyboardButton(
                    "🏪 Открыть магазин",
                    callback_data=(
                        f"store_{store_id}"
                    ),
                )
            ]
        )

    buttons.append(
        [
            InlineKeyboardButton(
                "⬅️ Назад",
                callback_data=(
                    f"store_{store_id}"
                    if store_id
                    else "stores"
                ),
            )
        ]
    )

    await query.edit_message_text(
        text,
        reply_markup=InlineKeyboardMarkup(
            buttons
        ),
    )

    await safe_query_answer(query)

async def review_product_menu(
    update,
    context,
    product_id,
):
    query = update.callback_query

    product = await asyncio.to_thread(get_product, product_id)

    if not product:
        await safe_query_answer(
            query,
            "Товар не найден.",
        )
        return

    user_id = query.from_user.id

    orders = await asyncio.to_thread(db_select, 'orders', filters_dict={'buyer_id': user_id, 'product_id': product_id, 'status': 'completed'})

    if not orders:
        await safe_query_answer(
            query,
            "Оставить отзыв можно после выполненной покупки.",
            show_alert=True,
        )
        return

    keyboard = []

    row = []

    for rating in range(1, 6):
        row.append(
            InlineKeyboardButton(
                "⭐" * rating,
                callback_data=(
                    f"set_product_rating_"
                    f"{product_id}_{rating}"
                ),
            )
        )

    keyboard.append(row)

    keyboard.append(
        [
            InlineKeyboardButton(
                "💬 Написать отзыв",
                callback_data=(
                    f"write_review_{product_id}"
                ),
            )
        ]
    )

    keyboard.append(
        [
            InlineKeyboardButton(
                "⬅️ Назад",
                callback_data=(
                    f"product_{product_id}"
                ),
            )
        ]
    )

    await query.edit_message_text(
        f"⭐ Оценка товара\n\n"
        f"📦 {product.get('name')}\n\n"
        "Выбери оценку:",
        reply_markup=InlineKeyboardMarkup(
            keyboard
        ),
    )

    await safe_query_answer(query)

async def set_product_rating(
    update,
    context,
    product_id,
    rating,
):
    if rating not in range(1, 6):
        await safe_query_answer(update.callback_query, "Оценка должна быть от 1 до 5.", show_alert=True)
        return

    query = update.callback_query
    user_id = query.from_user.id

    orders = await asyncio.to_thread(db_select, 'orders', filters_dict={'buyer_id': user_id, 'product_id': product_id, 'status': 'completed'}, limit=1)

    if not orders:
        await safe_query_answer(
            query,
            "Сначала нужно получить товар.",
            show_alert=True,
        )
        return

    existing = await asyncio.to_thread(db_select, 'product_reviews', filters_dict={'product_id': product_id, 'user_id': user_id}, limit=1)

    if existing:
        await asyncio.to_thread(db_update, 'product_reviews', {'rating': rating, 'updated_at': datetime.now(timezone.utc).isoformat()}, {'id': existing[0]['id']})

        message = "⭐ Оценка обновлена!"

    else:
        await asyncio.to_thread(db_insert, 'product_reviews', {'product_id': product_id, 'user_id': user_id, 'order_id': orders[0]['id'], 'rating': rating, 'review': None})

        await add_xp(
            context.bot,
            user_id,
            XP_REVIEW,
            "review",
        )

        message = "⭐ Товар оценён!"

    await award_achievement(
        context.bot,
        user_id,
        "first_review",
    )

    await safe_query_answer(
        query,
        message,
    )

    await show_product(
        update,
        context,
        product_id,
    )

async def write_review(
    update,
    context,
    product_id,
):
    query = update.callback_query

    user_id = query.from_user.id

    orders = await asyncio.to_thread(db_select, 'orders', filters_dict={'buyer_id': user_id, 'product_id': product_id, 'status': 'completed'}, limit=1)

    if not orders:
        await safe_query_answer(
            query,
            "Сначала нужно купить товар.",
            show_alert=True,
        )
        return

    context.user_data[
        "writing_review"
    ] = {
        "product_id": product_id,
        "order_id": orders[0]["id"],
    }

    await query.edit_message_text(
        "💬 Напиши свой отзыв о товаре:"
    )

    await safe_query_answer(query)

async def process_review(
    update,
    context,
):
    data = context.user_data.get(
        "writing_review"
    )

    if not data:
        return False

    context.user_data.pop(
        "writing_review",
        None,
    )

    review_text = update.message.text.strip()

    if not review_text:
        await update.message.reply_text(
            "❌ Отзыв не может быть пустым."
        )
        return True

    user_id = update.effective_user.id

    existing = await asyncio.to_thread(db_select, 'product_reviews', filters_dict={'product_id': data['product_id'], 'user_id': user_id}, limit=1)

    if existing:
        await asyncio.to_thread(db_update, 'product_reviews', {'review': review_text, 'updated_at': datetime.now(timezone.utc).isoformat()}, {'id': existing[0]['id']})
    else:
        await asyncio.to_thread(db_insert, 'product_reviews', {'product_id': data['product_id'], 'user_id': user_id, 'order_id': data['order_id'], 'rating': 5, 'review': review_text})

        await add_xp(
            context.bot,
            user_id,
            XP_REVIEW,
            "review",
        )

    await award_achievement(
        context.bot,
        user_id,
        "first_review",
    )

    await update.message.reply_text(
        "💬 Отзыв сохранён! ⭐",
        reply_markup=buyer_menu(
            user_id
        ),
    )

    return True

async def edit_product_menu(
    update,
    context,
    product_id,
):
    query = update.callback_query

    product = await asyncio.to_thread(get_product, product_id)

    if not product:
        await safe_query_answer(
            query,
            "Товар не найден.",
        )
        return

    store_id = product.get("store_id")

    if not await asyncio.to_thread(is_store_member, query.from_user.id, store_id):
        await safe_query_answer(
            query,
            "Нет доступа.",
        )
        return

    keyboard = [
        [
            InlineKeyboardButton(
                "📦 Название",
                callback_data=(
                    f"edit_product_field_"
                    f"{product_id}_name"
                ),
            )
        ],
        [
            InlineKeyboardButton(
                "📝 Описание",
                callback_data=(
                    f"edit_product_field_"
                    f"{product_id}_description"
                ),
            )
        ],
        [
            InlineKeyboardButton(
                "💰 Цена",
                callback_data=(
                    f"edit_product_field_"
                    f"{product_id}_price"
                ),
            )
        ],
        [
            InlineKeyboardButton(
                "💸 Кэшбэк",
                callback_data=(
                    f"edit_product_field_"
                    f"{product_id}_cashback"
                ),
            )
        ],
        [
            InlineKeyboardButton(
                "🗂 Категория",
                callback_data=(
                    f"edit_product_category_{product_id}"
                ),
            )
        ],
        [
            InlineKeyboardButton(
                "⬅️ Назад",
                callback_data="my_products",
            )
        ],
    ]

    await query.edit_message_text(
        "✏️ Редактирование товара\n\n"
        f"📦 {product.get('name')}\n"
        f"💰 {product.get('price', 0)} VXC\n"
        f"💸 Кэшбэк: {product.get('cashback', 0)} VXC\n"
        f"🗂 Категория: {await asyncio.to_thread(category_name, product) or 'нет'}\n\n"
        "Что изменить?",
        reply_markup=InlineKeyboardMarkup(
            keyboard
        ),
    )

    await safe_query_answer(query)

async def edit_product_field(
    update,
    context,
    product_id,
    field,
):
    query = update.callback_query

    product = await asyncio.to_thread(get_product, product_id)

    if not product:
        await safe_query_answer(
            query,
            "Товар не найден.",
        )
        return

    if not await asyncio.to_thread(is_store_member, query.from_user.id, product.get('store_id')):
        await safe_query_answer(
            query,
            "Нет доступа.",
        )
        return

    context.user_data[
        "editing_product"
    ] = {
        "product_id": product_id,
        "field": field,
    }

    names = {
        "name": "название",
        "description": "описание",
        "price": "цену",
        "cashback": "кэшбэк",
    }

    await query.edit_message_text(
        f"✏️ Введи новое "
        f"{names.get(field, field)}:"
    )

    await safe_query_answer(query)

async def process_product_edit(
    update,
    context,
):
    data = context.user_data.get(
        "editing_product"
    )

    if not data:
        return False

    context.user_data.pop(
        "editing_product",
        None,
    )

    product_id = data["product_id"]
    field = data["field"]

    if field == "stock":
        await update.message.reply_text("ℹ️ Учёт остатков отключён.")
        return True

    product = await asyncio.to_thread(get_product, product_id)

    if not product:
        await update.message.reply_text(
            "❌ Товар не найден."
        )
        return True

    if not await asyncio.to_thread(is_store_member, update.effective_user.id, product.get('store_id')):
        await update.message.reply_text(
            "❌ Нет доступа."
        )
        return True

    value = update.message.text.strip()

    if field in (
        "price",
        "cashback",
    ):
        try:
            value = int(value)

            if value < 0:
                raise ValueError

        except ValueError:
            await update.message.reply_text(
                "❌ Здесь нужно указать "
                "целое число не меньше 0."
            )
            return True

    if field in (
        "name",
        "description",
    ) and not value:
        await update.message.reply_text(
            "❌ Поле не может быть пустым."
        )
        return True

    await asyncio.to_thread(db_update, 'products', {field: value}, {'id': product_id})

    await update.message.reply_text(
        "✅ Товар обновлён!",
        reply_markup=seller_menu(
            update.effective_user.id
        ),
    )

    return True

async def delete_product_confirm(
    update,
    context,
    product_id,
):
    query = update.callback_query

    product = await asyncio.to_thread(get_product, product_id)

    if not product:
        await safe_query_answer(
            query,
            "Товар не найден.",
        )
        return

    if not await asyncio.to_thread(is_store_member, query.from_user.id, product.get('store_id')):
        await safe_query_answer(
            query,
            "Нет доступа.",
        )
        return

    keyboard = [
        [
            InlineKeyboardButton(
                "❌ Да, удалить",
                callback_data=(
                    f"delete_product_yes_{product_id}"
                ),
            ),
            InlineKeyboardButton(
                "↩️ Отмена",
                callback_data="my_products",
            ),
        ]
    ]

    await query.edit_message_text(
        "⚠️ Удаление товара\n\n"
        f"Ты действительно хочешь удалить "
        f"«{product.get('name')}»?",
        reply_markup=InlineKeyboardMarkup(
            keyboard
        ),
    )

    await safe_query_answer(query)

async def delete_product(
    update,
    context,
    product_id,
):
    query = update.callback_query

    product = await asyncio.to_thread(get_product, product_id)

    if not product:
        await safe_query_answer(
            query,
            "Товар уже удалён.",
        )
        return

    if not await asyncio.to_thread(is_store_member, query.from_user.id, product.get('store_id')):
        await safe_query_answer(
            query,
            "Нет доступа.",
        )
        return

    await asyncio.to_thread(db_delete, 'cart', {'product_id': product_id})

    await asyncio.to_thread(db_delete, 'product_reviews', {'product_id': product_id})

    await asyncio.to_thread(db_delete, 'products', {'id': product_id})

    await query.edit_message_text(
        "🗑️ Товар удалён.",
        reply_markup=seller_menu(
            query.from_user.id
        ),
    )

    await safe_query_answer(query)

async def add_to_cart(
    update,
    context,
    product_id,
):
    query = update.callback_query
    user_id = query.from_user.id

    product = await asyncio.to_thread(get_product, product_id)

    if not product:
        await safe_query_answer(
            query,
            "Товар не найден.",
        )
        return

    existing = await asyncio.to_thread(db_select, 'cart', filters_dict={'user_id': user_id, 'product_id': product_id}, limit=1)

    if existing:
        await asyncio.to_thread(db_update, 'cart', {'quantity': existing[0].get('quantity', 1) + 1}, {'id': existing[0]['id']})

    else:
        await asyncio.to_thread(db_insert, 'cart', {'user_id': user_id, 'product_id': product_id, 'quantity': 1})

    await safe_query_answer(
        query,
        "✅ Добавлено в корзину!",
    )

async def show_cart(
    update,
    context,
    acknowledge=True,
):
    query = update.callback_query
    user_id = query.from_user.id

    rows = await asyncio.to_thread(db_select, 'cart', filters_dict={'user_id': user_id})

    if not rows:
        await query.edit_message_text(
            "🛒 Корзина пуста.",
            reply_markup=InlineKeyboardMarkup(
                [[
                    InlineKeyboardButton(
                        "⬅️ Назад",
                        callback_data="back_menu",
                    )
                ]]
            ),
        )

        if acknowledge:
            await safe_query_answer(query)

        return

    total = 0
    text = "🛒 Корзина:\n\n"

    for row in rows:
        product = await asyncio.to_thread(get_product, row.get('product_id'))

        if not product:
            continue

        quantity = row.get(
            "quantity",
            1,
        )

        price = product.get(
            "price",
            0,
        )

        subtotal = price * quantity
        total += subtotal

        text += (
            f"📦 {product.get('name')}\n"
            f"{price} VXC × {quantity} = "
            f"{subtotal} VXC\n\n"
        )

    text += f"💰 Итого: {total} VXC"

    buttons = [
        [
            InlineKeyboardButton(
                "💳 Оформить заказ",
                callback_data="checkout_cart",
            )
        ],
        [
            InlineKeyboardButton(
                "🗑 Очистить корзину",
                callback_data="clear_cart",
            )
        ],
        [
            InlineKeyboardButton(
                "⬅️ Назад",
                callback_data="back_menu",
            )
        ],
    ]

    await query.edit_message_text(
        text,
        reply_markup=InlineKeyboardMarkup(
            buttons
        ),
    )

    if acknowledge:
        await safe_query_answer(query)

async def clear_cart(
    update,
    context,
):
    query = update.callback_query

    await asyncio.to_thread(db_delete, 'cart', {'user_id': query.from_user.id})

    await safe_query_answer(
        query,
        "🗑 Корзина очищена.",
    )

    await show_cart(
        update,
        context,
        acknowledge=False,
    )

async def notify_order_sellers(bot, order_ids):
    for order_id in order_ids:
        rows = await asyncio.to_thread(db_select, 'orders', filters_dict={'id': int(order_id)}, limit=1)
        if not rows:
            continue
        order = rows[0]
        if order.get("status") != "pending" or not order.get("store_id"):
            continue

        items = await asyncio.to_thread(get_order_items, order.get('id'))
        if items:
            item_text = "\n".join(
                f"• {item.get('product_name') or 'Товар'} ×{item.get('quantity', 1)} — {item.get('total_price', 0)} VXC"
                for item in items
            )
        else:
            item_text = (
                f"• {order.get('product_name') or 'Товар'} ×{order.get('quantity', 1)}"
            )

        buyer = await asyncio.to_thread(get_user, order.get('buyer_id') or order.get('user_id'))
        buyer_name = (buyer or {}).get("first_name") or (buyer or {}).get("username") or "Покупатель"
        message = (
            "🛒 Новый заказ!\n\n"
            f"{item_text}\n\n"
            f"💰 Сумма: {order.get('total_price', 0)} VXC\n"
            f"👤 Покупатель: {buyer_name}\n"
            f"🧾 Заказ: #{order.get('id')}"
        )
        for member_id in await asyncio.to_thread(get_store_member_ids, order.get('store_id')):
            await notify_user(bot, member_id, message)

def get_order_items(order_id):
    """Возвращает позиции заказа; старые заказы поддерживаются через fallback."""
    return db_select(
        "order_items",
        filters_dict={"order_id": order_id},
        order_by="id",
        ascending=True,
    )

def order_items_text(order, bullet="• "):
    items = get_order_items(order.get("id"))
    if items:
        return "\n".join(
            f"{bullet}{item.get('product_name') or 'Товар'} ×{item.get('quantity', 1)} — {item.get('total_price', 0)} VXC"
            for item in items
        )
    return (
        f"{bullet}{order.get('product_name') or 'Товар'} ×{order.get('quantity', 1)}"
        f" — {order.get('total_price', 0)} VXC"
    )

def build_order_receipt(order):
    store = get_store(order.get("store_id")) if order.get("store_id") else None
    quantity = int(order.get("quantity", 1) or 1)
    total = int(order.get("total_price", 0) or 0)
    created_at = order.get("created_at")
    date_text = "не указана"
    if created_at:
        try:
            dt = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            date_text = dt.astimezone(ZoneInfo("Asia/Omsk")).strftime("%d.%m.%Y %H:%M")
        except Exception:
            date_text = str(created_at)
    store_name = store.get("name") if store else "Магазин удалён или не указан"
    items = get_order_items(order.get("id"))
    if items:
        products_text = "\n".join(
            f"• {item.get('product_name') or 'Товар'} ×{item.get('quantity', 1)} — "
            f"{item.get('unit_price', 0)} VXC/шт. · {item.get('total_price', 0)} VXC"
            for item in items
        )
    else:
        unit_price = order.get("price")
        if unit_price is None:
            unit_price = total // max(quantity, 1)
        products_text = (
            f"• {order.get('product_name') or 'Товар'} ×{quantity} — {unit_price} VXC/шт."
        )
    return (
        "🧾 ЭЛЕКТРОННЫЙ ЧЕК VEXMART\n\n"
        f"🏪 Магазин: {store_name}\n"
        f"📦 Состав заказа:\n{products_text}\n\n"
        f"💰 Итого: {total} VXC\n"
        f"📅 Дата заказа: {date_text}\n"
        f"🆔 Заказ: #{order.get('id')}\n\n"
        "Спасибо за покупку в VexMart!"
    )

async def buy_product(update, context, product_id):
    query = update.callback_query
    user_id = query.from_user.id
    product = await asyncio.to_thread(get_product, product_id)
    if not product:
        await safe_query_answer(query, "Товар не найден.")
        return
    result = await asyncio.to_thread(db_rpc, 'checkout_vxc', {'p_buyer_id': user_id, 'p_product_items': [{'product_id': int(product_id), 'quantity': 1}], 'p_clear_cart': False})
    if isinstance(result, list):
        result = result[0] if result else None
    if not isinstance(result, dict):
        await safe_query_answer(query, "❌ Не удалось оформить покупку. Проверь баланс и попробуй ещё раз.", show_alert=True)
        return
    order_ids = result.get("order_ids") or []
    await award_achievement(context.bot, user_id, "first_purchase")
    await notify_order_sellers(context.bot, order_ids)
    await safe_query_answer(query, "✅ Покупка оформлена!")
    status_text = "Заказ передан продавцу." if product.get("store_id") and store_is_open(await asyncio.to_thread(get_store, product.get('store_id'))) else "Заказ сохранён в очереди магазина."
    await query.edit_message_text(
        "✅ Заказ оформлен!\n\n"
        f"📦 {product.get('name')}\n"
        f"💰 {product.get('price', 0)} VXC\n"
        f"🧾 Номер заказа: #{order_ids[0] if order_ids else '—'}\n\n"
        f"{status_text}",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📦 Мои заказы", callback_data="buyer_orders")],
            [InlineKeyboardButton("⬅️ В меню", callback_data="back_menu")],
        ]),
    )

async def checkout_cart(update, context):
    query = update.callback_query
    user_id = query.from_user.id
    cart_rows = await asyncio.to_thread(db_select, 'cart', filters_dict={'user_id': user_id})
    if not cart_rows:
        await safe_query_answer(query, "Корзина пуста.", show_alert=True)
        await show_cart(update, context, acknowledge=False)
        return

    result = await asyncio.to_thread(db_rpc, 'checkout_vxc', {'p_buyer_id': user_id, 'p_product_items': None, 'p_clear_cart': True})
    if isinstance(result, list):
        result = result[0] if result else None
    if not isinstance(result, dict):
        await safe_query_answer(query, "❌ Не удалось оформить заказ. Проверь баланс и наличие товаров.", show_alert=True)
        return

    order_ids = result.get("order_ids") or []
    await award_achievement(context.bot, user_id, "first_purchase")
    await notify_order_sellers(context.bot, order_ids)
    await safe_query_answer(query, "✅ Заказы оформлены!")
    ids_text = ", ".join(f"#{x}" for x in order_ids) or "—"
    await query.edit_message_text(
        "✅ Корзина оформлена!\n\n"
        f"📦 Заказов создано: {len(order_ids)}\n"
        f"🧾 Номера заказов: {ids_text}\n"
        f"💰 Списано: {result.get('total', 0)} VXC\n"
        f"💳 Остаток: {result.get('new_balance', '—')} VXC",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📦 Мои заказы", callback_data="buyer_orders")],
            [InlineKeyboardButton("⬅️ В меню", callback_data="back_menu")],
        ]),
    )

async def buyer_orders(update, context):
    query = update.callback_query
    user_id = query.from_user.id
    orders = await asyncio.to_thread(db_select, 'orders', filters_dict={'buyer_id': user_id}, order_by='created_at', ascending=False, limit=20)
    if not orders:
        await query.edit_message_text(
            "📦 У тебя пока нет заказов.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="back_menu")]]),
        )
        await safe_query_answer(query)
        return

    status_text = {
        "pending": "⏳ Ожидает продавца",
        "queued": "⏸ В очереди",
        "accepted": "✅ Принят",
        "delivered": "📬 Ожидает подтверждения",
        "completed": "🎉 Выполнен",
        "done": "🎉 Выполнен",
        "rejected": "❌ Отклонён",
        "cancelled": "❌ Отменён",
    }
    lines = ["📦 Мои заказы (последние 20):\n"]
    buttons = []
    for order in orders:
        item_rows = await asyncio.to_thread(get_order_items, order.get('id'))
        item_names = ", ".join(
            f"{item.get('product_name') or 'Товар'} ×{item.get('quantity', 1)}"
            for item in item_rows
        ) if item_rows else (order.get("product_name") or "Товар")
        lines.append(
            f"#{order.get('id')} — {item_names} · "
            f"{order.get('total_price', 0)} VXC · "
            f"{status_text.get(order.get('status'), order.get('status'))}"
        )
        buttons.append([InlineKeyboardButton(
            f"📦 Заказ #{order.get('id')}",
            callback_data=f"buyer_order_{order.get('id')}",
        )])
    buttons.append([InlineKeyboardButton("⬅️ Назад", callback_data="back_menu")])
    await query.edit_message_text("\n".join(lines)[:3900], reply_markup=InlineKeyboardMarkup(buttons))
    await safe_query_answer(query)

async def buyer_order_details(update, context, order_id):
    query = update.callback_query
    rows = await asyncio.to_thread(db_select, 'orders', filters_dict={'id': order_id, 'buyer_id': query.from_user.id}, limit=1)
    if not rows:
        await safe_query_answer(query, "Заказ не найден.", show_alert=True)
        return

    order = rows[0]
    status = order.get("status")
    if status in {"completed", "done"}:
        text = await asyncio.to_thread(build_order_receipt, order)
    else:
        status_names = {
            "pending": "⏳ Ожидает продавца",
            "queued": "⏸ Ожидает открытия магазина",
            "accepted": "✅ Продавец принял заказ",
            "delivered": "📬 Продавец отметил заказ доставленным. Подтверди получение.",
            "rejected": "❌ Продавец отклонил заказ. VXC возвращены.",
            "cancelled": "❌ Заказ отменён. VXC возвращены.",
        }
        text = (
            f"📦 Заказ #{order_id}\n\n"
            f"Состав заказа:\n{await asyncio.to_thread(order_items_text, order)}\n\n"
            f"Сумма: {order.get('total_price', 0)} VXC\n"
            f"Статус: {status_names.get(status, status)}"
        )

    buttons = []
    if status in {"pending", "queued"}:
        buttons.append([InlineKeyboardButton("❌ Отменить заказ", callback_data=f"buyer_cancel_order_{order_id}")])
    if status == "delivered":
        buttons.append([InlineKeyboardButton("✅ Подтвердить получение", callback_data=f"buyer_confirm_order_{order_id}")])
    if status in {"completed", "done"}:
        buttons.append([InlineKeyboardButton("🔄 Повторить заказ", callback_data=f"repeat_order_{order_id}")])
    buttons.append([InlineKeyboardButton("⬅️ К заказам", callback_data="buyer_orders")])
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons))
    await safe_query_answer(query)

async def buyer_cancel_order(update, context, order_id):
    query = update.callback_query
    buyer_id = query.from_user.id
    rows = await asyncio.to_thread(db_select, 'orders', filters_dict={'id': order_id, 'buyer_id': buyer_id}, limit=1)
    if not rows:
        await safe_query_answer(query, "Заказ не найден.", show_alert=True)
        return
    order = rows[0]
    if order.get("status") not in {"pending", "queued"}:
        await safe_query_answer(query, "Этот заказ уже нельзя отменить.", show_alert=True)
        return

    result = rpc_result_dict(await asyncio.to_thread(db_rpc, 'cancel_order', {'p_order_id': order_id, 'p_buyer_id': buyer_id}))
    if not result:
        await safe_query_answer(query, "Не удалось отменить заказ. Возможно, он уже обработан.", show_alert=True)
        return

    await safe_query_answer(query, f"Заказ отменён. Возвращено {result.get('refunded', order.get('total_price', 0))} VXC.", show_alert=True)
    for member_id in await asyncio.to_thread(get_store_member_ids, order.get('store_id')):
        await notify_user(context.bot, member_id, f"ℹ️ Покупатель отменил заказ #{order_id}.")
    await buyer_order_details(update, context, order_id)

async def buyer_confirm_order(update, context, order_id):
    query = update.callback_query
    buyer_id = query.from_user.id
    rows = await asyncio.to_thread(db_select, 'orders', filters_dict={'id': order_id, 'buyer_id': buyer_id}, limit=1)
    if not rows:
        await safe_query_answer(query, "Заказ не найден.", show_alert=True)
        return
    order = rows[0]
    if order.get("status") != "delivered":
        await safe_query_answer(query, "Продавец ещё не отметил заказ доставленным.", show_alert=True)
        return

    result = rpc_result_dict(await asyncio.to_thread(db_rpc, 'confirm_order_receipt', {'p_order_id': order_id, 'p_buyer_id': buyer_id}))
    if not result:
        await safe_query_answer(query, "Не удалось подтвердить получение. Возможно, заказ уже обработан.", show_alert=True)
        return

    await asyncio.to_thread(increment_user_counter, buyer_id, 'purchase_count', 1)
    await add_xp(context.bot, buyer_id, XP_PURCHASE, "purchase")
    seller_id = order.get("seller_id")
    if seller_id:
        await add_xp(context.bot, seller_id, XP_SALE, "sale")
        await notify_user(context.bot, seller_id, f"🎉 Покупатель подтвердил получение заказа #{order_id}. Продажа засчитана!")

    await safe_query_answer(query, "🎉 Получение подтверждено!", show_alert=True)
    await buyer_order_details(update, context, order_id)

async def repeat_order(update, context, order_id):
    query = update.callback_query
    rows = await asyncio.to_thread(db_select, 'orders', filters_dict={'id': order_id, 'buyer_id': query.from_user.id}, limit=1)
    if not rows or rows[0].get("status") not in {"completed", "done"}:
        await safe_query_answer(query, "Повторить можно только выполненный заказ.", show_alert=True)
        return

    order = rows[0]
    items = await asyncio.to_thread(get_order_items, order_id)
    if not items:
        items = [{
            "product_id": order.get("product_id"),
            "quantity": order.get("quantity", 1),
            "product_name": order.get("product_name"),
        }]

    added = 0
    for item in items:
        product = await asyncio.to_thread(get_product, item.get('product_id')) if item.get("product_id") else None
        if not product:
            continue
        quantity = max(1, min(int(item.get("quantity", 1) or 1), 99))
        existing = await asyncio.to_thread(db_select, 'cart', filters_dict={'user_id': query.from_user.id, 'product_id': product['id']}, limit=1)
        if existing:
            old_quantity = int(existing[0].get("quantity", 0) or 0)
            new_quantity = min(99, old_quantity + quantity)
            await asyncio.to_thread(db_update, 'cart', {'quantity': new_quantity}, {'id': existing[0]['id']})
        else:
            await asyncio.to_thread(db_insert, 'cart', {'user_id': query.from_user.id, 'product_id': product['id'], 'quantity': quantity})
        added += 1

    if not added:
        await safe_query_answer(query, "Товары из этого заказа больше недоступны.", show_alert=True)
        return
    await safe_query_answer(query, f"Добавлено товаров в корзину: {added}")
    await show_cart(update, context, acknowledge=False)

async def seller_orders(update, context, acknowledge=True):
    query = update.callback_query
    user_id = query.from_user.id
    stores = await asyncio.to_thread(get_user_stores, user_id)
    store_ids = {store["id"] for store in stores}

    if not store_ids:
        await query.edit_message_text(
            "🏪 У тебя нет магазина.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="seller_menu")]]),
        )
        if acknowledge:
            await safe_query_answer(query)
        return

    all_orders = await asyncio.to_thread(db_select, 'orders', order_by='created_at', ascending=False)
    orders = [order for order in all_orders if order.get("store_id") in store_ids]
    if not orders:
        await query.edit_message_text(
            "🛒 Заказов пока нет.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="seller_menu")]]),
        )
        if acknowledge:
            await safe_query_answer(query)
        return

    status_text = {
        "pending": "⏳ Ожидает принятия",
        "queued": "⏸ В очереди",
        "accepted": "✅ Принят — ожидает доставки",
        "delivered": "📬 Ожидает подтверждения покупателя",
        "completed": "🎉 Завершён",
        "done": "🎉 Завершён",
        "rejected": "❌ Отклонён",
        "cancelled": "❌ Отменён",
    }
    lines = ["🛒 Заказы магазина:\n"]
    buttons = []
    for order in orders:
        item_rows = await asyncio.to_thread(get_order_items, order.get('id'))
        names = ", ".join(
            f"{item.get('product_name') or 'Товар'} ×{item.get('quantity', 1)}"
            for item in item_rows
        ) if item_rows else (order.get("product_name") or "Товар")
        lines.append(
            f"#{order.get('id')} — {names}\n"
            f"💰 {order.get('total_price', 0)} VXC\n"
            f"Статус: {status_text.get(order.get('status'), order.get('status'))}\n"
        )
        buttons.append([InlineKeyboardButton(
            f"📦 Заказ #{order.get('id')}",
            callback_data=f"seller_order_{order['id']}",
        )])
    buttons.append([InlineKeyboardButton("⬅️ Назад", callback_data="seller_menu")])
    await query.edit_message_text("\n".join(lines)[:3900], reply_markup=InlineKeyboardMarkup(buttons))
    if acknowledge:
        await safe_query_answer(query)

async def seller_order_details(update, context, order_id, acknowledge=True):
    query = update.callback_query
    user_id = query.from_user.id
    orders = await asyncio.to_thread(db_select, 'orders', filters_dict={'id': order_id}, limit=1)
    if not orders:
        await safe_query_answer(query, "Заказ не найден.", show_alert=True)
        return

    order = orders[0]
    store_id = order.get("store_id")
    if not store_id or not await asyncio.to_thread(is_store_member, user_id, store_id):
        await safe_query_answer(query, "Нет доступа.", show_alert=True)
        return

    buyer = await asyncio.to_thread(get_user, order.get('buyer_id') or order.get('user_id'))
    buyer_name = (buyer or {}).get("first_name") or (buyer or {}).get("username") or "Покупатель"
    status = order.get("status", "pending")
    status_names = {
        "pending": "⏳ Ожидает принятия",
        "queued": "⏸ Магазин закрыт — заказ в очереди",
        "accepted": "✅ Принят, ожидает доставки",
        "delivered": "📬 Доставлен, ждёт подтверждения покупателя",
        "completed": "🎉 Завершён",
        "done": "🎉 Завершён (старый статус)",
        "rejected": "❌ Отклонён",
        "cancelled": "❌ Отменён покупателем",
    }
    text = (
        f"📦 Заказ #{order.get('id')}\n\n"
        f"Состав заказа:\n{await asyncio.to_thread(order_items_text, order)}\n\n"
        f"Сумма: {order.get('total_price', 0)} VXC\n"
        f"Покупатель: {buyer_name}\n"
        f"Статус: {status_names.get(status, status)}"
    )

    buttons = []
    if status == "queued":
        buttons.append([InlineKeyboardButton("⏸ Ожидает открытия магазина", callback_data="noop")])
    elif status == "pending":
        buttons.append([
            InlineKeyboardButton("✅ Принять", callback_data=f"accept_order_{order_id}"),
            InlineKeyboardButton("❌ Отклонить", callback_data=f"cancel_order_{order_id}"),
        ])
    elif status == "accepted":
        buttons.append([InlineKeyboardButton("📦 Отметить доставку", callback_data=f"complete_order_{order_id}")])
    buttons.append([InlineKeyboardButton("⬅️ Заказы", callback_data="seller_orders")])

    await query.edit_message_text(text[:3900], reply_markup=InlineKeyboardMarkup(buttons))
    if acknowledge:
        await safe_query_answer(query)

async def accept_order(update, context, order_id):
    query = update.callback_query
    user_id = query.from_user.id
    orders = await asyncio.to_thread(db_select, 'orders', filters_dict={'id': order_id}, limit=1)
    if not orders:
        await safe_query_answer(query, "Заказ не найден.", show_alert=True)
        return
    order = orders[0]
    if not await asyncio.to_thread(is_store_member, user_id, order.get('store_id')):
        await safe_query_answer(query, "Нет доступа.", show_alert=True)
        return
    if order.get("status") != "pending":
        await safe_query_answer(query, "Заказ уже обработан.", show_alert=True)
        return

    store = await asyncio.to_thread(get_store, order.get('store_id'))
    seller_id = order.get("seller_id") or (store or {}).get("owner_id")
    if not seller_id:
        await safe_query_answer(query, "Не удалось определить владельца магазина.", show_alert=True)
        return
    result = rpc_result_dict(await asyncio.to_thread(db_rpc, 'accept_order', {'p_order_id': order_id, 'p_seller_id': seller_id}))
    if not result:
        await safe_query_answer(query, "Не удалось принять заказ. Возможно, он уже обработан.", show_alert=True)
        return

    await safe_query_answer(query, "✅ Заказ принят!")
    await seller_order_details(update, context, order_id, acknowledge=False)
    buyer_id = order.get("buyer_id") or order.get("user_id")
    await notify_user(context.bot, buyer_id, f"✅ Продавец принял твой заказ #{order_id}!\n\n{await asyncio.to_thread(order_items_text, order)}")

async def cancel_order(update, context, order_id):
    """Отклонение продавцом с атомарным возвратом VXC в SQL."""
    query = update.callback_query
    user_id = query.from_user.id
    orders = await asyncio.to_thread(db_select, 'orders', filters_dict={'id': order_id}, limit=1)
    if not orders:
        await safe_query_answer(query, "Заказ не найден.", show_alert=True)
        return
    order = orders[0]
    if not await asyncio.to_thread(is_store_member, user_id, order.get('store_id')):
        await safe_query_answer(query, "Нет доступа.", show_alert=True)
        return
    if order.get("status") != "pending":
        await safe_query_answer(query, "Можно отклонить только ожидающий заказ.", show_alert=True)
        return

    store = await asyncio.to_thread(get_store, order.get('store_id'))
    seller_id = order.get("seller_id") or (store or {}).get("owner_id")
    if not seller_id:
        await safe_query_answer(query, "Не удалось определить владельца магазина.", show_alert=True)
        return
    result = rpc_result_dict(await asyncio.to_thread(db_rpc, 'reject_order', {'p_order_id': order_id, 'p_seller_id': seller_id}))
    if not result:
        await safe_query_answer(query, "Не удалось отклонить заказ. Возможно, он уже обработан.", show_alert=True)
        return

    buyer_id = order.get("buyer_id") or order.get("user_id")
    await notify_user(
        context.bot,
        buyer_id,
        f"❌ Твой заказ #{order_id} отклонён продавцом.\n"
        f"💰 Возвращено: {result.get('refunded', order.get('total_price', 0))} VXC\n\n"
        f"{await asyncio.to_thread(order_items_text, order)}",
    )
    await safe_query_answer(query, "❌ Заказ отклонён, VXC возвращены.")
    await seller_orders(update, context, acknowledge=False)

async def complete_order(update, context, order_id):
    """Старое имя callback сохранено; теперь действие только отмечает доставку."""
    query = update.callback_query
    user_id = query.from_user.id
    orders = await asyncio.to_thread(db_select, 'orders', filters_dict={'id': order_id}, limit=1)
    if not orders:
        await safe_query_answer(query, "Заказ не найден.", show_alert=True)
        return
    order = orders[0]
    if not await asyncio.to_thread(is_store_member, user_id, order.get('store_id')):
        await safe_query_answer(query, "Нет доступа.", show_alert=True)
        return
    if order.get("status") != "accepted":
        await safe_query_answer(query, "Сначала продавец должен принять заказ.", show_alert=True)
        return

    store = await asyncio.to_thread(get_store, order.get('store_id'))
    seller_id = order.get("seller_id") or (store or {}).get("owner_id")
    if not seller_id:
        await safe_query_answer(query, "Не удалось определить владельца магазина.", show_alert=True)
        return
    result = rpc_result_dict(await asyncio.to_thread(db_rpc, 'mark_order_delivered', {'p_order_id': order_id, 'p_seller_id': seller_id}))
    if not result:
        await safe_query_answer(query, "Не удалось отметить доставку. Возможно, заказ уже обработан.", show_alert=True)
        return

    buyer_id = order.get("buyer_id") or order.get("user_id")
    await notify_user(
        context.bot,
        buyer_id,
        f"📬 Продавец отметил заказ #{order_id} доставленным.\n\n"
        f"Проверь заказ и подтверди получение в разделе «Мои заказы».\n"
        f"{await asyncio.to_thread(order_items_text, order)}",
    )
    await safe_query_answer(query, "📬 Доставка отмечена. Ждём подтверждения покупателя.")
    await seller_order_details(update, context, order_id, acknowledge=False)

async def my_store(
    update,
    context,
):
    query = update.callback_query
    user_id = query.from_user.id

    store = await asyncio.to_thread(get_owned_store, user_id)

    if not store:
        store = await asyncio.to_thread(get_user_store, user_id)

    if not store:
        await query.edit_message_text(
            "🏪 У тебя пока нет магазина.",
            reply_markup=InlineKeyboardMarkup(
                [[
                    InlineKeyboardButton(
                        "⬅️ Назад",
                        callback_data="seller_menu",
                    )
                ]]
            ),
        )

        await safe_query_answer(query)
        return

    store_id = store["id"]
    owner = store.get("owner_id") == user_id

    members = await asyncio.to_thread(get_store_member_ids, store_id)

    rating, count = await asyncio.to_thread(get_store_rating, store_id)

    rating_text = (
        f"⭐ {rating:.1f}/5 ({count})"
        if rating is not None
        else "⭐ Нет оценок"
    )

    text = (
        f"🏪 {store.get('name')}\n\n"
        f"{store.get('description') or 'Описание отсутствует.'}\n\n"
        f"👥 Продавцов: {len(members)}\n"
        f"{rating_text}\n"
        f"Статус: {store_status_text(store)}"
    )

    if store.get("address"):
        text += (
            f"\n📍 {store.get('address')}"
        )

    buttons = [
        [
            InlineKeyboardButton("📊 Статистика магазина", callback_data="store_stats"),
            InlineKeyboardButton("💬 Вопросы покупателей", callback_data="seller_questions"),
        ],
        [
            InlineKeyboardButton(
                "👥 Продавцы",
                callback_data=(
                    f"store_sellers_{store_id}"
                ),
            )
        ],
        [
            InlineKeyboardButton(
                "📦 Товары магазина",
                callback_data=(
                    f"store_{store_id}"
                ),
            )
        ],
        [
            InlineKeyboardButton(
                "➕ Добавить продавца",
                callback_data="add_seller",
            )
        ],
        [
            InlineKeyboardButton(
                "📨 Запросы",
                callback_data="seller_requests",
            )
        ],
    ]

    if owner:
        if store_is_open(store):
            buttons.append([
                InlineKeyboardButton(
                    "🔴 Закрыть магазин",
                    callback_data=f"close_store_{store_id}",
                )
            ])
        else:
            buttons.append([
                InlineKeyboardButton(
                    "🟢 Открыть магазин",
                    callback_data=f"open_store_{store_id}",
                )
            ])

        buttons.append(
            [
                InlineKeyboardButton(
                    "✏️ Редактировать магазин",
                    callback_data="edit_store",
                )
            ]
        )

        buttons.append(
            [
                InlineKeyboardButton(
                    "🗑️ Удалить магазин",
                    callback_data="delete_store",
                )
            ]
        )

    buttons.append(
        [
            InlineKeyboardButton(
                "⬅️ Назад",
                callback_data="seller_menu",
            )
        ]
    )

    await query.edit_message_text(
        text,
        reply_markup=InlineKeyboardMarkup(
            buttons
        ),
    )

    await safe_query_answer(query)

async def store_sellers(
    update,
    context,
    store_id,
):
    query = update.callback_query

    store = await asyncio.to_thread(get_store, store_id)

    if not store:
        await safe_query_answer(
            query,
            "Магазин не найден.",
        )
        return

    if not await asyncio.to_thread(is_store_member, query.from_user.id, store_id):
        await safe_query_answer(
            query,
            "Нет доступа.",
        )
        return

    text = (
        f"👥 Продавцы магазина "
        f"«{store.get('name')}»:\n\n"
    )

    for member_id in await asyncio.to_thread(get_store_member_ids, store_id):
        member = await asyncio.to_thread(get_user, member_id)

        if not member:
            continue

        name = (
            member.get("first_name")
            or "Без имени"
        )

        username = member.get(
            "username"
        )

        if username:
            name += f" (@{username})"

        if member_id == store.get(
            "owner_id"
        ):
            text += (
                f"👑 {name} — владелец\n"
            )
        else:
            text += (
                f"👤 {name}\n"
            )

    await query.edit_message_text(
        text,
        reply_markup=InlineKeyboardMarkup(
            [[
                InlineKeyboardButton(
                    "⬅️ Назад",
                    callback_data="my_store",
                )
            ]]
        ),
    )

    await safe_query_answer(query)

async def store_stats(update, context):
    query = update.callback_query
    stores = await asyncio.to_thread(get_user_stores, query.from_user.id)
    if not stores:
        await safe_query_answer(query, "У тебя нет магазина.", show_alert=True)
        return
    store_ids = {int(store["id"]) for store in stores}
    all_orders = await asyncio.to_thread(db_select, 'orders', order_by='created_at', ascending=False)
    orders = [order for order in all_orders if order.get("store_id") in store_ids]
    completed = [order for order in orders if order.get("status") == "completed"]
    waiting = [order for order in orders if order.get("status") in {"pending", "queued", "accepted"}]
    cancelled = [order for order in orders if order.get("status") == "cancelled"]
    revenue = sum(int(order.get("total_price", 0) or 0) for order in completed)
    popular = {}
    for order in completed:
        name = order.get("product_name") or "Товар"
        popular[name] = popular.get(name, 0) + int(order.get("quantity", 1) or 1)
    top = sorted(popular.items(), key=lambda item: item[1], reverse=True)[:5]
    store_names = ", ".join(store.get("name", "Магазин") for store in stores)
    lines = [
        "📊 Статистика магазина\n",
        f"🏪 Магазины: {store_names}",
        f"🛒 Всего заказов: {len(orders)}",
        f"🎉 Выполнено: {len(completed)}",
        f"⏳ В работе: {len(waiting)}",
        f"❌ Отменено: {len(cancelled)}",
        f"💰 Выручка: {revenue} VXC",
        "\n🔥 Популярные товары:",
    ]
    if top:
        for index, (name, quantity) in enumerate(top, 1):
            lines.append(f"{index}. {name[:45]} — {quantity} шт.")
    else:
        lines.append("Пока нет завершённых продаж.")
    await query.edit_message_text(
        "\n".join(lines)[:3900],
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ В мой магазин", callback_data="my_store")]]),
    )
    await safe_query_answer(query)

async def show_tasks(
    update,
    context,
):
    query = update.callback_query
    user_id = query.from_user.id

    tasks = await asyncio.to_thread(db_select, 'tasks', filters_dict={'user_id': user_id})

    if not tasks:
        default_tasks = [
            ("Посетить VexMart", 15),
            ("Совершить покупку", 50),
            ("Оставить отзыв", 30),
            ("Открыть магазин", 100),
        ]

        for task_name, reward in default_tasks:
            await asyncio.to_thread(db_insert, 'tasks', {'user_id': user_id, 'task': task_name, 'reward': reward, 'completed': False})

        tasks = await asyncio.to_thread(db_select, 'tasks', filters_dict={'user_id': user_id})

    # Миграция старого задания 0.43, которое нельзя было проверить
    # по данным сервера. Теперь оно становится проверяемым.
    for task in tasks:
        if str(task.get("task", "")).strip().lower() == "посмотреть товар":
            await asyncio.to_thread(db_update, 'tasks', {'task': 'Совершить покупку'}, {'id': task.get('id')})
            task["task"] = "Совершить покупку"

    text = "📋 Задания:\n\n"
    buttons = []

    for task in tasks:
        completed = bool(task.get("completed"))
        mark = "✅" if completed else "⬜"
        text += (
            f"{mark} {task.get('task')}\n"
            f"💰 Награда: {task.get('reward', 0)} VXC\n\n"
        )

        if not completed:
            buttons.append([
                InlineKeyboardButton(
                    f"🎁 Получить награду #{task.get('id')}",
                    callback_data=f"claim_task_{task.get('id')}",
                )
            ])

    buttons.append([
        InlineKeyboardButton(
            "⬅️ Назад",
            callback_data="back_menu",
        )
    ])

    await query.edit_message_text(
        text[:4000],
        reply_markup=InlineKeyboardMarkup(buttons),
    )
    await safe_query_answer(query)

async def create_store_start(update, context):
    query = update.callback_query
    user_id = query.from_user.id
    existing = await asyncio.to_thread(get_owned_store, user_id)

    if existing:
        await asyncio.to_thread(set_role, user_id, 'seller')
        await query.edit_message_text(
            "🏪 У тебя уже есть магазин.",
            reply_markup=seller_menu(user_id),
        )
        await safe_query_answer(query)
        return

    context.user_data["creating_store"] = True
    await query.edit_message_text(
        "🏪 Создание магазина\n\n"
        "Напиши название магазина:"
    )
    await safe_query_answer(query)

async def process_create_store(update, context):
    if not context.user_data.get("creating_store"):
        return False

    context.user_data.pop("creating_store", None)
    user_id = update.effective_user.id
    name = update.message.text.strip()

    if not name:
        await update.message.reply_text(
            "❌ Название не может быть пустым."
        )
        return True

    created = await asyncio.to_thread(db_insert, 'stores', {'owner_id': user_id, 'name': name[:100], 'description': '', 'status': 'open'})

    if not created:
        await update.message.reply_text(
            "❌ Не удалось создать магазин."
        )
        return True

    await asyncio.to_thread(set_role, user_id, 'seller')
    await add_xp(
        context.bot,
        user_id,
        XP_STORE_CREATE,
        "store_create",
    )
    await award_achievement(
        context.bot,
        user_id,
        "first_store",
    )

    await update.message.reply_text(
        "🎉 Магазин создан!",
        reply_markup=seller_menu(user_id),
    )
    return True

async def become_seller(
    update,
    context,
):
    query = update.callback_query

    user_id = query.from_user.id

    stores = await asyncio.to_thread(get_user_stores, user_id)

    if stores:
        await asyncio.to_thread(set_role, user_id, 'seller')

        await query.edit_message_text(
            "💼 Ты уже являешься продавцом.\n\n"
            "Переключаю тебя в меню продавца.",
            reply_markup=seller_menu(
                user_id
            ),
        )

        await safe_query_answer(query)
        return

    await query.edit_message_text(
        "💼 Чтобы стать продавцом магазина, "
        "открой магазин и отправь запрос "
        "«Запроситься в продавцы».\n\n"
        "После одобрения владельцем магазина "
        "ты автоматически станешь продавцом.",
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "🏪 Магазины",
                        callback_data="stores",
                    )
                ],
                [
                    InlineKeyboardButton(
                        "⬅️ Назад",
                        callback_data="back_menu",
                    )
                ],
            ]
        ),
    )

    await safe_query_answer(query)

async def switch_buyer(
    update,
    context,
):
    query = update.callback_query

    await asyncio.to_thread(set_role, query.from_user.id, 'buyer')

    await query.edit_message_text(
        "🛍 Ты переключён в режим покупателя.",
        reply_markup=buyer_menu(
            query.from_user.id
        ),
    )

    await safe_query_answer(query)

async def show_seller_menu(
    update,
    context,
):
    query = update.callback_query

    user_id = query.from_user.id

    user = await asyncio.to_thread(get_user, user_id)

    if not user:
        user = await asyncio.to_thread(ensure_user, query.from_user)

    await query.edit_message_text(
        "💼 Меню продавца",
        reply_markup=seller_menu(
            user_id
        ),
    )

    await safe_query_answer(query)

async def my_products(
    update,
    context,
):
    query = update.callback_query

    user_id = query.from_user.id

    stores = await asyncio.to_thread(get_user_stores, user_id)

    if not stores:
        await query.edit_message_text(
            "📦 У тебя нет магазина.",
            reply_markup=InlineKeyboardMarkup(
                [[
                    InlineKeyboardButton(
                        "⬅️ Назад",
                        callback_data="seller_menu",
                    )
                ]]
            ),
        )

        await safe_query_answer(query)
        return

    store_ids = {
        store["id"]
        for store in stores
    }

    products = await asyncio.to_thread(db_select, 'products')

    products = [
        p
        for p in products
        if p.get("store_id")
        in store_ids
    ]

    if not products:
        await query.edit_message_text(
            "📦 Товаров пока нет.",
            reply_markup=InlineKeyboardMarkup(
                [[
                    InlineKeyboardButton(
                        "⬅️ Назад",
                        callback_data="seller_menu",
                    )
                ]]
            ),
        )

        await safe_query_answer(query)
        return

    text = "📦 Твои товары:\n\n"
    buttons = []

    for product in products:
        text += (
            f"{product_title(product)}\n"
            f"💰 {product.get('price', 0)} VXC\n"
            f"🗂 Категория: {await asyncio.to_thread(category_name, product) or 'нет'}\n\n"
        )

        buttons.append(
            [
                InlineKeyboardButton(
                    f"✏️ {product.get('name')}",
                    callback_data=(
                        f"edit_product_{product['id']}"
                    ),
                ),
                InlineKeyboardButton(
                    "🗑️",
                    callback_data=(
                        f"delete_product_"
                        f"{product['id']}"
                    ),
                ),
            ]
        )

    buttons.append(
        [
            InlineKeyboardButton(
                "⬅️ Назад",
                callback_data="seller_menu",
            )
        ]
    )

    await query.edit_message_text(
        text[:4000],
        reply_markup=InlineKeyboardMarkup(
            buttons
        ),
    )

    await safe_query_answer(query)

async def nearby_stores(
    update,
    context,
):
    query = update.callback_query

    await query.edit_message_text(
        "📍 Чтобы найти магазины рядом, "
        "отправь свою геолокацию.",
        reply_markup=InlineKeyboardMarkup(
            [[
                InlineKeyboardButton(
                    "⬅️ Назад",
                    callback_data="back_menu",
                )
            ]]
        ),
    )

    context.user_data[
        "awaiting_location"
    ] = True

    await safe_query_answer(query)

async def receive_location(
    update,
    context,
):
    if not context.user_data.get(
        "awaiting_location"
    ):
        return

    context.user_data[
        "awaiting_location"
    ] = False

    location = update.message.location

    latitude = location.latitude
    longitude = location.longitude

    stores = await asyncio.to_thread(db_select, 'stores')

    nearby = []

    for store in stores:
        lat = store.get("latitude")
        lon = store.get("longitude")

        if lat is None or lon is None:
            continue

        lat_diff = abs(
            float(lat) - latitude
        )

        lon_diff = abs(
            float(lon) - longitude
        )

        distance = (
            lat_diff ** 2
            + lon_diff ** 2
        ) ** 0.5

        nearby.append(
            (
                distance,
                store,
            )
        )

    nearby.sort(
        key=lambda x: x[0]
    )

    nearby = nearby[:10]

    if not nearby:
        await update.message.reply_text(
            "📍 Рядом магазинов не найдено.",
            reply_markup=buyer_menu(
                update.effective_user.id
            ),
        )
        return

    text = "📍 Магазины рядом:\n\n"
    buttons = []

    for _, store in nearby:
        text += (
            f"🏪 {store.get('name')}\n"
            f"📍 {store.get('address') or 'Адрес не указан'}\n\n"
        )

        buttons.append(
            [
                InlineKeyboardButton(
                    f"🏪 {store.get('name')}",
                    callback_data=(
                        f"store_{store['id']}"
                    ),
                )
            ]
        )

    await update.message.reply_text(
        text,
        reply_markup=InlineKeyboardMarkup(
            buttons
        ),
    )

def is_superadmin(user_id):
    return bool(SUPERADMIN_ID) and user_id == SUPERADMIN_ID

def is_admin(user_id):
    return user_id in ADMIN_IDS or is_superadmin(user_id)

async def salary_command(update, context):
    """Выдача зарплаты в VXC доступна только SUPERADMIN_ID."""
    message = update.effective_message
    actor = update.effective_user

    if not actor or not is_superadmin(actor.id):
        await message.reply_text("⛔ Выдавать зарплату может только главный администратор.")
        return

    if len(context.args) != 2:
        await message.reply_text(
            "Использование:\n"
            "/salary @username сумма\n"
            "или /salary Telegram_ID сумма\n\n"
            "Например: /salary @friend 50"
        )
        return

    target_text = context.args[0].strip()
    try:
        amount = int(context.args[1])
    except (TypeError, ValueError):
        await message.reply_text("❌ Сумма должна быть целым числом VXC.")
        return

    if amount <= 0:
        await message.reply_text("❌ Сумма зарплаты должна быть больше нуля.")
        return
    if amount > 1_000_000:
        await message.reply_text("❌ За одну выдачу можно начислить не больше 1 000 000 VXC.")
        return

    users = await asyncio.to_thread(db_select, 'users')
    target = None

    if target_text.startswith("@"):
        username = target_text[1:].casefold()
        target = next(
            (user for user in users
             if str(user.get("username") or "").casefold() == username),
            None,
        )
    else:
        try:
            target_id = int(target_text)
        except ValueError:
            await message.reply_text(
                "❌ Укажи Telegram ID числом или username с символом @."
            )
            return
        target = next(
            (user for user in users if user.get("id") == target_id),
            None,
        )

    if not target:
        await message.reply_text(
            "❌ Пользователь не найден в VexMart. Пусть он сначала запустит бота командой /start."
        )
        return

    if target.get("id") == actor.id:
        await message.reply_text("ℹ️ Зарплату можно выдавать другим пользователям, не самому себе.")
        return

    if not await asyncio.to_thread(add_balance, target['id'], amount):
        await message.reply_text("⚠️ Не получилось начислить зарплату. Попробуй позже.")
        return

    new_balance = int(target.get("balance", 0) or 0) + amount
    target_name = (
        f"@{target.get('username')}"
        if target.get("username")
        else str(target.get("first_name") or target.get("id"))
    )
    await message.reply_text(
        "✅ Зарплата начислена!\n\n"
        f"👤 Получатель: {target_name}\n"
        f"💵 Начислено: +{amount} VXC\n"
        f"💰 Новый баланс: {new_balance} VXC"
    )

async def salary_menu(update, context):
    query = update.callback_query
    if not is_superadmin(query.from_user.id):
        await safe_query_answer(query, "Нет доступа.", show_alert=True)
        return
    admins = sorted((uid for uid in ADMIN_IDS if uid != SUPERADMIN_ID))
    users = {int(u.get("id")): u for u in await asyncio.to_thread(db_select, 'users') if u.get("id") is not None}
    rows = []
    for uid in admins:
        user = users.get(uid, {})
        name = user.get("first_name") or user.get("username") or str(uid)
        rows.append([InlineKeyboardButton(f"👤 {str(name)[:28]} · {uid}", callback_data=f"salary_user_{uid}")])
    rows.append([InlineKeyboardButton("📜 История выплат", callback_data="salary_history")])
    rows.append([InlineKeyboardButton("🗓 Мои планы выплат", callback_data="salary_plans")])
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="admin")])
    await query.edit_message_text("💰 Зарплата\n\nВыбери обычного администратора:", reply_markup=InlineKeyboardMarkup(rows))
    await safe_query_answer(query)

async def salary_history(update, context):
    q = update.callback_query
    if not is_superadmin(q.from_user.id):
        await safe_query_answer(q, "Нет доступа.", show_alert=True); return
    rows = await asyncio.to_thread(db_select, 'salary_payments', order_by='paid_at', limit=20)
    lines = ["📜 Последние выплаты зарплаты:\n"]
    for r in rows:
        lines.append(f"• {r.get('amount')} VXC → {r.get('recipient_id')} · {str(r.get('paid_at') or '')[:16]}")
    if not rows: lines.append("Выплат пока нет.")
    await q.edit_message_text("\n".join(lines)[:3900], reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ К зарплате", callback_data="salary_menu")]]))
    await safe_query_answer(q)

async def salary_plans(update, context):
    q = update.callback_query
    if not is_superadmin(q.from_user.id):
        await safe_query_answer(q, "Нет доступа.", show_alert=True); return
    plans = await asyncio.to_thread(db_select, 'salary_plans', order_by='created_at', limit=30)
    lines = ["🗓 Планы выплат:\n"]
    buttons = []
    for plan in plans:
        state = "🟢" if plan.get("active") else "⏸"
        lines.append(f"{state} #{plan.get('id')} · {plan.get('recipient_id')} · {plan.get('amount')} VXC · {plan.get('period')}")
        buttons.append([InlineKeyboardButton(f"{state} План #{plan.get('id')} — вкл/выкл", callback_data=f"salary_toggle_{plan.get('id')}"), InlineKeyboardButton("Изменить сумму", callback_data=f"salary_edit_{plan.get('id')}")])
        buttons.append([InlineKeyboardButton(f"❌ Отменить план #{plan.get('id')}", callback_data=f"salary_cancel_{plan.get('id')}")])
    if not plans: lines.append("Планов пока нет.")
    buttons.append([InlineKeyboardButton("⬅️ К зарплате", callback_data="salary_menu")])
    await q.edit_message_text("\n".join(lines)[:3900], reply_markup=InlineKeyboardMarkup(buttons))
    await safe_query_answer(q)

async def salary_toggle(update, context, plan_id):
    q = update.callback_query
    if not is_superadmin(q.from_user.id):
        await safe_query_answer(q, "Нет доступа.", show_alert=True); return
    plans = await asyncio.to_thread(db_select, 'salary_plans', filters_dict={'id': plan_id}, limit=1)
    if not plans:
        await safe_query_answer(q, "План не найден.", show_alert=True); return
    await asyncio.to_thread(db_update, 'salary_plans', {'active': not bool(plans[0].get('active'))}, {'id': plan_id})
    await salary_plans(update, context)

async def salary_begin_amount(update, context, recipient_id):
    q = update.callback_query
    if not is_superadmin(q.from_user.id) or recipient_id not in ADMIN_IDS or recipient_id == SUPERADMIN_ID:
        await safe_query_answer(q, "Получатель не является обычным администратором.", show_alert=True); return
    context.user_data["salary_draft"] = {"recipient_id": recipient_id}
    await q.edit_message_text("Введи сумму зарплаты в VXC (целое число от 1 до 1 000 000):", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Отмена", callback_data="salary_menu")]]))
    await safe_query_answer(q)

async def process_salary_text(update, context):
    draft = context.user_data.get("salary_draft")
    if not draft:
        return False
    if not is_superadmin(update.effective_user.id):
        context.user_data.pop("salary_draft", None); return True
    raw = (update.message.text or "").strip()
    stage = draft.get("stage", "amount")
    if stage == "amount":
        try: amount = int(raw)
        except ValueError:
            await update.message.reply_text("Введи целое число VXC."); return True
        if not 1 <= amount <= 1_000_000:
            await update.message.reply_text("Сумма должна быть от 1 до 1 000 000 VXC."); return True
        draft["amount"] = amount
        draft["stage"] = "mode"
        await update.message.reply_text("Как начислять зарплату?", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Один раз", callback_data="salary_once"), InlineKeyboardButton("По расписанию", callback_data="salary_repeat")],[InlineKeyboardButton("Отмена", callback_data="salary_menu")]]))
        return True
    if stage == "schedule":
        period = draft["period"]
        parts = [x.strip() for x in raw.splitlines() if x.strip()]
        try:
            if len(parts) != draft["count"]: raise ValueError
            schedule=[]
            if period == "daily":
                for item in parts:
                    hh, mm = map(int, item.split(":"))
                    if not (0 <= hh <= 23 and 0 <= mm <= 59): raise ValueError
                    schedule.append({"hour":hh,"minute":mm})
            elif period == "weekly":
                days={"пн":1,"понедельник":1,"вт":2,"вторник":2,"ср":3,"среда":3,"чт":4,"четверг":4,"пт":5,"пятница":5,"сб":6,"суббота":6,"вс":7,"воскресенье":7}
                for item in parts:
                    day, clock = item.split()
                    weekday = days.get(day.casefold())
                    if weekday is None and day.isdigit() and 1 <= int(day) <= 7: weekday=int(day)
                    hh,mm=map(int,clock.split(":"))
                    if weekday is None or not (0<=hh<=23 and 0<=mm<=59): raise ValueError
                    schedule.append({"weekday":weekday,"hour":hh,"minute":mm})
            else:
                for item in parts:
                    day=int(item)
                    if not 1 <= day <= 31: raise ValueError
                    schedule.append({"day":day})
        except Exception:
            example = "09:00\\n18:30" if period=="daily" else ("пн 09:00\\nпт 18:00" if period=="weekly" else "1\\n15")
            await update.message.reply_text(f"Формат не подходит. Отправь ровно {draft['count']} строк(и). Пример:\n{example}")
            return True
        now = datetime.now(timezone.utc)
        first = next_salary_due(period, schedule, now)
        record={"recipient_id":draft["recipient_id"],"created_by":update.effective_user.id,"amount":draft["amount"],"period":period,"schedule":schedule,"active":True,"next_run_at":first.isoformat()}
        inserted=await asyncio.to_thread(db_insert, 'salary_plans', record)
        if not inserted:
            await update.message.reply_text("Не удалось сохранить план. Проверь, что SQL-миграция 0.48.0 выполнена в Supabase.")
        else:
            await update.message.reply_text(f"✅ План зарплаты создан: {draft['amount']} VXC за каждое начисление. Первое — {first.astimezone(ZoneInfo('Asia/Omsk')).strftime('%d.%m.%Y %H:%M Омск')}.")
        context.user_data.pop("salary_draft",None)
        return True
    return False

def next_salary_due(period, schedule, after):
    from datetime import time as dtime
    local_tz = ZoneInfo("Asia/Omsk")
    after = after.astimezone(local_tz)
    candidates=[]
    if period == "daily":
        for item in schedule:
            candidate=after.replace(hour=item["hour"],minute=item["minute"],second=0,microsecond=0)
            if candidate <= after: candidate += timedelta(days=1)
            candidates.append(candidate.astimezone(timezone.utc))
    elif period == "weekly":
        for item in schedule:
            delta=(item["weekday"]-after.isoweekday())%7
            candidate=(after+timedelta(days=delta)).replace(hour=item["hour"],minute=item["minute"],second=0,microsecond=0)
            if candidate <= after: candidate += timedelta(days=7)
            candidates.append(candidate.astimezone(timezone.utc))
    else:
        for item in schedule:
            day=item["day"]
            year,month=after.year,after.month
            for _ in range(24):
                import calendar
                last=calendar.monthrange(year,month)[1]
                if day <= last:
                    candidate=after.replace(year=year,month=month,day=day,hour=0,minute=0,second=0,microsecond=0)
                    if candidate > after: candidates.append(candidate.astimezone(timezone.utc))
                    break
                month += 1
                if month == 13: month=1; year += 1
    if not candidates: raise ValueError("No future salary date")
    return min(candidates)

async def salary_scheduler(application):
    while True:
        try:
            now=datetime.now(timezone.utc)
            due=await asyncio.to_thread(db_select, 'salary_plans', filters_dict={'active': True}, limit=200)
            for plan in due:
                run_at=_parse_datetime(plan.get("next_run_at"))
                if not run_at or run_at > now: continue
                next_run=next_salary_due(plan["period"],plan["schedule"],run_at+timedelta(seconds=1))
                try:
                    result=supabase.rpc("process_salary_payout",{"p_plan_id":plan["id"],"p_due_at":run_at.isoformat(),"p_next_run_at":next_run.isoformat()}).execute()
                    if result.data:
                        await notify_user(application.bot,int(plan["recipient_id"]),f"💰 Зарплата начислена автоматически: +{plan['amount']} VXC.")
                        await notify_user(application.bot,SUPERADMIN_ID,f"✅ Зарплата {plan['amount']} VXC начислена администратору {plan['recipient_id']}.")
                except Exception as e: print(f"[SALARY SCHEDULER ERROR] plan={plan.get('id')}: {e}")
        except Exception as e: print(f"[SALARY LOOP ERROR] {e}")
        await asyncio.sleep(30)

async def start_salary_scheduler(application):
    application.bot_data["salary_task"] = asyncio.create_task(salary_scheduler(application))

async def stop_salary_scheduler(application):
    task=application.bot_data.get("salary_task")
    if task:
        task.cancel()
        try: await task
        except asyncio.CancelledError: pass

async def admin_panel(
    update,
    context,
):
    query = update.callback_query

    if not is_admin(query.from_user.id):
        await safe_query_answer(
            query,
            "Нет доступа.",
        )
        return

    users = await asyncio.to_thread(db_select, 'users')
    stores = await asyncio.to_thread(db_select, 'stores')
    products = await asyncio.to_thread(db_select, 'products')
    orders = await asyncio.to_thread(db_select, 'orders')
    categories = await asyncio.to_thread(db_select, 'categories')

    open_stores = sum(
        1 for store in stores
        if store_is_open(store)
    )
    balance_total = sum(
        int(user.get("balance", 0) or 0)
        for user in users
    )

    status_counts = {}
    for order in orders:
        status = str(order.get("status") or "unknown")
        status_counts[status] = status_counts.get(status, 0) + 1

    status_text = ", ".join(
        f"{status}: {count}"
        for status, count in sorted(status_counts.items())
    ) or "нет заказов"

    buttons = [
        [
            InlineKeyboardButton(
                "🛍 Открыть Mini App",
                web_app=WebAppInfo(url=MINI_APP_URL),
            )
        ],
        [
            InlineKeyboardButton(
                "📊 Статистика",
                callback_data="admin_stats",
            )
        ],
        [
            InlineKeyboardButton(
                "👥 Пользователи",
                callback_data="admin_users",
            ),
            InlineKeyboardButton(
                "🏪 Магазины",
                callback_data="admin_stores",
            ),
        ],
        [
            InlineKeyboardButton(
                "📦 Товары",
                callback_data="admin_products",
            ),
            InlineKeyboardButton(
                "🛒 Заказы",
                callback_data="admin_orders",
            ),
        ],
        [
            InlineKeyboardButton(
                "🗂 Категории",
                callback_data="admin_categories",
            )
        ],
        [InlineKeyboardButton("🩺 Диагностика VexMart", callback_data="admin_diagnostics")],
        *([[InlineKeyboardButton("💰 Зарплата", callback_data="salary_menu")]] if is_superadmin(query.from_user.id) else []),
        [
            InlineKeyboardButton(
                "⬅️ Назад",
                callback_data="back_menu",
            )
        ],
    ]

    text = (
        "🛠 Админ-панель\n\n"
        f"VexMart {VERSION}\n\n"
        f"👥 Пользователей: {len(users)}\n"
        f"🏪 Магазинов: {len(stores)} "
        f"(🟢 {open_stores})\n"
        f"📦 Товаров: {len(products)}\n"
        f"🗂 Категорий: {len(categories)}\n"
        f"🛒 Заказов: {len(orders)}\n"
        f"💰 Баланс пользователей: {balance_total} VXC\n\n"
        f"📋 Статусы заказов: {status_text}"
    )

    await query.edit_message_text(
        text[:4000],
        reply_markup=InlineKeyboardMarkup(buttons),
    )
    await safe_query_answer(query)

async def admin_stats(update, context):
    query = update.callback_query

    if not is_admin(query.from_user.id):
        await safe_query_answer(query, "Нет доступа.")
        return

    users = await asyncio.to_thread(db_select, 'users')
    stores = await asyncio.to_thread(db_select, 'stores')
    products = await asyncio.to_thread(db_select, 'products')
    orders = await asyncio.to_thread(db_select, 'orders')
    reviews = await asyncio.to_thread(db_select, 'product_reviews')
    ratings = await asyncio.to_thread(db_select, 'store_ratings')
    visits = await asyncio.to_thread(db_select, 'bot_visits')

    completed = sum(
        1 for order in orders
        if order.get("status") == "completed"
    )
    pending = sum(
        1 for order in orders
        if order.get("status") in {"pending", "queued"}
    )
    total_sales = sum(
        int(order.get("total_price", 0) or 0)
        for order in orders
        if order.get("status") == "completed"
    )

    text = (
        "📊 Техническая статистика VexMart\n\n"
        f"👥 Пользователей: {len(users)}\n"
        f"🏪 Магазинов: {len(stores)}\n"
        f"📦 Товаров: {len(products)}\n"
        f"🛒 Заказов: {len(orders)}\n"
        f"✅ Завершённых: {completed}\n"
        f"⏳ Ожидающих: {pending}\n"
        f"💰 Сумма завершённых продаж: {total_sales} VXC\n"
        f"⭐ Отзывов: {len(reviews)}\n"
        f"⭐ Оценок магазинов: {len(ratings)}\n"
        f"👀 Посещений бота: {len(visits)}"
    )

    await query.edit_message_text(
        text,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(
                "⬅️ Назад",
                callback_data="admin",
            )]
        ]),
    )
    await safe_query_answer(query)

async def admin_categories(update, context):
    query = update.callback_query

    if not is_admin(query.from_user.id):
        await safe_query_answer(query, "Нет доступа.")
        return

    categories = await asyncio.to_thread(get_categories)
    products = await asyncio.to_thread(db_select, 'products')

    lines = ["🗂 Категории\n"]
    for category in categories:
        count = sum(
            1 for product in products
            if product.get("category_id") == category.get("id")
        )
        lines.append(
            f"#{category.get('id')} "
            f"{category.get('name')} — {count} товаров"
        )

    if not categories:
        lines.append("Категорий пока нет.")

    await query.edit_message_text(
        "\n".join(lines)[:4000],
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(
                "⬅️ Назад",
                callback_data="admin",
            )]
        ]),
    )
    await safe_query_answer(query)

async def admin_users(
    update,
    context,
):
    query = update.callback_query

    if not is_admin(
        query.from_user.id
    ):
        await safe_query_answer(
            query,
            "Нет доступа.",
        )
        return

    users = await asyncio.to_thread(db_select, 'users', order_by='id', ascending=False, limit=30)

    text = "👥 Пользователи:\n\n"

    for user in users:
        text += (
            f"🆔 {user.get('id')}\n"
            f"👤 {user.get('first_name') or '—'}\n"
            f"@{user.get('username') or '—'}\n"
            f"Роль: {user.get('role')}\n"
            f"💰 {user.get('balance', 0)} VXC\n\n"
        )

    await query.edit_message_text(
        text[:4000],
        reply_markup=InlineKeyboardMarkup(
            [[
                InlineKeyboardButton(
                    "⬅️ Назад",
                    callback_data="admin",
                )
            ]]
        ),
    )

    await safe_query_answer(query)

async def admin_stores(
    update,
    context,
):
    query = update.callback_query

    if not is_admin(
        query.from_user.id
    ):
        await safe_query_answer(
            query,
            "Нет доступа.",
        )
        return

    stores = await asyncio.to_thread(db_select, 'stores', order_by='created_at', ascending=False)

    text = "🏪 Магазины:\n\n"

    for store in stores:
        members = await asyncio.to_thread(get_store_member_ids, store['id'])

        text += (
            f"#{store['id']} "
            f"{store.get('name')}\n"
            f"👑 Владелец: "
            f"{store.get('owner_id')}\n"
            f"👥 Продавцов: "
            f"{len(members)}\n\n"
        )

    await query.edit_message_text(
        text[:4000],
        reply_markup=InlineKeyboardMarkup(
            [[
                InlineKeyboardButton(
                    "⬅️ Назад",
                    callback_data="admin",
                )
            ]]
        ),
    )

    await safe_query_answer(query)

async def admin_products(
    update,
    context,
):
    query = update.callback_query

    if not is_admin(
        query.from_user.id
    ):
        await safe_query_answer(
            query,
            "Нет доступа.",
        )
        return

    products = await asyncio.to_thread(db_select, 'products', order_by='id', ascending=False, limit=50)

    text = "📦 Товары:\n\n"

    for product in products:
        text += (
            f"#{product.get('id')} "
            f"{product_title(product)}\n"
            f"💰 {product.get('price', 0)} VXC\n"
            f"🏪 {product.get('store_id') or '—'}\n\n"
        )

    await query.edit_message_text(
        text[:4000],
        reply_markup=InlineKeyboardMarkup(
            [[
                InlineKeyboardButton(
                    "⬅️ Назад",
                    callback_data="admin",
                )
            ]]
        ),
    )

    await safe_query_answer(query)

async def admin_orders(
    update,
    context,
):
    query = update.callback_query

    if not is_admin(
        query.from_user.id
    ):
        await safe_query_answer(
            query,
            "Нет доступа.",
        )
        return

    orders = await asyncio.to_thread(db_select, 'orders', order_by='created_at', ascending=False, limit=50)

    text = "🛒 Заказы:\n\n"

    for order in orders:
        text += (
            f"#{order.get('id')}\n"
            f"📦 {order.get('product_name') or 'Товар'}\n"
            f"💰 {order.get('total_price', 0)} VXC\n"
            f"👤 Покупатель: "
            f"{order.get('buyer_id') or order.get('user_id')}\n"
            f"💼 Продавец: "
            f"{order.get('seller_id') or '—'}\n"
            f"Статус: "
            f"{order.get('status')}\n\n"
        )

    await query.edit_message_text(
        text[:4000],
        reply_markup=InlineKeyboardMarkup(
            [[
                InlineKeyboardButton(
                    "⬅️ Назад",
                    callback_data="admin",
                )
            ]]
        ),
    )

    await safe_query_answer(query)

async def back_menu(
    update,
    context,
):
    query = update.callback_query

    user = await asyncio.to_thread(get_user, query.from_user.id)

    if not user:
        await asyncio.to_thread(ensure_user, query.from_user)

        user = await asyncio.to_thread(get_user, query.from_user.id)

    if (
        user
        and user.get("role") == "seller"
    ):
        await query.edit_message_text(
            "💼 Меню продавца",
            reply_markup=seller_menu(
                query.from_user.id
            ),
        )

    else:
        await query.edit_message_text(
            "🛍 Главное меню",
            reply_markup=buyer_menu(
                query.from_user.id
            ),
        )

    await safe_query_answer(query)

async def api_auth_login(request):
    if _auth_rate_limited(request, "login"):
        return web.json_response(
            {"ok": False, "error": "too_many_attempts"},
            status=429,
        )

    data = await _read_json_object(request)
    if not data:
        return web.json_response({"ok": False, "error": "invalid_json"}, status=400)
    username = data.get("username")
    password = data.get("password")
    if not isinstance(username, str) or not isinstance(password, str):
        return web.json_response({"ok": False, "error": "invalid_credentials"}, status=401)

    accounts = await asyncio.to_thread(
        db_select,
        "app_accounts",
        "id,username,username_normalized,password_hash,telegram_user_id",
        {"username_normalized": _normalise_username(username)},
        1,
    )
    account = accounts[0] if accounts else None
    stored_hash = account.get("password_hash") if account else None
    if not stored_hash or not _verify_password(password, stored_hash):
        return web.json_response({"ok": False, "error": "invalid_credentials"}, status=401)

    token = await asyncio.to_thread(_create_app_session, account["id"])
    if not token:
        return web.json_response({"ok": False, "error": "session_creation_failed"}, status=500)
    return web.json_response({
        "ok": True,
        "token": token,
        "expires_in": AUTH_SESSION_DAYS * 24 * 60 * 60,
        "account": {
            "id": account["id"],
            "username": account["username"],
            "telegram_linked": bool(account.get("telegram_user_id")),
        },
    })

async def api_auth_me(request):
    token = _bearer_token(request)
    account = await asyncio.to_thread(_get_account_for_token, token) if token else None
    if not account:
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    return web.json_response({
        "ok": True,
        "account": {
            "id": account["id"],
            "username": account["username"],
            "telegram_linked": bool(account.get("telegram_user_id")),
        },
    })

async def api_wallet(request):
    """Return the authenticated Telegram user's real VXC balance."""
    token = _bearer_token(request)
    account = await asyncio.to_thread(_get_account_for_token, token) if token else None
    if not account:
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)

    # The Telegram ID comes only from the server-side linked app account.
    # Never accept a buyer/user ID supplied by the Mini App client.
    telegram_user_id = account.get("telegram_user_id")
    if not telegram_user_id:
        return web.json_response({
            "ok": False,
            "error": "telegram_not_linked",
            "message": "Сначала войди через Telegram.",
        }, status=409)

    users = await asyncio.to_thread(
        db_select,
        "users",
        "id,username,first_name,balance,role",
        {"id": int(telegram_user_id)},
        1,
    )
    if not users:
        return web.json_response({"ok": False, "error": "telegram_user_not_found"}, status=404)

    user = users[0]
    try:
        balance = int(user.get("balance", 0) or 0)
    except (TypeError, ValueError):
        balance = 0

    return web.json_response({
        "ok": True,
        "wallet": {
            "balance": balance,
            "currency": "VXC",
        },
        "user": {
            "telegram_user_id": int(telegram_user_id),
            "username": user.get("username"),
            "first_name": user.get("first_name"),
            "role": user.get("role"),
        },
    })


async def _api_user_id(request):
    token = _bearer_token(request)
    account = await asyncio.to_thread(_get_account_for_token, token) if token else None
    uid = (account or {}).get("telegram_user_id")
    return int(uid) if uid else None

async def api_profile(request):
    uid = await _api_user_id(request)
    if not uid:
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    xp = await asyncio.to_thread(get_user_xp, uid)
    bonus = await asyncio.to_thread(get_daily_bonus, uid) or {}
    last = _parse_datetime(bonus.get("last_claimed_at")) if bonus.get("last_claimed_at") else None
    return web.json_response({
        "ok": True, "xp": xp, "level": xp // XP_PER_LEVEL + 1,
        "streak": bonus.get("streak") or 0,
        "next_bonus_at": (last + timedelta(days=1)).isoformat() if last else None,
    })

async def api_daily_bonus(request):
    uid = await _api_user_id(request)
    if not uid:
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    result = rpc_result_dict(await asyncio.to_thread(db_rpc, "claim_daily_bonus", {"p_user_id": uid}))
    if not result or not result.get("claimed"):
        return web.json_response({"ok": False, "error": "bonus_unavailable"}, status=409)
    application = request.app.get("telegram_application")
    if application:
        await add_xp(application.bot, uid, XP_DAILY_BONUS, "daily_bonus")
        for days in (7, 30):
            if result["streak"] >= days:
                await award_achievement(application.bot, uid, f"daily_{days}")
    return web.json_response({"ok": True, "reward": result["reward"]})

def _api_fail(error, status=400, message=None):
    return web.json_response({"ok": False, "error": error, "message": message}, status=status)

async def api_checkout(request):
    uid = await _api_user_id(request)
    if not uid:
        return _api_fail("unauthorized", 401)
    try:
        body = await request.json()
        items = [{"product_id": int(i["product_id"]), "quantity": int(i["quantity"])} for i in body["items"]]
        if not 1 <= len(items) <= 50 or any(not 1 <= i["quantity"] <= 100 for i in items):
            raise ValueError
    except (ValueError, TypeError, KeyError):
        return _api_fail("bad_request")
    result = rpc_result_dict(await asyncio.to_thread(db_rpc, "checkout_vxc", {"p_buyer_id": uid, "p_product_items": items, "p_clear_cart": False}))
    if not result:
        return _api_fail("checkout_failed", 409, "проверьте баланс и наличие товаров")
    application = request.app.get("telegram_application")
    if application:
        await award_achievement(application.bot, uid, "first_purchase")
        await notify_order_sellers(application.bot, result.get("order_ids") or [])
    return web.json_response({"ok": True, "order_ids": result.get("order_ids")})

async def api_orders(request):
    uid = await _api_user_id(request)
    if not uid:
        return _api_fail("unauthorized", 401)
    rows = await asyncio.to_thread(db_select, "orders", "id,status,total_price,store_id", {"buyer_id": uid}, 30, "id")
    return web.json_response({"ok": True, "orders": rows})

async def api_order_action(request):
    uid = await _api_user_id(request)
    if not uid:
        return _api_fail("unauthorized", 401)
    order_id, action = int(request.match_info["order_id"]), request.match_info["action"]
    rows = await asyncio.to_thread(db_select, "orders", filters_dict={"id": order_id, "buyer_id": uid}, limit=1)
    if not rows:
        return _api_fail("order_not_found", 404)
    order = rows[0]
    allowed = {"cancel": ("pending", "queued"), "confirm": ("delivered",)}
    if order.get("status") not in allowed[action]:
        return _api_fail("wrong_status", 409, "заказ уже обработан")
    function = "cancel_order" if action == "cancel" else "confirm_order_receipt"
    if not rpc_result_dict(await asyncio.to_thread(db_rpc, function, {"p_order_id": order_id, "p_buyer_id": uid})):
        return _api_fail("action_failed", 409)
    application = request.app.get("telegram_application")
    if application and action == "cancel":
        for member_id in await asyncio.to_thread(get_store_member_ids, order.get("store_id")):
            await notify_user(application.bot, member_id, f"ℹ️ Покупатель отменил заказ #{order_id}.")
    elif application:
        await asyncio.to_thread(increment_user_counter, uid, "purchase_count", 1)
        await add_xp(application.bot, uid, XP_PURCHASE, "purchase")
        seller_id = order.get("seller_id")
        if seller_id:
            await add_xp(application.bot, seller_id, XP_SALE, "sale")
            await notify_user(application.bot, seller_id, f"🎉 Покупатель подтвердил получение заказа #{order_id}.")
    return web.json_response({"ok": True})

async def api_transfer(request):
    uid = await _api_user_id(request)
    if not uid:
        return _api_fail("unauthorized", 401)
    try:
        body = await request.json()
        to, amount = str(body["to"]).strip().lstrip("@"), int(body["amount"])
    except (ValueError, TypeError, KeyError):
        return _api_fail("bad_request")
    if not to or not 1 <= amount <= 1_000_000:
        return _api_fail("bad_request")
    if to.isdigit():
        target = await asyncio.to_thread(get_user, int(to))
    else:
        users = await asyncio.to_thread(db_select, "users")
        target = next((u for u in users if str(u.get("username") or "").casefold() == to.casefold()), None)
    if not target or int(target["id"]) == uid:
        return _api_fail("recipient_not_found", 404, "получатель не найден")
    result = rpc_result_dict(await asyncio.to_thread(db_rpc, "transfer_vxc", {"p_sender_id": uid, "p_recipient_id": int(target["id"]), "p_amount": amount}))
    if not result:
        return _api_fail("transfer_failed", 409, "проверьте баланс")
    application = request.app.get("telegram_application")
    if application:
        await notify_user(application.bot, int(target["id"]), f"💸 Тебе перевели {amount} VXC в VexMart!")
    return web.json_response({"ok": True})

async def api_seller(request):
    uid = await _api_user_id(request)
    if not uid:
        return _api_fail("unauthorized", 401)
    store = await asyncio.to_thread(get_owned_store, uid)
    if not store:
        return web.json_response({"ok": True, "store": None})
    orders = await asyncio.to_thread(db_select, "orders", "id,status,total_price", {"store_id": store["id"]}, 30, "id")
    products = await asyncio.to_thread(db_select, "products", "id,name,price", {"store_id": store["id"]})
    return web.json_response({"ok": True, "store": {"name": store.get("name"), "open": store_is_open(store)}, "orders": orders, "products": products})

CATEGORY_WORDS = {
    "Еда и напитки": ("еда", "напит", "лимонад", "сок", "вода", "чай", "печень", "конфет", "хлеб", "яблок", "пицц", "чипс", "шоколад"),
    "Стройматериалы": ("кам", "камен", "палк", "палоч", "доск", "кирпич", "гвозд", "песок", "бревн", "веревк"),
    "Природа": ("лист", "цвет", "шишк", "желуд", "ракушк", "трав", "воздух"),
    "Игрушки": ("игрушк", "машинк", "кукл", "мяч", "конструктор", "наклейк"),
}

def detect_category(text):
    words = "".join(c if c.isalnum() else " " for c in text.casefold().replace("ё", "е")).split()
    name = next((title for word in words for title, roots in CATEGORY_WORDS.items() if any(word.startswith(r) and (len(r) > 3 or len(word) <= len(r) + 2) for r in roots)), "Разное")
    return next((c.get("id") for c in get_categories() if c.get("name") == name), None)

async def api_seller_action(request):
    uid = await _api_user_id(request)
    if not uid:
        return _api_fail("unauthorized", 401)
    store = await asyncio.to_thread(get_owned_store, uid)
    if not store:
        return _api_fail("no_store", 403, "у вас нет магазина")
    try:
        body = await request.json()
        action = body["action"]
        if action == "add":
            name, price = str(body["name"]).strip(), int(body["price"])
            description = str(body.get("description") or "").strip()
            if not 1 <= len(name) <= 100 or len(description) > 500 or not 1 <= price <= 1_000_000:
                return _api_fail("bad_request", message="проверьте название и цену")
        elif action != "toggle":
            target = int(body["id"])
    except (ValueError, TypeError, KeyError):
        return _api_fail("bad_request")
    application = request.app.get("telegram_application")
    if action == "add":
        record = {"store_id": store["id"], "name": name, "description": description, "price": price, "cashback": 0}
        category_id = await asyncio.to_thread(detect_category, f"{name} {description}")
        if category_id:
            record["category_id"] = category_id
        if not await asyncio.to_thread(db_insert, "products", record):
            return _api_fail("insert_failed", 500, "товар не сохранён")
    elif action == "toggle":
        opening = not store_is_open(store)
        queued = await asyncio.to_thread(db_select, "orders", filters_dict={"store_id": store["id"], "status": "queued"}) if opening else []
        await asyncio.to_thread(db_update, "stores", {"status": "open" if opening else "closed"}, {"id": store["id"]})
        if opening and rpc_result_dict(await asyncio.to_thread(db_rpc, "activate_queued_orders", {"p_store_id": store["id"], "p_seller_id": uid})) is None:
            await asyncio.to_thread(db_update, "stores", {"status": "closed"}, {"id": store["id"]})
            return _api_fail("open_failed", 500, "не удалось открыть магазин")
        if application:
            for order in queued:
                await notify_user(application.bot, order.get("buyer_id"), f"🟢 Магазин открылся. Заказ #{order['id']} передан продавцу.")
    elif action == "delete":
        if not await asyncio.to_thread(db_select, "products", "id", {"id": target, "store_id": store["id"]}, 1):
            return _api_fail("not_found", 404)
        await asyncio.to_thread(db_delete, "cart", {"product_id": target})
        await asyncio.to_thread(db_delete, "product_reviews", {"product_id": target})
        await asyncio.to_thread(db_delete, "products", {"id": target})
    elif action in ("accept", "reject", "deliver"):
        rows = await asyncio.to_thread(db_select, "orders", filters_dict={"id": target, "store_id": store["id"]}, limit=1)
        if not rows:
            return _api_fail("not_found", 404)
        order = rows[0]
        if order.get("status") != ("accepted" if action == "deliver" else "pending"):
            return _api_fail("wrong_status", 409, "заказ уже обработан")
        function = {"accept": "accept_order", "reject": "reject_order", "deliver": "mark_order_delivered"}[action]
        if not rpc_result_dict(await asyncio.to_thread(db_rpc, function, {"p_order_id": target, "p_seller_id": order.get("seller_id") or uid})):
            return _api_fail("action_failed", 409)
        if application:
            text = {"accept": "принят", "reject": "отклонён, VXC возвращены", "deliver": "доставлен. Подтверди получение"}[action]
            await notify_user(application.bot, order.get("buyer_id") or order.get("user_id"), f"Заказ #{target} {text}.")
    else:
        return _api_fail("bad_request")
    return web.json_response({"ok": True})

async def api_catalog(request):
    products = await asyncio.to_thread(db_select, "products", "*")
    categories = await asyncio.to_thread(get_categories)
    return web.json_response({"ok": True, "products": products, "categories": [{"id": c.get("id"), "name": c.get("name")} for c in categories]})

async def api_more(request):
    uid = await _api_user_id(request)
    if not uid:
        return _api_fail("unauthorized", 401)
    favorites = await asyncio.to_thread(db_select, "favorites", "product_id", {"user_id": uid})
    tasks = await asyncio.to_thread(db_select, "tasks", "id,task,reward,completed", {"user_id": uid})
    achievements = await asyncio.to_thread(db_select, "achievements", "id,name,description,icon")
    earned = await asyncio.to_thread(db_select, "user_achievements", "achievement_id", {"user_id": uid})
    earned_ids = {row.get("achievement_id") for row in earned}
    leaders = await asyncio.to_thread(get_leaderboard, "xp")
    return web.json_response({
        "ok": True,
        "buyers": [{"name": leaderboard_name(u), "count": u.get("purchase_count") or 0} for u in await asyncio.to_thread(get_leaderboard, "purchase_count")],
        "sellers": [{"name": leaderboard_name(u), "count": u.get("sales_count") or 0} for u in await asyncio.to_thread(get_leaderboard, "sales_count")],
        "favorites": [row["product_id"] for row in favorites],
        "tasks": tasks,
        "achievements": [{**a, "earned": a.get("id") in earned_ids} for a in achievements],
        "leaders": [{"name": leaderboard_name(u), "xp": u.get("xp") or 0} for u in leaders],
    })

async def api_more_action(request):
    uid = await _api_user_id(request)
    if not uid:
        return _api_fail("unauthorized", 401)
    try:
        body = await request.json()
        action, target = body["action"], int(body["id"])
        rating = int(body.get("rating") or 0)
    except (ValueError, TypeError, KeyError):
        return _api_fail("bad_request")
    now = datetime.now(timezone.utc).isoformat()
    if action == "favorite":
        if not await asyncio.to_thread(get_product, target):
            return _api_fail("not_found", 404)
        keys = {"user_id": uid, "product_id": target}
        if await asyncio.to_thread(db_select, "favorites", "*", keys, 1):
            await asyncio.to_thread(db_delete, "favorites", keys)
        else:
            await asyncio.to_thread(db_insert, "favorites", keys)
    elif action == "claim":
        rows = await asyncio.to_thread(db_select, "tasks", filters_dict={"id": target, "user_id": uid}, limit=1)
        if not rows or rows[0].get("completed") or not await asyncio.to_thread(task_condition, uid, rows[0]):
            return _api_fail("not_ready", 409, "условие задания ещё не выполнено")
        if not await asyncio.to_thread(db_update, "tasks", {"completed": True}, {"id": target, "user_id": uid, "completed": False}):
            return _api_fail("claimed", 409, "награда уже получена")
        await asyncio.to_thread(add_balance, uid, int(rows[0].get("reward") or 0))
        application = request.app.get("telegram_application")
        if application:
            await add_xp(application.bot, uid, XP_TASK, "task")
    elif action == "rate":
        if rating not in range(1, 6):
            return _api_fail("bad_request")
        bought = await asyncio.to_thread(db_select, "orders", "id", {"buyer_id": uid, "product_id": target, "status": "completed"}, 1)
        if not bought:
            return _api_fail("not_bought", 409, "сначала получите этот товар")
        keys = {"product_id": target, "user_id": uid}
        if await asyncio.to_thread(db_select, "product_reviews", "*", keys, 1):
            saved = await asyncio.to_thread(db_update, "product_reviews", {"rating": rating, "updated_at": now}, keys)
        else:
            saved = await asyncio.to_thread(db_insert, "product_reviews", {**keys, "order_id": bought[0]["id"], "rating": rating})
        if not saved:
            return _api_fail("save_failed", 500, "оценка не сохранена")
    else:
        return _api_fail("bad_request")
    return web.json_response({"ok": True})

async def api_auth_webapp(request):
    import hmac, hashlib, json, os
    from urllib.parse import parse_qsl
    try:
        body = await request.json()
        data = dict(parse_qsl(str(body["init_data"]), keep_blank_values=True))
        received = data.pop("hash")
        check = "\n".join(f"{key}={value}" for key, value in sorted(data.items()))
        secret = hmac.new(b"WebAppData", os.environ["BOT_TOKEN"].encode(), hashlib.sha256).digest()
        expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, received) or _utc_now().timestamp() - int(data["auth_date"]) > 86400:
            return _api_fail("unauthorized", 401)
        uid = int(json.loads(data["user"])["id"])
    except (ValueError, TypeError, KeyError):
        return _api_fail("unauthorized", 401)
    if not await asyncio.to_thread(get_user, uid):
        return _api_fail("no_user", 404, "напишите боту /start")
    rows = await asyncio.to_thread(db_select, "app_accounts", filters_dict={"telegram_user_id": uid}, limit=1)
    if not rows:
        rows = await asyncio.to_thread(db_insert, "app_accounts", {"username": f"tg_{uid}", "username_normalized": f"tg_{uid}", "password_hash": None, "telegram_user_id": uid})
    token = await asyncio.to_thread(_create_app_session, rows[0]["id"]) if rows else None
    if not token:
        return _api_fail("session_failed", 500)
    return web.json_response({"ok": True, "token": token})

async def api_inbox(request):
    uid = await _api_user_id(request)
    if not uid:
        return _api_fail("unauthorized", 401)
    rows = await asyncio.to_thread(db_select, "seller_questions", filters_dict={"buyer_id": uid}, limit=30, order_by="id")
    for store in await asyncio.to_thread(get_user_stores, uid):
        for row in await asyncio.to_thread(db_select, "seller_questions", filters_dict={"store_id": store["id"]}, limit=30, order_by="id"):
            rows.append({**row, "can_answer": row.get("status") == "open"})
    keys = ("id", "question", "answer", "can_answer")
    return web.json_response({"ok": True, "questions": [{key: r.get(key) for key in keys} for r in rows], "admin": is_admin(uid)})

async def api_do(request):
    uid = await _api_user_id(request)
    if not uid:
        return _api_fail("unauthorized", 401)
    try:
        body = await request.json()
        action, target = body["action"], int(body["id"])
        text = str(body.get("text") or "").strip()
    except (ValueError, TypeError, KeyError):
        return _api_fail("bad_request")
    application = request.app.get("telegram_application")
    if action in ("ask", "answer", "review") and not 1 <= len(text) <= 1000:
        return _api_fail("bad_request", message="нужен текст до 1000 символов")
    if action == "ask":
        product = await asyncio.to_thread(get_product, target)
        store = await asyncio.to_thread(get_store, product.get("store_id")) if product else None
        if not store or await asyncio.to_thread(is_store_member, uid, store["id"]):
            return _api_fail("not_allowed", 409, "этому магазину вопрос отправить нельзя")
        created = await asyncio.to_thread(db_insert, "seller_questions", {"product_id": target, "store_id": store["id"], "buyer_id": uid, "seller_id": int(store["owner_id"]), "question": text, "status": "open"})
        if not created:
            return _api_fail("save_failed", 500)
        if application:
            markup = InlineKeyboardMarkup([[InlineKeyboardButton("↩️ Ответить", callback_data=f"answer_question_{created[0]['id']}")]])
            for member in await asyncio.to_thread(get_store_member_ids, store["id"]):
                await notify_user(application.bot, member, f"💬 Вопрос о товаре {product.get('name')}:\n{text}", reply_markup=markup)
    elif action == "answer":
        rows = await asyncio.to_thread(db_select, "seller_questions", filters_dict={"id": target}, limit=1)
        if not rows or not await asyncio.to_thread(is_store_member, uid, rows[0]["store_id"]):
            return _api_fail("not_found", 404)
        if not await asyncio.to_thread(db_update, "seller_questions", {"answer": text, "status": "answered", "answered_at": _iso_utc(_utc_now())}, {"id": target, "status": "open"}):
            return _api_fail("answered", 409, "на вопрос уже ответили")
        if application:
            await notify_user(application.bot, rows[0]["buyer_id"], f"💬 Продавец ответил:\n{text}")
    elif action == "review":
        keys = {"product_id": target, "user_id": uid}
        if not await asyncio.to_thread(db_update, "product_reviews", {"review": text, "updated_at": _iso_utc(_utc_now())}, keys):
            return _api_fail("rate_first", 409, "сначала поставьте оценку товару")
    elif action == "reviews":
        rows = await asyncio.to_thread(db_select, "product_reviews", "rating,review", {"product_id": target}, 30)
        return web.json_response({"ok": True, "text": "\n\n".join(f"{r.get('rating')}★ {r.get('review') or ''}" for r in rows) or "Отзывов пока нет."})
    elif action in ("receipt", "repeat"):
        rows = await asyncio.to_thread(db_select, "orders", filters_dict={"id": target, "buyer_id": uid}, limit=1)
        if not rows:
            return _api_fail("not_found", 404)
        if action == "receipt":
            return web.json_response({"ok": True, "text": await asyncio.to_thread(build_order_receipt, rows[0])})
        items = await asyncio.to_thread(get_order_items, target) or [rows[0]]
        found = []
        for item in items:
            product = await asyncio.to_thread(get_product, item.get("product_id")) if item.get("product_id") else None
            if product:
                found.append({"id": product["id"], "name": product["name"], "price": product["price"], "qty": min(99, int(item.get("quantity") or 1))})
        return web.json_response({"ok": True, "items": found})
    else:
        return _api_fail("bad_request")
    return web.json_response({"ok": True})

async def api_admin(request):
    uid = await _api_user_id(request)
    if not uid or not is_admin(uid):
        return _api_fail("forbidden", 403, "только для админов")
    counts = {}
    for table in ("users", "stores", "products", "orders"):
        counts[table] = len(await asyncio.to_thread(db_select, table, "id"))
    result = {"ok": True, "counts": counts, "super": is_superadmin(uid)}
    if request.method == "POST":
        if not is_superadmin(uid):
            return _api_fail("forbidden", 403, "зарплату выдаёт только superadmin")
        try:
            body = await request.json()
            action = body.get("action", "pay")
            if action == "plan_amount":
                plan_id, amount = int(body["id"]), int(body["amount"])
                if not 1 <= amount <= 1_000_000 or not await asyncio.to_thread(db_update, "salary_plans", {"amount": amount}, {"id": plan_id}):
                    return _api_fail("bad_request")
                return web.json_response({"ok": True})
            if action in ("plan_toggle", "plan_delete"):
                plan_id = int(body["id"])
                plans = await asyncio.to_thread(db_select, "salary_plans", filters_dict={"id": plan_id}, limit=1)
                if not plans:
                    return _api_fail("not_found", 404)
                if action == "plan_delete":
                    await asyncio.to_thread(db_delete, "salary_plans", {"id": plan_id})
                else:
                    await asyncio.to_thread(db_update, "salary_plans", {"active": not plans[0].get("active")}, {"id": plan_id})
                return web.json_response({"ok": True})
            target, amount = int(body["to"]), int(body["amount"])
        except (ValueError, TypeError, KeyError):
            return _api_fail("bad_request")
        if not 1 <= amount <= 1_000_000 or not is_admin(target) or not await asyncio.to_thread(get_user, target):
            return _api_fail("bad_request", message="получатель должен быть админом")
        if action == "plan_add":
            try:
                period, when = body["period"], str(body["when"]).strip()
                if period == "monthly":
                    item = {"day": int(when)}
                    if not 1 <= item["day"] <= 31:
                        raise ValueError
                else:
                    day, clock = when.split() if period == "weekly" else ("1", when)
                    hour, minute = map(int, clock.split(":"))
                    if period not in ("daily", "weekly") or not (1 <= int(day) <= 7 and 0 <= hour <= 23 and 0 <= minute <= 59):
                        raise ValueError
                    item = {"weekday": int(day), "hour": hour, "minute": minute}
                first = next_salary_due(period, [item], _utc_now())
            except (ValueError, TypeError, KeyError):
                return _api_fail("bad_request", message="неверный формат времени")
            record = {"recipient_id": target, "created_by": uid, "amount": amount, "period": period, "schedule": [item], "active": True, "next_run_at": first.isoformat()}
            if not await asyncio.to_thread(db_insert, "salary_plans", record):
                return _api_fail("save_failed", 500)
            return web.json_response({"ok": True})
        if not await asyncio.to_thread(add_balance, target, amount):
            return _api_fail("pay_failed", 500, "не удалось начислить")
        await asyncio.to_thread(db_insert, "salary_payments", {"recipient_id": target, "amount": amount, "created_by": uid, "payment_type": "manual"})
        application = request.app.get("telegram_application")
        if application:
            await notify_user(application.bot, target, f"💰 Тебе начислена зарплата: +{amount} VXC.")
    for name, table, columns in (("users", "users", "id,username,balance"), ("stores", "stores", "id,name,status"), ("products", "products", "id,name,price"), ("orders", "orders", "id,status,total_price"), ("categories", "categories", "id,name")):
        result[name] = await asyncio.to_thread(db_select, table, columns, None, 30, "id")
    if result["super"]:
        result["plans"] = await asyncio.to_thread(db_select, "salary_plans", "id,recipient_id,amount,period,active", None, 30, "id")
        result["payments"] = await asyncio.to_thread(db_select, "salary_payments", "recipient_id,amount", None, 20, "id")
    return web.json_response(result)

async def api_edit(request):
    uid = await _api_user_id(request)
    if not uid:
        return _api_fail("unauthorized", 401)
    try:
        body = await request.json()
        action, target = body["action"], int(body.get("id") or 0)
        name = str(body.get("name") or "").strip()
        description = str(body.get("description") or "").strip()
        price = int(body.get("price") or 0)
        rating = int(body.get("rating") or 0)
    except (ValueError, TypeError, KeyError, AttributeError):
        return _api_fail("bad_request")
    if len(name) > 100 or len(description) > 500 or not 0 <= price <= 1_000_000:
        return _api_fail("bad_request", message="слишком длинный текст или неверная цена")
    if action == "rate":
        if rating not in range(1, 6) or not await asyncio.to_thread(get_store, target):
            return _api_fail("bad_request")
        if await asyncio.to_thread(is_store_member, uid, target):
            return _api_fail("own_store", 409, "свой магазин оценить нельзя")
        keys = {"store_id": target, "user_id": uid}
        if await asyncio.to_thread(db_select, "store_ratings", "*", keys, 1):
            saved = await asyncio.to_thread(db_update, "store_ratings", {"rating": rating, "updated_at": _iso_utc(_utc_now())}, keys)
        else:
            saved = await asyncio.to_thread(db_insert, "store_ratings", {**keys, "rating": rating})
    else:
        store = await asyncio.to_thread(get_owned_store, uid)
        if not store:
            return _api_fail("no_store", 403, "менять может только владелец")
        changes = {key: value for key, value in (("name", name), ("description", description)) if value}
        if action == "product":
            if price:
                changes["price"] = price
            where = {"id": target, "store_id": store["id"]}
            table = "products"
        elif action == "store":
            where = {"id": store["id"]}
            table = "stores"
        else:
            return _api_fail("bad_request")
        if not changes:
            return _api_fail("empty", message="заполните хотя бы одно поле")
        saved = await asyncio.to_thread(db_update, table, changes, where)
    if not saved:
        return _api_fail("save_failed", 500, "не сохранено")
    return web.json_response({"ok": True})

async def api_map(request):
    stores = await asyncio.to_thread(db_select, "stores", "id,name,latitude,longitude")
    return web.json_response({"ok": True, "stores": [s for s in stores if s.get("latitude") is not None and s.get("longitude") is not None]})

async def api_team(request):
    uid = await _api_user_id(request)
    if not uid:
        return _api_fail("unauthorized", 401)
    store = await asyncio.to_thread(get_owned_store, uid)
    application = request.app.get("telegram_application")
    if request.method == "GET":
        requests_ = await asyncio.to_thread(db_select, "store_seller_requests", filters_dict={"receiver_id": uid, "status": "pending"})
        result = {"ok": True, "requests": [{"id": r["id"], "store": r.get("store_id"), "from": r.get("sender_id")} for r in requests_], "sellers": [], "stats": None}
        if store:
            rows = await asyncio.to_thread(db_select, "store_sellers", filters_dict={"store_id": store["id"]})
            orders = await asyncio.to_thread(db_select, "orders", "status,total_price", {"store_id": store["id"]})
            done = [o for o in orders if o.get("status") in ("completed", "done")]
            result["sellers"] = [r.get("user_id") for r in rows]
            result["stats"] = {"orders": len(orders), "done": len(done), "revenue": sum(int(o.get("total_price") or 0) for o in done)}
        return web.json_response(result)
    try:
        body = await request.json()
        action, target = body["action"], int(body.get("id") or 0)
    except (ValueError, TypeError, KeyError, AttributeError):
        return _api_fail("bad_request")
    if action in ("apply", "invite"):
        if action == "apply":
            shop = await asyncio.to_thread(get_store, target)
            sender, receiver = uid, int(shop["owner_id"]) if shop else 0
        else:
            shop = store
            sender, receiver = uid, target
        if not shop or sender == receiver or not await asyncio.to_thread(get_user, receiver):
            return _api_fail("not_found", 404, "не найдено: пользователь должен написать боту /start")
        if await asyncio.to_thread(is_store_member, uid if action == "apply" else receiver, shop["id"]):
            return _api_fail("member", 409, "уже продавец этого магазина")
        keys = {"store_id": shop["id"], "sender_id": sender, "receiver_id": receiver, "status": "pending"}
        if await asyncio.to_thread(db_select, "store_seller_requests", "id", keys, 1):
            return _api_fail("duplicate", 409, "уже отправлено")
        if not await asyncio.to_thread(db_insert, "store_seller_requests", keys):
            return _api_fail("save_failed", 500)
        if application:
            await notify_user(application.bot, receiver, "📨 Новая заявка в продавцы. Открой приложение: Продажи → Команда.")
    elif action in ("accept", "reject"):
        rows = await asyncio.to_thread(db_select, "store_seller_requests", filters_dict={"id": target, "receiver_id": uid, "status": "pending"}, limit=1)
        shop = await asyncio.to_thread(get_store, rows[0]["store_id"]) if rows else None
        if not shop:
            return _api_fail("not_found", 404)
        seller = int(rows[0]["sender_id"]) if int(shop["owner_id"]) == uid else uid
        if action == "accept" and not await asyncio.to_thread(is_store_member, seller, shop["id"]):
            if not await asyncio.to_thread(db_insert, "store_sellers", {"store_id": shop["id"], "user_id": seller}):
                return _api_fail("save_failed", 500)
            await asyncio.to_thread(set_role, seller, "seller")
        await asyncio.to_thread(db_update, "store_seller_requests", {"status": "accepted" if action == "accept" else "rejected"}, {"id": target})
    elif not store:
        return _api_fail("no_store", 403, "только для владельца")
    elif action == "delete_store":
        orders = await asyncio.to_thread(db_select, "orders", "status", {"store_id": store["id"]})
        if any(o.get("status") in ("queued", "pending", "accepted", "delivered") for o in orders):
            return _api_fail("active_orders", 409, "есть незавершённые заказы")
        for product in await asyncio.to_thread(db_select, "products", "id", {"store_id": store["id"]}):
            await asyncio.to_thread(db_delete, "cart", {"product_id": product["id"]})
            await asyncio.to_thread(db_delete, "product_reviews", {"product_id": product["id"]})
        for table in ("products", "store_sellers", "store_seller_requests", "store_ratings"):
            await asyncio.to_thread(db_delete, table, {"store_id": store["id"]})
        await asyncio.to_thread(db_delete, "stores", {"id": store["id"]})
        await asyncio.to_thread(set_role, uid, "buyer")
    elif action == "product_extra":
        where = {"id": target, "store_id": store["id"]}
        rows = await asyncio.to_thread(db_select, "products", "*", where, 1)
        if not rows:
            return _api_fail("not_found", 404)
        try:
            changes = {}
            if body.get("category"):
                changes["category_id"] = int(body["category"])
            if str(body.get("cashback") or "").strip():
                changes["cashback"] = int(body["cashback"])
                if not 0 <= changes["cashback"] <= int(rows[0].get("price") or 0):
                    raise ValueError
            image = str(body.get("image") or "").strip()
            if image:
                if not image.startswith("https://") or len(image) > 500:
                    raise ValueError
                changes["image_url"] = image
        except (ValueError, TypeError):
            return _api_fail("bad_request", message="кэшбэк не больше цены, фото только по https-ссылке")
        if changes and not await asyncio.to_thread(db_update, "products", changes, where):
            return _api_fail("save_failed", 500, "не сохранено")
    else:
        return _api_fail("bad_request")
    return web.json_response({"ok": True})

async def api_check(request):
    uid = await _api_user_id(request)
    if not uid or not is_admin(uid):
        return _api_fail("forbidden", 403, "только для админов")
    product_id = request.query.get("product", "")
    if product_id.isdigit():
        product = await asyncio.to_thread(get_product, int(product_id))
        store = await asyncio.to_thread(get_store, product.get("store_id")) if product else None
        user = await asyncio.to_thread(get_user, uid) or {}
        checks = {"Товар найден": bool(product), "Магазин найден": bool(store), "Магазин открыт": bool(store) and store_is_open(store), "Хватает баланса": bool(product) and int(user.get("balance") or 0) >= int(product.get("price") or 0)}
    else:
        checks = {}
        for table in ("users", "stores", "products", "orders", "categories", "tasks", "salary_plans"):
            try:
                await asyncio.to_thread(lambda name=table: supabase.table(name).select("*").limit(1).execute())
                checks[f"Таблица {table}"] = True
            except Exception:
                checks[f"Таблица {table}"] = False
    return web.json_response({"ok": True, "text": "\n".join(f"{'✅' if good else '❌'} {name}" for name, good in checks.items())})

async def api_photo(request):
    import base64, time
    uid = await _api_user_id(request)
    if not uid:
        return _api_fail("unauthorized", 401)
    store = await asyncio.to_thread(get_owned_store, uid)
    try:
        body = await request.json()
        product_id = int(body["id"])
        data = base64.b64decode(str(body["image"]), validate=True)
    except (ValueError, TypeError, KeyError):
        return _api_fail("bad_request", message="не удалось прочитать фото")
    if not data.startswith(b"\xff\xd8\xff") or len(data) > 700_000:
        return _api_fail("bad_request", message="фото слишком большое или не JPEG")
    where = {"id": product_id, "store_id": store["id"]} if store else None
    if not where or not await asyncio.to_thread(db_select, "products", "id", where, 1):
        return _api_fail("not_found", 404, "это не ваш товар")
    path = f"{product_id}-{int(time.time())}.jpg"
    try:
        bucket = supabase.storage.from_("products")
        await asyncio.to_thread(bucket.upload, path, data, {"content-type": "image/jpeg"})
        url = bucket.get_public_url(path)
    except Exception as error:
        print(f"[PHOTO UPLOAD ERROR] {error}")
        return _api_fail("upload_failed", 500, "хранилище не приняло фото")
    if not await asyncio.to_thread(db_update, "products", {"image_url": url}, where):
        return _api_fail("save_failed", 500, "фото не сохранено")
    return web.json_response({"ok": True})

async def api_auth_logout(request):
    token = _bearer_token(request)
    if not token:
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    sessions = await asyncio.to_thread(
        db_select, "app_sessions", filters_dict={"token_hash": _sha256(token)}, limit=1
    )
    if not sessions:
        return web.json_response({"ok": True})
    await asyncio.to_thread(
        db_update,
        "app_sessions",
        {"revoked_at": _iso_utc(_utc_now())},
        {"id": sessions[0]["id"]},
    )
    return web.json_response({"ok": True})

async def api_auth_telegram_start(request):
    if _auth_rate_limited(request, "telegram_start"):
        return web.json_response({"ok": False, "error": "too_many_attempts"}, status=429)

    application = request.app.get("telegram_application")
    if not application:
        return web.json_response({"ok": False, "error": "telegram_unavailable"}, status=503)
    try:
        bot_info = await application.bot.get_me()
    except Exception as exc:
        print(f"[AUTH TELEGRAM BOT INFO ERROR] {exc}")
        return web.json_response({"ok": False, "error": "telegram_unavailable"}, status=503)

    challenge = secrets.token_urlsafe(24)
    expires_at = _iso_utc(_utc_now() + timedelta(minutes=AUTH_CHALLENGE_MINUTES))
    created = await asyncio.to_thread(
        db_insert,
        "telegram_login_challenges",
        {
            "challenge_hash": _sha256(challenge),
            "expires_at": expires_at,
        },
    )
    if not created:
        return web.json_response({"ok": False, "error": "challenge_creation_failed"}, status=500)

    return web.json_response({
        "ok": True,
        "bot_link": f"https://t.me/{bot_info.username}?start=auth_{challenge}",
        "expires_in": AUTH_CHALLENGE_MINUTES * 60,
        "message": "Открой ссылку и подтверди вход в Telegram-боте, затем проверь статус.",
    })

async def api_auth_telegram_status(request):
    challenge = request.query.get("challenge", "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,100}", challenge):
        return web.json_response({"ok": False, "error": "invalid_challenge"}, status=400)

    rows = await asyncio.to_thread(
        db_select,
        "telegram_login_challenges",
        filters_dict={"challenge_hash": _sha256(challenge)},
        limit=1,
    )
    if not rows:
        return web.json_response({"ok": False, "error": "challenge_not_found"}, status=404)
    row = rows[0]
    if row.get("consumed_at"):
        return web.json_response({"ok": False, "error": "challenge_already_used"}, status=410)
    expires = _parse_datetime(row.get("expires_at"))
    if not expires or expires <= _utc_now():
        return web.json_response({"ok": False, "error": "challenge_expired"}, status=410)
    if not row.get("confirmed_at") or not row.get("telegram_user_id"):
        return web.json_response({"ok": True, "confirmed": False})

    telegram_id = int(row["telegram_user_id"])
    accounts = await asyncio.to_thread(
        db_select,
        "app_accounts",
        filters_dict={"telegram_user_id": telegram_id},
        limit=1,
    )
    account = accounts[0] if accounts else None

    if not account:
        # Telegram-only account; keep Telegram bot's existing users table and balances intact.
        created = await asyncio.to_thread(
            db_insert,
            "app_accounts",
            {
                "username": f"tg_{telegram_id}",
                "username_normalized": f"tg_{telegram_id}",
                "password_hash": None,
                "telegram_user_id": telegram_id,
            },
        )
        if not created:
            # If two polls raced, re-read the account before returning an error.
            accounts = await asyncio.to_thread(
                db_select,
                "app_accounts",
                filters_dict={"telegram_user_id": telegram_id},
                limit=1,
            )
            account = accounts[0] if accounts else None
        else:
            account = created[0]

    if not account:
        return web.json_response({"ok": False, "error": "telegram_account_failed"}, status=500)

    token = await asyncio.to_thread(_create_app_session, account["id"])
    if not token:
        return web.json_response({"ok": False, "error": "session_creation_failed"}, status=500)

    await asyncio.to_thread(
        db_update,
        "telegram_login_challenges",
        {"consumed_at": _iso_utc(_utc_now())},
        {"id": row["id"]},
    )
    return web.json_response({
        "ok": True,
        "confirmed": True,
        "token": token,
        "expires_in": AUTH_SESSION_DAYS * 24 * 60 * 60,
        "account": {
            "id": account["id"],
            "username": account["username"],
            "telegram_linked": True,
        },
    })

async def confirm_telegram_auth_start(update, context, payload):
    """Confirm a one-time app login challenge from a Telegram deep link."""
    challenge = payload[len("auth_"):]
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,100}", challenge):
        return False

    rows = await asyncio.to_thread(
        db_select,
        "telegram_login_challenges",
        filters_dict={"challenge_hash": _sha256(challenge)},
        limit=1,
    )
    if not rows:
        await update.message.reply_text("❌ Ссылка входа не найдена или уже недействительна.")
        return True

    row = rows[0]
    expires = _parse_datetime(row.get("expires_at"))
    if row.get("consumed_at") or not expires or expires <= _utc_now():
        await update.message.reply_text("⌛ Ссылка входа истекла. Вернись в приложение и запроси новую.")
        return True

    # Telegram supplies the identity; never trust an ID sent by the app.
    telegram_user = update.effective_user
    await asyncio.to_thread(ensure_user, telegram_user)
    await asyncio.to_thread(
        db_update,
        "telegram_login_challenges",
        {
            "telegram_user_id": telegram_user.id,
            "confirmed_at": _iso_utc(_utc_now()),
        },
        {"id": row["id"]},
    )
    await update.message.reply_text(
        "✅ Вход в VexMart подтверждён!\n\n"
        "Вернись в приложение — оно завершит вход автоматически."
    )
    return True

async def health(request):
    return web.Response(
        text=f"VexMart {VERSION} is alive!"
    )

@web.middleware
async def api_cors_middleware(request, handler):
    """Allow the read-only catalog API to be called from Expo web preview."""
    if request.method == "OPTIONS":
        response = web.Response(status=204)
    else:
        response = await handler(request)

    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    return response

async def api_stores(request):
    """Return public store-card fields only; do not expose exact location data."""
    stores = await asyncio.to_thread(
        db_select,
        "stores",
        "id,name,description,status,created_at",
        None,
        100,
        "created_at",
        False,
    )
    return web.json_response({
        "ok": True,
        "count": len(stores),
        "stores": stores,
    })


def _create_store_api_record(owner_id, name):
    """Create one store for an authenticated Telegram user."""
    user_result = (
        supabase.table("users")
        .select("id")
        .eq("id", owner_id)
        .limit(1)
        .execute()
    )
    if not user_result.data:
        return "user_not_found", None

    existing_result = (
        supabase.table("stores")
        .select("id,name,description,status,created_at")
        .eq("owner_id", owner_id)
        .limit(1)
        .execute()
    )
    if existing_result.data:
        return "store_exists", existing_result.data[0]

    created_result = (
        supabase.table("stores")
        .insert({
            "owner_id": owner_id,
            "name": name,
            "description": "",
            "status": "open",
        })
        .execute()
    )
    created = created_result.data or []
    if not created:
        raise RuntimeError("Store insert returned no data")

    # Match the Telegram bot's existing store-creation flow.
    try:
        db_update("users", {"role": "seller"}, {"id": owner_id})
    except Exception as e:
        print(f"[STORE ROLE UPDATE ERROR] {e}")

    return "created", created[0]


async def api_store_create(request):
    """Create a store for the Telegram account linked to the bearer session."""
    if _auth_rate_limited(request, "store_create"):
        return web.json_response(
            {"ok": False, "error": "too_many_attempts"},
            status=429,
        )

    token = _bearer_token(request)
    account = (
        await asyncio.to_thread(_get_account_for_token, token)
        if token else None
    )
    if not account:
        return web.json_response(
            {"ok": False, "error": "unauthorized"},
            status=401,
        )

    telegram_id = account.get("telegram_user_id")
    if not telegram_id:
        return web.json_response(
            {"ok": False, "error": "telegram_not_linked"},
            status=409,
        )

    try:
        telegram_id = int(telegram_id)
    except (TypeError, ValueError):
        return web.json_response(
            {"ok": False, "error": "invalid_telegram_account"},
            status=409,
        )

    data = await _read_json_object(request)
    if data is None:
        return web.json_response(
            {"ok": False, "error": "invalid_json"},
            status=400,
        )

    name = data.get("name")
    if not isinstance(name, str):
        return web.json_response(
            {"ok": False, "error": "invalid_store_name"},
            status=400,
        )

    name = name.strip()
    if not name or len(name) > 100:
        return web.json_response(
            {
                "ok": False,
                "error": "invalid_store_name",
                "message": "Название должно содержать от 1 до 100 символов.",
            },
            status=400,
        )

    try:
        result, store = await asyncio.to_thread(
            _create_store_api_record,
            telegram_id,
            name,
        )
    except Exception as e:
        print(f"[API STORE CREATE ERROR] {e}")
        return web.json_response(
            {"ok": False, "error": "database_error"},
            status=503,
        )

    if result == "user_not_found":
        return web.json_response(
            {"ok": False, "error": "telegram_user_not_found"},
            status=404,
        )

    if result == "store_exists":
        return web.json_response(
            {
                "ok": False,
                "error": "store_already_exists",
                "store": store,
            },
            status=409,
        )

    # Store creation remains successful even if a reward notification fails.
    try:
        bot = request.app["telegram_application"].bot
        await add_xp(
            bot,
            telegram_id,
            XP_STORE_CREATE,
            "store_create",
        )
        await award_achievement(
            bot,
            telegram_id,
            "first_store",
        )
    except Exception as e:
        print(f"[STORE REWARD ERROR] {e}")

    return web.json_response(
        {
            "ok": True,
            "message": "Магазин создан!",
            "store": {
                "id": store.get("id"),
                "name": store.get("name"),
                "description": store.get("description"),
                "status": store.get("status"),
                "created_at": store.get("created_at"),
            },
        },
        status=201,
    )


async def api_store_products(request):
    try:
        store_id = int(request.match_info["store_id"])
        if store_id < 1:
            raise ValueError
    except (TypeError, ValueError):
        return web.json_response(
            {"ok": False, "error": "invalid_store_id"},
            status=400,
        )

    stores = await asyncio.to_thread(
        db_select,
        "stores",
        "id,name,status",
        {"id": store_id},
        1,
    )
    if not stores:
        return web.json_response(
            {"ok": False, "error": "store_not_found"},
            status=404,
        )

    products = await asyncio.to_thread(
        db_select,
        "products",
        "id,name,description,price,store_id,cashback,created_at,category_id",
        {"store_id": store_id},
        100,
        "created_at",
        False,
    )
    return web.json_response({
        "ok": True,
        "store": stores[0],
        "count": len(products),
        "products": products,
    })

async def api_options(request):
    return web.Response(status=204)

async def start_web_server(
    application,
):
    port = int(
        os.getenv(
            "PORT",
            "10000",
        )
    )

    app = web.Application(middlewares=[api_cors_middleware])
    app["telegram_application"] = application

    app.router.add_get(
        "/",
        health,
    )

    app.router.add_get(
        "/health",
        health,
    )
    app.router.add_get("/api/stores", api_stores)
    app.router.add_post("/api/stores", api_store_create)

    # Authentication API. Secrets stay on the server; only token hashes are stored.
    app.router.add_post("/api/auth/register", api_auth_register)
    app.router.add_post("/api/auth/login", api_auth_login)
    app.router.add_get("/api/auth/me", api_auth_me)
    app.router.add_get("/api/wallet", api_wallet)
    app.router.add_get("/api/profile", api_profile)
    app.router.add_post("/api/checkout", api_checkout)
    app.router.add_get("/api/orders", api_orders)
    app.router.add_post("/api/orders/{order_id:[0-9]+}/{action:cancel|confirm}", api_order_action)
    app.router.add_post("/api/transfer", api_transfer)
    app.router.add_get("/api/seller", api_seller)
    app.router.add_get("/api/map", api_map)
    app.router.add_get("/api/team", api_team)
    app.router.add_post("/api/team", api_team)
    app.router.add_get("/api/check", api_check)
    app.router.add_post("/api/photo", api_photo)
    app.router.add_post("/api/edit", api_edit)
    app.router.add_post("/api/auth/webapp", api_auth_webapp)
    app.router.add_get("/api/inbox", api_inbox)
    app.router.add_post("/api/do", api_do)
    app.router.add_get("/api/admin", api_admin)
    app.router.add_post("/api/admin", api_admin)
    app.router.add_get("/api/catalog", api_catalog)
    app.router.add_get("/api/more", api_more)
    app.router.add_post("/api/more", api_more_action)
    app.router.add_post("/api/seller", api_seller_action)
    app.router.add_post("/api/bonus/daily", api_daily_bonus)
    app.router.add_post("/api/auth/logout", api_auth_logout)
    app.router.add_post("/api/auth/telegram/start", api_auth_telegram_start)
    app.router.add_get("/api/auth/telegram/status", api_auth_telegram_status)
    app.router.add_get(
        "/api/stores/{store_id}/products",
        api_store_products,
    )
    app.router.add_route("OPTIONS", "/{tail:.*}", api_options)

    runner = web.AppRunner(app)

    await runner.setup()

    site = web.TCPSite(
        runner,
        "0.0.0.0",
        port,
    )

    await site.start()

    application.bot_data[
        "web_runner"
    ] = runner

    print(
        f"[WEB] Health server started "
        f"on port {port}"
    )

    await start_keep_alive(application)
    await start_salary_scheduler(application)

async def stop_web_server(
    application,
):
    runner = application.bot_data.get(
        "web_runner"
    )

    if runner:
        try:
            await runner.cleanup()

        except Exception as e:
            print(
                f"[WEB CLEANUP ERROR] {e}"
            )

    await stop_keep_alive(application)
    await stop_salary_scheduler(application)

async def error_handler(
    update,
    context,
):
    print(
        "[BOT ERROR]",
        context.error,
    )

async def admin_test_purchase_menu(update, context):
    """Показывает товары для безопасной имитации покупки (только чтение)."""
    query = update.callback_query
    user = query.from_user if query else update.effective_user
    if not user or not is_admin(user.id):
        if query:
            await safe_query_answer(query, "⛔ Нет доступа.", show_alert=True)
        elif update.effective_message:
            await update.effective_message.reply_text("⛔ Нет доступа.")
        return

    try:
        products = await asyncio.wait_for(
            asyncio.to_thread(
                db_select,
                "products",
                order_by="id",
                ascending=False,
                limit=10,
            ),
            timeout=15,
        )
    except Exception as exc:
        products = None
        error_text = f"{type(exc).__name__}: {str(exc)[:160]}"

    if products is None:
        text = "🧪 Тестовая покупка\n\n❌ Не удалось получить список товаров.\n" + error_text
        buttons = [[InlineKeyboardButton("⬅️ К диагностике", callback_data="admin_diagnostics")]]
    elif not products:
        text = "🧪 Тестовая покупка\n\nВ каталоге пока нет товаров для проверки."
        buttons = [[InlineKeyboardButton("⬅️ К диагностике", callback_data="admin_diagnostics")]]
    else:
        text = (
            "🧪 Тестовая покупка — безопасный режим\n\n"
            "Выбери товар. Бот проверит профиль покупателя, цену, баланс и магазин.\n"
            "Реальный заказ не создаётся, VXC не списываются."
        )
        buttons = []
        for product in products:
            try:
                product_id = int(product.get("id"))
                price = int(product.get("price", 0) or 0)
            except (TypeError, ValueError):
                continue
            name = str(product.get("name") or "Товар")[:35]
            buttons.append([InlineKeyboardButton(
                f"📦 {name} · {price} VXC",
                callback_data=f"admin_test_purchase_product_{product_id}",
            )])
        buttons.append([InlineKeyboardButton("⬅️ К диагностике", callback_data="admin_diagnostics")])

    markup = InlineKeyboardMarkup(buttons)
    if query:
        await query.edit_message_text(text[:4000], reply_markup=markup)
        await safe_query_answer(query)
    elif update.effective_message:
        await update.effective_message.reply_text(text[:4000], reply_markup=markup)


async def admin_test_purchase_run(update, context, product_id):
    """Read-only dry-run: проверяет условия покупки, не вызывая checkout RPC."""
    query = update.callback_query
    user_id = query.from_user.id
    if not is_admin(user_id):
        await safe_query_answer(query, "⛔ Нет доступа.", show_alert=True)
        return

    try:
        product_id = int(product_id)
        buyer, product = await asyncio.gather(
            asyncio.to_thread(get_user, user_id),
            asyncio.to_thread(get_product, product_id),
        )
        store = None
        if product and product.get("store_id"):
            store = await asyncio.to_thread(get_store, product.get("store_id"))
    except Exception as exc:
        await query.edit_message_text(
            "🧪 Тестовая покупка\n\n"
            f"❌ Ошибка проверки: {type(exc).__name__}: {str(exc)[:180]}",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ К товарам", callback_data="admin_test_purchase")]]),
        )
        await safe_query_answer(query)
        return

    checks = []
    passed = True
    if buyer:
        checks.append("✅ Профиль покупателя найден")
    else:
        checks.append("❌ Профиль покупателя не найден")
        passed = False

    if product:
        checks.append(f"✅ Товар найден: {product_title(product)}")
    else:
        checks.append("❌ Товар не найден")
        passed = False

    price = None
    if product:
        try:
            price = int(product.get("price", 0) or 0)
            if price < 0:
                raise ValueError("negative price")
            checks.append(f"✅ Цена корректна: {price} VXC")
        except (TypeError, ValueError):
            checks.append("❌ Некорректная цена товара")
            passed = False

    if buyer and price is not None:
        try:
            balance = int(buyer.get("balance", 0) or 0)
        except (TypeError, ValueError):
            balance = -1
        if balance >= price:
            checks.append(f"✅ Баланса достаточно: {balance} VXC")
        else:
            checks.append(f"❌ Недостаточно средств: баланс {balance} VXC, нужно {price} VXC")
            passed = False

    if product:
        if product.get("store_id") and store:
            if store_is_open(store):
                checks.append("✅ Магазин найден и открыт")
            else:
                checks.append("ℹ️ Магазин найден, но закрыт: реальный заказ должен попасть в очередь")
        else:
            checks.append("❌ Магазин товара не найден")
            passed = False

    result_label = "✅ ИМИТАЦИЯ ПРОЙДЕНА" if passed else "⚠️ ИМИТАЦИЯ НЕ ПРОЙДЕНА"
    text = (
        "🧪 Результат тестовой покупки\n\n"
        f"{result_label}\n\n"
        + "\n".join(checks)
        + "\n\nℹ️ Это только проверка условий. Функция checkout_vxc не вызывалась.\n"
        "💰 Баланс, товары, корзина и заказы не изменялись."
    )
    await query.edit_message_text(
        text[:4000],
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🔁 Проверить другой товар", callback_data="admin_test_purchase")],
            [InlineKeyboardButton("⬅️ К диагностике", callback_data="admin_diagnostics")],
        ]),
    )
    await safe_query_answer(query)


async def diagnostics_command(update, context):
    """Read-only health check; available only to admins."""
    user = update.effective_user
    if not user or not is_admin(user.id):
        if update.message:
            await update.message.reply_text("⛔ Нет доступа.")
        return

    started = datetime.now(timezone.utc)
    report = [f"🩺 VexMart diagnostics — {VERSION}", f"Время UTC: {started.strftime('%Y-%m-%d %H:%M:%S')}"]

    try:
        me = await asyncio.wait_for(context.bot.get_me(), timeout=12)
        report.append(f"✅ Telegram API: доступен (@{me.username or 'без username'})")
    except Exception as exc:
        report.append(f"❌ Telegram API: {type(exc).__name__}: {str(exc)[:180]}")

    try:
        def _check_supabase():
            return supabase.table("users").select("id").limit(1).execute()
        result = await asyncio.wait_for(asyncio.to_thread(_check_supabase), timeout=15)
        report.append(f"✅ Supabase: ответ получен (тестовая выборка: {len(result.data or [])} строк)")
    except Exception as exc:
        report.append(f"❌ Supabase: {type(exc).__name__}: {str(exc)[:180]}")

    report.append(f"🐍 Python: {__import__('sys').version.split()[0]}")
    render_detected = bool(os.getenv("RENDER") or os.getenv("RENDER_SERVICE_ID"))
    report.append("☁️ Render: окружение обнаружено" if render_detected else "☁️ Render: признак окружения не найден")
    last_callback = context.application.bot_data.get("last_callback_duration_ms")
    report.append(f"⏱ Последняя обработка кнопки: {last_callback} мс" if last_callback is not None else "⏱ Время обработки кнопок: пока нет замеров")
    report.append("ℹ️ Проверка только читает данные; баланс, товары и заказы не изменяются.")
    report.append("ℹ️ Тестовая покупка доступна отдельно в безопасном режиме: без списания VXC и создания заказа.")
    text = "\n".join(report)
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🧪 Тестовая покупка", callback_data="admin_test_purchase")],
        [InlineKeyboardButton("⬅️ Назад", callback_data="admin")],
    ])
    if update.message:
        await update.message.reply_text(text[:4000], reply_markup=keyboard)
    elif update.callback_query:
        await update.callback_query.edit_message_text(text[:4000], reply_markup=keyboard)
        await safe_query_answer(update.callback_query)

async def callback_router(update, context):
    """Measure callback handling time without changing routing behavior."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        return await _callback_router_impl(update, context)
    finally:
        elapsed_ms = round((loop.time() - started) * 1000, 1)
        context.application.bot_data["last_callback_duration_ms"] = elapsed_ms
        if elapsed_ms >= 3000:
            print(f"[SLOW CALLBACK] {elapsed_ms} ms", flush=True)

async def _callback_router_impl(
    update,
    context,
):
    query = update.callback_query
    data = query.data or ""
    print(f"[CALLBACK RECEIVED] user={query.from_user.id}, data={data}", flush=True)

    try:

        if data == "admin_diagnostics":
            await diagnostics_command(update, context)
            return

        if data == "admin_test_purchase":
            await admin_test_purchase_menu(update, context)
            return

        if data.startswith("admin_test_purchase_product_"):
            await admin_test_purchase_run(
                update,
                context,
                data.rsplit("_", 1)[1],
            )
            return

        # ----------------------------
        # DAILY BONUS
        # ----------------------------

        if data == "daily_bonus":
            await claim_daily_bonus(
                update,
                context,
            )
            return

        if data == "achievements":
            await show_achievements(
                update,
                context,
            )
            return

        if data == "favorites":
            await show_favorites(update, context)
            return

        if data.startswith("favorite_toggle_"):
            await toggle_favorite(update, context, int(data.rsplit("_", 1)[1]))
            return

        if data.startswith("ask_seller_"):
            await ask_seller_start(update, context, int(data.rsplit("_", 1)[1]))
            return

        if data == "seller_questions":
            await show_seller_questions(update, context)
            return

        if data.startswith("answer_question_"):
            await answer_seller_question_start(update, context, int(data.rsplit("_", 1)[1]))
            return

        if data == "transfer_vxc":
            await start_vxc_transfer(update, context)
            return

        if data.startswith("buyer_order_"):
            await buyer_order_details(update, context, int(data.rsplit("_", 1)[1]))
            return

        if data.startswith("buyer_cancel_order_"):
            await buyer_cancel_order(update, context, int(data.rsplit("_", 1)[1]))
            return

        if data.startswith("buyer_confirm_order_"):
            await buyer_confirm_order(update, context, int(data.rsplit("_", 1)[1]))
            return

        if data.startswith("repeat_order_"):
            await repeat_order(update, context, int(data.rsplit("_", 1)[1]))
            return

        if data == "checkout_cart":
            await checkout_cart(update, context)
            return

        if data == "categories":
            await show_categories(update, context)
            return

        if data.startswith("category_"):
            await show_category_products(
                update,
                context,
                int(data.split("_")[-1]),
            )
            return

        if data == "smart_search":
            await smart_search_start(update, context)
            return

        if data == "store_map":
            await show_store_map(update, context)
            return

        if data == "edit_product_category":
            await safe_query_answer(query)
            return

        if data.startswith("edit_product_category_"):
            await choose_product_category(
                update,
                context,
                int(data.split("_")[-1]),
            )
            return

        if data.startswith("set_product_category_"):
            parts = data.split("_")
            await set_product_category(
                update,
                context,
                int(parts[3]),
                int(parts[4]),
            )
            return

        if data == "create_store":
            await create_store_start(update, context)
            return

        if data.startswith("leaderboard_"):
            await show_leaderboard(
                update,
                context,
                data[len("leaderboard_"):],
            )
            return

        if data.startswith("claim_task_"):
            await claim_task(
                update,
                context,
                int(data.split("_")[-1]),
            )
            return

        if data.startswith("open_store_"):
            await open_store(
                update,
                context,
                int(data.split("_")[-1]),
            )
            return

        if data.startswith("close_store_"):
            await close_store(
                update,
                context,
                int(data.split("_")[-1]),
            )
            return

        if data == "noop":
            await safe_query_answer(query)
            return

        # ----------------------------
        # STORE EDIT / DELETE
        # ----------------------------

        if data == "edit_store":
            await edit_store_menu(
                update,
                context,
            )
            return

        if data == "delete_store":
            await delete_store_confirm(
                update,
                context,
            )
            return

        if data.startswith(
            "delete_store_yes_"
        ):
            store_id = int(
                data.split("_")[-1]
            )

            await delete_store(
                update,
                context,
                store_id,
            )
            return

        if data.startswith(
            "edit_store_field_"
        ):
            parts = data.split("_")
            store_id = int(parts[3])
            field = parts[4]

            await edit_store_field(
                update,
                context,
                store_id,
                field,
            )
            return

        # ----------------------------
        # PRODUCT EDIT / DELETE
        # ----------------------------

        if data.startswith(
            "edit_product_field_"
        ):
            parts = data.split("_")
            product_id = int(parts[3])
            field = parts[4]

            await edit_product_field(
                update,
                context,
                product_id,
                field,
            )
            return

        if data.startswith(
            "edit_product_"
        ):
            product_id = int(
                data.split("_")[-1]
            )

            await edit_product_menu(
                update,
                context,
                product_id,
            )
            return

        if data.startswith(
            "delete_product_"
        ):
            product_id = int(
                data.split("_")[-1]
            )

            await delete_product_confirm(
                update,
                context,
                product_id,
            )
            return

        if data.startswith(
            "delete_product_yes_"
        ):
            product_id = int(
                data.split("_")[-1]
            )

            await delete_product(
                update,
                context,
                product_id,
            )
            return

        # ----------------------------
        # STORE RATINGS
        # ----------------------------

        if data.startswith(
            "rate_store_"
        ):
            store_id = int(
                data.split("_")[-1]
            )

            await rate_store_menu(
                update,
                context,
                store_id,
            )
            return

        if data.startswith(
            "set_store_rating_"
        ):
            parts = data.split("_")
            store_id = int(parts[3])
            rating = int(parts[4])

            await set_store_rating(
                update,
                context,
                store_id,
                rating,
            )
            return

        # ----------------------------
        # PRODUCT REVIEWS
        # ----------------------------

        if data.startswith(
            "review_product_"
        ):
            product_id = int(
                data.split("_")[-1]
            )

            await review_product_menu(
                update,
                context,
                product_id,
            )
            return

        if data.startswith(
            "set_product_rating_"
        ):
            parts = data.split("_")
            product_id = int(parts[3])
            rating = int(parts[4])

            await set_product_rating(
                update,
                context,
                product_id,
                rating,
            )
            return

        if data.startswith(
            "write_review_"
        ):
            product_id = int(
                data.split("_")[-1]
            )

            await write_review(
                update,
                context,
                product_id,
            )
            return

        # ----------------------------
        # REQUESTS
        # ----------------------------

        if data.startswith(
            "approve_request_"
        ):
            request_id = int(
                data.split("_")[-1]
            )

            await approve_request(
                update,
                context,
                request_id,
            )
            return

        if data.startswith(
            "reject_request_"
        ):
            request_id = int(
                data.split("_")[-1]
            )

            await reject_request(
                update,
                context,
                request_id,
            )
            return

        if data.startswith(
            "approve_invite_"
        ):
            request_id = int(
                data.split("_")[-1]
            )

            await approve_invite(
                update,
                context,
                request_id,
            )
            return

        if data.startswith(
            "reject_invite_"
        ):
            request_id = int(
                data.split("_")[-1]
            )

            await reject_invite(
                update,
                context,
                request_id,
            )
            return

        # ----------------------------
        # JOIN STORE
        # ----------------------------

        if data.startswith(
            "join_store_"
        ):
            store_id = int(
                data.split("_")[-1]
            )

            await join_store(
                update,
                context,
                store_id,
            )
            return

        # ----------------------------
        # SELLER ORDERS
        # ----------------------------

        if data.startswith(
            "seller_order_"
        ):
            order_id = int(
                data.split("_")[-1]
            )

            await seller_order_details(
                update,
                context,
                order_id,
            )
            return

        if data.startswith(
            "accept_order_"
        ):
            order_id = int(
                data.split("_")[-1]
            )

            await accept_order(
                update,
                context,
                order_id,
            )
            return

        if data.startswith(
            "cancel_order_"
        ):
            order_id = int(
                data.split("_")[-1]
            )

            await cancel_order(
                update,
                context,
                order_id,
            )
            return

        if data.startswith(
            "complete_order_"
        ):
            order_id = int(
                data.split("_")[-1]
            )

            await complete_order(
                update,
                context,
                order_id,
            )
            return

        # ----------------------------
        # STORE SELLERS
        # ----------------------------

        if data.startswith(
            "store_sellers_"
        ):
            store_id = int(
                data.split("_")[-1]
            )

            await store_sellers(
                update,
                context,
                store_id,
            )
            return

        # ----------------------------
        # PRODUCTS
        # ----------------------------

        if data.startswith(
            "addcart_"
        ):
            product_id = int(
                data.split("_")[-1]
            )

            await add_to_cart(
                update,
                context,
                product_id,
            )
            return

        if data.startswith(
            "buy_"
        ):
            product_id = int(
                data.split("_")[-1]
            )

            await buy_product(
                update,
                context,
                product_id,
            )
            return

        if data.startswith(
            "product_"
        ):
            product_id = int(
                data.split("_")[-1]
            )

            await show_product(
                update,
                context,
                product_id,
            )
            return

        # ----------------------------
        # STORE STATS
        # ----------------------------

        # Обрабатываем раньше общего префикса store_,
        # иначе store_stats воспринимается как ID магазина.
        if data == "store_stats":
            await store_stats(update, context)
            return

        # ----------------------------
        # STORES
        # ----------------------------

        if data.startswith(
            "store_"
        ):
            suffix = data[
                len("store_"):
            ]

            if not suffix.isdigit():
                await safe_query_answer(
                    query,
                    "⚠️ Старая кнопка больше не действует.",
                )
                return

            store_id = int(suffix)

            await show_store(
                update,
                context,
                store_id,
            )
            return

        # ----------------------------
        # ADMIN
        # ----------------------------

        if data == "admin":
            await admin_panel(
                update,
                context,
            )
            return
        if data == "salary_menu":
            await salary_menu(update, context); return
        if data == "salary_history":
            await salary_history(update, context); return
        if data == "salary_plans":
            await salary_plans(update, context); return
        if data.startswith("salary_user_"):
            await salary_begin_amount(update, context, int(data.rsplit("_",1)[1])); return
        if data.startswith("salary_toggle_"):
            await salary_toggle(update, context, int(data.rsplit("_",1)[1])); return
        if data.startswith("salary_edit_"):
            if not is_superadmin(query.from_user.id):
                await safe_query_answer(query,"Нет доступа.",show_alert=True); return
            plan_id=int(data.rsplit("_",1)[1])
            if not await asyncio.to_thread(db_select, 'salary_plans', filters_dict={'id': plan_id}, limit=1):
                await safe_query_answer(query,"План не найден.",show_alert=True); return
            context.user_data["salary_edit_plan_id"]=plan_id
            await query.edit_message_text(f"Введи новую сумму VXC для плана #{plan_id} (1–1 000 000):")
            await safe_query_answer(query); return
        if data.startswith("salary_cancel_"):
            if not is_superadmin(query.from_user.id):
                await safe_query_answer(query,"Нет доступа.",show_alert=True); return
            plan_id=int(data.rsplit("_",1)[1])
            await asyncio.to_thread(db_delete, 'salary_plans', {'id': plan_id})
            await salary_plans(update,context); return
        if data in {"salary_once", "salary_repeat"}:
            if not is_superadmin(query.from_user.id):
                await safe_query_answer(query, "Нет доступа.", show_alert=True); return
            draft=context.user_data.get("salary_draft")
            if not draft:
                await safe_query_answer(query, "Сессия истекла. Начни заново.", show_alert=True); return
            if data == "salary_once":
                target_id=int(draft["recipient_id"]); amount=int(draft["amount"])
                target=await asyncio.to_thread(get_user, target_id)
                if not target or not await asyncio.to_thread(add_balance, target_id, amount):
                    await safe_query_answer(query,"Не удалось начислить зарплату.",show_alert=True); return
                await asyncio.to_thread(db_insert, 'salary_payments', {'recipient_id': target_id, 'amount': amount, 'created_by': query.from_user.id, 'payment_type': 'manual'})
                context.user_data.pop("salary_draft",None)
                await query.edit_message_text(f"✅ Начислено {amount} VXC администратору {target_id}. Баланс не списывался ни у кого.",reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ К зарплате",callback_data="salary_menu")]]))
                await notify_user(context.bot,target_id,f"💰 Тебе начислена зарплата: +{amount} VXC.")
                await notify_user(context.bot,SUPERADMIN_ID,f"✅ Ты начислил зарплату {amount} VXC администратору {target_id}.")
                await safe_query_answer(query); return
            draft["stage"]="period"
            await query.edit_message_text("Выбери период:",reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Ежедневно",callback_data="salary_period_daily")],[InlineKeyboardButton("Еженедельно",callback_data="salary_period_weekly")],[InlineKeyboardButton("Ежемесячно",callback_data="salary_period_monthly")]]))
            await safe_query_answer(query); return
        if data.startswith("salary_period_"):
            if not is_superadmin(query.from_user.id):
                await safe_query_answer(query,"Нет доступа.",show_alert=True); return
            draft=context.user_data.get("salary_draft")
            if not draft:
                await safe_query_answer(query,"Сессия истекла.",show_alert=True); return
            period=data.rsplit("_",1)[1]; draft["period"]=period; draft["stage"]="count"
            await query.edit_message_text("Сколько выплат в каждом периоде? Введи число от 1 до 10.")
            await safe_query_answer(query); return

        if data == "admin_stats":
            await admin_stats(update, context)
            return

        if data == "admin_categories":
            await admin_categories(update, context)
            return

        if data == "admin_users":
            await admin_users(
                update,
                context,
            )
            return

        if data == "admin_stores":
            await admin_stores(
                update,
                context,
            )
            return

        if data == "admin_products":
            await admin_products(
                update,
                context,
            )
            return

        if data == "admin_orders":
            await admin_orders(
                update,
                context,
            )
            return

        # ----------------------------
        # MENUS
        # ----------------------------

        if data == "back_menu":
            await back_menu(
                update,
                context,
            )
            return

        if data == "seller_menu":
            await show_seller_menu(
                update,
                context,
            )
            return

        if data == "stores":
            await show_stores(
                update,
                context,
            )
            return

        if data == "nearby_stores":
            await nearby_stores(
                update,
                context,
            )
            return

        if data == "profile":
            await show_profile(
                update,
                context,
            )
            return

        if data == "cart":
            await show_cart(
                update,
                context,
            )
            return

        if data == "clear_cart":
            await clear_cart(
                update,
                context,
            )
            return

        if data == "buyer_orders":
            await buyer_orders(
                update,
                context,
            )
            return

        if data == "seller_orders":
            await seller_orders(
                update,
                context,
            )
            return

        if data == "tasks":
            await show_tasks(
                update,
                context,
            )
            return

        if data == "my_store":
            await my_store(
                update,
                context,
            )
            return

        if data == "my_products":
            await my_products(
                update,
                context,
            )
            return

        if data == "add_seller":
            await add_seller(
                update,
                context,
            )
            return

        if data == "seller_requests":
            await show_seller_requests(
                update,
                context,
            )
            return

        if data == "become_seller":
            await become_seller(
                update,
                context,
            )
            return

        if data == "switch_buyer":
            await switch_buyer(
                update,
                context,
            )
            return

        # ----------------------------
        # UNKNOWN
        # ----------------------------

        await safe_query_answer(
            query,
            "Неизвестная команда.",
        )

    except Exception as e:
        print(
            f"[CALLBACK ERROR] {data}: {e}"
        )

        await safe_query_answer(
            query,
            "⚠️ Произошла ошибка.",
        )

async def text_handler(
    update,
    context,
):
    edit_plan_id=context.user_data.get("salary_edit_plan_id")
    if edit_plan_id is not None:
        if not is_superadmin(update.effective_user.id):
            context.user_data.pop("salary_edit_plan_id",None); return
        try: new_amount=int((update.message.text or "").strip())
        except ValueError: new_amount=0
        if not 1 <= new_amount <= 1_000_000:
            await update.message.reply_text("Введи целое число от 1 до 1 000 000 VXC."); return
        await asyncio.to_thread(db_update, 'salary_plans', {'amount': new_amount}, {'id': edit_plan_id})
        context.user_data.pop("salary_edit_plan_id",None)
        await update.message.reply_text(f"✅ Сумма выплат в плане #{edit_plan_id} изменена на {new_amount} VXC.")
        return
    if await process_vxc_transfer_text(update, context):
        return
    if await process_seller_question_text(update, context):
        return
    if await process_seller_question_reply(update, context):
        return
    if await process_salary_text(update, context):
        return
    draft=context.user_data.get("salary_draft")
    if draft and draft.get("stage") == "count":
        try: count=int((update.message.text or "").strip())
        except ValueError: count=0
        if not 1 <= count <= 10:
            await update.message.reply_text("Введи число от 1 до 10."); return
        draft["count"]=count; draft["stage"]="schedule"
        period=draft["period"]
        example="09:00\n18:30" if period=="daily" else ("пн 09:00\nпт 18:00" if period=="weekly" else "1\n15")
        description="Время HH:MM, каждая выплата отдельной строкой." if period=="daily" else ("День недели и время (пн/вт/ср/чт/пт/сб/вс HH:MM)." if period=="weekly" else "Только число месяца 1–31, без времени. Несуществующий день месяца пропускается.")
        await update.message.reply_text(f"Теперь отправь {count} строк(и). {description}\nПример:\n{example}")
        return
    if await process_smart_search(update, context):
        return

    if await process_create_store(
        update,
        context,
    ):
        return

    if await process_seller_username(
        update,
        context,
    ):
        return

    if await process_store_edit(
        update,
        context,
    ):
        return

    if await process_product_edit(
        update,
        context,
    ):
        return

    if await process_review(
        update,
        context,
    ):
        return

    if context.user_data.get(
        "awaiting_location"
    ):
        return

    # ========================================================
    # EASTER EGGS — exact message match, case-insensitive
    # Images are stored in the project's root directory.
    # ========================================================
    easter_eggs = {
        "человек": "IMG_20261031_171705.jpg",
        "песня": "i (14).jpeg",
        "авиасейлс": "a6a456o5tgt30yrnjnp72hpjbjz8pxsx.png",
    }

    easter_egg_file = easter_eggs.get(
        (update.message.text or "").strip().casefold()
    )

    if easter_egg_file:
        image_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            easter_egg_file,
        )

        try:
            with open(image_path, "rb") as image:
                await update.message.reply_photo(photo=image)
        except FileNotFoundError:
            print(f"[EASTER EGG ERROR] Image not found: {image_path}")
            await update.message.reply_text(
                "🥚 Эта пасхалка временно недоступна."
            )
        except Exception as e:
            print(f"[EASTER EGG ERROR] {e}")
            await update.message.reply_text(
                "Не получилось отправить пасхалку. Попробуй ещё раз."
            )
        return

    await update.message.reply_text(
        "Используй кнопки меню 👇",
        reply_markup=buyer_menu(
            update.effective_user.id
        ),
    )

async def location_handler(
    update,
    context,
):
    await receive_location(
        update,
        context,
    )

async def telegram_keep_alive(application):
    """
    Периодически обращаемся к Telegram API, чтобы поддерживать
    активную сессию бота и не допускать ситуации, когда после
    длительного простоя inline-кнопки начинают вести себя так,
    будто бот больше не отвечает.

    Интервал специально меньше 30 минут.
    """
    while True:
        try:
            await application.bot.get_me()
            print("[KEEP-ALIVE] Telegram connection refreshed")
        except Exception as e:
            print(f"[KEEP-ALIVE ERROR] {e}")

        await asyncio.sleep(5 * 60)

async def start_keep_alive(application):
    task = asyncio.create_task(
        telegram_keep_alive(application)
    )
    application.bot_data["keep_alive_task"] = task

async def stop_keep_alive(application):
    task = application.bot_data.get("keep_alive_task")

    if task:
        task.cancel()

        try:
            await task
        except asyncio.CancelledError:
            pass

AUTH_SESSION_DAYS = 30

AUTH_CHALLENGE_MINUTES = 5

AUTH_RATE_WINDOW_SECONDS = 600

AUTH_RATE_MAX_ATTEMPTS = 10

_auth_attempts = defaultdict(deque)

def _utc_now():
    return datetime.now(timezone.utc)

def _iso_utc(value):
    return value.isoformat()

def _parse_datetime(value):
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if result.tzinfo is None:
            result = result.replace(tzinfo=timezone.utc)
        return result
    except (TypeError, ValueError):
        return None

def _sha256(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()

def _hash_password(password, salt=None):
    salt_bytes = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt_bytes,
        n=16384,
        r=8,
        p=1,
        dklen=64,
    )
    return f"scrypt$16384$8$1${salt_bytes.hex()}${digest.hex()}"

def _verify_password(password, stored):
    try:
        algorithm, n, r, p_value, salt_hex, digest_hex = stored.split("$", 5)
        if algorithm != "scrypt":
            return False
        calculated = hashlib.scrypt(
            password.encode("utf-8"),
            salt=bytes.fromhex(salt_hex),
            n=int(n),
            r=int(r),
            p=int(p_value),
            dklen=len(bytes.fromhex(digest_hex)),
        )
        return hmac.compare_digest(calculated.hex(), digest_hex)
    except (ValueError, TypeError, MemoryError):
        return False

def _normalise_username(username):
    return str(username or "").strip().casefold()

def _valid_username(username):
    if not isinstance(username, str):
        return False
    username = username.strip()
    return (
        3 <= len(username) <= 24
        and all(ch.isalnum() or ch in "_.-" for ch in username)
    )

def _auth_rate_limited(request, action):
    now = _utc_now().timestamp()
    ip = request.remote or "unknown"
    key = f"{ip}:{action}"
    attempts = _auth_attempts[key]
    while attempts and now - attempts[0] > AUTH_RATE_WINDOW_SECONDS:
        attempts.popleft()
    if len(attempts) >= AUTH_RATE_MAX_ATTEMPTS:
        return True
    attempts.append(now)
    return False

def _bearer_token(request):
    value = request.headers.get("Authorization", "")
    if not value.lower().startswith("bearer "):
        return None
    token = value[7:].strip()
    return token if 20 <= len(token) <= 256 else None

def _get_account_for_token(token):
    sessions = db_select(
        "app_sessions",
        filters_dict={"token_hash": _sha256(token)},
        limit=1,
    )
    if not sessions:
        return None
    session = sessions[0]
    expires = _parse_datetime(session.get("expires_at"))
    if session.get("revoked_at") or not expires or expires <= _utc_now():
        return None
    accounts = db_select(
        "app_accounts",
        filters_dict={"id": session.get("account_id")},
        limit=1,
    )
    return accounts[0] if accounts else None

def _create_app_session(account_id):
    token = secrets.token_urlsafe(40)
    created = db_insert("app_sessions", {
        "account_id": account_id,
        "token_hash": _sha256(token),
        "expires_at": _iso_utc(_utc_now() + timedelta(days=AUTH_SESSION_DAYS)),
    })
    return token if created else None

async def _read_json_object(request):
    try:
        value = await request.json()
    except Exception:
        return None
    return value if isinstance(value, dict) else None

async def api_auth_register(request):
    if _auth_rate_limited(request, "register"):
        return web.json_response(
            {"ok": False, "error": "too_many_attempts"},
            status=429,
        )

    data = await _read_json_object(request)
    if not data:
        return web.json_response({"ok": False, "error": "invalid_json"}, status=400)

    username = str(data.get("username") or "").strip()
    password = data.get("password")
    if not _valid_username(username):
        return web.json_response({
            "ok": False,
            "error": "invalid_username",
            "message": "Логин должен содержать 3–24 буквы, цифры, точку, дефис или подчёркивание.",
        }, status=400)
    if not isinstance(password, str) or not 8 <= len(password) <= 128:
        return web.json_response({
            "ok": False,
            "error": "invalid_password",
            "message": "Пароль должен содержать от 8 до 128 символов.",
        }, status=400)

    normalized = _normalise_username(username)
    existing = await asyncio.to_thread(
        db_select, "app_accounts", "id", {"username_normalized": normalized}, 1
    )
    if existing:
        return web.json_response({"ok": False, "error": "username_taken"}, status=409)

    created = await asyncio.to_thread(
        db_insert,
        "app_accounts",
        {
            "username": username,
            "username_normalized": normalized,
            "password_hash": _hash_password(password),
        },
    )
    if not created:
        # A unique constraint also protects against simultaneous registrations.
        return web.json_response({"ok": False, "error": "registration_failed"}, status=409)

    account = created[0]
    token = await asyncio.to_thread(_create_app_session, account["id"])
    if not token:
        return web.json_response({"ok": False, "error": "session_creation_failed"}, status=500)

    return web.json_response({
        "ok": True,
        "token": token,
        "expires_in": AUTH_SESSION_DAYS * 24 * 60 * 60,
        "account": {
            "id": account["id"],
            "username": account["username"],
            "telegram_linked": bool(account.get("telegram_user_id")),
        },
    }, status=201)

def main():
    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(
            start_web_server
        )
        .post_shutdown(
            stop_web_server
        )
        .build()
    )

    application.add_handler(
        CommandHandler(
            "start",
            start,
        )
    )

    application.add_handler(
        CommandHandler(
            "salary",
            salary_command,
        )
    )
    application.add_handler(CommandHandler("diagnostics", diagnostics_command))

    application.add_handler(
        CallbackQueryHandler(
            callback_router,
        )
    )

    application.add_handler(
        MessageHandler(
            filters.LOCATION,
            location_handler,
        )
    )

    application.add_handler(
        MessageHandler(
            filters.TEXT
            & ~filters.COMMAND,
            text_handler,
        )
    )

    application.add_error_handler(
        error_handler
    )

    print(
        f"🚀 VexMart {VERSION} starting..."
    )

    application.run_polling(
        drop_pending_updates=True
    )

if __name__ == "__main__":
    main()
