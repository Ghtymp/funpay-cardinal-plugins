"""
Steam Rent 2.0: автоаренда Steam-аккаунтов для FunPay Cardinal с управлением кнопками.

Открой меню командой /rentSTEAM в Telegram-боте Cardinal.

GitHub: https://github.com/Ghtymp/funpay-cardinal-plugins
Telegram-канал: https://t.me/cardinalpluginforfunpay

Меню:
  🎮 Аренды      активные аренды: продлить, написать покупателю, завершить, Guard-код
  👥 Аккаунты    добавление (maFile файлом или shared_secret), редактирование, удаление
  📊 Статистика  доход, число аренд, средний чек, топ игр, график за 14 дней
  ⚙️ Настройки   пауза автовыдачи, таймеры, шаблоны сообщений покупателю, чёрный список

Для покупателя в чате заказа: !код, !время, !help.

Срок аренды берётся из названия лота ("3 часа", "1 сутки"), умножается на количество в заказе.
Аккаунт подбирается по ключевому слову игры, которое должно встречаться в названии лота.

ВАЖНО: файл storage/plugins/steam_rent.json содержит пароли и shared_secret.
Никогда не публикуй его и добавь storage/ в .gitignore.
"""

from __future__ import annotations

import base64
import copy
import datetime
import hashlib
import hmac
import html
import json
import logging
import os
import re
import struct
import threading
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cardinal import Cardinal

from FunPayAPI.updater.events import NewMessageEvent, NewOrderEvent
from telebot import types as tt
from telebot.apihelper import ApiTelegramException

NAME = "Steam Rent"
VERSION = "2.0.0"
DESCRIPTION = "Автоаренда Steam-аккаунтов: выдача, Steam Guard коды, таймеры, кнопочное меню в Telegram (/rentSTEAM)."
CREDITS = "@cardinalpluginforfunpay | github.com/Ghtymp/funpay-cardinal-plugins"
UUID = "7c1e5b3a-2f4d-4e8a-9b6c-3d5a1f0e8c42"
SETTINGS_PAGE = False

GITHUB_URL = "https://github.com/Ghtymp/funpay-cardinal-plugins"
CHANNEL_URL = "https://t.me/cardinalpluginforfunpay"
CHANNEL_NAME = "@cardinalpluginforfunpay"

LOGGER_PREFIX = "[STEAM RENT]"
logger = logging.getLogger("FPC.steam_rent")

DATA_PATH = os.path.join("storage", "plugins", "steam_rent.json")
CHECK_INTERVAL_SEC = 30
PAGE_SIZE = 6
HISTORY_LIMIT = 5000
WARN_OPTIONS = [5, 10, 15, 30]
COOLDOWN_OPTIONS = [10, 20, 30, 60]

DEFAULT_TEMPLATES = {
    "rent": ("Спасибо за покупку! Ваш аккаунт:\nЛогин: {login}\nПароль: {password}\nСрок аренды: {left}\n\n"
             "Команды:\n!код: актуальный Steam Guard код\n!время: сколько осталось аренды\n\n"
             "Пожалуйста, не меняйте пароль и данные аккаунта."),
    "extend": "Аренда продлена! Осталось: {left}\nЛогин: {login}\nПароль: {password}",
    "warn": "Аренда закончится через {left}. Чтобы продлить, оформите новый заказ на этот же лот.",
    "expire": "Время аренды истекло. Спасибо, что выбрали нас! Если всё понравилось, оставьте, пожалуйста, отзыв к заказу.",
    "nofree": "К сожалению, свободных аккаунтов сейчас нет. Администратор свяжется с вами или оформит возврат средств.",
    "paused": "Автовыдача временно приостановлена. Администратор выдаст аккаунт вручную в ближайшее время.",
}
TEMPLATE_TITLES = {
    "rent": "Выдача аккаунта",
    "extend": "Продление аренды",
    "warn": "Скоро конец аренды",
    "expire": "Аренда завершена",
    "nofree": "Нет свободных аккаунтов",
    "paused": "Автовыдача на паузе",
}
TEMPLATE_VARS = "{login} {password} {left} {game} {hours}"

DEFAULT_SETTINGS = {"paused": False, "warn_min": 10, "code_cooldown": 20, "templates": {}}

_lock = threading.RLock()
_last_code_request: dict[int, float] = {}
_prompts: dict[int, int] = {}
_watcher_started = False
_C: Cardinal | None = None
_BOT = None


# ───────────────────────── хранилище ─────────────────────────

def _load() -> dict:
    with _lock:
        data = {}
        if os.path.exists(DATA_PATH):
            try:
                with open(DATA_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, json.JSONDecodeError):
                logger.error(f"{LOGGER_PREFIX} Не удалось прочитать {DATA_PATH}", exc_info=True)
        changed = False
        for key, default in (("accounts", []), ("banned", []), ("history", []), ("settings", {})):
            if key not in data:
                data[key] = default
                changed = True
        for k, v in DEFAULT_SETTINGS.items():
            if k not in data["settings"]:
                data["settings"][k] = copy.deepcopy(v)
                changed = True
        next_id = max([a.get("id", 0) for a in data["accounts"]] or [0])
        for a in data["accounts"]:
            if not a.get("id"):
                next_id += 1
                a["id"] = next_id
                changed = True
        if changed and (data["accounts"] or os.path.exists(DATA_PATH)):
            _save(data)
        return data


def _save(data: dict) -> None:
    with _lock:
        os.makedirs(os.path.dirname(DATA_PATH), exist_ok=True)
        tmp = DATA_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, DATA_PATH)


