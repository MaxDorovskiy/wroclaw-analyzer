# -*- coding: utf-8 -*-
"""API и раздача фронтенда. Контракт — docs/API.md.

Сервер закрыт паролем (WRO_WEB_PASS) мидлваром — накрывает всё, включая
статику. Пустой пароль = открыт всем, об этом предупреждение в логе при старте
(так работает только превью на копии базы).
"""
import base64
import csv
import io
import json
import logging
import os
import random
import re
import secrets
import shutil
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Dict, List, Optional

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, or_, select, text
from starlette.concurrency import run_in_threadpool
from sqlalchemy.orm import Session

from . import (analytics, dedup, fx, geo, i18n, night_status, presentation, questions, rent_analytics,
               scraper, translate)
from .config import (BASE_DIR, DATA_DIR, DB_PATH, FRONTEND_DIST, HOUSE_OF, KINDS, SAFE_KEYS, SCAN_HOUR_RENT,
                     SCAN_HOURS_SALE, SCAN_JITTER_SEC, SCAN_MINUTE_RENT, SECRET_KEYS,
                     SECRET_MASK, VERSION)
from .db import SessionLocal, ensure_columns, get_db
from .models import (AccessLog, Favorite, Listing, PriceHistory, ScrapeRun, UnknownValue,
                     UserAction, UserProfile)
from .settings_store import get_float, get_settings, set_setting
from .tz import KYIV, install_json_encoder

# ---------- логи ----------
# Под uvicorn basicConfig ничего не делает — ставим уровень и файл явно.
# Ротацию делает сам Python: на Windows нет launchd со StandardOutPath.
_root = logging.getLogger()
_root.setLevel(logging.INFO)
if not any(isinstance(h, RotatingFileHandler) for h in _root.handlers):
    _fh = RotatingFileHandler(str(DATA_DIR / "server.log"), maxBytes=20 * 1024 * 1024,
                              backupCount=3, encoding="utf-8")
    _fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    _root.addHandler(_fh)
logging.getLogger("httpx").setLevel(logging.WARNING)   # его INFO — половина лога
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("main")

app = FastAPI(title=u"Wrocław Analyzer", version=VERSION)
install_json_encoder()

# ---------- пароль, логины, роли ----------
# WRO_WEB_USERS = "admin:пароль;yulia:пароль2" — несколько логинов; WRO_WEB_USER /
# WRO_WEB_PASS оставлены для триггеров и совместимости (это логин администратора).
# Администратор — WRO_WEB_USER (по умолчанию admin): ему настройки, прогоны и
# журнал; остальным — каталог, карточки, избранное, заметки, экспорт.
# WRO_WEB_ADMINS = "codex" — ещё логины с правами администратора (владелец
# 27.10.2026 дал их аудитору Codex; каждое его действие — в журнале).
ADMIN_USER = os.environ.get("WRO_WEB_USER", "admin")


def _admins() -> set:
    return {ADMIN_USER} | {u.strip() for u in re.split(r"[;,]", os.environ.get("WRO_WEB_ADMINS", "")) if u.strip()}


def _users() -> Dict[str, str]:
    users: Dict[str, str] = {}
    for part in re.split(r"[;,]", os.environ.get("WRO_WEB_USERS", "")):
        if ":" in part:
            u, _, pw = part.partition(":")
            if u.strip() and pw:
                users[u.strip()] = pw
    pw = os.environ.get("WRO_WEB_PASS", "")
    if pw:
        users.setdefault(ADMIN_USER, pw)
    return users


if not _users():
    log.warning(u"WRO_WEB_PASS / WRO_WEB_USERS не заданы — сервер открыт всем, кто до него дотянется")

# Что считать действием человека (в журнал), а что — шумом страницы (нет).
_NOISE = ("/api/summary", "/api/runs", "/api/translate/status", "/api/jobs", "/api/health",
          "/api/geo", "/api/me", "/api/settings", "/api/activity", "/api/stats",
          "/api/price_index", "/api/trends", "/api/rent/yield_top", "/api/translate/unknown_values")


# Изменения, у которых есть своё имя в журнале (остальные — «other»).
_WRITE_ACTIONS = (("/api/scrape/stop", "scrape_stop"), ("/api/scrape/pause", "pause"),
                  ("/api/scrape/resume", "resume"), ("/api/scrape", "scrape"),
                  ("/api/recompute", "recompute"), ("/api/translate/run", "translate_run"),
                  ("/api/admin/restart", "restart"),
                  ("/api/settings", "settings"), ("/api/profile", "profile"))


def _classify(method: str, path: str):
    """-> (action, listing_id) или None, если писать в журнал нечего.

    Любое изменение (не GET) пишется всегда: до 27.10.2026 смена настроек в
    журнал не попадала вовсе (/api/settings стоял в списке шума)."""
    m = re.match(r"^/api/listings/(\d+)(?:/(\w+))?$", path)
    if m:
        lid = int(m.group(1))
        sub = m.group(2)
        if method == "GET" and not sub:
            return "view_card", lid
        if sub in ("favorite", "manual", "detach", "translate"):
            return sub, lid
        return ("other", lid) if method != "GET" else None
    if method != "GET" and path.startswith("/api/"):
        for prefix, action in _WRITE_ACTIONS:
            if path.startswith(prefix):
                return action, None
    if path == "/api/listings" and method == "GET":
        return "search", None
    if path.startswith("/api/export") or path.startswith("/api/contacts/export"):
        return "export", None
    if path.startswith("/api/presentation"):
        return "presentation", None
    if path.startswith("/api/contacts"):
        return "contacts", None
    # ответы владельца видны в Журнале как ответы, а не как «инше»
    if path.startswith("/api/questions"):
        return "question", None
    if method != "GET" and path.startswith("/api/"):
        return "other", None
    return None


def _write_access(user: str, method: str, path: str, query: str, status: int = None, note: str = None):
    cls = _classify(method, path)
    # Отказ — всегда действие, даже на чтение: GET /api/settings от «просмотра»
    # (403) и вход с неверным паролем (401) не писались (Codex, F-006).
    # У изменения остаётся своё имя («зміна налаштувань», код 403) — видно, ЧТО пытались.
    if status == 401:
        cls = ("login_failed", None)
    elif status == 403 and not cls:
        cls = ("denied", None)
    if not cls:
        return
    db = SessionLocal()
    try:
        db.add(AccessLog(user=user, action=cls[0], method=method, path=path,
                         query=query[:500] if query else None, listing_id=cls[1],
                         status=status, note=(note or None) and note[:1000]))
        db.commit()
    except Exception as e:  # noqa: BLE001 — журнал не должен ронять запрос
        db.rollback()
        log.warning("журнал доступа: %s", e)
    finally:
        db.close()


@app.middleware("http")
async def _basic_auth(request: Request, call_next):
    users = _users()
    user = ADMIN_USER
    if users and request.url.path != "/api/health":
        auth = request.headers.get("authorization", "")
        ok = False
        if auth.startswith("Basic "):
            try:
                u, _, pwd = base64.b64decode(auth[6:]).decode("utf-8").partition(":")
                ok = u in users and secrets.compare_digest(pwd, users[u])
                user = u if ok else user
            except Exception:  # noqa: BLE001
                ok = False
        if not ok:
            # Пустой заголовок — обычный первый запрос браузера до окна входа, не
            # попытка; неверный пароль — пишем под тем именем, которое ввели (без
            # пароля). Имя обрезаем: в нём может быть что угодно. Сама страница
            # «/» — тоже: обычный вход в браузере идёт именно на неё, и такой отказ
            # в журнал не попадал (F-006 Codex 03.11.2026); скрипты и картинки —
            # нет, иначе одна попытка дала бы десяток строк
            if auth.startswith("Basic ") and (request.url.path.startswith("/api/")
                                              or request.url.path in ("/", "/index.html")):
                try:
                    tried = base64.b64decode(auth[6:]).decode("utf-8", "replace").partition(":")[0]
                except Exception:  # noqa: BLE001
                    tried = ""
                await run_in_threadpool(_write_access, u"?" + (re.sub(r"\s+", " ", tried)[:40] or u"без імені"),
                                        request.method, request.url.path, "", 401, u"невдалий вхід")
            return Response(u"Потрібен вхід", status_code=401,
                            headers={"WWW-Authenticate": 'Basic realm="Wroclaw Analyzer"'})
    request.state.user = user
    response = await call_next(request)
    # чтение — только удачное (неудачный поиск ничего не показал), изменение —
    # любое: попытка без прав (403) или с ошибкой тоже действие
    if request.url.path.startswith("/api/") and (response.status_code < 400 or request.method != "GET"
                                                 or response.status_code == 403):
        # В ПОТОКЕ, а не здесь: это запись в SQLite внутри async-прослойки,
        # то есть прямо в цикле событий. Пока долгий запрос держал базу, она
        # ждала блокировки и с ней ждал весь сервер — не отвечал даже /api/health.
        # Именно так один тяжёлый запрос ронял сайт для всех (10.10.2026).
        await run_in_threadpool(_write_access, user, request.method, request.url.path,
                                str(request.url.query or ""), response.status_code,
                                getattr(request.state, "audit_note", None))
    return response


def current_user(request: Request) -> str:
    return getattr(request.state, "user", ADMIN_USER)


def is_admin(request: Request) -> bool:
    return current_user(request) in _admins()


def require_admin(request: Request):
    """Настройки, прогоны, пересчёты и журнал — только администратору."""
    if not is_admin(request):
        raise HTTPException(403, u"лише для адміністратора")


@app.get("/api/me")
def api_me(request: Request):
    return {"user": current_user(request), "role": "admin" if is_admin(request) else "viewer",
            "users": sorted(_users()) if is_admin(request) else None}


# ---------- сериализация ----------
def _images(l: Listing, n: int = 3) -> List[str]:
    try:
        return (json.loads(l.images_json or "[]") or [])[:n]
    except ValueError:
        return []


def seller_key(l: Listing) -> Optional[str]:
    if l.seller_id:
        return l.seller_id
    if l.seller_phone:
        return "phone:" + l.seller_phone
    if l.seller_name:
        return "name:" + l.seller_name.strip().lower()
    return None


# ---------- обране (у каждого логина своё) ----------
def fav_ids(db: Session, user: str, listing_ids: Optional[List[int]] = None) -> set:
    q = select(Favorite.listing_id).where(Favorite.user == user)
    if listing_ids is not None:
        if not listing_ids:
            return set()
        q = q.where(Favorite.listing_id.in_(listing_ids))
    return {r[0] for r in db.execute(q).all()}


def fav_counts(db: Session) -> Dict[str, int]:
    return {u: n for u, n in db.execute(
        select(Favorite.user, func.count()).group_by(Favorite.user)).all()}


