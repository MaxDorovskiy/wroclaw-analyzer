# -*- coding: utf-8 -*-
"""Конфигурация: пути, константы источников, настройки по умолчанию.

Всё, что владелец может захотеть подкрутить без правки кода, лежит в
DEFAULT_SETTINGS и правится в «Налаштуваннях». Всё остальное — константы с
объяснением, почему именно такие.
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent.parent      # wroclaw-analyzer/
# WRO_DATA — куда класть базу и логи: на ПК владельца это отдельный большой
# диск, а не папка проекта рядом с кодом
DATA_DIR = Path(os.environ.get("WRO_DATA") or (BASE_DIR / "data"))
# WRO_DB позволяет поднять сервер на копии базы (правки проверяются на копии,
# а не на боевой — правило из киевской системы, оплаченное потерянными прогонами).
DB_PATH = Path(os.environ.get("WRO_DB") or (DATA_DIR / "wro.db"))
FRONTEND_DIST = BASE_DIR / "frontend" / "dist"
PROBE_DIR = DATA_DIR / "probe"          # сырые ответы источников для разбора
DATA_DIR.mkdir(parents=True, exist_ok=True)

VERSION = "1.0"

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)

CITY = u"Wrocław"

# ---------- Otodom ----------
# Выдача Otodom — Next.js, объявления лежат в <script id="__NEXT_DATA__">.
# limit=72 — максимум, который принимает выдача; меньше страниц = меньше
# запросов при том же темпе.
OTODOM_SEARCH = {
    "sale": "https://www.otodom.pl/pl/wyniki/sprzedaz/mieszkanie/dolnoslaskie/wroclaw/wroclaw/wroclaw",
    "rent": "https://www.otodom.pl/pl/wyniki/wynajem/mieszkanie/dolnoslaskie/wroclaw/wroclaw/wroclaw",
    # дома — решение владельца 03.11.2026 (№12): «дома да, комнаты пока нет».
    # Живая выдача 03.11: продажа 9 страниц по 72, аренда 59 объявлений.
    "house_sale": "https://www.otodom.pl/pl/wyniki/sprzedaz/dom/dolnoslaskie/wroclaw/wroclaw/wroclaw",
    "house_rent": "https://www.otodom.pl/pl/wyniki/wynajem/dom/dolnoslaskie/wroclaw/wroclaw/wroclaw",
}
#: Типы сделки. Дома — отдельные типы, а не признак у квартиры: вся аналитика
#: квартир (медианы, выгодность, доходность, склейка) отбирает 'sale' / 'rent',
#: и дома в неё не попадут ни одним забытым запросом.
KINDS = ("sale", "rent", "house_sale", "house_rent")
HOUSE_OF = {"sale": "house_sale", "rent": "house_rent"}
#: Тип строк-фантомов Otodom (служебная копия первого объявления страницы, см.
#: otodom._without_copies, scripts/mark_technical_copies.py). Это не наблюдения о рынке:
#: всё, что считает по типу сделки, их не видит, строки при этом не удалены.
TECHNICAL_COPY = "technical_copy"


def is_rent(kind: str) -> bool:
    return kind in ("rent", "house_rent")
OTODOM_PAGE_SIZE = 72
# slug на выдаче уже оканчивается на «-ID<код>» (код в URL буквенно-цифровой и
# НЕ равен числовому id из JSON) — поэтому адрес карточки строится из slug
OTODOM_AD_URL = "https://www.otodom.pl/pl/oferta/{slug}"
# id города в reverseGeocoding выдачи: по нему отличаем Вроцлав от пригородов,
# которые продавцы помечают городом (см. otodom.outside_city)
OTODOM_CITY_ID = "dolnoslaskie/wroclaw/wroclaw/wroclaw"

# ---------- OLX ----------
# Публичный JSON API, которым ходит сам сайт. Id категорий и города со
# временем МЕНЯЮТСЯ (об этом пишут все авторы парсеров) — поэтому они в
# настройках, а перед прогоном адаптер пробует получить их по «дружественной»
# ссылке (friendly-links) и лишь при неудаче берёт настройку.
OLX_API = "https://www.olx.pl/api/v1/offers/"
OLX_FRIENDLY = "https://www.olx.pl/api/v1/friendly-links/query-params/"
# Части пути — через ЗАПЯТУЮ. Проверено на живом API 18.09.2026: через слэш
# («a/b/c/» и «a/b/c») -> 404 «unknown method or incorrect parameters»,
# через запятую («a,b,c/») -> 200 {"data": {"category_id": 14, "city_id": 19701}}.
OLX_PATHS = {
    "sale": "nieruchomosci,mieszkania,sprzedaz,wroclaw/",
    "rent": "nieruchomosci,mieszkania,wynajem,wroclaw/",
    # живой API 03.11.2026: category_id 18 / 20, город тот же 19701; 144 и 27 объявлений
    "house_sale": "nieruchomosci,domy,sprzedaz,wroclaw/",
    "house_rent": "nieruchomosci,domy,wynajem,wroclaw/",
}
OLX_PAGE_SIZE = 40      # обычных объявлений на страницу; сверху API докладывает ~12 рекламных
# Потолок выдачи: metadata.total_elements никогда не больше 1000, сколько бы
# объявлений ни было (настоящее число — visible_total_count). Выдачу дробим
# по цене на полосы, где объявлений меньше потолка.
OLX_MAX_OFFSET = 1000

# ---------- темп и жизнь ----------
# ≤15 запросов в минуту — тот же потолок, что уберёг киевскую систему от
# Cloudflare Error 1015 (1.29 млн строк лога без единого бана).
REQUESTS_PER_MINUTE = 14
REQUEST_TIMEOUT = 40
INACTIVE_AFTER_DAYS = 3        # не видели N дней при полном обходе -> снято
WATCHDOG_MINUTES = 180         # прогон без отметки жизни -> failed
BEAT_EVERY_SEC = 30

# Санитарные пороги: ниже/выше — гаражи, доли, опечатки, «cena za m²»
# вместо цены. Числа — из оферт сентября 2026 (медиана ~13.5 тыс. zł/м²).
SANE_SQM_SALE = (4000, 40000)
SANE_SQM_RENT = (20, 250)      # zł/м²/мес
MIN_AREA = 12.0
MAX_AREA = 400.0

# ---------- расписание (Киев) ----------
# Окна не пересекаются с киевской системой (8/14/20 +30-50 мин и хвост до
# часа; аренда 13:05-13:25): с одного домашнего IP два обхода — тот же
# всплеск, что и один быстрый.
SCAN_HOURS_SALE = (11, 17)
SCAN_HOUR_RENT = 2
SCAN_MINUTE_RENT = 30
SCAN_JITTER_SEC = (0, 20 * 60)

# ---------- настройки по умолчанию ----------
DEFAULT_SETTINGS = {
    # перевод
    "translate_provider": "ollama",          # ollama | anthropic | google | deepl | none
    "translate_ollama_url": "http://127.0.0.1:11434",
    "translate_ollama_model": "gemma3:12b",
    # Окно контекста запроса к Ollama. Если ту же модель на этой карте уже держит
    # другая система (киевский ремонт), ставить ЕЁ значение (колонка CONTEXT в
    # `ollama ps`): при несовпадении Ollama перезагружает модель на КАЖДЫЙ запрос —
    # замер 18.09.2026 на RTX 5070 Ti: 15-25 с загрузки против 0.0 с при совпадении.
    "translate_ollama_num_ctx": "8192",
    "translate_anthropic_model": "claude-opus-5",
    "translate_anthropic_key": "",
    "translate_google_key": "",
    "translate_deepl_key": "",
    "translate_daily_cap": "800",            # описаний в сутки
    "translate_enabled": "1",
    # аналитика
    "deal_threshold_pct": "10",              # порог «вигідне»
    "renovation_cost_sqm_pln": "3860",       # отделка, zł/м²: решение владельца 24.09.2026 — $1000/м²
    # источники
    "olx_category_sale": "14",
    "olx_category_rent": "15",
    "olx_category_house_sale": "18",
    "olx_category_house_rent": "20",
    "houses_enabled": "1",                  # дома после квартир в тех же прогонах (№12)
    "olx_city_id": "19701",
    "fetch_mode": "httpx",                   # httpx | browser
    "requests_per_minute": str(REQUESTS_PER_MINUTE),
    "sources_enabled": "otodom,olx",
    "details_per_run": "600",                # карточек Otodom за один хвост (~40 мин при 15/мин)
    # скрап
    "scrape_paused_until": "",               # ISO UTC; пусто — не на паузе
    "scrape_stop_requested": "0",
    # прочее
    # Вторая копия базы — на ДРУГОМ диске (у владельца — внешний WD Elements, D:). 09.12.2026
    # файловая система C: оказалась повреждена, и испорченными были и база, и все три копии рядом
    # с ней; пусто — без второй копии
    "backup_mirror_dir": "D:\\wro-backup",
    "public_url": "http://127.0.0.1:8020",
    "telegram_token": "",
    "telegram_chat_id": "",
}

# Ключи, которые можно менять через API. Новая настройка НЕ сохранится,
# пока её ключ не внесён сюда — поле в интерфейсе будет молча ничего не
# делать (грабли из Киева).
SAFE_KEYS = {
    "translate_provider", "translate_ollama_url", "translate_ollama_model", "translate_ollama_num_ctx",
    "translate_anthropic_model", "translate_anthropic_key", "translate_google_key",
    "translate_deepl_key", "translate_daily_cap", "translate_enabled",
    "deal_threshold_pct", "renovation_cost_sqm_pln",
    "olx_category_sale", "olx_category_rent", "olx_city_id", "fetch_mode",
    "olx_category_house_sale", "olx_category_house_rent", "houses_enabled",
    "requests_per_minute", "sources_enabled", "details_per_run", "public_url",
    "telegram_token", "telegram_chat_id", "backup_mirror_dir",
}
# Наружу не отдаются даже за паролем — вместо них маска.
SECRET_KEYS = {"translate_anthropic_key", "translate_google_key",
               "translate_deepl_key", "telegram_token"}
SECRET_MASK = u"••••••••"
