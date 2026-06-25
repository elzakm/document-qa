"""aiogram bot: handlers, FSM, menus, presets.

All public entry points:
    set_client(client)   — inject the shared MrktClient before build_dispatcher()
    build_dispatcher()   — wire routers and return the Dispatcher
"""

import copy
import logging
from typing import Optional

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import config
import db
import filters as filters_module
import monitor
from mrkt_api import Gift, MrktClient

log = logging.getLogger("bot")

_client: Optional[MrktClient] = None


def set_client(client: MrktClient) -> None:
    global _client
    _client = client


def _get_client() -> MrktClient:
    if _client is None:
        raise RuntimeError("set_client() must be called before handlers run")
    return _client


# --------------------------------------------------------------------------
# FSM states
# --------------------------------------------------------------------------
class FilterFSM(StatesGroup):
    waiting_max_price = State()
    waiting_interval = State()
    waiting_preset_save_name = State()
    waiting_preset_load_name = State()
    waiting_preset_delete_name = State()
    waiting_collection = State()
    waiting_beautiful_threshold = State()


# --------------------------------------------------------------------------
# Keyboards
# --------------------------------------------------------------------------

def _main_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎛 Задать фильтры", callback_data="menu:filters")],
        [InlineKeyboardButton(text="🎁 Показать подарки", callback_data="show:0")],
        [InlineKeyboardButton(text="💾 Мои пресеты", callback_data="menu:presets")],
        [InlineKeyboardButton(text="🟢 Мониторинг вкл", callback_data="monitor:on"),
         InlineKeyboardButton(text="⚪️ Выкл", callback_data="monitor:off")],
    ])