def row_dict(l: Listing, ph: Optional[dict] = None, is_fav: bool = False) -> Dict:
    cond = l.condition_override or l.condition or "unknown"
    osiedle = l.osiedle_override or l.osiedle
    district = geo.district_of(osiedle) or l.district
    start = l.posted_at or l.first_seen
    d = {
        "id": l.id, "source": l.source, "source_id": l.source_id, "url": l.url,
        "offer_type": l.offer_type, "external_url": l.external_url,
        "title_pl": l.title_pl, "title_uk": l.title_uk,
        "price_pln": l.price_pln, "price_usd": l.price_usd, "price_eur": l.price_eur,
        "price_per_m2": l.price_per_m2, "czynsz_pln": l.czynsz_pln, "hide_price": l.hide_price,
        "area": l.area, "plot_area": l.plot_area, "rooms": l.rooms, "floor": l.floor, "floor_uk": i18n.floor_uk(l.floor),
        "floors_total": l.floors_total, "build_year": l.build_year,
        "market": l.market, "market_uk": i18n.uk("market", l.market),
        "building_type": l.building_type, "building_type_uk": i18n.uk("building_type", l.building_type),
        "condition": cond, "condition_uk": i18n.uk("condition", cond),
        "condition_src": "manual" if l.condition_override else l.condition_src,
        "district": district, "district_uk": geo.district_uk(district),
        "osiedle": osiedle, "osiedle_uk": geo.osiedle_uk(osiedle),
        "osiedle_src": "manual" if l.osiedle_override else (l.osiedle_src or "source"),
        "street": l.street, "lat": l.lat, "lon": l.lon, "geo_radius_km": l.geo_radius_km,
        "price_note": l.price_note or None,
        "seller_type": l.seller_type, "seller_type_uk": i18n.uk("seller_type", l.seller_type),
        "seller_name": l.seller_name, "seller_phone": l.seller_phone, "seller_id": l.seller_id,
        "seller_key": seller_key(l), "no_commission": l.no_commission,
        "images": _images(l), "image_count": l.image_count,
        "posted_at": l.posted_at, "first_seen": l.first_seen, "last_seen": l.last_seen,
        "is_active": l.is_active, "removed_at": l.removed_at,
        "days_on_market": (datetime.utcnow() - start).days if start else None,
        "dedup_group": l.dedup_group, "group_size": l.group_size, "is_representative": l.is_representative,
        # 'investment' — в группе РАЗНЫЕ квартиры одной инвестиции, а не одна и та же
        "group_kind": l.group_kind,
        "discount_pct": l.discount_pct, "baseline_sqm": l.baseline_sqm,
        "baseline_level": l.baseline_level, "baseline_level_uk": i18n.LEVELS.get(l.baseline_level or "", ("", ""))[1],
        "baseline_count": l.baseline_count, "deal_thin_base": l.deal_thin_base,
        "yield_pct": l.yield_pct, "rent_median_pln": l.rent_median_pln,
        "rent_baseline_level": l.rent_baseline_level, "rent_baseline_count": l.rent_baseline_count,
        "price_changes": (ph or {}).get("changes", 0), "price_drop_pct": (ph or {}).get("drop_pct"),
        "is_favorite": bool(is_fav), "translated": bool(l.title_uk),
        "furnished": l.furnished, "elevator": l.elevator,
    }
    return d


def _price_stats(db: Session, ids: List[int]) -> Dict[int, dict]:
    """Число смен цены и % от первой цены — одним запросом на страницу."""
    if not ids:
        return {}
    rows = db.execute(select(PriceHistory.listing_id, PriceHistory.price_pln, PriceHistory.seen_at)
                      .where(PriceHistory.listing_id.in_(ids)).order_by(PriceHistory.seen_at)).all()
    out: Dict[int, dict] = {}
    first: Dict[int, float] = {}
    for lid, price, _ in rows:
        o = out.setdefault(lid, {"changes": -1, "drop_pct": None})
        o["changes"] += 1
        first.setdefault(lid, price)
        if first[lid] and price:
            o["drop_pct"] = round((price - first[lid]) / first[lid] * 100, 1)
    for o in out.values():
        o["changes"] = max(0, o["changes"])
        if o["changes"] == 0:
            o["drop_pct"] = None
    return out


HIDDEN_CHARACTERISTICS = {"is_ai_video_enabled"}


def _characteristics(l: Listing) -> List[dict]:
    try:
        chars = json.loads(l.characteristics_json or "{}") or {}
    except ValueError:
        chars = {}
    field_of = {"market": "market", "building_type": "building_type", "builttype": "building_type",
                "building_material": "building_material", "construction_status": "construction_status",
                "windows_type": "windows", "heating": "heating", "building_ownership": "ownership",
                "extras_types": "extras", "security_types": "extras", "media_types": "extras",
                "equipment_types": "extras"}
    out = []
    for key, c in chars.items():
        # служебные флаги площадки — не характеристика квартиры (Codex, F-009:
        # «is_ai_video_enabled» стоял в карточке в обеих колонках, у 797 активных)
        if not isinstance(c, dict) or key in HIDDEN_CHARACTERISTICS:
            continue
        label_pl, label_uk = i18n.label_pair(key)
        if c.get("label"):
            label_pl = c["label"]
        value_pl = c.get("localized") or c.get("value")
        value_uk = None
        fld = field_of.get(key)
        raw_val = c.get("value")
        if fld == "extras" and raw_val:
            from .normalize import canon_extra
            parts = raw_val if isinstance(raw_val, list) else str(raw_val).replace("::", ",").split(",")
            uks = [i18n.uk("extras", canon_extra(p)) or p for p in parts if p]
            value_uk = u", ".join(uks)
        elif fld:
            from .normalize import _map, _BUILDING, _MATERIAL, _STATUS, _OWNERSHIP, _HEATING, _WINDOWS
            table = {"building_type": _BUILDING, "building_material": _MATERIAL,
                     "construction_status": _STATUS, "ownership": _OWNERSHIP,
                     "heating": _HEATING, "windows": _WINDOWS}.get(fld)
            canon = _map(table, raw_val) if table else None
            if fld == "market":
                from .normalize import parse_market
                canon = parse_market(raw_val)
            value_uk = i18n.uk(fld, canon)
        elif key in ("floor_no", "floor_select"):
            from .normalize import parse_floor
            value_uk = i18n.floor_uk(parse_floor(raw_val))
        elif raw_val is not None and str(raw_val).lower() in i18n.YES_NO:
            value_uk = i18n.YES_NO[str(raw_val).lower()][1]
        out.append({"key": key, "label_pl": label_pl, "label_uk": label_uk,
                    "value_pl": value_pl if value_pl is not None else "", "value_uk": value_uk})
    return out


_POOL_MARKET_UK = {"any": u"будь-який ринок", "primary": u"первинний ринок", "secondary": u"вторинний ринок"}
_POOL_CLASS_UK = {"mixed": u"усі стани", "developer_bare": u"від забудовника", "to_renovate": u"під ремонт",
                  "to_refresh": u"косметичне оновлення", "renovated": u"з ремонтом"}
ERA_UK = {"<1945": u"будинки до 1945 р.", "1945-1999": u"будинки 1945–1999 рр.",
          "2000-2014": u"будинки 2000–2014 рр.", "2015+": u"будинки від 2015 р."}


def pool_key_uk(level: Optional[str], key) -> Optional[str]:
    """Ключ пула словами: «Ołbin · 2 кімн. · вторинний ринок · під ремонт · будинки до 1945 р.».

    Карточка показывала его массивом, и React склеивал элементы без пробелов:
    «(Ołbin2secondaryto_renovate)» — проверено в превью 15.10.2026."""
    parts_ = analytics.split_key(level, key)
    if not parts_:
        return None
    head, market, cls, era = parts_
    if level.startswith("osiedle"):
        parts = [geo.osiedle_uk(head[0]) or head[0]]
    elif level.startswith("district"):
        parts = [geo.district_uk(head[0]) or head[0]]
    else:
        parts = [u"усе місто"]
    if level.endswith("_rooms") and head:
        parts.append(u"%s кімн." % (u"4+" if head[-1] == 4 else head[-1]))
    parts += [_POOL_MARKET_UK.get(market, market), _POOL_CLASS_UK.get(cls, cls)]
    parts.append(ERA_UK.get(era, u"будинки всіх років"))
    return u" · ".join(u"%s" % p for p in parts)


def full_dict(db: Session, l: Listing, user: str = "") -> Dict:
    d = row_dict(l, _price_stats(db, [l.id]).get(l.id), is_fav=l.id in fav_ids(db, user, [l.id]))
    d.update({
        "description_pl": l.description_pl, "description_uk": l.description_uk,
        "translated_at": l.translated_at, "translate_provider": l.translate_provider,
        "characteristics": _characteristics(l),
        "images": _images(l, 40),
        "price_history": [{"price_pln": p, "seen_at": at} for p, at in db.execute(
            select(PriceHistory.price_pln, PriceHistory.seen_at).where(PriceHistory.listing_id == l.id)
            .order_by(PriceHistory.seen_at)).all()],
        "note": l.note, "raw_available": bool(l.raw_json), "details_fetched": l.details_fetched,
        "extras": json.loads(l.extras_json or "[]"), "media": json.loads(l.media_json or "[]"),
        "security": json.loads(l.security_json or "[]"),
        "heating": l.heating, "heating_uk": i18n.uk("heating", l.heating),
        "windows": l.windows, "windows_uk": i18n.uk("windows", l.windows),
        "ownership": l.ownership, "ownership_uk": i18n.uk("ownership", l.ownership),
        "building_material": l.building_material, "building_material_uk": i18n.uk("building_material", l.building_material),
        "construction_status": l.construction_status, "construction_status_uk": i18n.uk("construction_status", l.construction_status),
        "address_raw": l.address_raw, "location_raw": l.location_raw,
    })
    d["extras_uk"] = [i18n.uk("extras", x) or x for x in d["extras"]]
    dupes = db.query(Listing).filter(Listing.dedup_group == l.dedup_group, Listing.id != l.id).all() \
        if l.dedup_group else []
    d["dupes"] = [{"id": x.id, "source": x.source, "url": x.url, "price_pln": x.price_pln,
                   "seller_type": x.seller_type, "seller_type_uk": i18n.uk("seller_type", x.seller_type),
                   "seller_name": x.seller_name, "first_seen": x.first_seen, "is_active": x.is_active,
                   "rooms": x.rooms, "area": x.area, "floor": x.floor} for x in dupes]
    coef, era_coef = {}, {}
    try:
        st = get_settings(db)
        coef = json.loads(st.get("area_coef_sale") or "{}")
        era_coef = json.loads(st.get("era_coef_sale") or "{}")
    except ValueError:
        pass
    band_lbl = analytics.band_label(analytics.band(l.area))
    key = json.loads(l.baseline_key) if l.baseline_key else None
    era = analytics.era(l)
    d["deal_explain"] = None if l.discount_pct is None else {
        "level": l.baseline_level, "level_uk": i18n.LEVELS.get(l.baseline_level or "", ("", ""))[1],
        "key": key, "key_uk": pool_key_uk(l.baseline_level, key),
        "pool_size": l.baseline_count, "median_sqm": l.baseline_sqm,
        "price_sqm_adj": l.price_sqm_adj, "band": band_lbl, "area_coef": coef.get(band_lbl),
        "era": era, "era_uk": ERA_UK.get(era), "era_coef": era_coef.get(era) if era else None,
        "thin": l.deal_thin_base, "discount_pct": l.discount_pct,
    }
    # с кем сравнивали, если не со своим классом (analytics._bucket)
    split = analytics.split_key(l.baseline_level, key)
    if d["deal_explain"] and split and split[2] == "to_renovate" and (l.condition_override or l.condition) == "developer_bare":
        d["deal_explain"]["note_uk"] = (u"«Do wykończenia» у будинку, що не є новобудовою, — це квартира під повне "
                                        u"оздоблення, тож порівнюємо з квартирами під ремонт, а не з новобудовами")
    d["rent_explain"] = rent_analytics.rent_explain(db, l)
    if d["rent_explain"]:
        d["rent_explain"]["level_uk"] = i18n.LEVELS.get(l.rent_baseline_level or "", ("", ""))[1]
    return d


