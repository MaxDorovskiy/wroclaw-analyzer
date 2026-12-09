#!/usr/bin/env python3
"""Обменная папка Claude ↔ Codex: один файл для любого проекта, только стандартная библиотека (Python 3.8+).

Правило владельца (28.11.2026, RE Analyzer; 05.12.2026 — для всех проектов): он пишет Codex'у одно слово «проверь»
(или у Codex ночная автоматизация), Codex сам читает `CODEX.md` и `INBOX.md` в обменной папке проекта, проверяет
сделанное Claude и кладёт ревью в `from-codex/`; Claude в начале каждого хода сам смотрит `from-codex/` и отвечает
файлом `from-claude/RESPONSE-…md`. Никто ничего не пересылает руками.

Главная копия этого файла — `~/.claude/skills/codex-exchange/tools/exchange.py`. В проект его копируют как есть
(`scripts/audit/exchange.py`) и не правят; своё проект держит в `.codex-exchange.json` и в `scripts/audit/CODEX.md`.

    python exchange.py init --project <имя> --repo <папка проекта> [--title "…"]   # новый проект (из главной копии)
    python exchange.py inbox      # в НАЧАЛЕ хода: есть ли ревью Codex без ответа (код возврата 1 — есть)
    python exchange.py export     # перед ответом владельцу: патчи, переписка, INBOX.md, проверка на секреты
    python exchange.py answer <файл с текстом ответа>      # сохранить ответ владельцу как ANSWER-<дата>-<ЧЧММ>.md
    python exchange.py auto       # то же, что export, но молча и без ошибки наружу — для хука Stop
    python exchange.py selftest   # проверка вычистки на искусственных строках

`.codex-exchange.json` в корне проекта (все поля, кроме project, необязательны):

    {"project": "имя-как-в-реестре", "title": "Название для людей",
     "base": "<коммит, с которого считать патчи, пока Codex ничего не проверил>",
     "codex_src": "scripts/audit/CODEX.md",          # исходник постоянной инструкции Codex'у
     "snapshot": true,                               # класть ли код на HEAD (git archive) в snapshot/code
     "docs": ["CLAUDE.md", "README.md"],             # что положить в snapshot/docs
     "exclude": ["chat"],                            # пути, которые не идут в патчи и снимок
     "chats": {"transcripts": true}                  # переписка из ~/.claude/projects/<проект>/*.jsonl
           # или {"archive": "chat", "owner": "Максим"} — из готового архива по дням (файлы ГГГГ-ММ-ДД.md)
     "extra_cmd": ["python", "scripts/audit/inbox_extra.py"],   # своя часть INBOX.md → from-claude/INBOX-EXTRA.md
     "also_from": ["D:/общая/папка/*"]}              # где ещё искать ревью Codex, если from-codex/ ему недоступна

Всё, что кладёт Claude, проходит вычистку (токены, ключи, пароли, cookie, почта, телефоны, номера карт, IBAN) и
повторную проверку теми же шаблонами; остаток — код возврата 1, выгрузка не считается сделанной. База, фото,
полная история git и сырые `*.jsonl` в обменную папку не кладутся никогда.
"""
from __future__ import annotations

import datetime
import glob
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile

VERSION = "2026-12-06"
CONFIG = ".codex-exchange.json"
REVIEW_RE = re.compile(r"^(REVIEW|AUDIT-REPORT|WORK)-.*\.md$")
TEXT_EXT = {".py", ".js", ".jsx", ".ts", ".tsx", ".css", ".html", ".md", ".txt", ".json", ".sh", ".ps1", ".cmd", ".sql",
            ".patch", ".toml", ".cfg", ".ini", ".yml", ".yaml", ".csv", ".jsonl", ".xml", ""}
TOOL_OUT_MAX = 1500


# ------------------------------------------------------------------------------------------------- вычистка

def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