def _filters_kb(current: dict) -> InlineKeyboardMarkup:
    def check(key: str) -> str:
        return "✅" if current.get(key) else "☐"

    sort_label = "↑ дешевле" if current.get("sort_asc", True) else "↓ дороже"
    price_label = f"Цена ≤ {current['max_price']} TON" if current.get("max_price") else "Цена: без лимита"
    coll_label = f"Коллекция: {current['collection']}" if current.get("collection") else "Коллекция: все"

    b_cfg = current.get("beautiful", config.DEFAULT_BEAUTIFUL_CONFIG)
    beautiful_mark = "✅" if b_cfg.get("enabled") else "☐"

    rows = [
        [InlineKeyboardButton(text=f"{price_label} | {sort_label}", callback_data="filter:price")],
        [InlineKeyboardButton(text=f"{check('black_backdrop')} Чёрный фон", callback_data="filter:black"),
         InlineKeyboardButton(text=f"{check('monochrome')} Монохром", callback_data="filter:mono")],
        [InlineKeyboardButton(text=f"{beautiful_mark} Красивые номера", callback_data="filter:beautiful")],
        [InlineKeyboardButton(text=coll_label, callback_data="filter:collection")],
        [InlineKeyboardButton(text="◀️ Назад", callback_data="menu:main")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _beautiful_kb(cfg: dict) -> InlineKeyboardMarkup:
    def c(k):
        return "✅" if cfg.get(k) else "☐"

    rows = [
        [InlineKeyboardButton(
            text=f"{'🟢' if cfg.get('enabled') else '⚪️'} Включить фильтр красивых номеров",
            callback_data="beautiful:toggle_enabled")],
        [InlineKeyboardButton(text=f"{c('repdigits')} Репдигиты (111, 7777)", callback_data="beautiful:repdigits"),
         InlineKeyboardButton(text=f"{c('round')} Круглые (1000, 5000)", callback_data="beautiful:round")],
        [InlineKeyboardButton(text=f"{c('low')} Малые (≤ порога)", callback_data="beautiful:low"),
         InlineKeyboardButton(text=f"Порог: {cfg.get('low_threshold', 100)}", callback_data="beautiful:set_threshold")],
        [InlineKeyboardButton(text=f"{c('ascending')} Возрастающие (123)", callback_data="beautiful:ascending"),
         InlineKeyboardButton(text=f"{c('descending')} Убывающие (321)", callback_data="beautiful:descending")],
        [InlineKeyboardButton(text=f"{c('palindrome')} Палиндромы (1221)", callback_data="beautiful:palindrome")],
        [InlineKeyboardButton(text="◀️ Назад к фильтрам", callback_data="menu:filters")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _presets_kb(names: list[str]) -> InlineKeyboardMarkup:
    rows = []
    for name in names:
        rows.append([
            InlineKeyboardButton(text=f"▶ {name}", callback_data=f"preset:load:{name}"),
            InlineKeyboardButton(text="🗑", callback_data=f"preset:delete:{name}"),
        ])
    rows.append([InlineKeyboardButton(text="💾 Сохранить текущий", callback_data="preset:save")])
    rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data="menu:main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# --------------------------------------------------------------------------
# Session filter state (in-memory per user, keyed by user_id)
# --------------------------------------------------------------------------
_user_filters: dict[int, dict] = {}


def _get_filters(user_id: int) -> dict:
    if user_id not in _user_filters:
        _user_filters[user_id] = {
            "max_price": None,
            "sort_asc": True,
            "black_backdrop": False,
            "monochrome": False,
            "beautiful": copy.deepcopy(config.DEFAULT_BEAUTIFUL_CONFIG),
            "collection": None,
        }
    return _user_filters[user_id]


# --------------------------------------------------------------------------
# Guards
# --------------------------------------------------------------------------

def _only_owner(user_id: int) -> bool:
    return user_id == config.TELEGRAM_USER_ID


# --------------------------------------------------------------------------
# Router
# --------------------------------------------------------------------------
router = Router()


@router.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext):
    if not _only_owner(message.from_user.id):
        return
    await state.clear()
    await message.answer(
        "Привет! Я слежу за подарками на MRKT.\nВыберите действие:",
        reply_markup=_main_kb(),
    )


@router.message(Command("interval"))
async def cmd_interval(message: Message):
    if not _only_owner(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer(f"Использование: /interval <секунды> (минимум {config.MIN_MONITOR_INTERVAL})")
        return
    secs = max(int(parts[1]), config.MIN_MONITOR_INTERVAL)
    await monitor.set_interval(secs)
    await message.answer(f"Интервал мониторинга установлен: {secs} с.")


# --------------------------------------------------------------------------
# Menu callbacks
# --------------------------------------------------------------------------

@router.callback_query(F.data == "menu:main")
async def cb_menu_main(cb: CallbackQuery, state: FSMContext):
    if not _only_owner(cb.from_user.id):
        await cb.answer()
        return
    await state.clear()
    await cb.message.edit_text("Главное меню:", reply_markup=_main_kb())
    await cb.answer()


@router.callback_query(F.data == "menu:filters")
async def cb_menu_filters(cb: CallbackQuery, state: FSMContext):
    if not _only_owner(cb.from_user.id):
        await cb.answer()
        return
    await state.clear()
    f = _get_filters(cb.from_user.id)
    text = "Текущие фильтры:\n" + filters_module.describe_filters(f)
    await cb.message.edit_text(text, reply_markup=_filters_kb(f))
    await cb.answer()


@router.callback_query(F.data == "menu:presets")
async def cb_menu_presets(cb: CallbackQuery, state: FSMContext):
    if not _only_owner(cb.from_user.id):
        await cb.answer()
        return
    await state.clear()
    names = await db.preset_list(cb.from_user.id)
    text = "Ваши пресеты:" if names else "У вас нет сохранённых пресетов."
    await cb.message.edit_text(text, reply_markup=_presets_kb(names))
    await cb.answer()


# --------------------------------------------------------------------------
# Filter toggle callbacks
# --------------------------------------------------------------------------

@router.callback_query(F.data == "filter:black")
async def cb_filter_black(cb: CallbackQuery):
    if not _only_owner(cb.from_user.id):
        await cb.answer()
        return
    f = _get_filters(cb.from_user.id)
    f["black_backdrop"] = not f["black_backdrop"]
    if f["black_backdrop"]:
        f["monochrome"] = False
    text = "Текущие фильтры:\n" + filters_module.describe_filters(f)
    await cb.message.edit_text(text, reply_markup=_filters_kb(f))
    await cb.answer()


@router.callback_query(F.data == "filter:mono")
async def cb_filter_mono(cb: CallbackQuery):
    if not _only_owner(cb.from_user.id):
        await cb.answer()
        return
    f = _get_filters(cb.from_user.id)
    f["monochrome"] = not f["monochrome"]
    if f["monochrome"]:
        f["black_backdrop"] = False
    text = "Текущие фильтры:\n" + filters_module.describe_filters(f)
    await cb.message.edit_text(text, reply_markup=_filters_kb(f))
    await cb.answer()


@router.callback_query(F.data == "filter:price")
async def cb_filter_price(cb: CallbackQuery, state: FSMContext):
    if not _only_owner(cb.from_user.id):
        await cb.answer()
        return
    f = _get_filters(cb.from_user.id)
    cur = f.get("max_price")
    sort = "по возрастанию" if f.get("sort_asc", True) else "по убыванию"
    await cb.message.edit_text(
        f"Текущая цена: {'≤ ' + str(cur) + ' TON' if cur else 'без лимита'} ({sort})\n\n"
        "Отправьте:\n"
        "• число — установить потолок цены (TON)\n"
        "• <b>0</b> — убрать лимит\n"
        "• <b>asc</b> / <b>desc</b> — сортировка\n"
        "• <b>back</b> — назад",
        parse_mode="HTML",
    )
    await state.set_state(FilterFSM.waiting_max_price)
    await cb.answer()


@router.message(FilterFSM.waiting_max_price)
async def fsm_max_price(message: Message, state: FSMContext):
    if not _only_owner(message.from_user.id):
        return
    text = message.text.strip().lower()
    f = _get_filters(message.from_user.id)
    if text == "back":
        pass
    elif text == "asc":
        f["sort_asc"] = True
    elif text == "desc":
        f["sort_asc"] = False
    elif text == "0":
        f["max_price"] = None
    else:
        try:
            val = float(text.replace(",", "."))
            if val <= 0:
                await message.answer("Введите положительное число или 0 для отмены лимита.")
                return
            f["max_price"] = val
        except ValueError:
            await message.answer("Не понял. Введите число, asc, desc или back.")
            return
    await state.clear()
    desc = "Текущие фильтры:\n" + filters_module.describe_filters(f)
    await message.answer(desc, reply_markup=_filters_kb(f))


@router.callback_query(F.data == "filter:collection")
async def cb_filter_collection(cb: CallbackQuery, state: FSMContext):
    if not _only_owner(cb.from_user.id):
        await cb.answer()
        return
    f = _get_filters(cb.from_user.id)
    cur = f.get("collection") or "нет"
    await cb.message.edit_text(
        f"Текущая коллекция: <b>{cur}</b>\n\n"
        "Отправьте название коллекции или <b>-</b> для сброса.",
        parse_mode="HTML",
    )
    await state.set_state(FilterFSM.waiting_collection)
    await cb.answer()


@router.message(FilterFSM.waiting_collection)
async def fsm_collection(message: Message, state: FSMContext):
    if not _only_owner(message.from_user.id):
        return
    f = _get_filters(message.from_user.id)
    text = message.text.strip()
    f["collection"] = None if text == "-" else text
    await state.clear()
    desc = "Текущие фильтры:\n" + filters_module.describe_filters(f)
    await message.answer(desc, reply_markup=_filters_kb(f))


# --------------------------------------------------------------------------
# Beautiful-number sub-menu
# --------------------------------------------------------------------------

@router.callback_query(F.data == "filter:beautiful")
async def cb_filter_beautiful(cb: CallbackQuery):
    if not _only_owner(cb.from_user.id):
        await cb.answer()
        return
    f = _get_filters(cb.from_user.id)
    cfg = f.setdefault("beautiful", copy.deepcopy(config.DEFAULT_BEAUTIFUL_CONFIG))
    await cb.message.edit_text("Настройка фильтра красивых номеров:", reply_markup=_beautiful_kb(cfg))
    await cb.answer()


@router.callback_query(F.data.startswith("beautiful:"))
async def cb_beautiful(cb: CallbackQuery, state: FSMContext):
    if not _only_owner(cb.from_user.id):
        await cb.answer()
        return
    action = cb.data.split(":", 1)[1]
    f = _get_filters(cb.from_user.id)
    cfg = f.setdefault("beautiful", copy.deepcopy(config.DEFAULT_BEAUTIFUL_CONFIG))

    toggles = ("repdigits", "round", "low", "ascending", "descending", "palindrome")
    if action == "toggle_enabled":
        cfg["enabled"] = not cfg["enabled"]
    elif action in toggles:
        cfg[action] = not cfg[action]
    elif action == "set_threshold":
        await cb.message.edit_text(
            f"Текущий порог «малых» номеров: {cfg.get('low_threshold', 100)}\n"
            "Введите новое значение (целое число):"
        )
        await state.set_state(FilterFSM.waiting_beautiful_threshold)
        await cb.answer()
        return

    await cb.message.edit_text("Настройка фильтра красивых номеров:", reply_markup=_beautiful_kb(cfg))
    await cb.answer()


@router.message(FilterFSM.waiting_beautiful_threshold)
async def fsm_beautiful_threshold(message: Message, state: FSMContext):
    if not _only_owner(message.from_user.id):
        return
    try:
        val = int(message.text.strip())
        if val < 1:
            raise ValueError
    except ValueError:
        await message.answer("Введите целое положительное число.")
        return
    f = _get_filters(message.from_user.id)
    cfg = f.setdefault("beautiful", copy.deepcopy(config.DEFAULT_BEAUTIFUL_CONFIG))
    cfg["low_threshold"] = val
    await state.clear()
    await message.answer("Настройка фильтра красивых номеров:", reply_markup=_beautiful_kb(cfg))


# --------------------------------------------------------------------------
# Show gifts (paginated)
# --------------------------------------------------------------------------

# We keep ephemeral pagination state in memory: {user_id: [Gift, ...]}
_pending_gifts: dict[int, list[Gift]] = {}
_SHOW_BATCH = 5


@router.callback_query(F.data.startswith("show:"))
async def cb_show(cb: CallbackQuery, state: FSMContext):
    if not _only_owner(cb.from_user.id):
        await cb.answer()
        return

    offset = int(cb.data.split(":", 1)[1])
    user_id = cb.from_user.id

    if offset == 0:
        # Fresh fetch
        await cb.message.edit_text("Ищу подарки, подождите...")
        f = _get_filters(user_id)
        query, predicate = filters_module.build_request(f)
        try:
            gifts = await _get_client().fetch_saling(
                query, max_items=100, client_predicate=predicate
            )
        except Exception as exc:
            log.error("fetch_saling error: %s", exc, exc_info=True)
            await cb.message.edit_text(
                f"Ошибка при запросе: {exc}\nПопробуйте ещё раз.",
                reply_markup=_main_kb(),
            )
            await cb.answer()
            return
        _pending_gifts[user_id] = gifts

    gifts = _pending_gifts.get(user_id, [])
    batch = gifts[offset: offset + _SHOW_BATCH]

    if not gifts:
        await cb.message.edit_text("Подарков не найдено.", reply_markup=_main_kb())
        await cb.answer()
        return

    if offset == 0:
        await cb.message.edit_text(f"Найдено {len(gifts)} подарков:")

    for gift in batch:
        await cb.message.answer(gift.card(), parse_mode="HTML", disable_web_page_preview=True)

    next_offset = offset + _SHOW_BATCH
    if next_offset < len(gifts):
        nav = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"Дальше ({next_offset}/{len(gifts)})",
                                  callback_data=f"show:{next_offset}")],
            [InlineKeyboardButton(text="◀️ Главное меню", callback_data="menu:main")],
        ])
        await cb.message.answer("...", reply_markup=nav)
    else:
        await cb.message.answer(
            f"Показаны все {len(gifts)} подарков.",
            reply_markup=_main_kb(),
        )
    await cb.answer()