# ---------- фильтры каталога ----------
def _num(p: dict, key: str, default=None):
    """Число из строки запроса. Мусор — понятная 400, а не 500.

    Было: `?page=abc`, `?price_min=abc`, `?first_seen_days=nan` валили ручку
    в 500 — старая ссылка или опечатка в адресе выглядели как поломка сервера.
    nan и бесконечность отсекаем отдельно: float() их принимает, а SQLite потом
    сравнивает с ними молча и неверно."""
    v = p.get(key)
    if v in (None, ""):
        return default
    try:
        n = float(v)
    except (TypeError, ValueError):
        raise HTTPException(400, u"параметр %s: «%s» — не число" % (key, str(v)[:40]))
    if n != n or n in (float("inf"), float("-inf")):
        raise HTTPException(400, u"параметр %s: нечисловое значение" % key)
    return n


MAX_PAGE = 1000000


def _page(p: dict, max_per_page: int):
    """(page, per_page) с границами. page=1e100 — конечное число, _num его
    пропускал, а OFFSET за пределами 64 бит ронял ручку в 500 (Codex, F-008)."""
    page = _num(p, "page", 1)
    if page > MAX_PAGE:
        raise HTTPException(400, u"параметр page: не більше %d" % MAX_PAGE)
    return max(1, int(page)), min(max_per_page, max(1, int(min(_num(p, "per_page", 50), max_per_page))))


def _csv(v: Optional[str]) -> List[str]:
    return [x.strip() for x in (v or "").split(",") if x.strip()]


def _apply_filters(q, p: dict):
    # offer_type=all — продажа и аренда вместе; нужно разделу «Обране», где
    # квартира на продажу и квартира в аренду лежат одним списком
    offer_type = p.get("offer_type") or "sale"
    if offer_type != "all":
        q = q.filter(Listing.offer_type == offer_type)
    if str(p.get("active", "1")) != "0":
        q = q.filter(Listing.is_active.is_(True))
    if str(p.get("dupes", "0")) != "1":
        q = q.filter(Listing.is_representative.is_(True))
    rooms = [int(x) for x in _csv(p.get("rooms")) if x.isdigit()]
    if rooms:
        conds = [Listing.rooms == r for r in rooms if r < 4]
        if any(r >= 4 for r in rooms):
            conds.append(Listing.rooms >= 4)
        q = q.filter(or_(*conds))
    for key, col in (("price_min", Listing.price_pln), ("area_min", Listing.area),
                     ("sqm_min", Listing.price_per_m2), ("build_year_min", Listing.build_year),
                     ("floor_min", Listing.floor), ("discount_min", Listing.discount_pct),
                     ("yield_min", Listing.yield_pct)):
        if p.get(key) not in (None, ""):
            q = q.filter(col >= _num(p, key))
    for key, col in (("price_max", Listing.price_pln), ("area_max", Listing.area),
                     ("sqm_max", Listing.price_per_m2), ("build_year_max", Listing.build_year),
                     ("floor_max", Listing.floor)):
        if p.get(key) not in (None, ""):
            q = q.filter(col <= _num(p, key))
    if _csv(p.get("district")):
        q = q.filter(Listing.district.in_(_csv(p["district"])))
    if _csv(p.get("osiedle")):
        vals = _csv(p["osiedle"])
        q = q.filter(or_(Listing.osiedle_override.in_(vals),
                         (Listing.osiedle_override.is_(None)) & (Listing.osiedle.in_(vals))))
    if p.get("market"):
        q = q.filter(Listing.market == p["market"])
    if _csv(p.get("condition")):
        vals = _csv(p["condition"])
        q = q.filter(or_(Listing.condition_override.in_(vals),
                         (Listing.condition_override.is_(None)) & (Listing.condition.in_(vals))))
    if p.get("source"):
        q = q.filter(Listing.source == p["source"])
    if p.get("seller_type"):
        q = q.filter(Listing.seller_type == p["seller_type"])
    if str(p.get("has_phone", "0")) == "1":
        q = q.filter(Listing.seller_phone.isnot(None))
    if p.get("seller_key"):
        sk = p["seller_key"]
        if sk.startswith("phone:"):
            q = q.filter(Listing.seller_phone == sk[6:])
        elif sk.startswith("name:"):
            q = q.filter(func.lower(Listing.seller_name) == sk[5:])
        else:
            q = q.filter(Listing.seller_id == sk)
    if p.get("first_seen_days") not in (None, ""):
        days = max(0.0, min(3650.0, _num(p, "first_seen_days", 0.0)))
        q = q.filter(Listing.first_seen >= datetime.utcnow() - timedelta(days=days))
    if str(p.get("dropped", "0")) == "1":
        # только те, у кого цена ДЕЙСТВИТЕЛЬНО упала: без этого список
        # «Знизили ціну» начинался с квартир, у которых цена не менялась (NULL впереди)
        q = q.filter(Listing.price_drop_pct < 0)
    if str(p.get("only_deals", "0")) == "1":
        q = q.filter(Listing.discount_pct >= p.get("_deal_threshold", 10.0))
    # «База тонка» — сравнение с 6-9 соседями: карточка сама помечает такую
    # скидку серым как ненадёжную, а пресеты «Вигідні» и счётчик на главной
    # её считали (15.10.2026: 12% «выгодных», 6 из первых 20 в списке).
    if p.get("thin_base") == "exclude":
        q = q.filter(Listing.deal_thin_base.isnot(True))
    elif p.get("thin_base") == "only":
        q = q.filter(Listing.deal_thin_base.is_(True))
    if str(p.get("favorites", "0")) == "1":
        # обране того логина, который смотрит (админ может смотреть чужое — fav_user).
        # Именно join, а не подзапрос: он же даёт сортировку по дате добавления.
        q = q.join(Favorite, Favorite.listing_id == Listing.id).filter(
            Favorite.user == (p.get("_fav_user") or ""))
    if p.get("q"):
        like = u"%%%s%%" % p["q"].strip()
        q = q.filter(or_(Listing.title_pl.ilike(like), Listing.title_uk.ilike(like),
                         Listing.street.ilike(like), Listing.seller_name.ilike(like),
                         Listing.source_id == p["q"].strip()))
    return q


SORTS = {
    "discount": Listing.discount_pct, "price": Listing.price_pln, "price_sqm": Listing.price_per_m2,
    "posted": Listing.posted_at, "first_seen": Listing.first_seen, "area": Listing.area,
    # было Listing.discount_pct — сортировка «Зміни ціни» молча сортировала по скидке
    "yield": Listing.yield_pct, "price_drop": Listing.price_drop_pct, "last_seen": Listing.last_seen,
}


def _fav_user_of(request: Request, p: dict) -> str:
    """Чьё обране показываем. Своё — всегда; чужое (fav_user) — только
    администратору: иначе Юлия читала бы список владельца."""
    want = (p.get("fav_user") or "").strip()
    me = current_user(request)
    if want and want != me and not is_admin(request):
        raise HTTPException(403, u"чуже обране доступне лише адміністратору")
    return want or me


@app.get("/api/listings")
def api_listings(request: Request, db: Session = Depends(get_db)):
    p = dict(request.query_params)
    p["_deal_threshold"] = get_float(db, "deal_threshold_pct", 10.0)
    p["_fav_user"] = _fav_user_of(request, p)
    q = _apply_filters(db.query(Listing), p)
    total = q.count()
    key = p.get("sort") or "first_seen"
    # «за датою додавання» — только когда список и правда обране: без join
    # колонки Favorite в запросе нет
    if key == "fav" and str(p.get("favorites", "0")) != "1":
        key = "first_seen"
    sort = Favorite.at if key == "fav" else SORTS.get(key, Listing.first_seen)
    order = (p.get("order") or ("asc" if p.get("sort") in ("price", "price_sqm") else "desc")).lower()
    q = q.order_by(sort.asc().nullslast() if order == "asc" else sort.desc().nullslast(), Listing.id.desc())
    page, per_page = _page(p, 200)
    rows = q.offset((page - 1) * per_page).limit(per_page).all()
    ph = _price_stats(db, [r.id for r in rows])
    favs = fav_ids(db, current_user(request), [r.id for r in rows])
    return {"total": total, "page": page, "per_page": per_page,
            "fav_user": p["_fav_user"],
            "items": [row_dict(r, ph.get(r.id), is_fav=r.id in favs) for r in rows]}


# SQLite хранит целые в 8 байтах; `/api/listings/99999999999999999999` валил запрос в 500
MAX_ID = 2 ** 63 - 1


@app.get("/api/listings/{lid}")
def api_listing(request: Request, lid: int, db: Session = Depends(get_db)):
    l = db.get(Listing, lid) if abs(lid) <= MAX_ID else None
    if l is None:
        raise HTTPException(404, u"оголошення не знайдено")
    return full_dict(db, l, current_user(request))


def _log_action(db: Session, lid: int, action: str, payload: dict, request: Optional[Request] = None):
    db.add(UserAction(listing_id=lid, action=action, payload=json.dumps(payload, ensure_ascii=False),
                      user=current_user(request) if request is not None else None))


@app.post("/api/listings/{lid}/favorite")
def api_favorite(request: Request, lid: int, body: Optional[dict] = None, db: Session = Depends(get_db)):
    """Звезда всегда своя: правим обране ТОГО, кто вошёл, — чужое не трогаем."""
    if db.get(Listing, lid) is None:
        raise HTTPException(404)
    user = current_user(request)
    row = db.query(Favorite).filter_by(user=user, listing_id=lid).one_or_none()
    value = (body or {}).get("value")
    want = (row is None) if value is None else bool(value)
    if want and row is None:
        db.add(Favorite(user=user, listing_id=lid))
    elif not want and row is not None:
        db.delete(row)
    _log_action(db, lid, "favorite", {"value": want}, request)
    db.commit()
    return {"is_favorite": want}


# ---------- візитка ріелтора і PDF-презентації ----------
PROFILE_FIELDS = ("display_name", "phone", "email", "agency", "about", "pres_lang")


def profile_dict(db: Session, user: str) -> Dict:
    row = db.get(UserProfile, user)
    d = {"user": user, "is_admin": user == ADMIN_USER}
    for f in PROFILE_FIELDS:
        d[f] = getattr(row, f) if row else None
    d["display_name"] = d["display_name"] or user
    d["pres_lang"] = d["pres_lang"] or "uk"
    return d


@app.get("/api/profile")
def api_profile(request: Request, db: Session = Depends(get_db)):
    """Своя визитка. Чужую не отдаём никому: это личные контакты."""
    return profile_dict(db, current_user(request))


@app.post("/api/profile")
def api_profile_save(request: Request, body: dict, db: Session = Depends(get_db)):
    user = current_user(request)
    row = db.get(UserProfile, user)
    if row is None:
        row = UserProfile(user=user)
        db.add(row)
    for f in PROFILE_FIELDS:
        if f in (body or {}):
            v = body[f]
            setattr(row, f, (str(v).strip() or None) if v is not None else None)
    if row.pres_lang not in ("uk", "pl"):
        row.pres_lang = "uk"
    row.updated_at = datetime.utcnow()
    db.commit()
    return profile_dict(db, user)