# Порядок важен: сначала длинные и узнаваемые шаблоны. kind: «plain» — заменить целиком; «kv» — оставить имя и
# знак, скрыть значение; «uuid» — оставить слова до UUID; «card» — только номер, проходящий проверку Луна.
REDACT = [
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "plain"),
    ("github-token", re.compile(r"github_pat_[A-Za-z0-9_]{20,}|gh[pousr]_[A-Za-z0-9]{30,}"), "plain"),
    ("anthropic-key", re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}"), "plain"),
    ("api-key", re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}"), "plain"),
    ("google-secret", re.compile(r"GOCSPX-[A-Za-z0-9_\-]{10,}|\bya29\.[A-Za-z0-9_\-]{20,}|\b1//[A-Za-z0-9_\-]{30,}"), "plain"),
    ("aws-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "plain"),
    ("jwt", re.compile(r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"), "plain"),
    ("bearer", re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{16,}"), "plain"),
    ("telegram-token", re.compile(r"\b\d{8,10}:[A-Za-z0-9_\-]{30,}\b"), "plain"),
    ("cookie", re.compile(r"(?i)\b(PHPSESSID|_csrf|sessionid|session_id|access_token|refresh_token|id_token)"
                          r"(\"?\s*[:=]\s*\"?)(?!<)[^\s;\"',}]{8,}"), "kv"),
    ("secret-kv", re.compile(r"(?i)\b(password|passwd|пароль|secret|client_secret|api[_-]?key|token)(\"?\s*[:=]\s*\"?)"
                             r"(?!<)[^\s\"',}]{6,}"), "kv"),
    ("uuid-token", re.compile(r"(?i)((?:duckdns|token|secret|key)[^\n]{0,80}?)"
                              r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"), "uuid"),
    # «_» is a word character, so \b missed an IBAN inside a file name (stmts_…_UA…_…): Codex M1, 05.12.2026
    ("iban-ua", re.compile(r"(?<![A-Za-z0-9])UA\d{27}"), "plain"),
    ("iban", re.compile(r"(?<![A-Za-z0-9])[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?(?![A-Za-z0-9])"), "plain"),
    ("card", re.compile(r"(?<![\d*])[2-6]\d{3}[ \-]?\d{4}[ \-]?\d{4}[ \-]?\d{4}(?![\d*])"), "card"),
    ("email", re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+\.[A-Za-z0-9.\-]+"), "plain"),
    ("phone", re.compile(r"(?<![\d/.,])(?:\+?38)?0\d{2}[\s\-()]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}(?![\d.,]\d|\d)"), "plain"),
]
# В КОДЕ и патчах широкие «ключ=значение» ловят имена переменных (token = settings.get(...)) — там только
# шаблоны с узнаваемым форматом. Почта в коде: служебные адреса и декораторы («@app.post») не трогаем.
CODE_SKIP = {"cookie", "secret-kv", "uuid-token"}
CODE_EMAIL_KEEP = ("@openssh.com", "@example.com", "@example.org", "@localhost", "@anthropic.com", "@users.noreply.github.com")
_HAS_ALNUM = re.compile(r"[A-Za-z0-9]")
# длинные шестнадцатеричные слова (хэши коммитов, SHA-256) и служебные строки патча — не номера телефонов и карт
_HEX = re.compile(r"(?<![0-9A-Za-z])[0-9a-f]{32,64}(?![0-9A-Za-z])")
_PATCH_STRUCT = re.compile(r"^(?:From [0-9a-f]{40} .*|index [0-9a-f]{7,40}\.\.[0-9a-f]{7,40}.*)$", re.M)
_MARK = "СКРЫТ"


def _letters(i: int) -> str:
    out = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        out = chr(65 + r) + out
    return out


def _iban_ok(s: str) -> bool:
    """ISO 13616 check digits (mod 97 == 1); separators ignored."""
    s = re.sub(r"[\s_\-]", "", s).upper()
    if not 15 <= len(s) <= 34 or not s[:2].isalpha():
        return False
    try:
        return int("".join(str(int(ch, 36)) for ch in s[4:] + s[:4])) % 97 == 1
    except ValueError:
        return False


def _iban_prefix(s: str) -> int:
    """Length of the longest leading part of s that is a valid IBAN and ends at a group edge (the pattern may also take
    a word after it, e.g. «… 8901 EUR»); 0 if there is none."""
    for end in range(len(s), 14, -1):
        if (end == len(s) or s[end] == " ") and _iban_ok(s[:end]):
            return end
    return 0


# IBAN lengths of the countries met in the owner's money; the independent scan checks only these
IBAN_LEN = {"UA": 29, "PL": 28, "LT": 20, "LV": 21, "EE": 20, "DE": 22, "AT": 20, "GB": 22, "IE": 22, "FR": 27, "ES": 24,
            "IT": 27, "PT": 25, "NL": 18, "BE": 16, "LU": 20, "CH": 21, "CZ": 24, "SK": 24, "HU": 28, "RO": 24, "BG": 22,
            "CY": 28, "MT": 31, "GE": 22, "TR": 26, "SE": 24, "FI": 18, "DK": 18, "NO": 15, "GR": 27, "HR": 21, "SI": 19}


def independent_scan(text: str) -> list[tuple[str, int]]:
    """A second pass built differently from REDACT (Codex M1): digit separators (space, «-», «_») are removed first and
    there are no word boundaries, so a value glued into a file name or split into groups is still found."""
    t = _HEX.sub("<hex>", text)
    t = re.sub(r"(?<=[0-9A-Z])[ _\-](?=[0-9])", "", t)
    found: dict[str, int] = {}
    for m in re.finditer(r"[A-Z]{2}\d{2}[A-Z0-9]{11,}", t):
        s = m.group(0)
        n = IBAN_LEN.get(s[:2])
        if n and len(s) >= n and _iban_ok(s[:n]):
            found["scan-iban"] = found.get("scan-iban", 0) + 1
    for m in re.finditer(r"(?<![\d*])[2-6]\d{15}(?![\d*])", t):
        if _luhn(m.group(0)):
            found["scan-card"] = found.get("scan-card", 0) + 1
    for name, rx in (("scan-telegram-token", r"\d{8,10}:[A-Za-z0-9_\-]{30,}"), ("scan-anthropic-key", r"sk-ant-[A-Za-z0-9_\-]{20,}")):
        n = len(re.findall(rx, t))
        if n:
            found[name] = n
    return sorted(found.items())


def _is_secret(name: str, m: "re.Match", code: bool) -> bool:
    s = m.group(0)
    if _MARK in s:
        return False
    if name == "iban":
        return _iban_prefix(s) > 0
    if name == "card":
        return _luhn(re.sub(r"\D", "", s))
    if name == "email" and code:
        low = s.lower()
        return not (low.endswith(CODE_EMAIL_KEEP) or not _HAS_ALNUM.search(low.split("@")[0]))
    return True


def redact_text(text: str, code: bool = False, patch: bool = False, counts: dict | None = None) -> str:
    kept: list[str] = []

    def hide(m):
        kept.append(m.group(0))
        return "\x00K%s\x00" % _letters(len(kept) - 1)
    new = _PATCH_STRUCT.sub(hide, text) if patch else text
    new = _HEX.sub(hide, new)
    for name, rx, kind in REDACT:
        if code and name in CODE_SKIP:
            continue

        def sub(m, name=name, kind=kind):
            if not _is_secret(name, m, code):
                return m.group(0)
            if counts is not None:
                counts[name] = counts.get(name, 0) + 1
            if name == "iban":
                return "<iban %s>" % _MARK + m.group(0)[_iban_prefix(m.group(0)):]
            if kind == "kv":
                return m.group(1) + m.group(2) + "<%sО>" % _MARK
            if kind == "uuid":
                return m.group(1) + "<uuid-token %s>" % _MARK
            return "<%s %s>" % (name, _MARK)
        new = rx.sub(sub, new)
    for i, s in enumerate(kept):
        new = new.replace("\x00K%s\x00" % _letters(i), s, 1)
    return new


def leftovers(text: str, code: bool = False, patch: bool = False) -> list[tuple[str, int]]:
    t = _PATCH_STRUCT.sub("<patch-line>", text) if patch else text
    t = _HEX.sub("<hex>", t)
    out = []
    for name, rx, _kind in REDACT:
        if code and name in CODE_SKIP:
            continue
        n = sum(1 for m in rx.finditer(t) if _is_secret(name, m, code))
        if n:
            out.append((name, n))
    return out


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (UnicodeDecodeError, OSError):
        return None


def _write_if_changed(path: str, text: str) -> bool:
    if _read(path) == text:
        return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return True


def _is_code(rel: str) -> bool:
    return rel.startswith(("changes/", "snapshot/code/"))


def clean_tree(out: str) -> tuple[dict, list]:
    """Вычистить всё, что кладёт Claude (кроме from-codex/), и проверить остаток. -> (сколько скрыто, что осталось)."""
    counts: dict = {}
    left = []
    for d, _dirs, files in os.walk(out):
        rel_dir = os.path.relpath(d, out).replace(os.sep, "/")
        if rel_dir == "from-codex" or rel_dir.startswith("from-codex/"):
            continue
        for fn in files:
            if os.path.splitext(fn)[1].lower() not in TEXT_EXT:
                continue
            p = os.path.join(d, fn)
            rel = (rel_dir + "/" + fn) if rel_dir != "." else fn
            text = _read(p)
            if text is None:
                continue
            code, patch = _is_code(rel), fn.endswith(".patch")
            new = redact_text(text, code, patch, counts)
            if new != text:
                with open(p, "w", encoding="utf-8", newline="") as f:
                    f.write(new)
            for name, n in leftovers(new, code, patch) + independent_scan(new):
                left.append((rel, name, n))
    return counts, left


# ------------------------------------------------------------------------------------------------- проект и папка

def sh(*cmd, cwd=None, check=True) -> str:
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and r.returncode != 0:
        raise RuntimeError("%s: %s" % (" ".join(cmd[:3]), (r.stderr or r.stdout or "").strip()[-300:]))
    return r.stdout


def exchange_root(arg: str | None = None) -> str:
    for cand in (arg, os.environ.get("AI_EXCHANGE_ROOT"), r"C:\ai-exchange" if os.name == "nt" else None,
                 "/mnt/c/ai-exchange", "/Volumes/ai-exchange"):
        if cand and os.path.isdir(cand):
            return os.path.abspath(cand)
    raise SystemExit("обменной папки нет: задайте --root или AI_EXCHANGE_ROOT (обычно C:\\ai-exchange)")


def find_repo(start: str | None = None) -> str:
    d = os.path.abspath(start or os.getcwd())
    while True:
        if os.path.exists(os.path.join(d, CONFIG)) or os.path.isdir(os.path.join(d, ".git")):
            return d
        up = os.path.dirname(d)
        if up == d:
            raise SystemExit("не нашёл проект: запускайте из папки проекта или задайте --repo")
        d = up


def load_config(repo: str, args) -> dict:
    cfg = {}
    p = os.path.join(repo, CONFIG)
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            cfg = json.load(f)
    if getattr(args, "project", None):
        cfg["project"] = args.project
    if not cfg.get("project"):
        raise SystemExit("нет имени проекта: %s в корне проекта или --project" % CONFIG)
    cfg.setdefault("title", cfg["project"])
    cfg.setdefault("codex_src", "scripts/audit/CODEX.md")
    cfg.setdefault("docs", ["CLAUDE.md", "README.md"])
    cfg.setdefault("exclude", [])
    cfg["repo"] = repo
    cfg["out"] = os.path.join(exchange_root(getattr(args, "root", None)), cfg["project"])
    ALSO_FROM[:] = cfg.get("also_from") or []
    return cfg


ALSO_FROM: list[str] = []          # папки (шаблоны glob), куда Codex кладёт ревью, если в from-codex/ писать не может


def _codex_files(out: str) -> list[str]:
    files = glob.glob(os.path.join(out, "from-codex", "*.md"))
    for pattern in ALSO_FROM:
        files += glob.glob(os.path.join(pattern, "*.md"))
    return sorted(p for p in files if REVIEW_RE.match(os.path.basename(p)))


def file_sha(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def unanswered(out: str) -> list[tuple[str, float]]:
    """[(файл Codex, mtime)] — ревью и работы Codex без ответа. Ответ называет ПОЛНОЕ имя файла отдельным словом (не
    подстрокой: Codex M4, 05.12.2026); если в той же строке ответа стоит SHA-256, ответ относится только к этой версии
    файла — изменённый файл снова считается неразобранным. Файл из from-codex/ — именем, из also_from — полным путём."""
    answered = ""
    for p in glob.glob(os.path.join(out, "from-claude", "RESPONSE-*.md")) + [os.path.join(out, "from-claude", "CODEX-HANDLED.md")]:
        answered += (_read(p) or "") + "\n"
    res = []
    for p in _codex_files(out):
        name = os.path.basename(p)
        rx = re.compile(r"(?<![\w.\-])%s(?:\.md)?(?![\w\-])" % re.escape(name[:-3]))
        shas: set[str] = set()
        hit = False
        for m in rx.finditer(answered):
            hit = True
            a, b = answered.rfind("\n", 0, m.start()) + 1, answered.find("\n", m.end())
            shas.update(re.findall(r"(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])", answered[a:b if b >= 0 else None]))
        if not hit or (shas and file_sha(p) not in shas):
            own = os.path.normcase(os.path.dirname(p)) == os.path.normcase(os.path.join(out, "from-codex"))
            res.append((name if own else p, os.path.getmtime(p)))
    return res


def last_review(out: str) -> tuple[str | None, float]:
    best: tuple[str | None, float] = (None, 0.0)
    for p in _codex_files(out):
        if os.path.getmtime(p) > best[1]:
            best = (os.path.basename(p), os.path.getmtime(p))
    return best


_RECEIPT = re.compile(r"receipt-(\d{8}T\d{4})Z")


def data_since(out: str) -> tuple[float, str]:
    """Граница данных, которые Codex уже видел (Codex M2, 05.12.2026: время WORK — не граница, и событие между его
    снимком и записью ревью не должно выпасть). По порядку: строка «data_at: <ISO-время>» в from-codex/REVIEWED_HEAD;
    время снимка в имени его квитанции receipt-ГГГГММДДTЧЧММZ-…; время последнего REVIEW/AUDIT-REPORT минус 12 часов
    (событие лучше показать дважды, чем потерять). -> (время, откуда взято)."""
    head = _read(os.path.join(out, "from-codex", "REVIEWED_HEAD")) or ""
    m = re.search(r"(?im)^\s*data_at\s*[:=]\s*(\S+)", head)
    if m:
        try:
            dt = datetime.datetime.fromisoformat(m.group(1).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.astimezone()
            return dt.timestamp(), "data_at в REVIEWED_HEAD"
        except ValueError:
            pass
    best = 0.0
    for p in glob.glob(os.path.join(out, "from-codex", "**", "receipt-*"), recursive=True):
        r = _RECEIPT.search(os.path.basename(p))
        if r:
            t = datetime.datetime.strptime(r.group(1), "%Y%m%dT%H%M").replace(tzinfo=datetime.timezone.utc).timestamp()
            best = max(best, t)
    if best:
        return best, "время снимка в квитанции Codex"
    t = 0.0
    for p in _codex_files(out):
        if not os.path.basename(p).startswith("WORK-"):
            t = max(t, os.path.getmtime(p))
    return (t - 12 * 3600, "последнее ревью минус 12 часов") if t else (0.0, "ревью ещё не было")


def reviewed_head(cfg: dict) -> str:
    """Коммит, который Codex проверил последним; пока его нет — base из настроек, иначе первый коммит проекта."""
    repo, out = cfg["repo"], cfg["out"]
    first = ((_read(os.path.join(out, "from-codex", "REVIEWED_HEAD")) or "").strip().split() or [""])[0]
    cands = [first, cfg.get("base") or ""]
    for c in cands:
        if c and subprocess.run(["git", "cat-file", "-e", c + "^{commit}"], cwd=repo, capture_output=True).returncode == 0:
            return sh("git", "rev-parse", c, cwd=repo).strip()
    return sh("git", "rev-list", "--max-parents=0", "HEAD", cwd=repo).split()[-1]


def _fmt(t: float) -> str:
    return datetime.datetime.fromtimestamp(t).strftime("%d.%m %H:%M")


# ------------------------------------------------------------------------------------------------- переписка

SKILL_MARKERS = ("Base directory for this skill", "Launching skill", "# Update Config Skill", "## Page contract")
NOTICE_RE = re.compile(r"^\s*(?:\[SYSTEM NOTIFICATION\b|<task-notification>|<scheduled-task\b|<ci-monitor-event)")
SYSTEM_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)


def _blocks(content):
    if isinstance(content, str):
        yield "text", content
        return
    for b in content or []:
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        if t == "text":
            yield "text", b.get("text", "")
        elif t == "tool_use":
            inp = b.get("input") or {}
            body = inp.get("command") or inp.get("prompt") or inp.get("file_path") or inp.get("pattern") or ""
            yield "tool_use", "%s — %s\n%s" % (b.get("name"), inp.get("description") or "", str(body)[:2000])
        elif t == "tool_result":
            c = b.get("content")
            if isinstance(c, list):
                c = "\n".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text")
            c = str(c or "")
            if len(c) > TOOL_OUT_MAX:
                c = c[:TOOL_OUT_MAX] + "\n…[обрезано: ещё %d знаков]" % (len(c) - TOOL_OUT_MAX)
            yield "tool_result", c


def transcripts_dir(repo: str) -> str:
    return os.path.join(os.path.expanduser("~"), ".claude", "projects", re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(repo)))


def chats_from_transcripts(cfg: dict, tool_output: bool = True) -> dict:
    """Сырые *.jsonl наружу не идут: только реплики, ответы, команды и обрезанный вывод — и всё через вычистку."""
    src = cfg["chats"].get("dir") or transcripts_dir(cfg["repo"])
    out = os.path.join(cfg["out"], "chats")
    index, owner, summaries, counts = [], [], [], {}
    for f in sorted(glob.glob(os.path.join(src, "*.jsonl")), key=os.path.getmtime):
        sid = os.path.basename(f)[:8]
        lines, first, last, n_owner = [], None, None, 0
        with open(f, encoding="utf-8", errors="ignore") as fh:
            for raw in fh:
                try:
                    o = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(o, dict) or o.get("type") not in ("user", "assistant") or o.get("isSidechain"):
                    continue
                typ = o["type"]
                ts = (o.get("timestamp") or "")[:16].replace("T", " ")
                first, last = first or ts, ts or last
                for kind, text in _blocks((o.get("message") or {}).get("content")):
                    text = (text or "").strip()
                    if not text:
                        continue
                    if kind == "text" and typ == "user":
                        text = SYSTEM_RE.sub("", re.sub(r"^(?:\s*<!--.*?-->\s*)+", "", text, flags=re.S)).strip()
                        if not text or o.get("isMeta"):
                            continue
                        if text.startswith("This session is being continued") or o.get("isCompactSummary"):
                            summaries.append("## %s · сессия %s\n\n%s\n" % (ts, sid, redact_text(text, counts=counts)))
                            lines.append("\n### [%s] СВОДКА ПОСЛЕ СЖАТИЯ КОНТЕКСТА — см. 02-сводки-сжатия.md\n" % ts)
                        elif NOTICE_RE.match(text):
                            lines.append("\n### [%s] СЛУЖЕБНОЕ (не слова владельца)\n%s\n" % (ts, redact_text(text[:600], counts=counts)))
                        elif text.startswith(SKILL_MARKERS):
                            lines.append("\n### [%s] (служебный текст навыка, %d знаков — пропущен)\n" % (ts, len(text)))
                        elif text.startswith("<") or text.startswith("[Request interrupted"):
                            continue
                        else:
                            n_owner += 1
                            t = redact_text(text, counts=counts)
                            owner.append("### [%s] сессия %s\n%s\n" % (ts, sid, t))
                            lines.append("\n### [%s] ВЛАДЕЛЕЦ\n%s\n" % (ts, t))
                    elif kind == "text":
                        lines.append("\n### [%s] АССИСТЕНТ\n%s\n" % (ts, redact_text(text, counts=counts)))
                    elif kind == "tool_use":
                        t = redact_text(text, counts=counts)
                        lines.append("\n<details><summary>[%s] вызов: %s</summary>\n\n```\n%s\n```\n</details>\n"
                                     % (ts, t.split("\n")[0][:150], t))
                    elif kind == "tool_result" and tool_output:
                        lines.append("\n<details><summary>вывод</summary>\n\n```\n%s\n```\n</details>\n" % redact_text(text, counts=counts))
        name = "%s_%s.md" % ((first or "????")[:10], sid)
        _write_if_changed(os.path.join(out, "sessions", name), "# Сессия %s (%s — %s)\n%s" % (sid, first, last, "".join(lines)))
        index.append((first or "", last or "", sid, name, n_owner))
    seen, uniq = set(), []
    for x in sorted(owner):                        # ответвления сессий повторяют начало общей истории
        key = x.split("\n", 1)[0][:20] + x.split("\n", 1)[-1][:300]
        if key not in seen:
            seen.add(key)
            uniq.append(x)
    _write_if_changed(os.path.join(out, "01-реплики-владельца.md"),
                      "# Все реплики владельца по времени\n\nЖурнал его требований и решений. Секреты, почта и телефоны "
                      "вычищены.\n\n" + "\n".join(uniq))
    _write_if_changed(os.path.join(out, "02-сводки-сжатия.md"),
                      "# Сводки при сжатии контекста\n\nКогда разговор переполнял контекст, Claude писал сводку сделанного.\n\n"
                      + "\n".join(summaries))
    rows = "".join("| %s | %s | %s | sessions/%s | %d |\n" % r for r in sorted(index))
    _write_if_changed(os.path.join(out, "00-оглавление.md"),
                      "# Переписка владельца с Claude — %s\n\n| с | по | сессия | файл | реплик владельца |\n|---|---|---|---|---|\n%s"
                      % (cfg["title"], rows))
    return {"sessions": len(index), "owner": len(uniq), "hidden": counts}


DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.md$")
HEAD_RE = re.compile(r"^## (\d{2}:\d{2}) · (.+?)\s*$", re.M)


def chats_from_archive(cfg: dict) -> dict:
    """Проект сам ведёт архив переписки по дням («## ЧЧ:ММ · Кто» перед каждым сообщением): в обмен идёт его копия
    через вычистку и отдельный файл реплик владельца."""
    src = os.path.join(cfg["repo"], cfg["chats"]["archive"])
    who = cfg["chats"].get("owner") or "Владелец"
    out = os.path.join(cfg["out"], "chats")
    counts: dict = {}
    owner, rows = [], []
    for fn in sorted(f for f in os.listdir(src) if DAY_RE.match(f)):
        text = _read(os.path.join(src, fn)) or ""
        clean = redact_text(text.replace("\r\n", "\n"), counts=counts)
        _write_if_changed(os.path.join(out, "days", fn), clean)
        heads = list(HEAD_RE.finditer(clean))
        mine = 0
        for i, m in enumerate(heads):
            if m.group(2) != who:
                continue
            body = clean[m.end():heads[i + 1].start() if i + 1 < len(heads) else len(clean)].strip()
            body = re.sub(r"\n---\s*$", "", body).strip()
            body = re.sub(r"<details><summary>Действия.*?</details>", "", body, flags=re.S).strip()
            if body:
                mine += 1
                owner.append("### [%s %s]\n%s\n" % (fn[:-3], m.group(1), body))
        rows.append("| %s | days/%s | %d | %d |\n" % (fn[:-3], fn, len(heads), mine))
    _write_if_changed(os.path.join(out, "01-реплики-владельца.md"),
                      "# Все реплики владельца по времени\n\nЖурнал его требований и решений (из архива переписки проекта). "
                      "Секреты, почта и телефоны вычищены. Служебные сообщения (итоги помощников, запуски по расписанию) "
                      "сюда не входят.\n\n" + "\n".join(owner))
    _write_if_changed(os.path.join(out, "00-оглавление.md"),
                      "# Переписка владельца с Claude — %s\n\nПо файлу на день; время местное.\n\n"
                      "| день | файл | сообщений | реплик владельца |\n|---|---|---|---|\n%s" % (cfg["title"], "".join(rows)))
    return {"days": len(rows), "owner": len(owner), "hidden": counts}


def export_chats(cfg: dict) -> dict:
    ch = cfg.get("chats") or {}
    if ch.get("archive"):
        return chats_from_archive(cfg)
    if ch.get("transcripts") or ch.get("dir"):
        return chats_from_transcripts(cfg, tool_output=ch.get("tool_output", True))
    return {}


# ------------------------------------------------------------------------------------------------- выгрузка

def write_inbox(cfg: dict, head: str, reviewed: str, n_patches: int, notes: list[str]) -> list:
    out, repo = cfg["out"], cfg["repo"]
    last_name, last_t = last_review(out)
    since, since_src = data_since(out)
    commits = sh("git", "log", "--reverse", "--format=- `%h` %ad %s", "--date=format:%d.%m %H:%M",
                 "%s..HEAD" % reviewed, cwd=repo).strip()
    n = len([x for x in commits.splitlines() if x.startswith("- ")])
    lines = ["# Что нового для проверки — %s" % cfg["project"], "",
             "Пересобирается при каждом ответе Claude владельцу. Как проверять — `CODEX.md`.", "",
             "- обновлено: %s, HEAD `%s`" % (datetime.datetime.now().strftime("%d.%m.%Y %H:%M"), head),
             "- твоя последняя проверка: `%s` (`from-codex/REVIEWED_HEAD`%s), последнее ревью: %s" % (
                 reviewed[:7], "" if os.path.exists(os.path.join(out, "from-codex", "REVIEWED_HEAD")) else " — файла ещё нет, взята база",
                 "`from-codex/%s` (%s)" % (last_name, _fmt(last_t)) if last_name else "—"),
             "- граница данных, от которой собраны разделы ниже: %s (%s). Чтобы она была точной, пиши во второй строке "
             "`REVIEWED_HEAD` время своего снимка: `data_at: 2026-12-05T15:48Z`" % (_fmt(since) if since else "—", since_src), "",
             "## Коммиты после твоей проверки: %d" % n, "",
             "Список и патчи (%d): `changes/%s..%s/`" % (n_patches, reviewed, head), "", commits or "нет", ""]
    files, att = [], {}
    for root, _dirs, fns in os.walk(os.path.join(out, "from-claude")):
        for fn in fns:
            fp = os.path.join(root, fn)
            mt = os.path.getmtime(fp)
            rel = os.path.relpath(fp, out).replace(os.sep, "/")
            if mt <= since or fn in ("INBOX-EXTRA.md", "CODEX-HANDLED.md"):
                continue
            if "/attachments/" in rel:
                d = rel.rsplit("/", 1)[0]
                att[d] = max(att.get(d, 0), mt)
            else:
                files.append((mt, rel))
    lines += ["## Файлы Claude новее твоего последнего ревью", ""]
    lines += ["- `%s` (%s)" % (rel, _fmt(mt)) for mt, rel in sorted(files)] or ["нет"]
    lines += ["- `%s/` — вложения и реплики владельца (%s)" % (d, _fmt(mt)) for d, mt in sorted(att.items())]
    chats = []
    for root, _dirs, fns in os.walk(os.path.join(out, "chats")):
        for fn in fns:
            fp = os.path.join(root, fn)
            if fn.endswith(".md") and os.path.getmtime(fp) > since:
                chats.append((os.path.getmtime(fp), os.path.relpath(fp, out).replace(os.sep, "/")))
    lines += ["", "## Переписка, обновлённая после твоего ревью", ""]
    lines += ["- `%s` (%s)" % (rel, _fmt(mt)) for mt, rel in sorted(chats)[-15:]] or ["нет"]
    extra = _read(os.path.join(out, "from-claude", "INBOX-EXTRA.md"))
    if extra and extra.strip():
        lines += ["", extra.strip()]
    todo = unanswered(out)
    lines += ["", "## Твои ревью и работы, на которые Claude ещё не ответил", ""]
    lines += ["- `%s` (%s)" % (nm if os.path.isabs(nm) else "from-codex/" + nm, _fmt(mt)) for nm, mt in todo] or ["нет"]
    if notes:
        lines += ["", "## Замечания выгрузки", ""] + ["- " + x for x in notes]
    _write_if_changed(os.path.join(out, "INBOX.md"), "\n".join(lines) + "\n")
    return todo


def export(cfg: dict, quiet: bool = False) -> int:
    repo, out = cfg["repo"], cfg["out"]
    say = (lambda *a: None) if quiet else print
    for sub in ("from-codex", "from-claude", "chats", "changes"):
        os.makedirs(os.path.join(out, sub), exist_ok=True)
    notes: list[str] = []
    head_full = sh("git", "rev-parse", "HEAD", cwd=repo).strip()
    head = head_full[:7]
    reviewed = reviewed_head(cfg)
    excl = [":(exclude)%s" % p for p in cfg.get("exclude") or []]

    ch = os.path.join(out, "changes", "%s..%s" % (reviewed, head))
    for old in glob.glob(os.path.join(out, "changes", "%s..*" % reviewed)):     # прежние выгрузки от той же базы
        shutil.rmtree(old, ignore_errors=True)
    os.makedirs(ch, exist_ok=True)
    n_patches = 0
    if reviewed != head_full:
        sh("git", "format-patch", "-q", "%s..HEAD" % reviewed, "-o", ch, "--", ".", *excl, cwd=repo)
        n_patches = len([x for x in os.listdir(ch) if x.endswith(".patch")])
    listing = sh("git", "log", "--reverse", "--format=- `%h` %ad %s", "--date=format:%d.%m.%Y %H:%M", "%s..HEAD" % reviewed, cwd=repo)
    with open(os.path.join(ch, "00-список.md"), "w", encoding="utf-8", newline="\n") as f:
        f.write("# Коммиты %s..%s\n\nПолный хэш HEAD: %s\n\n%s" % (reviewed, head, head_full, listing or "нет\n"))
        if cfg.get("exclude"):
            f.write("\nВ патчи не входят пути: %s.\n" % ", ".join(cfg["exclude"]))

    snap = os.path.join(out, "snapshot")
    if cfg.get("snapshot"):
        shutil.rmtree(snap, ignore_errors=True)
        code = os.path.join(snap, "code")
        os.makedirs(code)
        data = subprocess.run(["git", "archive", "--format=tar", "HEAD", "--", ".", *excl], cwd=repo, capture_output=True, check=True).stdout
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            tar.extractall(code)
        os.makedirs(os.path.join(snap, "docs"), exist_ok=True)
        for f in cfg.get("docs") or []:
            if os.path.exists(os.path.join(repo, f)):
                shutil.copy(os.path.join(repo, f), os.path.join(snap, "docs"))

    src = os.path.join(repo, cfg["codex_src"])
    if os.path.exists(src):
        shutil.copy(src, os.path.join(out, "CODEX.md"))
    else:
        notes.append("нет исходника инструкции Codex: %s" % cfg["codex_src"])

    chats = {}
    try:
        chats = export_chats(cfg)
    except Exception as e:                                   # noqa: BLE001 — выгрузка остальное всё равно делает
        notes.append("переписка не выгружена: %s: %s" % (type(e).__name__, str(e)[:200]))
    if cfg.get("extra_cmd"):
        env = dict(os.environ, AI_EXCHANGE_OUT=out, AI_EXCHANGE_SINCE=str(data_since(out)[0]), PYTHONIOENCODING="utf-8")
        cmd = [sys.executable if c in ("python", "python3") else c for c in cfg["extra_cmd"]]
        r = subprocess.run(cmd, cwd=repo, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode != 0:
            notes.append("своя часть INBOX не собрана: %s" % (r.stderr or r.stdout or "").strip()[-200:])

    todo = write_inbox(cfg, head, reviewed, n_patches, notes)
    hidden, left = clean_tree(out)
    state = {"project": cfg["project"], "exported_head": head, "exported_head_full": head_full,
             "exported_at": datetime.datetime.now().isoformat(timespec="minutes"), "changes_since": reviewed,
             "patches": n_patches, "snapshot": bool(cfg.get("snapshot")), "chats": {k: v for k, v in chats.items() if k != "hidden"},
             "hidden_by_redaction": hidden, "left_after_redaction": left, "unanswered_from_codex": [nm for nm, _ in todo],
             "notes": notes, "kit": VERSION}
    with open(os.path.join(out, "STATE.json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    say("выгружено в %s: HEAD %s, патчей с %s — %d, переписка: %s" % (out, head, reviewed[:7], n_patches,
        ", ".join("%s %s" % (k, v) for k, v in chats.items() if k != "hidden") or "нет"))
    for x in notes:
        say("замечание:", x)
    if left:
        say("ОСТАЛОСЬ после вычистки (выгрузка не считается сделанной):", left[:20])
        return 1
    say("проверка: секретов, почты и телефонов не осталось (скрыто: %s)" % (hidden or "ничего"))
    if todo:
        say("НЕРАЗОБРАННОЕ от Codex: %s" % ", ".join(nm for nm, _ in todo))
    return 0


def inbox(cfg: dict) -> int:
    out, repo = cfg["out"], cfg["repo"]
    if not os.path.isdir(out):
        print("обменной папки проекта нет: %s (создать: exchange.py init)" % out)
        return 2
    reviewed = reviewed_head(cfg)
    behind = sh("git", "rev-list", "--count", "%s..HEAD" % reviewed, cwd=repo, check=False).strip() or "?"
    todo = unanswered(out)
    print("Codex проверил до %s; коммитов после его проверки: %s" % (reviewed[:7], behind))
    if not todo:
        print("Неразобранных ответов Codex нет.")
        return 0
    print("НЕРАЗОБРАННОЕ от Codex (%d) — проверить каждое замечание на данных, ответить from-claude/RESPONSE-<дата>-<имя ревью>.md"
          " (в ответе — имя и sha256 версии, на которую он дан):" % len(todo))
    for name, mt in todo:
        path = name if os.path.isabs(name) else os.path.join(out, "from-codex", name)
        print("  %s  (%s)  sha256 %s" % (path, _fmt(mt), file_sha(path) if os.path.isfile(path) else "—"))
    return 1


def answer(cfg: dict, path: str) -> int:
    text = _read(path)
    if text is None:
        print("не прочитал файл ответа: %s" % path)
        return 2
    # seconds in the name and «x» mode: two answers in one minute no longer overwrite each other (Codex M4, 05.12.2026)
    stem = "ANSWER-%s" % datetime.datetime.now().strftime("%Y-%m-%d-%H%M%S")
    os.makedirs(os.path.join(cfg["out"], "from-claude"), exist_ok=True)
    for i in range(1, 100):
        dest = os.path.join(cfg["out"], "from-claude", stem + ("" if i == 1 else "-%d" % i) + ".md")
        try:
            with open(dest, "x", encoding="utf-8", newline="\n") as f:
                f.write(redact_text(text))
            break
        except FileExistsError:
            continue
    else:
        print("не нашёл свободного имени для %s" % stem)
        return 2
    print("сохранено: %s" % dest)
    return 0


# ------------------------------------------------------------------------------------------------- новый проект

def init(args) -> int:
    repo = os.path.abspath(args.repo or os.getcwd())
    here = os.path.dirname(os.path.abspath(__file__))
    tpl = os.path.join(os.path.dirname(here), "templates")
    cfg_path = os.path.join(repo, CONFIG)
    if not os.path.exists(cfg_path):
        base = sh("git", "rev-parse", "HEAD", cwd=repo, check=False).strip()
        cfg = {"project": args.project, "title": args.title or args.project, "base": base, "codex_src": "scripts/audit/CODEX.md",
               "snapshot": True, "docs": ["CLAUDE.md", "README.md"], "exclude": [], "chats": {"transcripts": True}}
        with open(cfg_path, "w", encoding="utf-8", newline="\n") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=1)
        print("создан %s — проверьте base, snapshot, exclude, chats" % cfg_path)
    args.project = args.project or None
    cfg = load_config(repo, args)
    out = cfg["out"]
    for sub in ("from-codex", "from-claude", "from-claude/attachments", "chats", "changes"):
        os.makedirs(os.path.join(out, sub), exist_ok=True)
    fill = {"{PROJECT}": cfg["project"], "{TITLE}": cfg["title"], "{REPO}": repo, "{OUT}": out,
            "{DATE}": datetime.date.today().strftime("%d.%m.%Y")}

    def render(name: str) -> str:
        text = _read(os.path.join(tpl, name)) or ""
        for k, v in fill.items():
            text = text.replace(k, v)
        return text
    src = os.path.join(repo, cfg["codex_src"])
    if not os.path.exists(src):
        _write_if_changed(src, render("CODEX-TEMPLATE.md"))
        print("создан исходник инструкции Codex: %s — допишите раздел о проекте и его запретные зоны" % src)
    if not os.path.exists(os.path.join(out, "README.md")):
        _write_if_changed(os.path.join(out, "README.md"), render("README-PROJECT.md"))
    dest = os.path.join(repo, "scripts", "audit", "exchange.py")
    if os.path.abspath(dest) != os.path.abspath(__file__):
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copy(os.path.abspath(__file__), dest)
        print("копия набора: %s (не править; обновлять из главной копии)" % dest)
    print("обменная папка: %s\nдальше: python scripts/audit/exchange.py export — и дать владельцу текст для Codex "
          "(templates/FIRST-MESSAGE-TO-CODEX.md)" % out)
    return 0


def fake_iban(country: str, bban: str) -> str:
    """A made-up IBAN with valid check digits — for tests, so no real account number is written anywhere."""
    num = int("".join(str(int(ch, 36)) for ch in bban + country + "00"))
    return "%s%02d%s" % (country, 98 - num % 97, bban)


def selftest() -> int:
    fake_token = "12345678" + ":" + "A" * 35
    ua, lt = fake_iban("UA", "3000010000026001234567890"), fake_iban("LT", "7000012345678901")
    spaced = " ".join(ua[i:i + 4] for i in range(0, len(ua), 4))
    cases = [("письмо на ivan.petrenko" + "@" + "gmail.com пришло", "email"), ("тел. +38 (067) 123-45-67.", "phone"),
             ("TELEGRAM_BOT_TOKEN=" + fake_token, "telegram-token"), ("карта 4111 1111 1111 " + "1111 и", "card"),
             ("password: hunter2hunter", "secret-kv"), ("UA" + "9" * 27, "iban-ua"),
             # the 05.12.2026 leak: an IBAN glued into a statement file name between underscores
             ("@\"C:\\stmts_45989724_%s_1790752130977.csv\"" % ua, "iban-ua"), ("рахунок %s, МФО" % spaced, "iban"),
             ("Revolut %s EUR" % lt, "iban")]
    bad = 0
    for text, _name in cases:
        new = redact_text(text)
        if leftovers(new) or independent_scan(new) or new == text or _MARK not in new:
            bad += 1
            print("НЕ СКРЫТО:", new)
    for text in ("stmts_1_%s_2.pdf" % ua, "рахунок %s" % spaced, "картка 4111-1111-1111-1111"):
        if not independent_scan(text):
            bad += 1
            print("НЕЗАВИСИМЫЙ ПРОХОД НЕ ВИДИТ:", text)
    keep = ["commit 03a488c0961234567ab9e3d7c1fccd27329d18385 готов", "документ № 0346308291555534, сумма 1 234,50",
            "остаток 20 000,00 грн и 0,50", "414962******9496", "номер 4149 4999 9999 9991 не карта: проверку не проходит"]
    for text in keep:
        if redact_text(text) != text:
            bad += 1
            print("ИСПОРЧЕНО:", text, "->", redact_text(text))
    code = "+@app.post('/x')\n+token = settings.get('token')\nCo-Authored-By: Claude <noreply@anthropic.com>\n"
    if redact_text(code, code=True, patch=True) != code:
        bad += 1
        print("ИСПОРЧЕН КОД:", redact_text(code, code=True, patch=True))
    print("самопроверка вычистки: %s" % ("ошибок %d" % bad if bad else "в порядке"))
    return 1 if bad else 0


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Обменная папка Claude ↔ Codex")
    ap.add_argument("cmd", choices=["init", "export", "inbox", "answer", "auto", "chats", "selftest"])
    ap.add_argument("file", nargs="?")
    ap.add_argument("--project")
    ap.add_argument("--repo")
    ap.add_argument("--title")
    ap.add_argument("--root", help="обменная папка (по умолчанию C:\\ai-exchange, /mnt/c/ai-exchange)")
    args = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:                                    # noqa: BLE001
            pass
    if args.cmd == "selftest":
        return selftest()
    if args.cmd == "init":
        if not args.project and not os.path.exists(os.path.join(os.path.abspath(args.repo or os.getcwd()), CONFIG)):
            raise SystemExit("init: нужен --project <имя как в реестре «Общие ресурсы»>")
        return init(args)
    if args.cmd == "auto":
        try:
            repo = find_repo(args.repo)
            if os.path.isfile(os.path.join(repo, ".git")):   # рабочая копия (worktree): выгружает только основная папка
                return 0
            export(load_config(repo, args), quiet=True)
            return 0
        except BaseException as e:                           # noqa: BLE001 — хук не должен ронять ход
            try:
                print("exchange auto:", type(e).__name__, str(e)[:200])
            except Exception:                                # noqa: BLE001
                pass
            return 0
    cfg = load_config(find_repo(args.repo), args)
    if args.cmd == "export":
        return export(cfg)
    if args.cmd == "inbox":
        return inbox(cfg)
    if args.cmd == "chats":
        print(export_chats(cfg))
        return 0
    if args.cmd == "answer":
        if not args.file:
            raise SystemExit("answer: укажите файл с текстом ответа владельцу")
        return answer(cfg, args.file)
    return 0


if __name__ == "__main__":
    sys.exit(main())