# --------------------------------------------------------------------------
# Monitor on/off
# --------------------------------------------------------------------------

@router.callback_query(F.data == "monitor:on")
async def cb_monitor_on(cb: CallbackQuery):
    if not _only_owner(cb.from_user.id):
        await cb.answer()
        return
    f = _get_filters(cb.from_user.id)
    await monitor.set_filters(f)
    await monitor.set_enabled(True)
    interval = await monitor.get_interval()
    await cb.answer(f"Мониторинг включён (каждые {interval} с.)", show_alert=True)


@router.callback_query(F.data == "monitor:off")
async def cb_monitor_off(cb: CallbackQuery):
    if not _only_owner(cb.from_user.id):
        await cb.answer()
        return
    await monitor.set_enabled(False)
    await cb.answer("Мониторинг выключен.", show_alert=True)


# --------------------------------------------------------------------------
# Presets
# --------------------------------------------------------------------------

@router.callback_query(F.data == "preset:save")
async def cb_preset_save(cb: CallbackQuery, state: FSMContext):
    if not _only_owner(cb.from_user.id):
        await cb.answer()
        return
    await cb.message.edit_text("Введите название пресета:")
    await state.set_state(FilterFSM.waiting_preset_save_name)
    await cb.answer()


@router.message(FilterFSM.waiting_preset_save_name)
async def fsm_preset_save(message: Message, state: FSMContext):
    if not _only_owner(message.from_user.id):
        return
    name = message.text.strip()[:64]
    if not name:
        await message.answer("Имя не может быть пустым.")
        return
    f = _get_filters(message.from_user.id)
    await db.preset_save(message.from_user.id, name, f)
    await state.clear()
    await message.answer(f"Пресет «{name}» сохранён.", reply_markup=_main_kb())