@app.post("/api/presentation")
def api_presentation(request: Request, body: dict, db: Session = Depends(get_db)):
    """PDF-подборка выбранных объявлений с контактами ОТПРАВИТЕЛЯ.

    Синхронно: файл нужен здесь и сейчас, а Chromium верстает его за секунды.
    Ручка объявлена обычным `def`, поэтому FastAPI держит её в рабочем потоке —
    синхронный Playwright внутри цикла событий не работает."""
    ids = [int(x) for x in (body or {}).get("ids") or []]
    if not ids:
        raise HTTPException(400, u"не вибрано жодного оголошення")
    if len(ids) > presentation.MAX_ITEMS:
        raise HTTPException(400, u"забагато оголошень: максимум %d" % presentation.MAX_ITEMS)
    prof = profile_dict(db, current_user(request))
    lang = (body.get("lang") or prof["pres_lang"] or "uk").lower()
    if lang not in ("uk", "pl"):
        raise HTTPException(400, u"мова: uk або pl")
    rows = db.query(Listing).filter(Listing.id.in_(ids)).all()
    if not rows:
        raise HTTPException(404, u"оголошення не знайдені")
    order = {lid: i for i, lid in enumerate(ids)}        # порядок — как выбрал человек
    rows.sort(key=lambda r: order.get(r.id, 10 ** 6))
    # Украинская подборка с польским описанием бесполезна клиенту, а очередь
    # дойдёт до этих объявлений через дни. Переводим отобранное прямо сейчас:
    # их единицы, и это ровно тот момент, когда перевод нужен.
    missed = 0
    if lang == "uk" and (body.get("translate_missing", True)):
        prov = translate.get_provider(get_settings(db))
        for r in rows:
            if prov is None:
                break
            if r.title_uk and (r.description_uk or not r.description_pl):
                continue
            try:
                translate.translate_listing(db, r, prov)
            except Exception as e:  # noqa: BLE001 — без перевода отдадим оригинал
                missed += 1
                log.warning("презентация: перевод %s не вышел: %s", r.id, e)
    if missed:
        log.warning("презентация: %d оголошень пішли мовою оригіналу", missed)
    html_text = presentation.build_html(rows, prof, lang, body.get("title"), body.get("comment"))
    try:
        pdf = presentation.render_pdf(html_text)
    except Exception as e:  # noqa: BLE001 — без Chromium файл не собрать
        log.error("презентация: %s", e)
        raise HTTPException(500, u"не вдалося зібрати PDF: %s. Потрібен Chromium "
                                 u"(playwright install chromium)" % e)
    for lid in ids:
        _log_action(db, lid, "presentation", {"lang": lang, "n": len(rows)}, request)
    db.commit()
    name = u"%s-%s.pdf" % (u"pidbirka" if lang == "uk" else u"oferta",
                           datetime.now().strftime("%Y%m%d-%H%M"))
    return Response(pdf, media_type="application/pdf", headers={
        "Content-Disposition": "attachment; filename=%s" % name,
        "Content-Length": str(len(pdf)),
    })


@app.get("/api/favorites/users")
def api_favorite_users(request: Request, db: Session = Depends(get_db)):
    """Сколько у кого в обраному. Владельцу — по всем логинам (он выбирает,
    чей список смотреть), остальным — только свой."""
    counts = fav_counts(db)
    me = current_user(request)
    if not is_admin(request):
        return {"me": me, "users": [{"user": me, "count": counts.get(me, 0)}]}
    names = sorted(set(list(_users()) + list(counts)))
    return {"me": me, "users": [{"user": u, "count": counts.get(u, 0)} for u in names]}


@app.post("/api/listings/{lid}/translate")
def api_translate_one(request: Request, lid: int, db: Session = Depends(get_db)):
    l = db.get(Listing, lid)
    if l is None:
        raise HTTPException(404)
    settings = get_settings(db)
    provider = translate.get_provider(settings)
    if provider is None:
        raise HTTPException(400, u"провайдер перекладу не налаштований (Налаштування)")
    # Владелец нажал кнопку и ждёт ответа — это приоритет 10, выше нашего фона,
    # но если карту занял кто-то ещё важнее — ждём минуту и честно говорим, кто
    # её держит. Держать браузер дольше бессмысленно: ответ нужен сейчас.
    gpu = translate.gpu_for(settings)
    if gpu is not None and not gpu.wait_turn(priority=translate.GPU_PRIORITY_ASK, max_wait=60):
        raise HTTPException(503, u"відеокарта зайнята: %s" % gpu.can_run(translate.GPU_PRIORITY_ASK)[1])
    try:
        with _busy_as(u"переклад картки"):
            # перевод прежней версии подсказки кнопка обновляет: иначе устаревшее не освежить
            stale = l.translate_version != translate.PROMPT_VERSION
            res = translate.translate_listing(db, l, provider, force=(not l.description_uk) or stale)
    except _Closing:
        raise HTTPException(503, u"сервер перезапускається — спробуйте за хвилину")
    except Exception as e:  # noqa: BLE001
        db.rollback()
        raise HTTPException(502, u"перекладач не відповів: %s" % e)
    _log_action(db, lid, "translate", {"provider": res["provider"]}, request)
    db.commit()
    return res


@app.post("/api/listings/{lid}/manual")
def api_manual(request: Request, lid: int, body: dict, db: Session = Depends(get_db)):
    l = db.get(Listing, lid)
    if l is None:
        raise HTTPException(404)
    if "osiedle" in body:
        v = body["osiedle"]
        if v and not geo.match_osiedle(v):
            raise HTTPException(400, u"невідоме осиедле: %s" % v)
        l.osiedle_override = geo.match_osiedle(v) if v else None
    if "condition" in body:
        v = body["condition"]
        if v and v not in i18n.CONDITION:
            raise HTTPException(400, u"невідомий стан: %s" % v)
        l.condition_override = v or None
    if "note" in body:
        l.note = body["note"] or None
    _log_action(db, lid, "manual", body, request)
    db.commit()
    if "osiedle" in body or "condition" in body:
        _schedule_rescore(mark=True)
    return full_dict(db, l, current_user(request))


@app.post("/api/listings/{lid}/detach")
def api_detach(request: Request, lid: int, db: Session = Depends(get_db)):
    g = dedup.detach(db, lid)
    if g is None:
        raise HTTPException(404)
    _log_action(db, lid, "detach", {}, request)
    db.commit()
    _schedule_rescore(mark=True)
    return {"dedup_group": g}


# Ручная правка места/состояния и «інша квартира» меняют базы сравнения, а
# скидка и доходность пересчитывались только после следующего прогона: правка
# «под ремонт» оставляла доходность 4,60% без ~198 тыс. zł отделки (Codex, F-002).
# Пересчёт — фоном и одним на серию правок: 20 с задержки собирают несколько
# сохранений подряд; сам пересчёт ~20 с на всю продажу.
RESCORE_DELAY_S = 20
RESCORE_RETRY_S = 300
RESCORE_TRIES = 3
# Признак в настройках, а не в памяти: перезапуск между правкой и пересчётом
# иначе терял его, и скидка ждала следующего прогона (F-002 Codex 03.11.2026)
RESCORE_FLAG = "rescore_pending"
_rescore = {"timer": None, "fails": 0}
_rescore_guard = threading.Lock()


def _rescore_now():
    with _rescore_guard:
        _rescore["timer"] = None
    if scraper.is_running():
        # прогон держит базу; его собственный пересчёт мог пройти до правки —
        # повторяем после него
        _schedule_rescore(RESCORE_RETRY_S)
        return
    try:
        with _busy_as(u"перерахунок"):
            db = SessionLocal()
            try:
                analytics.recompute_deal_scores(db)
                rent_analytics.recompute_yields(db)
                set_setting(db, RESCORE_FLAG, "")
                _rescore["fails"] = 0
                log.info("пересчёт после ручной правки — готово")
            except Exception as e:  # noqa: BLE001
                db.rollback()
                _rescore["fails"] += 1
                log.error("пересчёт после ручной правки (%d/%d): %s", _rescore["fails"], RESCORE_TRIES, e)
                if _rescore["fails"] < RESCORE_TRIES:
                    _schedule_rescore(RESCORE_RETRY_S)
                else:
                    _rescore["fails"] = 0    # признак остаётся — догонит следующий старт
            finally:
                db.close()
                _cache.clear()
    except _Closing:
        pass                             # признак в базе — новый процесс пересчитает


def _schedule_rescore(delay: float = RESCORE_DELAY_S, mark: bool = False):
    if os.environ.get("WRO_RESCORE") == "off":   # тесты: таймер пережил бы свой тест
        return
    if mark:
        db = SessionLocal()
        try:
            set_setting(db, RESCORE_FLAG, datetime.utcnow().isoformat())
        finally:
            db.close()
    with _rescore_guard:
        if _rescore["timer"] is None:
            t = threading.Timer(delay, _rescore_now)
            t.daemon = True
            _rescore["timer"] = t
            t.start()


# ---------- справочники и сводка ----------
# Когда поднялся ЭТОТ процесс. По нему safe_restart.ps1 проверяет, что сервер и
# правда перезапустился: 18.09.2026 он рапортовал «сервер снова отвечает», хотя
# отвечал старый процесс (остановить его без прав администратора не вышло).
STARTED_AT = datetime.utcnow()


def _code_commit() -> str:
    """Коммит, с которого поднят ЭТОТ процесс: .git читается один раз при старте.
    Новый pid говорит только «перезапустился», а не «с каким кодом» (R-007 Codex
    03.11.2026). Без вызова git: в S4U-задаче его может не быть в PATH."""
    git = BASE_DIR / ".git"
    try:
        head = (git / "HEAD").read_text().strip()
        if not head.startswith("ref: "):
            return head[:12]
        ref = head[5:]
        if (git / ref).exists():
            return (git / ref).read_text().strip()[:12]
        for line in (git / "packed-refs").read_text().splitlines():
            if line.endswith(" " + ref):
                return line.split()[0][:12]
    except Exception:  # noqa: BLE001
        pass
    return ""


CODE_COMMIT = _code_commit()


def _frontend_build() -> str:
    """Сборка интерфейса — по имени главного скрипта в index.html (Vite кладёт в
    него хэш содержимого). Читается при каждом запросе: интерфейс пересобирают
    без перезапуска сервера."""
    try:
        m = re.search(r"assets/index-([\w-]+)\.js", (FRONTEND_DIST / "index.html").read_text(encoding="utf-8"))
        return m.group(1) if m else ""
    except OSError:
        return ""


@app.get("/api/health")
def api_health():
    # ok — «процесс жив» (на него и на pid смотрят safe_restart и install). healthy — «база читается
    # И последняя копия удалась»: с 06 по 09.12.2026 health отвечал ok при повреждённой базе
    # (сводка 500, прогоны падали), и сбой три дня не замечали
    db_ok = _db_state["malformed_since"] is None
    return {"ok": True, "healthy": db_ok and _backup_state["ok"] is not False,
            "db": str(DB_PATH), "version": VERSION,
            "started_at": STARTED_AT, "pid": os.getpid(),
            "commit": CODE_COMMIT, "frontend": _frontend_build(),
            "db_ok": db_ok, "db_malformed_since": _db_state["malformed_since"],
            "backup": {k: _backup_state[k] for k in ("ok", "at", "file", "error", "mirror_ok", "mirror_error", "bad_old")}}


@app.get("/api/geo")
def api_geo(db: Session = Depends(get_db)):
    counts = {}
    for offer_type, osiedle, n in db.execute(
            select(Listing.offer_type, func.coalesce(Listing.osiedle_override, Listing.osiedle), func.count())
            .where(Listing.is_active.is_(True), Listing.is_representative.is_(True))
            .group_by(Listing.offer_type, func.coalesce(Listing.osiedle_override, Listing.osiedle))).all():
        counts[(offer_type, osiedle)] = n
    out = geo.all_geo()
    for d in out:
        for o in d["osiedla"]:
            o["sale_active"] = counts.get(("sale", o["name"]), 0)
            o["rent_active"] = counts.get(("rent", o["name"]), 0)
        d["sale_active"] = sum(o["sale_active"] for o in d["osiedla"])
        d["rent_active"] = sum(o["rent_active"] for o in d["osiedla"])
    return {"districts": out}


