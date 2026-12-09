#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Своя часть INBOX.md для Codex: состояние системы на момент выгрузки (база, копии, прогоны, перевод).

Зовёт её `scripts/audit/exchange.py export` (настройка `extra_cmd` в `.codex-exchange.json`) и кладёт вывод
в `from-claude/INBOX-EXTRA.md`, а тот — в INBOX.md. Та же сводка, что сервер пишет каждую ночь в 02:55
(`backend/app/night_status.py`), только на момент ответа Claude. Боевая база — только чтение.
"""
import json
import os
import sys
import urllib.request

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
os.environ.setdefault("WRO_DATA", r"C:\wro-data")
os.environ.setdefault("WRO_DB", r"C:\wro-data\wro.db")
os.environ.setdefault("GPU_REGISTRY", "off")
sys.path.insert(0, os.path.join(ROOT, "backend"))
from app import night_status  # noqa: E402
from app.db import SessionLocal  # noqa: E402


def main():
    out = os.environ.get("AI_EXCHANGE_OUT") or str(night_status.exchange_dir() or "")
    try:
        with urllib.request.urlopen("http://127.0.0.1:8020/api/health", timeout=20) as r:
            health = json.loads(r.read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001 — сервер молчит: это и есть главное в сводке
        health = {"commit": "сервер не ответил: %s" % e.__class__.__name__}
    db = SessionLocal()
    try:
        body = night_status.build(db, health)
    finally:
        db.close()
    body = body.replace("# Состояние системы", "## Состояние системы на момент выгрузки", 1)
    if out:
        os.makedirs(os.path.join(out, "from-claude"), exist_ok=True)
        with open(os.path.join(out, "from-claude", "INBOX-EXTRA.md"), "w", encoding="utf-8", newline="\n") as f:
            f.write(body)
    print(body)


if __name__ == "__main__":
    main()