@router.callback_query(F.data.startswith("preset:load:"))
async def cb_preset_load(cb: CallbackQuery):
    if not _only_owner(cb.from_user.id):
        await cb.answer()
        return
    name = cb.data.split(":", 2)[2]
    data = await db.preset_load(cb.from_user.id, name)
    if not data:
        await cb.answer("Пресет не найден.", show_alert=True)
        return
    _user_filters[cb.from_user.id] = data
    await cb.answer(f"Применён пресет «{name}».", show_alert=True)
    f = _get_filters(cb.from_user.id)
    text = "Текущие фильтры:\n" + filters_module.describe_filters(f)
    await cb.message.edit_text(text, reply_markup=_filters_kb(f))


@router.callback_query(F.data.startswith("preset:delete:"))
async def cb_preset_delete(cb: CallbackQuery):
    if not _only_owner(cb.from_user.id):
        await cb.answer()
        return
    name = cb.data.split(":", 2)[2]
    deleted = await db.preset_delete(cb.from_user.id, name)
    if deleted:
        await cb.answer(f"Пресет «{name}» удалён.", show_alert=True)
    else:
        await cb.answer("Пресет не найден.", show_alert=True)
    names = await db.preset_list(cb.from_user.id)
    text = "Ваши пресеты:" if names else "У вас нет сохранённых пресетов."
    await cb.message.edit_text(text, reply_markup=_presets_kb(names))


# --------------------------------------------------------------------------
# Build Dispatcher
# --------------------------------------------------------------------------

def build_dispatcher() -> Dispatcher:
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    return dp