def _find(data: dict, acc_id: int) -> dict | None:
    return next((a for a in data["accounts"] if a.get("id") == acc_id), None)


# ───────────────────────── Steam Guard ─────────────────────────

def steam_guard_code(shared_secret: str, timestamp: float | None = None) -> str:
    """5-символьный Steam Guard код из shared_secret (maFile)."""
    t = int((timestamp if timestamp is not None else time.time()) // 30)
    key = base64.b64decode(shared_secret)
    digest = hmac.new(key, struct.pack(">Q", t), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    alphabet = "23456789BCDFGHJKMNPQRTVWXY"
    code = ""
    for _ in range(5):
        code += alphabet[value % len(alphabet)]
        value //= len(alphabet)
    return code


# ───────────────────────── утилиты ─────────────────────────

def esc(x) -> str:
    return html.escape(str(x), quote=False)


def _fmt_left(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h} ч {m} мин"
    if m:
        return f"{m} мин {s} сек"
    return f"{s} сек"


def _money(x: float) -> str:
    return f"{x:,.2f}".replace(",", " ").rstrip("0").rstrip(".") + " ₽"


def _parse_hours(description: str) -> int:
    m = re.search(r"(\d+)\s*(?:часов|часа|час|ч|hours|hour|h)(?![a-zа-яё])", description, re.I)
    if m:
        return max(1, int(m.group(1)))
    m = re.search(r"(\d+)\s*(?:суток|сутки|дней|дня|день|дн|сут|days|day|d)(?![a-zа-яё])", description, re.I)
    if m:
        return max(1, int(m.group(1))) * 24
    return 1


class _SafeDict(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def _tpl(data: dict, key: str, acc: dict | None = None, hours: float = 0) -> str:
    text = data["settings"]["templates"].get(key) or DEFAULT_TEMPLATES[key]
    values = _SafeDict(login="", password="", left="", game="", hours=hours)
    if acc:
        values.update(login=acc.get("login", ""), password=acc.get("password", ""), game=acc.get("game", ""),
                      left=_fmt_left(acc.get("rented_until", 0) - time.time()))
    try:
        return text.format_map(values)
    except (ValueError, IndexError):
        return text


def _send(c: Cardinal, chat_id, text: str, chat_name: str | None = None) -> None:
    try:
        c.send_message(chat_id, text, chat_name)
    except Exception:
        logger.warning(f"{LOGGER_PREFIX} send_message не сработал, пробую account.send_message", exc_info=True)
        try:
            c.account.send_message(chat_id, text, chat_name)
        except Exception:
            logger.error(f"{LOGGER_PREFIX} Не удалось отправить сообщение в чат {chat_id}", exc_info=True)


def _notify(c: Cardinal, text: str) -> None:
    try:
        tg = c.telegram
        for uid in list(tg.authorized_users):
            try:
                tg.bot.send_message(uid, text)
            except Exception:
                logger.warning(f"{LOGGER_PREFIX} Не удалось уведомить {uid}", exc_info=True)
    except Exception:
        logger.warning(f"{LOGGER_PREFIX} Telegram недоступен для уведомлений", exc_info=True)


def _is_admin(c: Cardinal, user_id: int) -> bool:
    try:
        return user_id in c.telegram.authorized_users
    except Exception:
        return False


def _is_free(acc: dict, now: float) -> bool:
    return not acc.get("buyer_id") or acc.get("rented_until", 0) <= now


def _release(acc: dict) -> None:
    acc.update({"rented_until": 0, "buyer_id": None, "buyer": "", "chat_id": None, "warned": False})


def _add_history(data: dict, acc: dict, buyer: str, hours: float, total: float) -> None:
    data["history"].append({"ts": time.time(), "acc_id": acc["id"], "game": acc["game"], "buyer": buyer,
                            "hours": hours, "sum": total})
    del data["history"][:-HISTORY_LIMIT]


# ───────────────────────── обработчики FunPay ─────────────────────────

def new_order_handler(c: Cardinal, e: NewOrderEvent) -> None:
    order = e.order
    desc = getattr(order, "description", "") or ""
    buyer_id, buyer_name, chat_id = order.buyer_id, order.buyer_username, order.chat_id

    data = _load()
    matching = [a for a in data["accounts"] if a.get("game", "").strip() and a["game"].lower() in desc.lower()]
    if not matching:
        return  # лот не относится к аренде

    if buyer_name and buyer_name.lower() in data["banned"]:
        _notify(c, f"🚫 Заказ #{order.id} от {buyer_name} (чёрный список): аккаунт не выдан.")
        return

    if data["settings"]["paused"]:
        _send(c, chat_id, _tpl(data, "paused"), buyer_name)
        _notify(c, f"⏸ Автовыдача на паузе. Заказ #{order.id} ({buyer_name}): «{desc}». Выдай аккаунт вручную.")
        return

    amount = getattr(order, "amount", None) or 1
    try:
        amount = c.account.get_order(order.id).amount or amount
    except Exception:
        logger.warning(f"{LOGGER_PREFIX} Не удалось получить количество в заказе {order.id}, беру {amount}", exc_info=True)

    hours = _parse_hours(desc) * int(amount)
    seconds = hours * 3600
    total = float(getattr(order, "price", 0) or 0)
    now = time.time()

    with _lock:
        data = _load()
        matching = [a for a in data["accounts"] if a.get("game", "").strip() and a["game"].lower() in desc.lower()]
        acc = next((a for a in matching if a.get("buyer_id") == buyer_id and a.get("rented_until", 0) > now), None)
        extended = acc is not None
        if acc:
            acc["rented_until"] += seconds
            acc["warned"] = False
        else:
            acc = next((a for a in matching if _is_free(a, now)), None)
            if acc:
                acc.update({"rented_until": now + seconds, "buyer_id": buyer_id, "buyer": buyer_name,
                            "chat_id": chat_id, "warned": False})
        if acc:
            _add_history(data, acc, buyer_name, hours, total)
            _save(data)

    if not acc:
        _send(c, chat_id, _tpl(data, "nofree"), buyer_name)
        _notify(c, f"⚠️ Заказ #{order.id} ({buyer_name}): нет свободных аккаунтов для «{desc}». Нужен возврат или ручная выдача.")
        return

    _send(c, chat_id, _tpl(data, "extend" if extended else "rent", acc, hours), buyer_name)
    _notify(c, f"{'🔁 Продление' if extended else '🎮 Новая аренда'}: {acc['login']} → {buyer_name}, "
               f"+{hours} ч, заказ #{order.id}")


def new_message_handler(c: Cardinal, e: NewMessageEvent) -> None:
    msg = e.message
    text = (msg.text or "").strip()
    if not text.startswith("!"):
        return
    if getattr(msg, "by_bot", False) or msg.author_id == c.account.id:
        return
    cmd = text.split()[0].lower()
    if cmd not in ("!код", "!kod", "!code", "!время", "!time", "!помощь", "!help"):
        return

    now = time.time()
    data = _load()
    acc = next((a for a in data["accounts"]
                if a.get("buyer_id") == msg.author_id and a.get("rented_until", 0) > now), None)
    if not acc:
        _send(c, msg.chat_id, "У вас нет активной аренды.", msg.chat_name)
        return

    if cmd in ("!код", "!kod", "!code"):
        cooldown = data["settings"]["code_cooldown"]
        last = _last_code_request.get(msg.author_id, 0)
        if now - last < cooldown:
            _send(c, msg.chat_id, f"Подождите {int(cooldown - (now - last)) + 1} сек. перед новым запросом.", msg.chat_name)
            return
        _last_code_request[msg.author_id] = now
        try:
            code = steam_guard_code(acc["shared_secret"])
        except Exception:
            logger.error(f"{LOGGER_PREFIX} Ошибка генерации кода для {acc['login']}", exc_info=True)
            _send(c, msg.chat_id, "Не удалось сгенерировать код, администратор уже уведомлён.", msg.chat_name)
            _notify(c, f"❌ Ошибка генерации Steam Guard для {acc['login']} (проверь maFile).")
            return
        _send(c, msg.chat_id, f"Steam Guard код: {code}\nДействует примерно {30 - int(now % 30)} сек.", msg.chat_name)
    elif cmd in ("!время", "!time"):
        _send(c, msg.chat_id, f"Осталось: {_fmt_left(acc['rented_until'] - now)}", msg.chat_name)
    else:
        _send(c, msg.chat_id, "!код: Steam Guard код\n!время: остаток аренды", msg.chat_name)


# ───────────────────────── фоновый контроль аренд ─────────────────────────

def _ready(c: Cardinal) -> bool:
    flag = getattr(c.account, "is_initiated", None)
    if flag is not None:
        return bool(flag)
    return getattr(c.account, "id", None) is not None


def _watcher(c: Cardinal) -> None:
    while not _ready(c):
        time.sleep(3)
    logger.info(f"{LOGGER_PREFIX} Контроль аренд запущен.")
    while True:
        try:
            _check_rentals(c)
        except Exception:
            logger.error(f"{LOGGER_PREFIX} Ошибка в цикле контроля аренд", exc_info=True)
        time.sleep(CHECK_INTERVAL_SEC)


def _check_rentals(c: Cardinal) -> None:
    now = time.time()
    outbox: list[tuple] = []
    with _lock:
        data = _load()
        warn_sec = data["settings"]["warn_min"] * 60
        changed = False
        for acc in data["accounts"]:
            if not acc.get("buyer_id"):
                continue
            left = acc.get("rented_until", 0) - now
            if left <= 0:
                outbox.append((acc["chat_id"], acc["buyer"], _tpl(data, "expire", acc),
                               f"⏹ Аренда {acc['login']} ({acc['buyer']}) завершена, аккаунт свободен."))
                _release(acc)
                changed = True
            elif left <= warn_sec and not acc.get("warned"):
                acc["warned"] = True
                changed = True
                outbox.append((acc["chat_id"], acc["buyer"], _tpl(data, "warn", acc), None))
        if changed:
            _save(data)
    for chat_id, buyer, buyer_text, admin_text in outbox:
        _send(c, chat_id, buyer_text, buyer)
        if admin_text:
            _notify(c, admin_text)


# ───────────────────────── UI: помощники ─────────────────────────

def B(text: str, cb: str) -> tt.InlineKeyboardButton:
    return tt.InlineKeyboardButton(text, callback_data=cb)


def U(text: str, url: str) -> tt.InlineKeyboardButton:
    return tt.InlineKeyboardButton(text, url=url)


def KB(*rows) -> tt.InlineKeyboardMarkup:
    m = tt.InlineKeyboardMarkup()
    for r in rows:
        if r:
            m.row(*r)
    return m


def _grid(buttons: list, per_row: int = 3) -> list[list]:
    return [buttons[i:i + per_row] for i in range(0, len(buttons), per_row)]


def _pager(page: int, total_pages: int, cb_prefix: str) -> list:
    if total_pages <= 1:
        return []
    prev_p, next_p = (page - 1) % total_pages, (page + 1) % total_pages
    return [B("◀️", f"{cb_prefix}:{prev_p}"), B(f"{page + 1}/{total_pages}", "sr:noop"), B("▶️", f"{cb_prefix}:{next_p}")]


def _edit(call, text: str, markup) -> None:
    try:
        _BOT.edit_message_text(text, call.message.chat.id, call.message.message_id,
                               parse_mode="HTML", reply_markup=markup)
    except ApiTelegramException as ex:
        if "not modified" in str(ex):
            return
        _BOT.send_message(call.message.chat.id, text, parse_mode="HTML", reply_markup=markup)


def _go(call, screen, *args) -> None:
    text, markup = screen(*args)
    _edit(call, text, markup)


def _send_screen(chat_id: int, screen, *args) -> None:
    text, markup = screen(*args)
    _BOT.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)


def _try_delete(chat_id: int, message_id: int) -> None:
    try:
        _BOT.delete_message(chat_id, message_id)
    except Exception:
        pass


def _ask(chat_id: int, prompt: str, on_message) -> None:
    """Просит ввод и ждёт следующее сообщение в этом чате."""
    _BOT.clear_step_handler_by_chat_id(chat_id)
    old = _prompts.pop(chat_id, None)
    if old:
        _try_delete(chat_id, old)
    msg = _BOT.send_message(chat_id, prompt, parse_mode="HTML", reply_markup=KB([B("❌ Отмена", "sr:cancel")]))
    _prompts[chat_id] = msg.message_id

    def wrapper(m):
        pid = _prompts.pop(chat_id, None)
        if pid:
            _try_delete(chat_id, pid)
        if not _is_admin(_C, m.from_user.id):
            return
        if m.content_type == "text" and (m.text or "").startswith("/"):
            _BOT.send_message(chat_id, "Отменено. Открой меню: /rentSTEAM")
            return
        try:
            on_message(m)
        except Exception:
            logger.error(f"{LOGGER_PREFIX} Ошибка обработки ввода", exc_info=True)
            _BOT.send_message(chat_id, "❌ Ошибка, подробности в логе.")

    _BOT.register_next_step_handler(msg, wrapper)


def _extract_secret(m) -> str | None:
    raw = None
    if m.content_type == "document":
        if m.document.file_size and m.document.file_size > 200_000:
            return None
        info = _BOT.get_file(m.document.file_id)
        raw = _BOT.download_file(info.file_path).decode("utf-8", "ignore")
    elif m.content_type == "text":
        raw = (m.text or "").strip()
    if not raw:
        return None
    if raw.lstrip().startswith("{"):
        try:
            raw = str(json.loads(raw).get("shared_secret", ""))
        except json.JSONDecodeError:
            return None
    raw = raw.strip()
    if len(raw) < 20:
        return None
    try:
        steam_guard_code(raw)
    except Exception:
        return None
    return raw


# ───────────────────────── UI: экраны ─────────────────────────

def scr_main():
    data = _load()
    now = time.time()
    rented = sum(1 for a in data["accounts"] if not _is_free(a, now))
    free = len(data["accounts"]) - rented
    midnight = datetime.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    today = sum(x.get("sum", 0) for x in data["history"] if x["ts"] >= midnight)
    paused = data["settings"]["paused"]
    text = (f"🎮 <b>Auto Rent Steam</b>\n"
            f"{'⏸ Автовыдача на паузе' if paused else '🟢 Автовыдача работает'}\n\n"
            f"Доход сегодня: <b>{_money(today)}</b>\n"
            f"В аренде: <b>{rented}</b>\n"
            f"Свободно: <b>{free}</b>\n\n"
            f"📢 Новые плагины: {CHANNEL_NAME}")
    markup = KB(
        [B("🎮 Аренды", "sr:rents"), B("👥 Аккаунты", "sr:accs:0")],
        [B("📊 Статистика", "sr:stats:30"), B("⚙️ Настройки", "sr:settings")],
        [B("▶️ Возобновить автовыдачу" if paused else "⏸ Пауза автовыдачи", "sr:pause")],
        [U("📦 GitHub", GITHUB_URL), U("📢 Telegram-канал", CHANNEL_URL)],
    )
    return text, markup


def scr_rents():
    data = _load()
    now = time.time()
    active = [a for a in data["accounts"] if not _is_free(a, now)]
    lines = [f"🎮 <b>Аренды</b>\nИдёт: {len(active)}\n"]
    for i, a in enumerate(active, 1):
        lines.append(f"{i}. <code>{esc(a['login'])}</code> · {esc(a['game'])} · {esc(a['buyer'])} · "
                     f"{_fmt_left(a['rented_until'] - now)}")
    if not active:
        lines.append("Сейчас нет активных аренд.")
    rows = _grid([B(str(i), f"sr:rent:{a['id']}") for i, a in enumerate(active, 1)])
    rows.append([B("🔄 Обновить", "sr:rents"), B("◀️ Назад", "sr:main")])
    return "\n".join(lines), KB(*rows)


def scr_rent(acc_id: int):
    data = _load()
    a = _find(data, acc_id)
    if not a or _is_free(a, time.time()):
        return "Аренда уже завершена.", KB([B("◀️ Назад", "sr:rents")])
    text = (f"🔴 <b>Аренда</b>\n\n"
            f"Аккаунт: <code>{esc(a['login'])}</code>\n"
            f"Игра: {esc(a['game'])}\n"
            f"Покупатель: {esc(a['buyer'])}\n"
            f"Осталось: <b>{_fmt_left(a['rented_until'] - time.time())}</b>")
    markup = KB(
        [B("🔑 Guard-код", f"sr:code:{acc_id}"), B("🔐 Пароль", f"sr:pw:{acc_id}")],
        [B("➕ 1 ч", f"sr:ext:{acc_id}:1"), B("➕ 24 ч", f"sr:ext:{acc_id}:24")],
        [B("✉️ Написать покупателю", f"sr:msg:{acc_id}")],
        [B("⏹ Завершить", f"sr:end:{acc_id}")],
        [B("◀️ Назад", "sr:rents")],
    )
    return text, markup


def scr_end_confirm(acc_id: int):
    data = _find_acc_text(acc_id)
    return (f"⏹ Завершить аренду <code>{esc(data)}</code> досрочно?\nПокупателю уйдёт уведомление.",
            KB([B("✅ Да, завершить", f"sr:endok:{acc_id}"), B("Отмена", f"sr:rent:{acc_id}")]))


def _find_acc_text(acc_id: int) -> str:
    a = _find(_load(), acc_id)
    return a["login"] if a else "?"


def scr_accs(page: int = 0):
    data = _load()
    now = time.time()
    accs = data["accounts"]
    total_pages = max(1, -(-len(accs) // PAGE_SIZE))
    page = max(0, min(page, total_pages - 1))
    chunk = accs[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    lines = [f"👥 <b>Аккаунты</b>\nВсего: {len(accs)}\n"]
    for i, a in enumerate(chunk, 1):
        status = "🟢" if _is_free(a, now) else "🔴"
        lines.append(f"{i}. {status} <code>{esc(a['login'])}</code> · {esc(a['game'])}")
    if not accs:
        lines.append("Аккаунтов пока нет. Нажми «Добавить».")
    rows = _grid([B(str(i), f"sr:acc:{a['id']}") for i, a in enumerate(chunk, 1)])
    rows.append([B("➕ Добавить аккаунт", "sr:add")])
    pager = _pager(page, total_pages, "sr:accs")
    if pager:
        rows.append(pager)
    rows.append([B("◀️ Назад", "sr:main")])
    return "\n".join(lines), KB(*rows)


def scr_acc(acc_id: int):
    data = _load()
    a = _find(data, acc_id)
    if not a:
        return "Аккаунт не найден.", KB([B("◀️ Назад", "sr:accs:0")])
    mine = [x for x in data["history"] if x.get("acc_id") == acc_id]
    free = _is_free(a, time.time())
    text = (f"{'🟢 Свободен' if free else '🔴 В аренде'}\n\n"
            f"Логин: <code>{esc(a['login'])}</code>\n"
            f"Игра: <b>{esc(a['game'])}</b>\n"
            f"Guard: {'🟢 Есть maFile' if a.get('shared_secret') else '🔴 Нет maFile'}\n"
            f"Сдан: <b>{len(mine)}</b> раз\n"
            f"Заработал: <b>{_money(sum(x.get('sum', 0) for x in mine))}</b>")
    if not free:
        text += f"\nАрендует: {esc(a['buyer'])}, осталось {_fmt_left(a['rented_until'] - time.time())}"
    markup = KB(
        [B("🔑 Guard-код", f"sr:code:{acc_id}"), B("🔐 Пароль", f"sr:pw:{acc_id}")],
        [B("✏️ Изменить", f"sr:edit:{acc_id}")],
        [B("🎮 Аренда", f"sr:rent:{acc_id}")],
        [B("🗑 Удалить", f"sr:del:{acc_id}")],
        [B("◀️ Назад", "sr:accs:0")],
    )
    return text, markup


def scr_edit(acc_id: int):
    a = _find(_load(), acc_id)
    login = a["login"] if a else "?"
    return (f"✏️ <b>Что изменить?</b>\n\nАккаунт: <code>{esc(login)}</code>",
            KB([B("🆔 Логин", f"sr:set:{acc_id}:login"), B("🔑 Пароль", f"sr:set:{acc_id}:password"),
                B("🎮 Игра", f"sr:set:{acc_id}:game")],
               [B("📎 Заменить maFile", f"sr:set:{acc_id}:mafile")],
               [B("◀️ Назад", f"sr:acc:{acc_id}")]))


def scr_del_confirm(acc_id: int):
    return (f"🗑 Удалить аккаунт <code>{esc(_find_acc_text(acc_id))}</code>? Это действие необратимо.",
            KB([B("✅ Да, удалить", f"sr:delok:{acc_id}"), B("Отмена", f"sr:acc:{acc_id}")]))


def _spark(values: list[float]) -> str:
    blocks = "▁▂▃▄▅▆▇█"
    top = max(values) if values else 0
    if top <= 0:
        return blocks[0] * len(values)
    return "".join(blocks[min(7, int(v / top * 7))] for v in values)


def scr_stats(period: str):
    data = _load()
    days = None if period == "all" else int(period)
    since = time.time() - days * 86400 if days else 0
    items = [x for x in data["history"] if x["ts"] >= since]
    n = len(items)
    income = sum(x.get("sum", 0) for x in items)
    avg_order = income / n if n else 0
    avg_hours = sum(x.get("hours", 0) for x in items) / n if n else 0
    buyers = len({x.get("buyer") for x in items})
    games: dict[str, int] = {}
    for x in items:
        games[x["game"]] = games.get(x["game"], 0) + 1

    today = datetime.date.today()
    daily = {(today - datetime.timedelta(days=i)): 0.0 for i in range(13, -1, -1)}
    for x in data["history"]:
        d = datetime.date.fromtimestamp(x["ts"])
        if d in daily:
            daily[d] += x.get("sum", 0)

    label = {"7": "7 дней", "30": "30 дней", "all": "всё время"}[period]
    now = time.time()
    rented = sum(1 for a in data["accounts"] if not _is_free(a, now))
    lines = [f"📊 <b>Статистика</b> · {label}\n",
             f"Доход: <b>{_money(income)}</b> · аренд: <b>{n}</b>",
             f"График за 14 дней: <code>{_spark(list(daily.values()))}</code>\n",
             f"Средний заказ: {_money(avg_order)}",
             f"Средний срок: {_fmt_left(avg_hours * 3600)}",
             f"Покупателей: {buyers}\n",
             f"Сейчас в аренде: {rented}, свободно: {len(data['accounts']) - rented}"]
    if games:
        lines.append("\n🏆 <b>Аренды по играм</b>")
        for g, cnt in sorted(games.items(), key=lambda kv: -kv[1])[:8]:
            lines.append(f"{esc(g)}: {cnt}")

    def pbtn(text, p):
        return B(("✅ " if p == period else "") + text, f"sr:stats:{p}")

    return "\n".join(lines), KB([pbtn("7 дней", "7"), pbtn("30 дней", "30"), pbtn("Всё", "all")],
                                [B("🔄 Обновить", f"sr:stats:{period}"), B("◀️ Назад", "sr:main")])


def scr_settings():
    s = _load()["settings"]
    text = ("⚙️ <b>Настройки</b>\n\n"
            f"Автовыдача: {'⏸ на паузе' if s['paused'] else '🟢 включена'}\n"
            f"Предупреждение за: <b>{s['warn_min']} мин</b> до конца\n"
            f"Пауза между запросами !код: <b>{s['code_cooldown']} сек</b>")
    return text, KB(
        [B("▶️ Возобновить" if s["paused"] else "⏸ Пауза", "sr:pause_s")],
        [B(f"⏰ Предупреждение: {s['warn_min']} мин", "sr:cyc:warn_min")],
        [B(f"⌛ Пауза !код: {s['code_cooldown']} сек", "sr:cyc:code_cooldown")],
        [B("💬 Сообщения покупателю", "sr:tpls")],
        [B("🚫 Чёрный список", "sr:bans")],
        [B("◀️ Назад", "sr:main")],
    )


def scr_tpls():
    data = _load()
    custom = data["settings"]["templates"]
    keys = list(DEFAULT_TEMPLATES)
    lines = [f"💬 <b>Сообщения покупателю</b>\nИзменено: {sum(1 for k in keys if custom.get(k))} из {len(keys)}\n"]
    for i, k in enumerate(keys, 1):
        mark = "✏️" if custom.get(k) else "▫️"
        lines.append(f"{i}. {mark} {TEMPLATE_TITLES[k]}")
    rows = _grid([B(str(i), f"sr:tpl:{k}") for i, k in enumerate(keys, 1)])
    rows.append([B("◀️ Назад", "sr:settings")])
    return "\n".join(lines), KB(*rows)


def scr_tpl(key: str):
    data = _load()
    current = data["settings"]["templates"].get(key) or DEFAULT_TEMPLATES[key]
    custom = bool(data["settings"]["templates"].get(key))
    text = (f"💬 <b>{TEMPLATE_TITLES[key]}</b> {'(изменён)' if custom else '(по умолчанию)'}\n\n"
            f"<blockquote>{esc(current)}</blockquote>\n"
            f"Переменные: <code>{esc(TEMPLATE_VARS)}</code>")
    return text, KB([B("✏️ Изменить", f"sr:tplset:{key}"), B("♻️ Сбросить", f"sr:tplreset:{key}")],
                    [B("◀️ Назад", "sr:tpls")])


def scr_bans():
    banned = _load()["banned"]
    text = "🚫 <b>Чёрный список</b>\n\n" + ("\n".join(f"• {esc(b)}" for b in banned) if banned else "Пусто.")
    return text, KB([B("➕ Добавить", "sr:banadd"), B("➖ Убрать", "sr:bandel")], [B("◀️ Назад", "sr:settings")])


# ───────────────────────── UI: действия ─────────────────────────

def _end_rental(acc_id: int) -> tuple | None:
    with _lock:
        data = _load()
        acc = _find(data, acc_id)
        if not acc or not acc.get("buyer_id"):
            return None
        info = (acc["chat_id"], acc["buyer"], acc["login"], _tpl(data, "expire", acc))
        _release(acc)
        _save(data)
    return info


def act_code(call, args):
    acc = _find(_load(), int(args[0]))
    if not acc or not acc.get("shared_secret"):
        return "Нет maFile у этого аккаунта."
    try:
        code = steam_guard_code(acc["shared_secret"])
    except Exception:
        return "Не удалось сгенерировать код: проверь maFile."
    return f"Guard-код для {acc['login']}:\n\n{code}\n\nДействует ещё {30 - int(time.time() % 30)} сек."


def act_pw(call, args):
    acc = _find(_load(), int(args[0]))
    return f"{acc['login']}\n{acc['password']}" if acc else "Аккаунт не найден."


def act_ext(call, args):
    acc_id, hours = int(args[0]), int(args[1])
    with _lock:
        data = _load()
        acc = _find(data, acc_id)
        if not acc or _is_free(acc, time.time()):
            return "Аренда уже завершена."
        acc["rented_until"] += hours * 3600
        acc["warned"] = False
        _save(data)
        chat_id, buyer = acc["chat_id"], acc["buyer"]
        left = _fmt_left(acc["rented_until"] - time.time())
    _send(_C, chat_id, f"Администратор продлил вашу аренду на {hours} ч. Осталось: {left}", buyer)
    _go(call, scr_rent, acc_id)
    return f"Продлено на {hours} ч."


def act_end_ok(call, args):
    info = _end_rental(int(args[0]))
    if not info:
        _go(call, scr_rents)
        return "Аренда уже завершена."
    _send(_C, info[0], info[3], info[1])
    _go(call, scr_rents)
    return f"Аренда {info[2]} завершена."


def act_msg(call, args):
    acc_id = int(args[0])
    chat_id = call.message.chat.id

    def done(m):
        acc = _find(_load(), acc_id)
        if not acc or not acc.get("chat_id"):
            _BOT.send_message(chat_id, "Аренда уже завершена.")
            return
        _send(_C, acc["chat_id"], m.text, acc["buyer"])
        _BOT.send_message(chat_id, "✅ Сообщение отправлено.")
        _send_screen(chat_id, scr_rent, acc_id)

    _ask(chat_id, "✉️ Отправь текст сообщения покупателю:", done)


def act_add(call, args):
    chat_id = call.message.chat.id
    draft: dict = {}

    def got_game(m):
        draft["game"] = (m.text or "").strip()
        _ask(chat_id, "🆔 Отправь <b>логин</b> Steam-аккаунта:", got_login)

    def got_login(m):
        login = (m.text or "").strip()
        if any(a["login"].lower() == login.lower() for a in _load()["accounts"]):
            _BOT.send_message(chat_id, "Такой логин уже есть.")
            return
        draft["login"] = login
        _try_delete(chat_id, m.message_id)
        _ask(chat_id, "🔑 Отправь <b>пароль</b> (сообщение будет удалено):", got_password)

    def got_password(m):
        draft["password"] = (m.text or "").strip()
        _try_delete(chat_id, m.message_id)
        _ask(chat_id, "📎 Отправь <b>maFile</b> файлом или текстом <code>shared_secret</code>:", got_secret)

    def got_secret(m):
        secret = _extract_secret(m)
        _try_delete(chat_id, m.message_id)
        if not secret:
            _BOT.send_message(chat_id, "❌ Не удалось прочитать shared_secret. Начни заново: /rentSTEAM")
            return
        with _lock:
            data = _load()
            next_id = max([a["id"] for a in data["accounts"]] or [0]) + 1
            data["accounts"].append({"id": next_id, "game": draft["game"], "login": draft["login"],
                                     "password": draft["password"], "shared_secret": secret, "rented_until": 0,
                                     "buyer_id": None, "buyer": "", "chat_id": None, "warned": False})
            _save(data)
        _BOT.send_message(chat_id, "✅ Аккаунт добавлен.")
        _send_screen(chat_id, scr_acc, next_id)

    _ask(chat_id, "🎮 Отправь <b>название игры</b>. Оно должно встречаться в названии лота на FunPay:", got_game)


def act_set(call, args):
    acc_id, field = int(args[0]), args[1]
    chat_id = call.message.chat.id
    prompts = {"login": "🆔 Отправь новый <b>логин</b>:", "password": "🔑 Отправь новый <b>пароль</b>:",
               "game": "🎮 Отправь новое <b>название игры</b>:",
               "mafile": "📎 Отправь <b>maFile</b> файлом или текстом <code>shared_secret</code>:"}

    def done(m):
        value = _extract_secret(m) if field == "mafile" else (m.text or "").strip()
        if field in ("login", "password", "mafile"):
            _try_delete(chat_id, m.message_id)
        if not value:
            _BOT.send_message(chat_id, "❌ Не удалось прочитать значение.")
            return
        with _lock:
            data = _load()
            acc = _find(data, acc_id)
            if not acc:
                _BOT.send_message(chat_id, "Аккаунт не найден.")
                return
            if field == "login" and any(a["login"].lower() == value.lower() and a["id"] != acc_id
                                        for a in data["accounts"]):
                _BOT.send_message(chat_id, "Такой логин уже есть.")
                return
            acc["shared_secret" if field == "mafile" else field] = value
            _save(data)
        _BOT.send_message(chat_id, "✅ Сохранено.")
        _send_screen(chat_id, scr_acc, acc_id)

    _ask(chat_id, prompts[field], done)


def act_del_ok(call, args):
    acc_id = int(args[0])
    with _lock:
        data = _load()
        acc = _find(data, acc_id)
        if acc and not _is_free(acc, time.time()):
            return "Нельзя удалить аккаунт, пока он в аренде."
        data["accounts"] = [a for a in data["accounts"] if a["id"] != acc_id]
        _save(data)
    _go(call, scr_accs, 0)
    return "Удалено."


def _toggle_pause() -> bool:
    with _lock:
        data = _load()
        data["settings"]["paused"] = not data["settings"]["paused"]
        _save(data)
        return data["settings"]["paused"]


def act_cycle(call, args):
    key = args[0]
    options = WARN_OPTIONS if key == "warn_min" else COOLDOWN_OPTIONS
    with _lock:
        data = _load()
        cur = data["settings"][key]
        data["settings"][key] = options[(options.index(cur) + 1) % len(options)] if cur in options else options[0]
        _save(data)
    _go(call, scr_settings)


def act_tplset(call, args):
    key = args[0]
    chat_id = call.message.chat.id

    def done(m):
        text = (m.text or "").strip()
        if not text:
            _BOT.send_message(chat_id, "Текст не может быть пустым.")
            return
        with _lock:
            data = _load()
            data["settings"]["templates"][key] = text
            _save(data)
        _BOT.send_message(chat_id, "✅ Шаблон сохранён.")
        _send_screen(chat_id, scr_tpl, key)

    _ask(chat_id, f"✏️ Отправь новый текст для «{TEMPLATE_TITLES[key]}».\nПеременные: <code>{esc(TEMPLATE_VARS)}</code>", done)


def act_tplreset(call, args):
    with _lock:
        data = _load()
        data["settings"]["templates"].pop(args[0], None)
        _save(data)
    _go(call, scr_tpl, args[0])
    return "Сброшено."


def act_ban(call, args, add: bool):
    chat_id = call.message.chat.id

    def done(m):
        nick = (m.text or "").strip().lower()
        with _lock:
            data = _load()
            if add and nick and nick not in data["banned"]:
                data["banned"].append(nick)
            if not add and nick in data["banned"]:
                data["banned"].remove(nick)
            _save(data)
        _send_screen(chat_id, scr_bans)

    _ask(chat_id, f"{'➕' if add else '➖'} Отправь ник покупателя на FunPay:", done)


def act_cancel(call, args):
    chat_id = call.message.chat.id
    _BOT.clear_step_handler_by_chat_id(chat_id)
    _prompts.pop(chat_id, None)
    _try_delete(chat_id, call.message.message_id)


def act_pause(call, args):
    _toggle_pause()
    _go(call, scr_main)


def act_pause_s(call, args):
    _toggle_pause()
    _go(call, scr_settings)


ACTIONS = {
    "noop": lambda call, a: None,
    "main": lambda call, a: _go(call, scr_main),
    "rents": lambda call, a: _go(call, scr_rents),
    "rent": lambda call, a: _go(call, scr_rent, int(a[0])),
    "end": lambda call, a: _go(call, scr_end_confirm, int(a[0])),
    "endok": act_end_ok,
    "ext": act_ext,
    "msg": act_msg,
    "code": act_code,
    "pw": act_pw,
    "accs": lambda call, a: _go(call, scr_accs, int(a[0]) if a else 0),
    "acc": lambda call, a: _go(call, scr_acc, int(a[0])),
    "add": act_add,
    "edit": lambda call, a: _go(call, scr_edit, int(a[0])),
    "set": act_set,
    "del": lambda call, a: _go(call, scr_del_confirm, int(a[0])),
    "delok": act_del_ok,
    "stats": lambda call, a: _go(call, scr_stats, a[0] if a else "30"),
    "settings": lambda call, a: _go(call, scr_settings),
    "cyc": act_cycle,
    "pause": act_pause,
    "pause_s": act_pause_s,
    "tpls": lambda call, a: _go(call, scr_tpls),
    "tpl": lambda call, a: _go(call, scr_tpl, a[0]),
    "tplset": act_tplset,
    "tplreset": act_tplreset,
    "bans": lambda call, a: _go(call, scr_bans),
    "banadd": lambda call, a: act_ban(call, a, True),
    "bandel": lambda call, a: act_ban(call, a, False),
    "cancel": act_cancel,
}


def on_callback(call) -> None:
    if not _is_admin(_C, call.from_user.id):
        _BOT.answer_callback_query(call.id, "Нет доступа.")
        return
    parts = (call.data or "").split(":")[1:]
    result = None
    try:
        fn = ACTIONS.get(parts[0]) if parts else None
        if fn:
            result = fn(call, parts[1:])
    except Exception:
        logger.error(f"{LOGGER_PREFIX} Ошибка в действии {call.data!r}", exc_info=True)
        result = "❌ Ошибка, подробности в логе."
    try:
        if isinstance(result, str):
            _BOT.answer_callback_query(call.id, result, show_alert=len(result) > 30 or "\n" in result)
        else:
            _BOT.answer_callback_query(call.id)
    except Exception:
        pass


def cmd_steamrent(m) -> None:
    if not _is_admin(_C, m.from_user.id):
        return
    _send_screen(m.chat.id, scr_main)


# ───────────────────────── инициализация ─────────────────────────

def init(c: Cardinal) -> None:
    global _watcher_started, _C, _BOT
    _C = c
    try:
        tg = c.telegram
        _BOT = tg.bot
        # Telegram-меню принимает команды только в нижнем регистре, а руками можно ввести оба варианта
        tg.msg_handler(cmd_steamrent, commands=["rentSTEAM", "rentsteam"])
        tg.cbq_handler(on_callback, lambda call: bool(call.data) and call.data.startswith("sr:"))
        c.add_telegram_commands(UUID, [("rentsteam", "Steam Rent: меню аренды", True)])
    except Exception:
        logger.error(f"{LOGGER_PREFIX} Не удалось зарегистрировать Telegram-меню", exc_info=True)
    if not _watcher_started:
        _watcher_started = True
        threading.Thread(target=_watcher, args=(c,), daemon=True, name="steam_rent_watcher").start()


BIND_TO_PRE_INIT = [init]
BIND_TO_NEW_MESSAGE = [new_message_handler]
BIND_TO_NEW_ORDER = [new_order_handler]
BIND_TO_DELETE = None
