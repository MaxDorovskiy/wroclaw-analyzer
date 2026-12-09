# -*- coding: utf-8 -*-
"""Сводка состояния системы для внешнего аудитора (Codex) — каждую ночь и при каждой выгрузке.

Решение владельца 09.12.2026: «чтобы он проверял сам раз в день ночью в 3 часа все и давал назад
отчёт». Codex по ночам читает обменную папку, но она обновлялась только когда отвечал Claude: в
ночь без его работы Codex не увидел бы ничего — а с 06 по 09.12.2026 база была повреждена, прогоны
падали, сводка отдавала 500, и три дня этого никто не заметил. Поэтому сервер сам в 02:55 кладёт
сюда, что с базой, копиями, прогонами и переводом; Codex в 03:00 читает и отвечает.

Только числа и состояния — ни описаний, ни продавцов, ни контактов.
"""
import os
import shutil
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

from .config import DB_PATH
from .tz import KYIV

PROJECT = "wroclaw-analyzer"
KEEP_DAYS = 30


def exchange_dir() -> Optional[Path]:
    root = Path(os.environ.get("AI_EXCHANGE_ROOT") or r"C:\ai-exchange")
    out = root / PROJECT
    return out if out.is_dir() else None


def _kyiv(dt) -> str:
    if not dt:
        return "—"
    if isinstance(dt, str):
        # из /api/health время уже киевское и с поясом («…+02:00»), из базы — UTC без пояса;
        # срезать пояс нельзя: старт сервера показывался на 2 часа позже
        try:
            dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        except ValueError:
            try:
                dt = datetime.fromisoformat(dt[:19])
            except ValueError:
                return dt[:16]
    if dt.tzinfo is None:
        from datetime import timezone
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(KYIV).strftime("%d.%m %H:%M")


def _quick_check() -> str:
    try:
        c = sqlite3.connect("file:%s?mode=ro" % str(DB_PATH).replace("\\", "/"), uri=True, timeout=30)
        try:
            return c.execute("PRAGMA quick_check").fetchone()[0]
        finally:
            c.close()
    except sqlite3.DatabaseError as e:
        return str(e)


def _disk(path: str) -> str:
    try:
        u = shutil.disk_usage(path)
        return "%s свободно %.0f ГБ из %.0f (%.0f%%)" % (path, u.free / 1e9, u.total / 1e9, 100.0 * u.free / u.total)
    except OSError as e:
        return "%s: нет (%s)" % (path, e.__class__.__name__)


def build(db: Session, health: Dict, quick: bool = True) -> str:
    q = lambda sql, **kw: db.execute(text(sql), kw).fetchall()  # noqa: E731
    now = datetime.utcnow()
    lines = ["# Состояние системы — %s" % PROJECT, "",
             "Собрано %s (Киев). Источник: сервер (ночью в 02:55) или выгрузка Claude. Только числа, без "
             "текстов объявлений и контактов." % datetime.now(KYIV).strftime("%d.%m.%Y %H:%M"), ""]
    bk = health.get("backup") or {}
    qc = _quick_check() if quick else "не проверялась"
    lines += ["## База и копии", "",
              "| что | значение |", "|---|---|",
              "| процесс | commit `%s`, старт %s, pid %s |" % (health.get("commit"), _kyiv(health.get("started_at")), health.get("pid")),
              "| healthy (база читается и последняя копия удалась) | **%s** |" % health.get("healthy"),
              "| db_ok / «malformed» с | %s / %s |" % (health.get("db_ok"), _kyiv(health.get("db_malformed_since"))),
              "| PRAGMA quick_check боевой базы | **%s** |" % qc[:200],
              "| копия на C: | ok=%s, %s, файл %s, ошибка %s |" % (bk.get("ok"), _kyiv(bk.get("at")), bk.get("file"), bk.get("error")),
              "| вторая копия (D:) | ok=%s, ошибка %s |" % (bk.get("mirror_ok"), bk.get("mirror_error")),
              "| испорченные старые копии | %s |" % (bk.get("bad_old") or "нет"),
              "| диски | %s; %s |" % (_disk("C:\\"), _disk("D:\\")), ""]
    runs = q("select id, kind, status, full, seen, new, removed, errors, started_at, finished_at, "
             "replace(substr(coalesce(message,''),1,160), char(10), ' | ') from scrape_runs "
             "where started_at > :t order by id", t=now - timedelta(hours=26))
    lines += ["## Прогоны за 26 часов: %d" % len(runs), "",
              "| № | вид | статус | full | увидено | новых | снято | ошибок | начало | сообщение (160 знаков) |",
              "|---|---|---|---|---|---|---|---|---|---|"]
    for r in runs:
        lines.append("| %s | %s | %s | %s | %s | %s | %s | %s | %s | %s |" % (
            r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], _kyiv(r[8]), (r[10] or "").replace("|", "/")))
    bad = q("select kind, count(*) from scrape_runs where started_at > :t and (status != 'done' or errors > 0 or coalesce(full,0) = 0) "
            "group by kind", t=now - timedelta(days=7))
    last_ok = q("select kind, max(finished_at) from scrape_runs where status='done' and coalesce(full,0)=1 group by kind")
    lines += ["", "- неудачных или неполных за 7 дней: %s" % (", ".join("%s %d" % (k, n) for k, n in bad) or "нет"),
              "- последний полный (done, full=1): %s" % ", ".join("%s %s" % (k, _kyiv(t)) for k, t in last_ok), ""]
    paused = q("select value from settings where key='scrape_paused_until'")
    vis = q("select offer_type, count(*), sum(is_representative) from listings where is_active=1 group by offer_type")
    tr = q("select sum(title_uk is null), sum(description_pl is not null and description_uk is null) from listings where is_active=1")[0]
    done = q("select count(*) from listings where translated_at > :t", t=now - timedelta(hours=24))[0][0]
    opn = q("select num from owner_questions where status = 'open' order by num")
    lines += ["## Данные", "",
              "- пауза сбора: %s" % ((paused[0][0] if paused else "") or "нет"),
              "- активных / видно на сайте: %s" % ", ".join("%s %d / %d" % (k, a, b or 0) for k, a, b in vis),
              "- очередь перевода: заголовков %s, описаний %s; переведено за сутки %s" % (tr[0], tr[1], done),
              "- открытые вопросы владельцу: %s" % (", ".join("№%d" % r[0] for r in opn) or "нет"), ""]
    return "\n".join(lines) + "\n"


def write(db: Session, health: Dict) -> Optional[Path]:
    """Кладёт сводку в from-claude/STATUS.md (и историю в from-claude/status/), старше 30 дней — удаляет."""
    out = exchange_dir()
    if out is None:
        return None
    body = build(db, health)
    hist = out / "from-claude" / "status"
    hist.mkdir(parents=True, exist_ok=True)
    day = hist / ("STATUS-%s.md" % datetime.now(KYIV).strftime("%Y-%m-%d"))
    day.write_text(body, encoding="utf-8")
    (out / "from-claude" / "STATUS.md").write_text(body, encoding="utf-8")
    cutoff = datetime.now() - timedelta(days=KEEP_DAYS)
    for f in hist.glob("STATUS-*.md"):
        if datetime.fromtimestamp(f.stat().st_mtime) < cutoff:
            f.unlink()
    return day