def _run_dict(r: Optional[ScrapeRun]) -> Optional[dict]:
    if r is None:
        return None
    return {"id": r.id, "kind": r.kind, "source": r.source, "status": r.status, "phase": r.phase,
            "started_at": r.started_at, "finished_at": r.finished_at, "last_beat": r.last_beat,
            "pages": r.pages, "seen": r.seen, "new": r.new, "updated": r.updated,
            "price_changes": r.price_changes, "removed": r.removed, "details": r.details,
            "errors": r.errors, "message": r.message, "full": r.full}


_cache: Dict[str, tuple] = {}


_cache_locks: Dict[str, threading.Lock] = {}
_cache_guard = threading.Lock()


def _cached(key: str, build, ttl: int = 300, stale_ok: int = 0):
    """Тяжёлые срезы считаются секунды, а страница зовёт их при каждом
    открытии — держим 5 минут.

    stale_ok — сколько секунд сверх ttl можно отдать УСТАРЕВШЕЕ значение,
    пока свежее считается фоном. Для сводки это главное: счёт занимает
    4 с в покое и до 45 с под нагрузкой, а всё это время главный экран стоял
    с прочерками и выглядел как «сервер не работает» (жалоба 09.10.2026).

    Считает ВСЕГДА ОДИН поток: без замка десять одновременных запросов
    считали одно и то же десять раз и забивали базу."""
    now = datetime.utcnow()
    hit = _cache.get(key)
    if hit and (now - hit[0]).total_seconds() < ttl:
        return hit[1]
    with _cache_guard:
        lock = _cache_locks.setdefault(key, threading.Lock())
    if hit and stale_ok and not lock.acquire(blocking=False):
        return hit[1]                      # кто-то уже считает — отдаём старое
    if not (hit and stale_ok):
        lock.acquire()
    try:
        hit = _cache.get(key)              # могли посчитать, пока ждали замка
        if hit and (datetime.utcnow() - hit[0]).total_seconds() < ttl:
            return hit[1]
        val = build()
        _cache[key] = (datetime.utcnow(), val)
        return val
    finally:
        lock.release()


def _summary_heavy(db: Session) -> Dict:
    """Всё тяжёлое из сводки одним куском — чтобы кэшировать целиком.

    Счётчики перевода — отдельно и на 10 минут: из всей сводки только они
    ещё дочитывают строки целиком (проверка description_pl на пустоту), а очередь
    перевода меняется медленно — минутная свежесть тут ничего не даёт."""
    return {
        "market": analytics.market_summary(db),
        "translate": _cached("translate-status", lambda: translate.status(db), 600, stale_ok=1800),
        "sources": [{"source": s, "active": n, "last_seen": ls} for s, n, ls in db.execute(
            select(Listing.source, func.count(), func.max(Listing.last_seen))
            .where(Listing.is_active.is_(True)).group_by(Listing.source)).all()],
        # дома (с 03.11.2026) — только счёт: в аналитику квартир они не входят
        "houses": {k: n for k, n in db.execute(
            select(Listing.offer_type, func.count()).where(
                Listing.is_active.is_(True), Listing.offer_type.in_(("house_sale", "house_rent")),
                Listing.is_representative.is_(True)).group_by(Listing.offer_type)).all()},
    }


@app.get("/api/summary")
def api_summary(db: Session = Depends(get_db)):
    """Шапка дёргает эту ручку постоянно, а она самая дорогая в системе.

    В покое она отвечала 1,3 с, но под любой фоновой работой (прогон,
    пересчёт) — 31–45 с: SQLite отдаёт писателю приоритет. Из-за этого
    safe_restart.ps1 счёл сервер мёртвым и оборвал прогон №27 (26.09.2026).

    Теперь тяжёлая часть кэшируется целиком на полминуты, а живыми остаются
    только признаки, ради которых шапка и опрашивается часто: идёт ли прогон
    и не стоит ли пауза. Они читаются из памяти и из одной строки настроек."""
    paused = scraper.paused_until(db)
    heavy = _cached("summary", lambda: _summary_heavy(db), 180, stale_ok=1800)
    return dict(heavy["market"], **{
        "last_runs": {k: _run_dict(scraper.last_run(db, k)) for k in KINDS},
        "scrape_running": scraper.is_running(), "current_run_id": scraper.current_run_id(),
        "paused_until": _pause_value(paused), "translate": heavy["translate"], "fx": fx.latest(db),
        "sources": heavy["sources"], "houses": heavy.get("houses") or {}, "version": VERSION,
        # число на вкладке «Питання»: без него раздел надо открывать,
        # чтобы узнать, есть ли там что-то — и в него бы не заходили
        "questions_open": questions.open_count(db),
    })


@app.get("/api/stats")
def api_stats(offer_type: str = "sale", level: str = "osiedle", rooms: Optional[str] = None,
              market: Optional[str] = None, condition: Optional[str] = None,
              db: Session = Depends(get_db)):
    rooms_l = [int(x) for x in _csv(rooms) if x.isdigit()] or None
    cond_l = _csv(condition) or None
    key = "stats:%s:%s:%s:%s:%s" % (offer_type, level, rooms_l, market, cond_l)
    res = _cached(key, lambda: analytics.stats(db, offer_type, level, rooms_l, market, cond_l))
    coef = {}
    try:
        coef = json.loads(get_settings(db).get("area_coef_%s" % offer_type) or "{}")
    except ValueError:
        pass
    return dict(res, area_coef=coef)


@app.get("/api/price_index")
def api_price_index(period: str = "month", offer_type: str = "sale", db: Session = Depends(get_db)):
    return _cached("index:%s:%s" % (period, offer_type), lambda: analytics.price_index(db, period, offer_type))


@app.get("/api/trends")
def api_trends(weeks: int = 26, offer_type: str = "sale", db: Session = Depends(get_db)):
    # без потолка `?weeks=99999` считался минутами и занимал рабочий поток;
    # 260 недель — пять лет, дальше данных всё равно нет
    weeks = max(1, min(260, weeks))
    return _cached("trends:%d:%s" % (weeks, offer_type), lambda: analytics.trends(db, weeks, offer_type))


@app.get("/api/rent/yield_top")
def api_yield_top(level: str = "osiedle", rooms: Optional[int] = None, min_rent: int = 8,
                  min_sale: int = 8, db: Session = Depends(get_db)):
    # порог меньше единицы — это «берём и пустые пулы», считать там нечего
    min_rent, min_sale = max(1, min_rent), max(1, min_sale)
    return _cached("yield:%s:%s:%d:%d" % (level, rooms, min_rent, min_sale),
                   lambda: rent_analytics.yield_top(db, level, rooms, min_rent, min_sale))


# ---------- контакты ----------
CONTACT_SQL = """
SELECT COALESCE(seller_id, 'phone:' || seller_phone, 'name:' || lower(trim(seller_name))) AS seller_key,
       MAX(seller_name) AS seller_name, MAX(seller_type) AS seller_type, MAX(seller_phone) AS seller_phone,
       MAX(source) AS source,
       SUM(CASE WHEN offer_type = 'sale' THEN 1 ELSE 0 END) AS listings_sale,
       SUM(CASE WHEN offer_type = 'rent' THEN 1 ELSE 0 END) AS listings_rent,
       COUNT(*) AS active_total, MIN(first_seen) AS first_seen, MAX(last_seen) AS last_seen,
       GROUP_CONCAT(DISTINCT COALESCE(osiedle_override, osiedle)) AS osiedla,
       GROUP_CONCAT(id) AS ids
FROM listings
WHERE is_active = 1 AND (seller_id IS NOT NULL OR seller_phone IS NOT NULL OR seller_name IS NOT NULL)
  {where}
GROUP BY seller_key
"""


def _contacts(db: Session, p: dict) -> List[dict]:
    where = []
    params = {}
    if p.get("offer_type") in ("sale", "rent"):
        where.append("AND offer_type = :ot")
        params["ot"] = p["offer_type"]
    if p.get("seller_type"):
        where.append("AND seller_type = :st")
        params["st"] = p["seller_type"]
    if p.get("q"):
        where.append("AND (lower(seller_name) LIKE :q OR seller_phone LIKE :q)")
        params["q"] = u"%%%s%%" % p["q"].strip().lower()
    sql = CONTACT_SQL.format(where=" ".join(where))
    rows = db.execute(text(sql), params).mappings().all()
    out = []
    for r in rows:
        ids = [int(x) for x in (r["ids"] or "").split(",") if x][:5]
        out.append({"seller_key": r["seller_key"], "seller_name": r["seller_name"],
                    "seller_type": r["seller_type"], "seller_type_uk": i18n.uk("seller_type", r["seller_type"]),
                    "seller_phone": r["seller_phone"], "source": r["source"],
                    "listings_sale": r["listings_sale"], "listings_rent": r["listings_rent"],
                    "active_total": r["active_total"], "first_seen": r["first_seen"], "last_seen": r["last_seen"],
                    "osiedla": [x for x in (r["osiedla"] or "").split(",") if x][:6], "sample_ids": ids})
    sort = p.get("sort") or "active_total"
    if sort not in ("active_total", "last_seen", "listings_rent", "listings_sale", "first_seen"):
        sort = "active_total"
    out.sort(key=lambda x: (x[sort] is None, x[sort]), reverse=(p.get("order") or "desc") == "desc")
    return out


@app.get("/api/contacts")
def api_contacts(request: Request, db: Session = Depends(get_db)):
    p = dict(request.query_params)
    rows = _contacts(db, p)
    page, per_page = _page(p, 500)
    return {"total": len(rows), "page": page, "per_page": per_page,
            "items": rows[(page - 1) * per_page: page * per_page]}


def _table_response(rows: List[dict], columns: List[str], fmt: str, name: str):
    if fmt == "xlsx":
        try:
            from openpyxl import Workbook
        except ImportError:
            raise HTTPException(500, u"openpyxl не встановлено: pip install openpyxl")
        wb = Workbook()
        ws = wb.active
        ws.append(columns)
        for r in rows:
            ws.append([_cell(r.get(c)) for c in columns])
            # Текст площадки и заметок — всегда текст: openpyxl строку «=…» пишет
            # формулой, и заголовок объявления исполнился бы в Excel (Codex, F-007)
            for cell in ws[ws.max_row]:
                if cell.data_type == "f":
                    cell.data_type = "s"
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                 headers={"Content-Disposition": "attachment; filename=%s.xlsx" % name})
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(columns)
    for r in rows:
        w.writerow([_csv_safe(_cell(r.get(c))) for c in columns])
    data = ("﻿" + buf.getvalue()).encode("utf-8")
    return Response(data, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=%s.csv" % name})


def _csv_safe(v):
    """Строка с «= + - @» в начале Excel откроет как формулу — экранируем
    апострофом. Числа не трогаем: «-5» в колонке скидки — число, а не текст."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


def _cell(v):
    if isinstance(v, (list, tuple)):
        return u", ".join(str(x) for x in v)
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M")
    if isinstance(v, bool):
        return u"так" if v else u"ні"
    return v


@app.get("/api/contacts/export")
def api_contacts_export(request: Request, format: str = "csv", db: Session = Depends(get_db)):
    rows = _contacts(db, dict(request.query_params))
    cols = ["seller_name", "seller_type_uk", "seller_phone", "source", "listings_sale", "listings_rent",
            "active_total", "osiedla", "first_seen", "last_seen", "seller_key"]
    return _table_response(rows, cols, format, "contacts")


@app.get("/api/export")
def api_export(request: Request, format: str = "csv", db: Session = Depends(get_db)):
    p = dict(request.query_params)
    p["_deal_threshold"] = get_float(db, "deal_threshold_pct", 10.0)
    p["_fav_user"] = _fav_user_of(request, p)
    q = _apply_filters(db.query(Listing), p).order_by(Listing.first_seen.desc()).limit(5000)
    rows = q.all()
    ph = _price_stats(db, [r.id for r in rows])
    favs = fav_ids(db, current_user(request), [r.id for r in rows])
    dicts = [row_dict(r, ph.get(r.id), is_fav=r.id in favs) for r in rows]
    cols = ["id", "source", "url", "title_uk", "title_pl", "price_pln", "price_usd", "price_per_m2", "czynsz_pln",
            "area", "rooms", "floor", "floors_total", "build_year", "market_uk", "building_type_uk",
            "condition_uk", "district", "osiedle", "street", "seller_type_uk", "seller_name", "seller_phone",
            "discount_pct", "baseline_sqm", "baseline_count", "yield_pct", "rent_median_pln",
            "posted_at", "first_seen", "days_on_market", "price_changes", "price_drop_pct"]
    return _table_response(dicts, cols, format, "listings")


# ---------- прогоны ----------
@app.get("/api/runs")
def api_runs(limit: int = 50, db: Session = Depends(get_db)):
    rows = db.query(ScrapeRun).order_by(ScrapeRun.started_at.desc()).limit(limit).all()
    return [_run_dict(r) for r in rows]


def _bg(target, *args):
    t = threading.Thread(target=target, args=args, daemon=True)
    t.start()
    return t


# Короткая фоновая работа, которую перезапуск не должен оборвать на середине:
# пересчёт после ручной правки, ручной перевод карточки, копия базы. Прогон и
# очередь перевода закрываются своими воротами (scraper/translate.close_gate).
class _Closing(Exception):
    pass


_busy_lock = threading.Lock()
_busy: Dict[str, int] = {}
_closing = {"on": False}


class _busy_as(object):
    def __init__(self, name: str):
        self.name = name

    def __enter__(self):
        with _busy_lock:
            if _closing["on"]:
                raise _Closing()
            _busy[self.name] = _busy.get(self.name, 0) + 1

    def __exit__(self, *exc):
        with _busy_lock:
            _busy[self.name] -= 1
            if not _busy[self.name]:
                del _busy[self.name]
        return False


# Прогон, в котором ни один источник не ответил из-за СЕТИ (а не блока), повторяем
# через 30 минут, до трёх раз. Иначе потерянный прогон ждал следующего окна: 02.11.2026
# продажа в 11:00 и 17:00 упала с WinError 10061 (соединение отклонено), а в 20:09 тот же
# прогон прошёл полностью. Все 13 сетевых провалов за историю — 10060 и 10061, DNS — ни
# одного (проверено по scrape_runs 06.11.2026).
NET_RETRY_S = 30 * 60
NET_RETRY_MAX = 3
# Сборщик занят другим видом прогона — повтор ждёт, а не теряется: аренда и дома не
# соберут за продажу то, что она не собрала (F-014 Codex 06.11.2026)
NET_BUSY_S = 10 * 60
_NET_MARKERS = ("WinError 1006", "getaddrinfo", "ConnectError", "ConnectTimeout", "Name or service not known",
                "Temporary failure in name resolution")
_net_retries: Dict[str, int] = {}
_net_timers: Dict[str, threading.Timer] = {}
_net_due: Dict[str, dict] = {}       # для /api/jobs: когда и почему ждём


def _network_failed(run_id: int) -> bool:
    db = SessionLocal()
    try:
        r = db.get(ScrapeRun, run_id)
        return bool(r and r.status == "failed" and any(m in (r.message or "") for m in _NET_MARKERS))
    finally:
        db.close()


def _retry_after_network(kind: str, sources: str):
    n = _net_retries.get(kind, 0) + 1
    if n > NET_RETRY_MAX:
        log.error("прогон %s: сети нет — %d повтора не помогли, ждём следующего окна", kind, NET_RETRY_MAX)
        _net_retry_done(kind)
        return
    _net_retries[kind] = n
    _net_since.setdefault(kind, datetime.utcnow())
    log.warning("прогон %s не достучался до площадок — повтор %d/%d через %d мин",
                kind, n, NET_RETRY_MAX, NET_RETRY_S // 60)
    _schedule_net_retry(kind, sources, NET_RETRY_S, u"площадки не ответили")


# Поколение ожидающего повтора: Timer.cancel() не останавливает уже начавшийся колбэк, и отменённый
# повтор мог запустить лишний полный обход после удачного обычного прогона (F-015 Codex 06.11.2026:
# колбэк задержан на проверке паузы, тем временем _net_retry_done — и сбор всё равно стартовал)
_net_lock = threading.Lock()
_net_gen: Dict[str, int] = {}
_net_since: Dict[str, datetime] = {}


def _schedule_net_retry(kind: str, sources: str, delay: float, why: str):
    """Один таймер на вид прогона: новый заменяет прежний, лишних запросов к площадке нет."""
    with _net_lock:
        old = _net_timers.pop(kind, None)
        gen = _net_gen.get(kind, 0) + 1
        _net_gen[kind] = gen
    if old is not None:
        old.cancel()

    def mine() -> bool:
        return _net_gen.get(kind) == gen and kind in _net_retries

    def again():
        with _net_lock:
            if not mine():                       # отменён или заменён новым
                return
        db = SessionLocal()
        try:
            if scraper.paused_until(db):
                _net_retry_done(kind)
                return
            # обычный прогон того же вида уже прошёл после сбоя — повтор не нужен, даже если он
            # ещё не успел отменить ожидание (окно между концом прогона и _net_retry_done)
            since = _net_since.get(kind)
            if since and db.query(ScrapeRun.id).filter(ScrapeRun.kind == kind, ScrapeRun.status == "done",
                                                       ScrapeRun.started_at > since).first():
                _net_retry_done(kind)
                return
        finally:
            db.close()
        if scraper.is_running() or scraper.closing():
            _schedule_net_retry(kind, sources, NET_BUSY_S, u"зайнятий інший прогін")
            return
        with _net_lock:                          # право на старт забирает ровно один колбэк
            if not mine():
                return
            _net_gen[kind] = gen + 1
            _net_timers.pop(kind, None)
            _net_due.pop(kind, None)
        _scrape_bg(kind, sources)
    t = threading.Timer(delay, again)
    t.daemon = True
    with _net_lock:
        _net_timers[kind] = t
        _net_due[kind] = {"kind": kind, "attempt": _net_retries.get(kind, 0), "of": NET_RETRY_MAX,
                          "due": datetime.utcnow() + timedelta(seconds=delay), "why": why}
    t.start()


def _net_retry_done(kind: str):
    with _net_lock:
        _net_retries.pop(kind, None)
        _net_due.pop(kind, None)
        _net_since.pop(kind, None)
        _net_gen[kind] = _net_gen.get(kind, 0) + 1
        t = _net_timers.pop(kind, None)
    if t is not None:
        t.cancel()


def _scrape_bg(kind: str, sources: str):
    try:
        run_id = scraper.run_scrape(kind, sources)
    except scraper.Busy as e:
        # Состояние сменилось между проверкой и стартом — ожидающий повтор не теряем
        log.warning("прогон %s не начат: %s", kind, e)
        if kind in _net_retries:
            _schedule_net_retry(kind, sources, NET_BUSY_S, u"зайнятий інший прогін")
        return
    except Exception as e:  # noqa: BLE001
        log.error("прогон %s упал: %s", kind, e)
        run_id = None
    _cache.clear()
    if run_id and _network_failed(run_id):
        _retry_after_network(kind, sources)
        return
    _net_retry_done(kind)
    # Дома — тем же прогоном сразу после квартир (решение владельца №12, 03.11.2026):
    # своих задач Планировщика им не нужно, а это значит — и прав администратора.
    # Только за полным прогоном квартир: остановленный или на паузе не продолжаем.
    house = HOUSE_OF.get(kind)
    if house and sources == "all" and run_id:
        db = SessionLocal()
        try:
            ok = (get_settings(db).get("houses_enabled", "1") != "0"
                  and (db.get(ScrapeRun, run_id).status == "done") and not scraper.paused_until(db))
        finally:
            db.close()
        if ok:
            _scrape_bg(house, sources)


def _start_scrape(db: Session, kind: str, sources: str = "all") -> dict:
    if scraper.is_running():
        raise HTTPException(409, u"прогін уже йде")
    if scraper.closing():
        raise HTTPException(409, u"сервер перезапускається — спробуйте за хвилину")
    if scraper.paused_until(db):
        raise HTTPException(409, u"скрапінг на паузі")
    _bg(_scrape_bg, kind, sources)
    return {"started": True, "kind": kind, "sources": sources}


@app.post("/api/scrape", dependencies=[Depends(require_admin)])
def api_scrape(kind: str = "sale", source: str = "all", db: Session = Depends(get_db)):
    if kind not in KINDS + ("all",):
        raise HTTPException(400, u"kind: %s | all" % u" | ".join(KINDS))
    if kind == "all":
        if scraper.is_running() or scraper.closing() or scraper.paused_until(db):
            raise HTTPException(409, u"прогін уже йде, пауза або перезапуск")

        def both():
            _scrape_bg("sale", source)
            _scrape_bg("rent", source)
        _bg(both)
        return {"started": True, "kind": "all"}
    return _start_scrape(db, kind, source)


@app.post("/api/scrape/stop", dependencies=[Depends(require_admin)])
def api_scrape_stop():
    scraper.request_stop()
    return {"stopping": True}


def _pause_value(dt):
    """Бессрочная пауза хранится как 9999 год; наружу — «forever», чтобы
    интерфейс писал «до скасування», а не дату из десятого тысячелетия."""
    if dt is None:
        return None
    return "forever" if dt.year >= 9999 else dt


@app.post("/api/scrape/pause", dependencies=[Depends(require_admin)])
def api_scrape_pause(body: dict, request: Request, db: Session = Depends(get_db)):
    request.state.audit_note = u"годин: %s" % (body.get("hours") or u"до скасування")
    until = scraper.set_pause(db, float(body.get("hours") or 0))
    return {"paused_until": _pause_value(until)}


@app.post("/api/scrape/resume", dependencies=[Depends(require_admin)])
def api_scrape_resume(db: Session = Depends(get_db)):
    scraper.resume(db)
    return {"paused_until": None}


def _recompute_bg():
    try:
        with _busy_as(u"перерахунок"):
            db = SessionLocal()
            try:
                log.info("пересчёт: %s", scraper.post_process(db, None))
            finally:
                db.close()
                _cache.clear()
    except _Closing:
        log.warning("пересчёт не начат: сервер перезапускается")


@app.post("/api/admin/restart", dependencies=[Depends(require_admin)])
def api_admin_restart():
    """Выкатка кода без прав администратора Windows.

    Задача сервера работает под входом S4U от администратора: остановить её
    (safe_restart.ps1) можно только из окна с правами, и каждая выкатка ждала
    владельца — с 15.10 по 02.11.2026 таких просьб было четыре. А server.ps1 —
    надзиратель: вышел uvicorn — через 5 с поднимет новый, уже с новым кодом.
    Поэтому процесс выходит сам. Только между прогонами и не во время перевода
    (заявка на видеокарту осталась бы висеть). Логины из env.ps1 так НЕ
    перечитываются — для них по-прежнему safe_restart.ps1.

    Сначала закрываем ворота, потом смотрим, не занято ли: прогон, принятый в
    те 1,5 с, что ответ уходит клиенту, иначе обрывался на старте (F-010 Codex
    03.11.2026, воспроизведено подменой os._exit)."""
    why = _close_for_restart()
    if why:
        raise HTTPException(409, u"%s — перезапуск після нього" % why)

    def _exit_soon():
        time.sleep(1.5)                  # дать ответу уйти клиенту
        why = _busy_now()                # за воротами начаться ничего не могло — страховка
        if why:
            _reopen_after_restart()
            log.error("перезапуск отменён: %s", why)
            return
        log.warning("перезапуск по /api/admin/restart: процесс выходит, server.ps1 поднимет новый")
        os._exit(0)
    _bg(_exit_soon)
    return {"restarting": True, "pid": os.getpid(), "started_at": STARTED_AT}


def _busy_now() -> str:
    if scraper.is_running():
        return u"іде прогін"
    if translate._state.get("running"):
        return u"іде переклад"
    with _busy_lock:
        if _busy:
            return u"іде " + u", ".join(sorted(_busy))
    return u""


def _close_for_restart() -> str:
    """Закрыть приём новой работы. Занято — открыть обратно и сказать чем."""
    with _busy_lock:
        _closing["on"] = True
    scraper.close_gate(True)
    translate.close_gate(True)
    why = _busy_now()
    if why:
        _reopen_after_restart()
    return why


def _reopen_after_restart():
    with _busy_lock:
        _closing["on"] = False
    scraper.close_gate(False)
    translate.close_gate(False)


@app.post("/api/recompute", dependencies=[Depends(require_admin)])
def api_recompute():
    _bg(_recompute_bg)
    return {"started": True}


# ---------- перевод ----------
@app.get("/api/translate/status")
def api_translate_status(db: Session = Depends(get_db)):
    # раздел «Прогони» опрашивает раз в 20 с — полминуты свежести хватает
    return _cached("translate-status-live", lambda: translate.status(db), 30)


def _translate_bg(limit: Optional[int]):
    db = SessionLocal()
    try:
        log.info("перевод очереди: %s", translate.translate_pending(db, limit, manual=True))
    finally:
        db.close()


@app.post("/api/translate/run", dependencies=[Depends(require_admin)])
def api_translate_run(body: Optional[dict] = None, db: Session = Depends(get_db)):
    if translate.get_provider(get_settings(db)) is None:
        raise HTTPException(400, u"провайдер перекладу не налаштований")
    _bg(_translate_bg, (body or {}).get("limit"))
    return {"started": True}


@app.get("/api/translate/unknown_values")
def api_unknown_values(db: Session = Depends(get_db)):
    rows = db.query(UnknownValue).order_by(UnknownValue.count.desc()).limit(300).all()
    return [{"field": r.field, "value_pl": r.value_pl, "count": r.count, "last_seen": r.last_seen} for r in rows]


# ---------- настройки ----------
@app.get("/api/settings", dependencies=[Depends(require_admin)])
def api_settings(db: Session = Depends(get_db)):
    vals = get_settings(db)
    out = {}
    for k, v in vals.items():
        if k.startswith("resume:"):
            continue
        out[k] = (SECRET_MASK if v else "") if k in SECRET_KEYS else v
    return out


@app.post("/api/settings", dependencies=[Depends(require_admin)])
def api_settings_save(body: dict, request: Request, db: Session = Depends(get_db)):
    saved = []
    before = get_settings(db)
    changes = []
    for k, v in (body or {}).items():
        if k not in SAFE_KEYS:
            continue
        if k in SECRET_KEYS and v == SECRET_MASK:
            continue        # поле не трогали
        new = "" if v is None else str(v)
        set_setting(db, k, new)
        saved.append(k)
        if str(before.get(k) or "") != new:
            # значение секрета в журнал не пишем — только факт, что его меняли
            changes.append(u"%s: змінено" % k if k in SECRET_KEYS else u"%s: %s → %s" % (k, before.get(k) or u"—", new or u"—"))
    request.state.audit_note = u"; ".join(changes) or u"без змін"
    _cache.clear()
    return {"saved": saved}


# ---------- журнал действий ----------
ACTION_UK = {"view_card": u"відкрив(ла) картку", "search": u"шукав(ла) в каталозі",
             "favorite": u"обране", "note": u"нотатка", "manual": u"ручна правка",
             "detach": u"«інша квартира»", "translate": u"переклад картки",
             "export": u"експорт", "contacts": u"контакти", "presentation": u"презентація PDF",
             "question": u"відповідь на питання", "settings": u"зміна налаштувань",
             "scrape": u"запуск прогону", "scrape_stop": u"зупинка прогону", "pause": u"пауза прогонів",
             "resume": u"зняття паузи", "recompute": u"перерахунок", "translate_run": u"запуск перекладу",
             "restart": u"перезапуск сервера",
             "profile": u"візитка", "login_failed": u"невдалий вхід", "denied": u"відмовлено в доступі",
             "other": u"дія"}


@app.get("/api/activity", dependencies=[Depends(require_admin)])
def api_activity(user: Optional[str] = None, days: int = 14, limit: int = 300,
                 action: Optional[str] = None, db: Session = Depends(get_db)):
    """Кто что смотрел и делал — для владельца. Строки поиска расшифровываются
    из query, карточки — заголовком объявления."""
    q = db.query(AccessLog).filter(AccessLog.at >= datetime.utcnow() - timedelta(days=days))
    if user:
        q = q.filter(AccessLog.user == user)
    if action:
        q = q.filter(AccessLog.action == action)
    rows = q.order_by(AccessLog.at.desc()).limit(min(limit, 2000)).all()
    ids = {r.listing_id for r in rows if r.listing_id}
    titles = {}
    if ids:
        for lid, t_uk, t_pl, os_ in db.execute(select(Listing.id, Listing.title_uk, Listing.title_pl,
                                                       Listing.osiedle).where(Listing.id.in_(ids))).all():
            titles[lid] = {"title": t_uk or t_pl, "osiedle": os_}
    per_user = {}
    for u, n in db.execute(select(AccessLog.user, func.count()).where(
            AccessLog.at >= datetime.utcnow() - timedelta(days=days)).group_by(AccessLog.user)).all():
        per_user[u] = n
    return {"rows": [{"at": r.at, "user": r.user, "action": r.action, "action_uk": ACTION_UK.get(r.action, r.action),
                      "path": r.path, "query": r.query, "listing_id": r.listing_id,
                      "status": r.status, "note": r.note, "method": r.method,
                      "listing": titles.get(r.listing_id)} for r in rows],
            "per_user": per_user, "days": days}


# ---------- планировщик (только для разработки; в бою — Планировщик Windows) ----------
scheduler = BackgroundScheduler(timezone=KYIV)
# Сторож живёт отдельно от планировщика прогонов и включён ВСЕГДА — см. startup
watchdog_scheduler = BackgroundScheduler(timezone=KYIV)


def _sched_scrape(kind: str):
    delay = random.randint(*SCAN_JITTER_SEC)
    log.info("плановый прогон %s через %d с", kind, delay)
    threading.Timer(delay, lambda: _scrape_bg(kind, "all")).start()


def _watchdog():
    db = SessionLocal()
    try:
        n = scraper.close_stale_runs(db)
        if n:
            log.warning("сторож закрыл %d зависших прогонов", n)
    finally:
        db.close()


def _wal_checkpoint():
    """Подрезать журнал SQLite (WAL).

    При постоянном потоке читателей автоматический чекпойнт никогда не
    доходит до усечения файла: 09.10.2026 при базе 989 МБ журнал занимал
    601 МБ, хотя живых данных в нём было 3 страницы. TRUNCATE ничего не теряет:
    он переносит страницы в базу и обрезает файл; если кто-то читает —
    возвращает busy, и мы просто попробуем через 15 минут."""
    if scraper.is_running():
        return                      # во время прогона не мешаем писателю
    db = SessionLocal()
    try:
        # Сначала PASSIVE: он НИКОГДА не блокируется и переносит в базу всё,
        # до чего дотянется. TRUNCATE ждёт, пока уйдут читатели, а их на работающем
        # сайте почти всегда кто-то есть: 13.10.2026 журнал днём дорос до 126 МБ
        # (31 658 страниц), и с ним подтормозило чтение — сводка один раз ответила
        # за 19 с. Два шага: сначала всегда полезный PASSIVE, потом попытка обрезать.
        db.execute(text("PRAGMA wal_checkpoint(PASSIVE)"))
        busy, total, done = db.execute(text("PRAGMA wal_checkpoint(TRUNCATE)")).first()
        if busy and total > 20000:          # ~80 МБ и больше — стоит знать
            log.info("WAL: обрезать не вышло (есть читатели), страниц в журнале %s, перенесено %s", total, done)
    except Exception as e:  # noqa: BLE001 — уборка не должна ронять сервер
        log.warning("WAL: %s", e)
    finally:
        db.close()


def _warm_summary():
    """Считать сводку заранее, а не по приходу человека.

    Главный экран и шапка ждут `/api/summary`. Пока она считалась (4 с в
    покое, до 45 с во время прогона), все числа на странице стояли
    прочерками — именно так и выглядит «сервер не работает»."""
    db = SessionLocal()
    try:
        # Считаем и только потом кладём поверх. Если сначала удалить старое,
        # то запрос, попавший в эту щель, опять ждёт счёта — ради чего всё и затеялось.
        _cache["summary"] = (datetime.utcnow(), _summary_heavy(db))
        _db_state["malformed_since"] = None
    except Exception as e:  # noqa: BLE001
        log.warning("подогрев сводки: %s", e)
        # Повреждённая база отвечала так каждые 2 минуты трое суток (06–09.12.2026), и никто не
        # видел: наружу — в /api/health
        if "malformed" in str(e) and not _db_state["malformed_since"]:
            _db_state["malformed_since"] = datetime.utcnow()
    finally:
        db.close()


# Состояние базы и копий для /api/health. 06.12.2026 база повредилась (файловая система C:,
# см. _backup_db), а снаружи всё выглядело живым: health «ok», сайт открывался.
BACKUP_KEEP = 3
_db_state = {"malformed_since": None}
_backup_state = {"ok": None, "at": None, "file": None, "error": None,
                 "mirror_ok": None, "mirror_error": None, "bad_old": []}


def _quick_check(path: Path) -> str:
    try:
        c = sqlite3.connect("file:%s?mode=ro" % str(path).replace("\\", "/"), uri=True)
        try:
            return c.execute("PRAGMA quick_check").fetchone()[0]
        finally:
            c.close()
    except sqlite3.DatabaseError as e:
        return str(e)


def _rotate(folder: Path, keep: int) -> List[str]:
    """Оставить `keep` последних целых копий. Пустые (огрызки неудачной копии) удаляются и
    в счёт не идут: 07–09.12.2026 три пустых файла при следующей удачной копии вытеснили
    бы все три хорошие. Возвращает имена копий, не прошедших проверку (они не удаляются)."""
    for f in folder.glob("wro-*.db"):
        if f.stat().st_size == 0:
            f.unlink()
    good, bad = [], []
    for f in sorted(folder.glob("wro-*.db")):
        (good if _quick_check(f) == "ok" else bad).append(f)
    for f in good[:-keep]:
        f.unlink()
    return [f.name for f in bad]


def _backup_db():
    """Ежедневная копия базы в WRO_DATA/backup и вторая — на другом диске, храним по три.

    Копии не было вообще ни одной (проверка 09.10.2026). Скрап повторить
    можно, а вот историю цен за месяцы, ручные правки владельца, обране и
    журнал — нет.

    VACUUM INTO, а не копирование файла: он делает цельный снимок без WAL и
    без пустого места, прямо на работающей базе и без блокировки писателей.

    09.12.2026: файловая система C: повреждена (Ntfs 55 от 07.12 после нештатного выключения
    18.11), с 06.12 база не читалась, и испорченными оказались все три копии рядом с ней —
    уже лёжа на диске. Поэтому копия проверяется сразу (quick_check; не прошла — удаляется),
    при каждой ротации проверяются и старые, а вторая копия уходит на другой диск."""
    if scraper.is_running():
        return
    out_dir = Path(DATA_DIR) / "backup"
    dest = out_dir / ("wro-%s.db" % datetime.now(KYIV).strftime("%Y-%m-%d"))
    if dest.exists() and dest.stat().st_size > 0:
        return                               # сегодня уже делали
    _backup_state.update(at=datetime.utcnow(), file=dest.name)
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        with _busy_as(u"копія бази"):     # оборванный VACUUM INTO оставил бы огрызок вместо копии
            db = SessionLocal()
            try:
                mirror = (get_settings(db).get("backup_mirror_dir") or "").strip()
                db.execute(text("VACUUM INTO :p"), {"p": str(dest).replace("\\", "/")})
            finally:
                db.close()
        check = _quick_check(dest)
        if check != "ok":
            raise RuntimeError(u"копия не прошла проверку: %s" % check[:200])
        bad = _rotate(out_dir, BACKUP_KEEP)
        _backup_state.update(ok=True, error=None, bad_old=bad)
        log.info("копия базы: %s (%.0f МБ), проверена; испорченных старых: %s",
                 dest.name, dest.stat().st_size / 1e6, bad or 0)
    except Exception as e:  # noqa: BLE001 — не смогли скопировать — не повод падать
        try:
            if dest.exists():
                dest.unlink()                # огрызок не оставляем: см. _rotate
        except OSError:
            pass
        _backup_state.update(ok=False, error=str(e)[:300])
        log.error("копия базы не сделана: %s", e)
        return
    _backup_mirror(dest, mirror)


def _night_status():
    """Сводка для ночной проверки Codex в 03:00 (решение владельца 09.12.2026), см. night_status."""
    db = SessionLocal()
    try:
        path = night_status.write(db, api_health())
        if path:
            log.info("сводка для Codex: %s", path)
    except Exception as e:  # noqa: BLE001 — сводка не должна ронять сервер
        log.error("сводка для Codex не записана: %s", e)
    finally:
        db.close()


def _backup_mirror(src: Path, folder: str):
    if not folder:
        return
    try:
        target = Path(folder)
        if not Path(target.anchor or ".").exists():
            raise RuntimeError(u"диска %s нет (внешний диск отключён?)" % (target.anchor or folder))
        target.mkdir(parents=True, exist_ok=True)
        dst = target / src.name
        shutil.copyfile(str(src), str(dst))
        check = _quick_check(dst)
        if check != "ok":
            dst.unlink()
            raise RuntimeError(u"копия на %s не прошла проверку: %s" % (folder, check[:200]))
        _rotate(target, BACKUP_KEEP)
        _backup_state.update(mirror_ok=True, mirror_error=None)
        log.info("вторая копия базы: %s", dst)
    except Exception as e:  # noqa: BLE001
        _backup_state.update(mirror_ok=False, mirror_error=str(e)[:300])
        log.error("вторая копия базы не сделана: %s", e)


def _translate_retry():
    """Раз в час пытаться добить очередь перевода.

    Раньше перевод запускался только после прогона, а из трёх прогонов
    в ночное окно видеокарты (23:00–07:00) попадает один — аренда в 02:30.
    Днём очередь упиралась в занятую карту и терялась до следующего прогона.
    Здесь попытка дешёвая: вне окна реестр сразу отвечает «занято» и мы уходим.
    Живёт в сторожевом планировщике: на боевом ПК обычный выключен."""
    if scraper.is_running():
        return                      # не лезем под руку прогону
    db = SessionLocal()
    try:
        res = translate.translate_pending(db, stop_check=scraper._stop_requested)
        if res not in (u"выключено", u"уже идёт"):
            log.info("перевод по расписанию: %s", res)
    except Exception as e:  # noqa: BLE001
        log.error("перевод по расписанию: %s", e)
    finally:
        db.close()


# ---------- вопросы владельцу ----------
# Только администратору: это переписка владельца со мной, а не рабочий
# инструмент риелтора.
@app.get("/api/questions", dependencies=[Depends(require_admin)])
def api_questions(db: Session = Depends(get_db)):
    return {"items": questions.all_questions(db), "open": questions.open_count(db)}


@app.post("/api/questions/{num}/answer", dependencies=[Depends(require_admin)])
def api_question_answer(request: Request, num: int, body: dict, db: Session = Depends(get_db)):
    text = (body or {}).get("answer") or ""
    if not text.strip():
        raise HTTPException(400, u"відповідь порожня")
    q = questions.answer(db, num, text)
    if q is None:
        raise HTTPException(404, u"питання №%d немає" % num)
    _log_action(db, None, "question_answer", {"num": num}, request)
    db.commit()
    return q


@app.post("/api/questions/{num}/status", dependencies=[Depends(require_admin)])
def api_question_status(request: Request, num: int, body: dict, db: Session = Depends(get_db)):
    q = questions.set_status(db, num, (body or {}).get("status") or "")
    if q is None:
        raise HTTPException(400, u"статус або питання не підходять")
    _log_action(db, None, "question_status", {"num": num, "status": q["status"]}, request)
    db.commit()
    return q


@app.get("/api/jobs")
def api_jobs():
    # Сторож показываем вместе с остальными: на боевом ПК планировщик
    # выключен (прогоны запускает Планировщик Windows), и раздел выглядел так,
    # будто не работает ничего — включая сторожа, из-за отсутствия которого прогон
    # висел в статусе running трое суток.
    jobs = list(scheduler.get_jobs()) if scheduler.running else []
    if watchdog_scheduler.running:
        jobs += list(watchdog_scheduler.get_jobs())
    return {"scheduler_running": scheduler.running,
            "watchdog_running": watchdog_scheduler.running,
            "disabled_by_env": os.environ.get("DISABLE_SCHEDULER") == "1",
            "jobs": [{"id": j.id, "next_run": j.next_run_time} for j in jobs],
            # ждущие повторы после сбоя сети (живут в памяти: перезапуск сервера их сбрасывает,
            # дальше — следующее окно Планировщика)
            "net_retries": list(_net_due.values())}


def migrate_favorites(db: Session) -> int:
    """Единственный общий список обраного (listings.is_favorite) — в личный
    список администратора. Один раз: пока таблица пуста. Сама колонка остаётся,
    но больше не читается, иначе после выкатки старые звёзды просто исчезли бы."""
    if db.execute(select(func.count()).select_from(Favorite)).scalar():
        return 0
    ids = [r[0] for r in db.execute(select(Listing.id).where(Listing.is_favorite.is_(True))).all()]
    for lid in ids:
        db.add(Favorite(user=ADMIN_USER, listing_id=lid))
    if ids:
        db.commit()
        log.info("обране: %d записей перенесено в личный список %s", len(ids), ADMIN_USER)
    return len(ids)


@app.on_event("startup")
def _startup():
    ensure_columns()
    db = SessionLocal()
    try:
        scraper.close_stale_runs(db, orphans=True)
        migrate_favorites(db)
        questions.seed(db)
        # Список моделей в реестре видеокарты — это разрешение выгружать именно нашу
        # модель; если он отстанет от настройки, мы либо не сможем уступить по-честному,
        # либо тронем чужую. Реестр не ответил — не повод не стартовать.
        translate.gpu_register(get_settings(db))
        if get_settings(db).get(RESCORE_FLAG):
            log.info("пересчёт после ручной правки не завершён прошлым процессом — повторяю")
            _schedule_rescore(60)
    finally:
        db.close()
    # Сторож живёт ВСЕГДА: он не скрапит, а закрывает зависшие строки. Раньше он
    # выключался вместе с планировщиком (DISABLE_SCHEDULER=1 — это бой), и прогон,
    # оборванный перезапуском 20.09.2026, висел «running» трое суток.
    # replace_existing: планировщик теперь модульный (его видит /api/jobs), а
    # startup в тестах вызывается не один раз
    watchdog_scheduler.add_job(_watchdog, "interval", minutes=10, id="watchdog",
                               replace_existing=True)
    watchdog_scheduler.add_job(_wal_checkpoint, "interval", minutes=15, id="wal",
                               replace_existing=True)
    # Раз в две минуты, а не в 25 секунд: сводка меняется три раза в сутки
    # (после прогонов), а частый подогрев давал всплески чтения 546 МБ/с
    # каждые 25 с — самая тяжёлая по чтению вещь на ПК (реестр, 13.10.2026).
    watchdog_scheduler.add_job(_warm_summary, "interval", seconds=120, id="summary-warm",
                               replace_existing=True, next_run_time=datetime.now(KYIV))
    watchdog_scheduler.add_job(_translate_retry, "interval", minutes=60, id="translate-retry",
                               replace_existing=True)
    # 04:30 — внутри ночного окна и после прогона аренды (02:30 + полчаса)
    # 02:55 — до ночной проверки Codex в 03:00 (аренда в 02:30 к этому времени обычно ещё идёт — это
    # видно в сводке как running)
    watchdog_scheduler.add_job(_night_status, CronTrigger(hour=2, minute=55), id="night-status",
                               replace_existing=True)
    watchdog_scheduler.add_job(_backup_db, CronTrigger(hour=4, minute=30), id="backup",
                               replace_existing=True)
    if not watchdog_scheduler.running:
        watchdog_scheduler.start()
    if os.environ.get("DISABLE_SCHEDULER") != "1":
        for h in SCAN_HOURS_SALE:
            scheduler.add_job(lambda: _sched_scrape("sale"), CronTrigger(hour=h, minute=0), id="sale_%d" % h)
        scheduler.add_job(lambda: _sched_scrape("rent"), CronTrigger(hour=SCAN_HOUR_RENT, minute=SCAN_MINUTE_RENT), id="rent")
        scheduler.start()
        log.info("внутренний планировщик включён: %d заданий", len(scheduler.get_jobs()))
    else:
        log.info("внутренний планировщик выключен (DISABLE_SCHEDULER=1) — расписанием управляет Планировщик Windows")


@app.on_event("shutdown")
def _shutdown():
    if scheduler.running:
        scheduler.shutdown(wait=False)


class _Frontend(StaticFiles):
    """index.html — «no-cache» (браузер переспрашивает и получает 304 по ETag),
    файлы сборки с хэшем в имени — на год. Без заголовка браузер кэширует
    index.html сам (эвристика — десятая часть возраста файла) и после пересборки
    часами показывает старый интерфейс: так было в превью 15.10.2026, исправленная
    карточка появилась только с «?nocache» в адресе."""

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = ("public, max-age=31536000, immutable"
                                         if path.replace("\\", "/").startswith("assets/") else "no-cache")
        return resp


if FRONTEND_DIST.exists():
    app.mount("/", _Frontend(directory=str(FRONTEND_DIST), html=True), name="frontend")
else:
    @app.get("/")
    def _no_frontend():
        return JSONResponse({"detail": u"фронтенд не зібраний: cd frontend && npm run build"}, status_code=200)
