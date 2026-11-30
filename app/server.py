#!/usr/bin/env python3
"""English Boost: local web app.

Run:   ./estudar.sh | estudar.bat | docker compose up -d   (or: python3 app/server.py [--port 8765])
Open:  http://127.0.0.1:8765

Python standard library only. The chat runs the locally installed Claude Code and Codex
CLIs headless; they use your own subscriptions (no API keys). The server listens on
127.0.0.1 (Docker: 0.0.0.0 inside the container, published on 127.0.0.1 only), checks the
Host header, and every POST needs the per-run token embedded in the page.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import errno
import glob
import json
import os
import platform
import re
import secrets
import shutil
import signal
import socketserver
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "app" / "static"


def _state_dir() -> Path:
    """app/state, or a per-user fallback when the project folder is read-only (e.g. a
    Docker bind mount owned by another UID): the app keeps working instead of crashing."""
    for cand in (os.environ.get("EB_STATE_DIR"), ROOT / "app" / "state", Path.home() / ".english-boost" / "state"):
        if not cand:
            continue
        try:
            d = Path(cand)
            d.mkdir(parents=True, exist_ok=True)
            probe = d / ".write-test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return d
        except OSError:
            continue
    raise SystemExit("No writable folder for the app state (set EB_STATE_DIR).")


STATE = _state_dir()
sys.path.insert(0, str(ROOT / "scripts"))
import build_dashboard as bd  # noqa: E402  (reuse the dashboard parsers)

TOKEN = secrets.token_urlsafe(24)
PORT = 8765
IS_WIN = os.name == "nt"
ENV_ID = "docker" if Path("/.dockerenv").exists() else f"native:{platform.node()}"
AGENT_TIMEOUT = int(os.environ.get("AGENT_TIMEOUT", "1800"))  # seconds; a hung agent is killed
MAX_MESSAGES = 400          # per agent, kept in app/state/chats.json
MAX_BODY = 2 * 1024 * 1024  # bytes per request

CHAT_LOCK = threading.Lock()   # app/state/chats.json
FILE_LOCK = threading.Lock()   # project files written by the app (log, spine, dashboard)
GIT_LOCK = threading.Lock()
SLOTS_LOCK = threading.Lock()  # RUNNING
RUNNING: dict[str, subprocess.Popen | None] = {}  # agent -> process (None while starting)
STOPPED: set[str] = set()

DOC_ALLOWED = ("plan/", "research/", "resources/", "materials/grammar/", "materials/generated/",
               "assessments/", "progress/", "speaking/", "writing/", "README.md", "AGENTS.md")
LISTENING_LINKS = [
    (r"voa.*let'?s learn", "https://learningenglish.voanews.com/p/5644.html"),
    (r"\bvoa\b", "https://learningenglish.voanews.com"),
    (r"esl ?lab", "https://www.esl-lab.com/easy/"),
    (r"elllo", "https://www.elllo.org"),
    (r"bbc", "https://www.bbc.co.uk/learningenglish"),
    (r"all ears", "https://www.allearsenglish.com"),
    (r"\bted\b", "https://ed.ted.com"),
    (r"statquest", "https://www.youtube.com/@statquest"),
    (r"news in levels", "https://www.newsinlevels.com"),
]
RESUME_FAILED = re.compile(r"no conversation found|no rollout found|could not find (?:the )?(?:session|thread|conversation)"
                           r"|(?:session|thread|conversation)[^\n]{0,40}not found|failed to resume|unknown (?:session|thread)", re.I)

APP_CONTEXT = """Context: you are talking to Juan in the local web app "English Boost" (not VS Code).
LANGUAGE RULE (most important): write ONLY in English. Never write Portuguese, even if Juan writes in Portuguese.
Use simple English at Juan's level (see Language-Tutor/learner-data/english/profile.json; now about A2): short sentences, common words, one idea per sentence. Explain a new word with an easy example, not a translation. Use richer English only when his level goes up.
STYLE: be brief and practical. Usually under 120 words: one short explanation, one example, then a task or a question for Juan. Practice first, theory second.
WORK SILENTLY: while you read files, search the web, write files or run checks, do not narrate ("I fetched...", "Now I will...", page summaries). The app shows Juan a progress bar and hides any text written before a tool call. Do all the work first, then write ONE reply to Juan at the end.
Follow AGENTS.md and use the project skills.
The app has a main workspace. To open material there, write a marker on its own line: [[open:today]] (today's plan), [[open:P1-02]] (interactive grammar unit), [[open:doc:path/file.md]] (a project document) or [[open:url:https://...]] (external link).
When Juan asks for today's study, open [[open:today]] and the grammar unit of the day, then guide him block by block.
When Juan finishes a block of today's plan, mark it as done with a marker on its own line: [[done:grammar]], [[done:listening]], [[done:output]] (speaking or writing) or [[done:srs]] (vocabulary). Only mark a block he really did.
When Juan asks for a practice set from the Practice page, use the practice-builder skill (it must pass scripts/check_practice.py), then open the new set with [[open:practice:<id>]].
External links: only direct exercise/audio pages from resources/exercise-links.md, never a home page or an index page.
The app checks grammar exercises, closes sessions (log, spine, dashboard) and commits with its own buttons: do not do these yourself and never ask Juan to run terminal commands. Only update progress/error-log.md when you see recurring errors.
Every file you write for Juan (feedback, results, plans, materials) must be in simple English and short: essentials only."""

CLAUDE_TOOLS = ",".join([
    "Read", "Write", "Edit", "Glob", "Grep", "Skill", "WebSearch", "WebFetch", "TodoWrite",
    "Bash(date*)", "Bash(ls*)", "Bash(cat*)", "Bash(pdftotext*)", "Bash(curl -s*)",
    "Bash(python3 scripts/build_dashboard.py*)", "Bash(python scripts/build_dashboard.py*)",
    "Bash(python3 scripts/check_practice.py*)", "Bash(python scripts/check_practice.py*)",
    "Bash(git status*)", "Bash(git log*)", "Bash(git diff*)",
])
MARKER = re.compile(r"\[\[(?:abrir|open|done):[^\]]+\]\]")  # same as MARK in static/app.js


class BadRequest(Exception):
    """Client error: becomes a 400 with the message."""


# ---------------------------------------------------------------- small helpers
def jload(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def atomic_write(path: Path, text: str) -> None:
    """Write via a temp file + rename so a crash or a concurrent reader never sees half a file."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    for attempt in range(5):  # Windows: the target can be briefly locked by an editor/indexer
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.1)


def jsave(path: Path, data) -> None:
    atomic_write(path, json.dumps(data, ensure_ascii=False, indent=1))


_CACHE: dict[str, tuple[float, object]] = {}


def cached(key: str, ttl: float, fn):
    now = time.monotonic()
    hit = _CACHE.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    val = fn()
    _CACHE[key] = (now, val)
    return val


EFFORTS = ("auto", "low", "medium", "high")  # levels both CLIs accept (claude --effort, codex model_reasoning_effort)
# "auto": high for work where quality matters most (building practice sets, grading writing/speaking,
# diagnostics and checkpoints), medium for everything else (chat, explanations, daily guidance).
HEAVY_TASK = re.compile(r"practice-builder|create a practice set|english-examiner|diagnostic|checkpoint|"
                        r"please check (it|my)|grade (my|this)", re.I)


def settings() -> dict:
    s = {"codex_model": "gpt-6-sol", "claude_model": "", "claude_bin": "", "codex_bin": "", "effort": "auto"}
    data = jload(STATE / "settings.json", {})
    if isinstance(data, dict):
        s.update({k: str(v) for k, v in data.items() if k in s})
    if s["effort"] not in EFFORTS:
        s["effort"] = "auto"
    return s


def effort_for(text: str, setting: str) -> str:
    """The effort level for one turn: the chosen level, or (auto) high for heavy tasks and medium otherwise."""
    if setting in EFFORTS and setting != "auto":
        return setting
    return "high" if HEAVY_TASK.search(text or "") else "medium"


def to_int(v, name: str, lo: int, hi: int, default=None) -> int | None:
    if v in (None, ""):
        return default
    try:
        n = int(float(str(v).strip().rstrip("%")))
    except ValueError:
        raise BadRequest(f"invalid {name}") from None
    return max(lo, min(hi, n))


# ---------------------------------------------------------------- agent discovery
def _ver(path: str):
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", path)
    return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)


def _usable(p: str | None) -> bool:
    # Windows .cmd/.bat shims (npm) mangle multi-line arguments; we only accept real .exe files
    # (or .py scripts, run with this Python, which the test-suite uses as fake agents).
    if not p or not os.path.isfile(p):
        return False
    if p.lower().endswith(".py"):
        return True
    if IS_WIN:
        return p.lower().endswith(".exe")
    return os.access(p, os.X_OK)


def _first(cands: list[str]) -> str | None:
    found = []
    for pat in cands:
        found += [p for p in glob.glob(os.path.expanduser(os.path.expandvars(pat)), recursive=True) if _usable(p)]
    return sorted(found, key=_ver)[-1] if found else None


def _which(name: str) -> str | None:
    for n in ([name + ".exe", name] if IS_WIN else [name]):
        p = shutil.which(n)
        if p and _usable(p):
            return p
    return None


def _find_claude() -> str | None:
    for p in (os.environ.get("CLAUDE_BIN"), settings().get("claude_bin")):
        if _usable(p):
            return p
    return _which("claude") or _first([
        "~/.local/bin/claude", "~/.local/bin/claude.exe", "~/.claude/local/claude",
        "~/.vscode/extensions/anthropic.claude-code-*/resources/native-binary/claude*",
        "~/.vscode-insiders/extensions/anthropic.claude-code-*/resources/native-binary/claude*",
        "~/.cursor/extensions/anthropic.claude-code-*/resources/native-binary/claude*",
        "%APPDATA%/npm/node_modules/@anthropic-ai/claude-code*/**/claude.exe",
    ])


def _find_codex() -> str | None:
    for p in (os.environ.get("CODEX_BIN"), settings().get("codex_bin")):
        if _usable(p):
            return p
    return _which("codex") or _first([
        "/usr/lib/chatgpt/resources/codex", "/Applications/Codex.app/Contents/Resources/codex",
        "~/.local/bin/codex", "~/.local/bin/codex.exe",
        "%LOCALAPPDATA%/Programs/*/resources/codex.exe",
        "%APPDATA%/npm/node_modules/@openai/codex*/**/codex.exe",
        "/usr/local/lib/node_modules/@openai/codex*/**/codex", "/usr/lib/node_modules/@openai/codex*/**/codex",
    ])


def find_claude() -> str | None:
    return cached("claude_bin", 30, _find_claude)


def find_codex() -> str | None:
    return cached("codex_bin", 30, _find_codex)


def launcher(path: str) -> list[str]:
    return [sys.executable, path] if path.lower().endswith(".py") else [path]


def _auth_check(agent: str, binp: str) -> bool | None:
    """Is the CLI logged in? True / False, or None when unknown (old CLI without the command, timeout)."""
    args = ["auth", "status"] if agent == "claude" else ["login", "status"]
    kw = {"creationflags": subprocess.CREATE_NO_WINDOW} if IS_WIN else {}
    try:
        r = subprocess.run(launcher(binp) + args, cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=20, **kw)
    except (OSError, subprocess.SubprocessError):
        return None
    if agent == "claude":  # `claude auth status` prints JSON with "loggedIn"
        try:
            v = json.loads(r.stdout).get("loggedIn")
        except (ValueError, AttributeError):
            return None
        return v if isinstance(v, bool) else None
    out = f"{r.stdout}\n{r.stderr}"  # `codex login status`: "Logged in using …" / "Not logged in"
    if re.search(r"\bnot logged in\b", out, re.I):
        return False
    return True if re.search(r"\blogged in\b", out, re.I) else None


def agent_auth(agent: str, binp: str | None) -> bool | None:
    """Cached login state: re-checked every 60 s when logged in, every 8 s when not (so a new login shows fast)."""
    if not binp:
        return False
    now = time.monotonic()
    hit = _CACHE.get(f"auth_{agent}")
    if hit and hit[1][0] == binp and now - hit[0] < (60 if hit[1][1] else 8):
        return hit[1][1]
    val = _auth_check(agent, binp)
    _CACHE[f"auth_{agent}"] = (now, (binp, val))
    return val


def codex_models() -> list[str]:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    data = jload(home / "models_cache.json", {})
    models = data.get("models", []) if isinstance(data, dict) else []
    return [m.get("slug") for m in models if isinstance(m, dict) and m.get("visibility") == "list" and m.get("slug")]


# ---------------------------------------------------------------- project files
def rel(p: str) -> str:
    try:
        return Path(p).resolve().relative_to(ROOT).as_posix()
    except Exception:
        return str(p)


def safe_doc(path: str) -> Path | None:
    path = (path or "").replace("\\", "/").lstrip("/")
    if not path or ".." in path.split("/") or ":" in path or "answers/" in path or not path.endswith(".md"):
        return None
    if not any(path == a or path.startswith(a) for a in DOC_ALLOWED):
        return None
    full = (ROOT / path).resolve()
    return full if full.is_file() and ROOT.resolve() in full.parents else None


def unit_path(uid: str, answers: bool = False) -> Path | None:
    if not re.fullmatch(r"P[12]-\d\d", uid or ""):
        return None
    p = ROOT / "materials" / "grammar" / ("answers" if answers else "") / f"{uid}.md"
    return p if p.is_file() else None


# Practice sets: made on demand by the tutor (practice-builder skill) from the Practice page.
PRACTICE = ROOT / "materials" / "generated" / "practice"
PRACTICE_ID = re.compile(r"\d{4}-\d\d-\d\d-[a-z0-9]+(?:-[a-z0-9]+)*")


def is_practice_id(pid: str) -> bool:
    return bool(pid) and len(pid) <= 72 and bool(PRACTICE_ID.fullmatch(pid))


def practice_path(pid: str, answers: bool = False) -> Path | None:
    if not is_practice_id(pid):
        return None
    p = PRACTICE / ("answers" if answers else "") / f"{pid}.md"
    return p if p.is_file() else None


def exercise_path(xid: str, answers: bool = False) -> Path | None:
    """A grammar unit (P1-02) or a practice set (2026-11-26-past-simple): both use the same format."""
    return unit_path(xid, answers) or practice_path(xid, answers)


def parse_key(path: Path) -> dict:
    key = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^\s*(\d+)\.\s+(.+)$", line)
        if m and m.group(1) not in key:
            key[m.group(1)] = m.group(2).strip()
    return key


def practice_result_path(pid: str) -> Path:
    return ROOT / "progress" / "exercises" / f"practice-{pid}.json"


def practice_list() -> list[dict]:
    """Practice sets, newest first: title, meta line, the learner's choices and the last score."""
    out = []
    for f in PRACTICE.glob("*.md") if PRACTICE.is_dir() else []:
        if not is_practice_id(f.stem):
            continue
        title, meta = f.stem, ""
        for line in f.read_text(encoding="utf-8").splitlines()[:8]:
            if line.startswith("# ") and title == f.stem:
                title = line[2:].strip()
            elif line.startswith("*") and not meta:
                meta = line.strip("* ").strip()
        res = jload(practice_result_path(f.stem), {})
        out.append({"id": f.stem, "date": f.stem[:10], "title": title, "meta": meta,
                    "choices": jload(PRACTICE / f"{f.stem}.json", None), "has_key": bool(practice_path(f.stem, True)),
                    "pct": res.get("pct"), "done_on": res.get("date"), "mtime": f.stat().st_mtime})
    out.sort(key=lambda x: (x["date"], x["mtime"]), reverse=True)
    for x in out:
        x.pop("mtime")
    return out


def listening_link(text: str) -> str | None:
    t = text.lower()
    for pat, url in LISTENING_LINKS:
        if re.search(pat, t):
            return url
    return None


def plan_for(day: dt.date):
    p = bd.today_plan(day)
    if not p:
        return None
    cells = (p["cells"] + ["", "", "", ""])[:4]
    m = re.search(r"P[12]-\d\d", cells[0])
    return {"date": day.isoformat(), "week": p["week"], "file": p["file"],
            "blocks": [
                {"key": "grammar", "label": "Grammar", "min": 22, "text": cells[0], "unit": m.group(0) if m else None},
                {"key": "listening", "label": "Listening", "min": 15, "text": cells[1], "url": listening_link(cells[1])},
                {"key": "output", "label": "Output", "min": 15, "text": cells[2],
                 "kind": "writing" if "escrita" in cells[2].lower() or "✍" in cells[2] else "speaking"},
                {"key": "srs", "label": "Vocabulary", "min": 8, "text": cells[3]},
            ]}


def state_payload() -> dict:
    today = dt.date.today()
    phase, week, day = bd.phase_info(today)
    plan = plan_for(today)
    if not plan:  # show the next planned day (e.g. before the start date)
        for i in range(1, 15):
            plan = plan_for(today + dt.timedelta(i))
            if plan:
                break
    log, spine = bd.load_log(), bd.load_spine()
    claude, codex = find_claude(), find_codex()
    return {
        "today": today.isoformat(), "phase": phase, "week": week, "day": day,
        "days_left": max((bd.END - today).days, 0),
        "plan": plan, "plan_is_today": bool(plan and plan["date"] == today.isoformat()),
        "is_review_day": bool(day and day % 7 == 0),
        "checkpoint": bd.CHECKPOINTS.get(today),
        "minutes_total": sum(r["min"] for r in log),
        "sessions": len({r["date"] for r in log}),
        "units_done": sum(1 for u in spine if u["status"] in ("done", "ok")),
        "units_total": len(spine),
        "agents": {"claude": bool(claude), "codex": bool(codex)}, "stt": stt_available(), "tts": tts_available(),
        "auth": {"claude": agent_auth("claude", claude), "codex": agent_auth("codex", codex)},
        "paths": {"claude": claude or "", "codex": codex or ""}, "os": os.name, "env": ENV_ID,
        "settings": settings(), "codex_models": cached("codex_models", 60, codex_models),
    }


def progress_payload() -> dict:
    today = dt.date.today()
    log, spine, errors = bd.load_log(), bd.load_spine(), bd.load_errors()
    by_day: dict[str, int] = {}
    for r in log:
        k = r["date"].isoformat()
        by_day[k] = by_day.get(k, 0) + r["min"]
    days, d = [], bd.START
    while d <= bd.END:
        days.append({"date": d.isoformat(), "min": by_day.get(d.isoformat(), 0),
                     "target": 60 if d < bd.PHASE2 else 150, "cp": bd.CHECKPOINTS.get(d, ""),
                     "past": d < today, "today": d == today, "dow": d.weekday()})
        d += dt.timedelta(1)
    streak, d = 0, today if today.isoformat() in by_day else today - dt.timedelta(1)
    while d.isoformat() in by_day:
        streak, d = streak + 1, d - dt.timedelta(1)
    planned = sum(x["target"] for x in days if x["date"] <= today.isoformat())
    results = [p.relative_to(ROOT).as_posix() for p in sorted((ROOT / "assessments").glob("*result*.md"))]
    reviews = [p.relative_to(ROOT).as_posix() for p in sorted((ROOT / "progress" / "weekly").glob("*.md"))]
    return {
        "minutes": sum(by_day.values()), "planned": planned, "streak": streak, "sessions": len(by_day),
        "days_left": max((bd.END - today).days, 0), "days": days, "spine": spine,
        "errors": errors[:12],
        "recent": [{**r, "date": r["date"].isoformat()} for r in sorted(log, key=lambda r: r["date"], reverse=True)[:10]],
        "checkpoints": [{"date": k.isoformat(), "name": v, "past": k < today} for k, v in bd.CHECKPOINTS.items()],
        "results": results, "reviews": reviews,
    }


def day_payload(date_s: str) -> dict:
    """The study plan and the logged sessions of one day (Progress calendar)."""
    try:
        day = dt.date.fromisoformat(date_s or "")
    except ValueError:
        raise BadRequest("invalid date")
    if not bd.START <= day <= bd.END:
        raise BadRequest("date out of range")
    today = dt.date.today()
    _, week, n = bd.phase_info(day)
    return {
        "date": day.isoformat(), "week": week, "day": n,
        "target": 60 if day < bd.PHASE2 else 150, "checkpoint": bd.CHECKPOINTS.get(day, ""),
        "plan": plan_for(day), "today": day == today, "past": day < today,
        "sessions": [{**r, "date": r["date"].isoformat()} for r in bd.load_log() if r["date"] == day],
    }


def cell(s) -> str:
    return re.sub(r"\s+", " ", str(s if s is not None else "").replace("|", "/")).strip()[:300]


def update_spine(uid: str, pct: int) -> str | None:
    p = ROOT / "plan" / "grammar-spine.md"
    status = "✅" if pct >= 90 else ("☑️" if pct >= 70 else "🔄")
    with FILE_LOCK:
        lines = p.read_text(encoding="utf-8").splitlines()
        found = False
        for i, line in enumerate(lines):
            if line.startswith(f"| {uid} |"):
                cells = [c.strip() for c in line.strip().strip("|").split("|")]
                if len(cells) >= 7:
                    cells[5], cells[6] = status, f"{pct}%"
                    lines[i] = "| " + " | ".join(cells) + " |"
                    found = True
        if not found:
            return None
        atomic_write(p, "\n".join(lines) + "\n")
    return status


LOG_HEADER = ("# Registo de sessões\n\n| Data | Min | Gramática | % | Listening | Output | Palavras novas | Notas |\n"
              "|---|---|---|---|---|---|---|---|\n")


def rebuild_dashboard() -> bool:
    try:
        (ROOT / "dashboard").mkdir(exist_ok=True)
        atomic_write(ROOT / "dashboard" / "index.html", bd.build(dt.date.today()))
        return True
    except Exception:
        traceback.print_exc()
        return False


def close_session(d: dict) -> dict:
    day = str(d.get("date") or dt.date.today().isoformat())
    try:
        dt.date.fromisoformat(day)
    except ValueError:
        raise BadRequest("invalid date") from None
    minutes = to_int(d.get("minutes"), "minutes", 0, 600, 0)
    pct = to_int(d.get("pct"), "percentage", 0, 100, None)
    words = to_int(d.get("words"), "words", 0, 500, 0)
    row = "| " + " | ".join(cell(x) for x in [
        day, minutes, d.get("grammar"), f"{pct}%" if pct is not None else "—",
        d.get("listening"), d.get("output"), words, d.get("notes")]) + " |"
    log = ROOT / "progress" / "log.md"
    with FILE_LOCK:
        text = log.read_text(encoding="utf-8") if log.exists() else LOG_HEADER
        atomic_write(log, text.rstrip("\n") + "\n" + row + "\n")
        dash = rebuild_dashboard()
    return {"ok": True, "row": row, "dashboard": dash}


# ---------------------------------------------------------------- speech to text (local Whisper)
STT_MODEL = os.environ.get("STT_MODEL", "base.en")
_STT: dict = {"model": None, "error": None}
STT_LOCK = threading.Lock()
MAX_AUDIO = 25 * 1024 * 1024


def stt_available() -> bool:
    if os.environ.get("EB_STT_FAKE"):  # test hook: returns a fixed transcript
        return True
    import importlib.util
    return importlib.util.find_spec("faster_whisper") is not None


def stt_model():
    """Load (and on first use, download) the Whisper model once. CPU, int8: works everywhere."""
    with STT_LOCK:
        if _STT["model"] is None and _STT["error"] is None:
            try:
                from faster_whisper import WhisperModel
                _STT["model"] = WhisperModel(STT_MODEL, device="cpu", compute_type="int8",
                                             download_root=os.environ.get("STT_MODELS_DIR") or None)
            except Exception as e:  # missing package, no network for the first download, ...
                _STT["error"] = f"{type(e).__name__}: {e}"
                traceback.print_exc()
        return _STT["model"]


def transcribe(audio: bytes, content_type: str) -> dict:
    if os.environ.get("EB_STT_FAKE"):
        return {"text": os.environ["EB_STT_FAKE"], "seconds": 1.0}
    model = stt_model()
    if model is None:
        raise RuntimeError(_STT["error"] or "speech model not available")
    import tempfile
    suffix = ".ogg" if "ogg" in content_type else ".mp4" if "mp4" in content_type else ".webm"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as f:
        f.write(audio)
        path = f.name
    try:
        with STT_LOCK:
            segments, info = model.transcribe(path, language="en", vad_filter=True, beam_size=5)
            text = " ".join(seg.text.strip() for seg in segments).strip()
        return {"text": text, "seconds": round(getattr(info, "duration", 0.0), 1)}
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


# ---------------------------------------------------------------- text-to-speech (listening scripts)
# Browsers on Linux often have no speech voices, so "Play" was silent. Piper runs locally on the
# CPU (fast, offline after the first download) with natural American voices; each speaker of a
# dialogue gets their own voice. Voice files are downloaded on first use into TTS_MODELS_DIR.
TTS_VOICES = {"f": ["lessac", "amy"], "m": ["ryan", "joe"]}  # en_US-<name>-medium
TTS_URL = "https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/en/en_US/{v}/medium/en_US-{v}-medium.{ext}"
TTS_DIR = Path(os.environ.get("TTS_MODELS_DIR") or (STATE / "piper"))
TTS_CACHE = STATE / "tts-cache"
TTS_LOCK = threading.Lock()
_TTS: dict = {}
MAX_TTS_CHARS = 5000
FEMALE = set("anna mia emma sarah lisa marta sofia sophia laura julia maria eleni ines chloe zoe amy kate lucy emily olivia nina "
             "hannah eva elena alice claire sophie lea lena ana sara rita jess jessica mary linda fatima aisha yuki mei".split())
MALE = set("tom jack juan pedro nikos john mark paul peter david ben sam max luca lukas pierre jan tim leo carlos diego "
           "ahmed omar hans thomas james mike michael daniel ryan joe kevin bart pieter wout raj ali".split())
SPEAKER_LINE = re.compile(r"^\s*([A-Z][\w.'’-]*(?: [A-Z][\w.'’-]*){0,2})\s*:\s*(.+)$")


def tts_available() -> bool:
    if os.environ.get("EB_TTS_FAKE"):
        return True
    import importlib.util
    return importlib.util.find_spec("piper") is not None


def parse_script(text: str) -> tuple[list[tuple[str | None, str]], dict[str, str]]:
    """'Mia: Hi!' lines → [(speaker, text)]. An optional first line 'voices: Mia=f, Jack=m' sets genders."""
    lines = [l.strip() for l in str(text).splitlines() if l.strip()]
    genders: dict[str, str] = {}
    if lines and re.match(r"(?i)^voices\s*:", lines[0]):
        for name, g in re.findall(r"([\w .'’-]+?)\s*=\s*(female|male|woman|man|f|m)\b", lines[0].split(":", 1)[1], re.I):
            genders[name.strip().lower()] = "f" if g.lower() in ("f", "female", "woman") else "m"
        lines = lines[1:]
    parts: list[tuple[str | None, str]] = []
    for l in lines:
        m = SPEAKER_LINE.match(l)
        if m:
            parts.append((m.group(1).strip(), m.group(2).strip()))
        elif parts:  # a continuation line belongs to the previous speaker
            parts[-1] = (parts[-1][0], parts[-1][1] + " " + l)
        else:
            parts.append((None, l))
    return parts, genders


def assign_voices(parts, genders: dict[str, str]) -> dict:
    """Each speaker gets a voice of the right gender (stated, guessed from the name, or alternating)."""
    out, used, last = {}, {"f": 0, "m": 0}, "m"
    for spk, _ in parts:
        if spk in out:
            continue
        low = (spk or "").lower()
        first = re.sub(r"^(mr|mrs|ms|miss|dr|prof)\.?\s+", "", low).split(" ")[0]
        g = genders.get(low) or ("m" if low.startswith("mr ") or low.startswith("mr.") else None) \
            or ("f" if re.match(r"^(mrs|ms|miss)\b", low) else None) \
            or ("f" if first in FEMALE else "m" if first in MALE else None) or ("f" if last == "m" else "m")
        pool = TTS_VOICES[g]
        out[spk] = pool[used[g] % len(pool)]
        used[g] += 1
        last = g
    return out


def tts_voice(name: str):
    with TTS_LOCK:
        if name in _TTS:
            return _TTS[name]
        from piper import PiperVoice
        TTS_DIR.mkdir(parents=True, exist_ok=True)
        model = TTS_DIR / f"en_US-{name}-medium.onnx"
        for ext, dst in (("onnx.json", Path(str(model) + ".json")), ("onnx", model)):
            if not dst.is_file():
                import urllib.request
                tmp = dst.with_suffix(dst.suffix + ".part")
                with urllib.request.urlopen(TTS_URL.format(v=name, ext=ext), timeout=120) as r, open(tmp, "wb") as f:
                    shutil.copyfileobj(r, f)
                tmp.replace(dst)
        _TTS[name] = PiperVoice.load(str(model))
        return _TTS[name]


def synthesize(text: str, slow: bool = False) -> bytes:
    """WAV bytes for a listening script (cached on disk)."""
    import hashlib
    import io
    import wave
    key = hashlib.sha1(f"{'slow' if slow else 'normal'}|{text}".encode()).hexdigest()
    TTS_CACHE.mkdir(parents=True, exist_ok=True)
    hit = TTS_CACHE / f"{key}.wav"
    if hit.is_file():
        return hit.read_bytes()
    parts, genders = parse_script(text)
    if not parts:
        raise BadRequest("nothing to read")
    rate, frames = 22050, []
    if os.environ.get("EB_TTS_FAKE"):  # test hook: silence, 0.1 s per part
        frames = [b"\0\0" * 2205 for _ in parts]
    else:
        from piper import SynthesisConfig
        voices = assign_voices(parts, genders)
        cfg = SynthesisConfig(length_scale=1.3 if slow else 1.05)
        for spk, line in parts:
            v = tts_voice(voices[spk])
            rate = v.config.sample_rate
            buf = io.BytesIO()
            with TTS_LOCK, wave.open(buf, "wb") as w:
                v.synthesize_wav(line, w, syn_config=cfg)
            buf.seek(0)
            with wave.open(buf, "rb") as r:
                frames.append(r.readframes(r.getnframes()))
    pause = b"\0\0" * int(rate * (0.7 if slow else 0.5))
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pause.join(frames))
    data = out.getvalue()
    hit.write_bytes(data)
    old = sorted(TTS_CACHE.glob("*.wav"), key=lambda p: p.stat().st_mtime)
    for p in old[:-300]:  # keep the cache small
        p.unlink(missing_ok=True)
    return data


# ---------------------------------------------------------------- git
def _git(*args, timeout=90, env=None):
    e = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never", **(env or {})}
    try:
        r = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, env=e, stdin=subprocess.DEVNULL)
        return r.returncode, (r.stdout + r.stderr).strip()
    except FileNotFoundError:
        return 127, "git is not installed"
    except subprocess.TimeoutExpired:
        return 124, "git took too long (network or credentials?)"


def _git_identity() -> list[str]:
    """`-c user.name=… -c user.email=…` when git has no identity (e.g. a fresh container)."""
    code, name = _git("config", "user.name")
    name = name if code == 0 else ""
    code, email = _git("config", "user.email")
    email = email if code == 0 else ""
    if name and email:
        return []
    if shutil.which("gh"):
        try:
            r = subprocess.run(["gh", "api", "user", "--jq", '[.login, (.id|tostring), (.name // "")] | join("\\n")'],
                               capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
            parts = r.stdout.strip().split("\n") if r.returncode == 0 else []
            if len(parts) >= 2 and parts[0]:
                name = name or (parts[2] if len(parts) > 2 and parts[2] else parts[0])
                email = email or f"{parts[1]}+{parts[0]}@users.noreply.github.com"
        except (OSError, subprocess.TimeoutExpired):
            pass
    return ["-c", f"user.name={name or 'English Boost'}", "-c", f"user.email={email or 'english-boost@localhost'}"]


def _commit_index(message: str) -> tuple[int, str]:
    """Commit what is staged without `git commit`.

    `git commit` re-checks every file in the work tree, and so does `git add -A`. Under Docker
    Desktop on Windows each file check crosses the bind mount (~4 ms a file), so that second scan
    cost about 4 s on every save. write-tree/commit-tree only read the index (~0.2 s)."""
    ident = _git_identity()
    code, tree = _git("write-tree")
    if code != 0:
        return code, tree
    code, parent = _git("rev-parse", "--verify", "-q", "HEAD")
    parents = ["-p", parent] if code == 0 and parent else []
    code, sha = _git(*ident, "commit-tree", tree, *parents, "-m", message)
    if code != 0:
        return code, sha
    sha = sha.splitlines()[-1].strip()
    return _git("update-ref", "-m", f"commit: {message}", "HEAD", sha, *parents[1:])  # old value: fails if HEAD moved meanwhile


def _git_repo_error() -> dict | None:
    if _git("rev-parse", "--is-inside-work-tree")[0] != 0:
        return {"ok": False, "msg": "This folder is not a Git repository."}
    return None


def git_save() -> dict:
    with GIT_LOCK:
        if err := _git_repo_error():
            return err
        code, msg = _git("add", "-A")  # the one slow step: it checks every file in the project
        if code != 0:
            return {"ok": False, "msg": msg[-600:]}
        if _git("diff", "--cached", "--quiet")[0] == 0:
            out = ["Nothing new to save."]
        else:
            code, msg = _commit_index(f"study: {dt.date.today().isoformat()} (app)")
            if code != 0:
                return {"ok": False, "msg": msg[-600:]}
            out = ["Committed."]
        if not _git("remote")[1]:
            out.append("No remote repository yet (push skipped).")
            return {"ok": True, "msg": " ".join(out)}
        has_upstream = _git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")[0] == 0
        if has_upstream:
            code, ahead = _git("rev-list", "--count", "@{u}..HEAD")
            if code == 0 and ahead.strip() == "0":
                out.append("GitHub is already up to date.")
                return {"ok": True, "msg": " ".join(out)}
        code, msg = _git("push") if has_upstream else _git("push", "-u", "origin", "HEAD")
        out.append("Pushed to GitHub." if code == 0 else f"Push failed: {msg[-300:]}")
        return {"ok": code == 0, "msg": " ".join(out)}


def git_pull() -> dict:
    """Bring in commits from GitHub (e.g. made on another computer). Local edits are kept (autostash)."""
    with GIT_LOCK:
        if err := _git_repo_error():
            return err
        if not _git("remote")[1]:
            return {"ok": False, "msg": "No remote repository yet."}
        if _git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")[0] != 0:
            return {"ok": False, "msg": "This branch is not linked to GitHub yet. Use Save to GitHub first."}
        code, msg = _git("fetch", "--quiet")
        if code != 0:
            return {"ok": False, "msg": f"Could not reach GitHub: {msg[-300:]}"}
        code, behind = _git("rev-list", "--count", "HEAD..@{u}")
        if code == 0 and behind.strip() == "0":
            return {"ok": True, "msg": "Already up to date with GitHub.", "changed": False}
        code, msg = _git(*_git_identity(), "pull", "--rebase", "--autostash", "--quiet", timeout=150)
        if code != 0:
            _git("rebase", "--abort")  # leave the folder as it was (no-op when no rebase is running)
            return {"ok": False, "msg": f"Get from GitHub failed (your files were not changed): {msg[-300:]}"}
        n = behind.strip() if behind.strip().isdigit() else "new"
        rebuild_dashboard()
        return {"ok": True, "msg": f"Got {n} change{'' if n == '1' else 's'} from GitHub.", "changed": True}


# ---------------------------------------------------------------- chat
def _empty_conv() -> dict:
    return {"session": None, "env": ENV_ID, "gen": 0, "messages": []}


def chats() -> dict:
    data = jload(STATE / "chats.json", {})
    data = data if isinstance(data, dict) else {}
    for a in ("claude", "codex"):
        if not isinstance(data.get(a), dict):
            data[a] = _empty_conv()
        data[a].setdefault("messages", [])
        data[a].setdefault("gen", 0)
    return data


def save_chat(agent: str, conv: dict, only_if_gen: int | None = None) -> bool:
    with CHAT_LOCK:
        all_ = chats()
        if only_if_gen is not None and all_[agent].get("gen", 0) != only_if_gen:
            return False  # the conversation was reset while the agent was answering
        conv["messages"] = conv.get("messages", [])[-MAX_MESSAGES:]
        all_[agent] = conv
        jsave(STATE / "chats.json", all_)
        return True


def reset_chat(agent: str) -> None:
    with CHAT_LOCK:
        all_ = chats()
        gen = all_[agent].get("gen", 0) + 1
        all_[agent] = {**_empty_conv(), "gen": gen}
        jsave(STATE / "chats.json", all_)


def short(v, n=90) -> str:
    v = str(v).replace("\n", " ")
    return v if len(v) <= n else v[: n - 1] + "…"


def claude_tool(name: str, inp: dict) -> str:
    if name in ("Read", "Write", "Edit", "NotebookEdit"):
        verb = {"Read": "Read", "Write": "Write", "Edit": "Edit"}.get(name, name)
        return f"{verb} {rel(inp.get('file_path', ''))}"
    if name == "Bash":
        return f"Command: {short(inp.get('command', ''))}"
    if name == "Skill":
        return f"Skill: {inp.get('skill') or inp.get('name') or ''}"
    if name in ("WebSearch", "WebFetch"):
        return f"Web: {short(inp.get('query') or inp.get('url') or '')}"
    if name in ("Glob", "Grep"):
        return f"Search: {short(inp.get('pattern', ''))}"
    return name


def kill_tree(proc: subprocess.Popen) -> None:
    """Stop the agent and everything it started (shell commands, sub-agents)."""
    if proc.poll() is not None:
        return
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=15)
        else:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        try:
            proc.kill()
        except OSError:
            pass


def build_cmd(agent: str, conv: dict, text: str = "") -> tuple[list[str] | None, str, str]:
    """Return (command, stdin_prefix, error). The user's text goes through stdin, never argv:
    no option injection, no Windows 32K command-line limit. `text` only picks the effort level."""
    s = settings()
    effort = effort_for(text, s["effort"])
    if agent == "claude":
        binp = find_claude()
        if not binp:
            return None, "", "Claude Code was not found (VS Code extension or CLI). Check Settings."
        cmd = launcher(binp) + ["-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
                                "--permission-mode", "acceptEdits", "--allowedTools", CLAUDE_TOOLS,
                                "--append-system-prompt", APP_CONTEXT]
        if s.get("claude_model"):
            cmd += ["--model", s["claude_model"]]
        cmd += ["--effort", effort]
        if conv.get("session"):
            cmd += ["--resume", conv["session"]]
        return cmd, "", ""
    binp = find_codex()
    if not binp:
        return None, "", "Codex CLI was not found. Check Settings."
    model = s.get("codex_model") or "gpt-6-sol"
    # In Docker the container is the sandbox (Codex's own sandbox needs kernel features
    # containers usually lack), so compose.yaml sets CODEX_SANDBOX=danger-full-access.
    sandbox = os.environ.get("CODEX_SANDBOX", "workspace-write")
    if conv.get("session"):
        cmd = launcher(binp) + ["exec", "resume", conv["session"], "--json", "-m", model,
                                "-c", f'sandbox_mode="{sandbox}"', "-c", f'model_reasoning_effort="{effort}"',
                                "--skip-git-repo-check", "-"]
        return cmd, "", ""
    cmd = launcher(binp) + ["exec", "--json", "-m", model, "-s", sandbox, "-c", f'model_reasoning_effort="{effort}"',
                            "--skip-git-repo-check", "-"]
    return cmd, APP_CONTEXT + "\n\n---\n\n", ""


def _attempt(agent: str, cmd: list[str], stdin_text: str, conv: dict, reply: dict, emit) -> dict:
    """Run one agent process and translate its JSON events. Returns a summary dict."""
    errors: list[str] = []
    res = {"errors": errors, "code": None, "stderr": "", "output": False, "timeout": False}
    kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if IS_WIN else {"start_new_session": True}
    try:
        proc = subprocess.Popen(cmd, cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace", bufsize=1, **kw)
    except OSError as e:
        errors.append(f"Could not start the agent: {e}")
        return res
    with SLOTS_LOCK:
        RUNNING[agent] = proc
        stop_now = agent in STOPPED  # "Parar" pressed while the process was starting
    if stop_now:
        kill_tree(proc)
    stderr_tail: collections.deque[str] = collections.deque(maxlen=60)

    def drain_stderr():  # without this, a chatty agent fills the pipe and both sides block
        for line in proc.stderr:
            stderr_tail.append(line.rstrip())

    def feed_stdin():
        try:
            proc.stdin.write(stdin_text)
            proc.stdin.close()
        except (OSError, ValueError):
            pass

    threading.Thread(target=drain_stderr, daemon=True).start()
    threading.Thread(target=feed_stdin, daemon=True).start()

    def on_timeout():
        res["timeout"] = True
        kill_tree(proc)
    watchdog = threading.Timer(AGENT_TIMEOUT, on_timeout)
    watchdog.daemon = True
    watchdog.start()

    def add_text(v: str):
        if v:
            res["output"] = True
            reply["text"] += v
            emit({"t": "text", "v": v})

    def add_tool(v: str):
        res["output"] = True
        reply["tools"].append(v)
        # Text written before a tool step is narration ("I fetched...", "Now I will..."): the learner
        # sees a progress bar instead. Keep only its markers, so [[open:...]] / [[done:...]] still work.
        if reply["text"]:
            narration = MARKER.sub("", reply["text"]).strip()
            if narration:
                res["dropped"] = narration
            reply["text"] = "".join(m.group(0) + "\n" for m in MARKER.finditer(reply["text"]))
            emit({"t": "reset", "v": reply["text"]})
        emit({"t": "tool", "v": v})

    streamed = False  # Claude: did this message arrive as deltas? (fallback for CLIs without partials)
    try:
        for line in proc.stdout:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if not isinstance(e, dict):
                continue
            et = e.get("type")
            if agent == "claude":
                if e.get("parent_tool_use_id") and et in ("stream_event", "assistant"):
                    continue  # a sub-agent's own messages: never shown in the chat
                if et == "system" and e.get("session_id"):
                    conv["session"] = e["session_id"]
                elif et == "stream_event":
                    ev = e.get("event") or {}
                    if ev.get("type") == "message_start":
                        streamed = False
                        if reply["text"] and not reply["text"].endswith("\n\n"):
                            add_text("\n\n")
                    elif ev.get("type") == "content_block_delta" and (ev.get("delta") or {}).get("type") == "text_delta":
                        streamed = True
                        add_text(ev["delta"].get("text", ""))
                elif et == "assistant":
                    for b in (e.get("message") or {}).get("content") or []:
                        if b.get("type") == "tool_use":
                            add_tool(claude_tool(b.get("name", ""), b.get("input") or {}))
                        elif b.get("type") == "text" and not streamed:
                            if reply["text"] and not reply["text"].endswith("\n\n"):
                                add_text("\n\n")
                            add_text(b.get("text", ""))
                elif et == "result":
                    if e.get("session_id"):
                        conv["session"] = e["session_id"]
                    if e.get("is_error"):
                        errors.append(short(e.get("result") or "Claude error", 400))
                    elif not MARKER.sub("", reply["text"]).strip() and e.get("result"):
                        add_text(str(e["result"]))
            else:
                if et == "thread.started":
                    conv["session"] = e.get("thread_id") or conv.get("session")
                elif et in ("item.started", "item.completed"):
                    it = e.get("item") or {}
                    ty = it.get("type")
                    if et == "item.completed" and ty == "agent_message":
                        if reply["text"]:
                            add_text("\n\n")
                        add_text(it.get("text", ""))
                    elif et == "item.started" and ty == "command_execution":
                        add_tool(f"Command: {short(it.get('command', ''))}")
                    elif et == "item.completed" and ty == "file_change":
                        for ch in it.get("changes") or []:
                            add_tool(f"Edit {rel(ch.get('path', ''))}")
                    elif et == "item.completed" and ty == "web_search":
                        add_tool(f"Web: {short(it.get('query', ''))}")
                elif et in ("turn.failed", "error"):
                    msg = e.get("message") or (e.get("error") or {}).get("message") or json.dumps(e)[:300]
                    errors.append(short(msg, 400))
        proc.wait()
        if res.get("dropped") and not MARKER.sub("", reply["text"]).strip():
            # The agent never wrote a final reply after its last step: show its last words after all.
            reply["text"] = (reply["text"] + "\n" + res["dropped"]).strip()
            emit({"t": "reset", "v": reply["text"]})
    finally:
        watchdog.cancel()
        if proc.poll() is None:
            kill_tree(proc)
        res["code"] = proc.returncode
        time.sleep(0.05)  # let the stderr thread catch the last lines
        res["stderr"] = "\n".join(l for l in stderr_tail if "rmcp" not in l and "mcp" not in l.lower())
    return res


def run_agent(agent: str, text: str, emit) -> None:
    """Run one chat turn. The caller must have reserved the agent slot (reserve())."""
    conv = chats()[agent]
    gen = conv.get("gen", 0)
    notice = None
    if conv.get("session") and conv.get("env") != ENV_ID:
        conv["session"] = None  # sessions live in each environment's own CLI store (native vs Docker)
        notice = "New conversation in this environment (old messages stay visible)."
    conv["env"] = ENV_ID
    conv["messages"].append({"role": "user", "text": text, "ts": dt.datetime.now().isoformat(timespec="seconds")})
    reply = {"role": "assistant", "text": "", "tools": [], "agent": agent,
             "ts": dt.datetime.now().isoformat(timespec="seconds")}
    if notice:
        reply["tools"].append(notice)
        emit({"t": "tool", "v": notice})
    try:
        for attempt in range(2):
            cmd, prefix, err = build_cmd(agent, conv, text)
            if not cmd:
                emit({"t": "error", "v": err})
                return
            had_session = bool(conv.get("session"))
            res = _attempt(agent, cmd, prefix + text, conv, reply, emit)
            failed = res["code"] not in (0, None) or res["errors"]
            blob = "\n".join(res["errors"]) + "\n" + res["stderr"]
            if (attempt == 0 and failed and had_session and not res["output"] and agent not in STOPPED
                    and not res["timeout"] and RESUME_FAILED.search(blob)):
                conv["session"] = None  # stale session id: start a fresh conversation once
                note = "The old conversation no longer exists for this agent, so a new one started."
                reply["tools"].append(note)
                emit({"t": "tool", "v": note})
                continue
            break
        if agent in STOPPED:
            emit({"t": "tool", "v": "Stopped."})
        elif res["timeout"]:
            emit({"t": "error", "v": f"The agent hit the time limit ({AGENT_TIMEOUT // 60} min) and was stopped."})
        else:
            for m in res["errors"]:
                emit({"t": "error", "v": m})
            if res["code"] not in (0, None) and not reply["text"] and not res["errors"]:
                tail = res["stderr"].strip().splitlines()[-3:]
                emit({"t": "error", "v": short(" ".join(tail) or f"The agent exited with code {res['code']}", 400)})
    finally:
        if reply["text"] or len(reply["tools"]) > (1 if notice else 0):
            conv["messages"].append(reply)
        conv["gen"] = gen
        save_chat(agent, conv, only_if_gen=gen)
        _CACHE.pop(f"auth_{agent}", None)  # a failed turn is often a lost login: re-check on the next /api/state
        release(agent)
        emit({"t": "done", "session": conv.get("session")})


def reserve(agent: str) -> bool:
    with SLOTS_LOCK:
        if agent in RUNNING:
            return False
        RUNNING[agent] = None
        STOPPED.discard(agent)
        return True


def release(agent: str) -> None:
    with SLOTS_LOCK:
        RUNNING.pop(agent, None)


def stop_agent(agent: str) -> bool:
    with SLOTS_LOCK:
        proc = RUNNING.get(agent)
        if agent in RUNNING:
            STOPPED.add(agent)
    if proc:
        kill_tree(proc)
    return proc is not None


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "EnglishBoost/1.1"

    def log_message(self, fmt, *args):  # quieter console: only non-API requests
        if args and "/api/" in str(args[0]):
            return
        sys.stderr.write("%s\n" % (fmt % args))

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if host.startswith("["):
            host = host[: host.find("]") + 1]
        else:
            host = host.split(":")[0]
        return host in ("127.0.0.1", "localhost", "[::1]")

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)
        self._sent = True

    def _json(self, data, code: int = 200):
        self._send(code, json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise BadRequest("invalid Content-Length") from None
        if n < 0 or n > MAX_BODY:
            raise BadRequest("request too large")
        raw = self.rfile.read(n) if n else b""
        if not raw:
            return {}
        try:
            d = json.loads(raw)
        except ValueError:
            raise BadRequest("invalid JSON") from None
        if not isinstance(d, dict):
            raise BadRequest("invalid JSON")
        return d

    def _safely(self, fn):
        self._sent = False
        try:
            fn()
        except BadRequest as e:
            if not self._sent:
                self._json({"error": str(e)}, 400)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # never leave the browser with a dropped connection
            traceback.print_exc()
            if not self._sent:
                try:
                    self._json({"error": f"internal error: {type(e).__name__}: {e}"}, 500)
                except OSError:
                    pass

    def do_GET(self):
        self._safely(self._get)

    def do_POST(self):
        self._safely(self._post)

    def _get(self):
        if not self._host_ok():
            return self._send(403, b"forbidden", "text/plain")
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        p = u.path
        if p in ("/", "/index.html"):
            html = (STATIC / "index.html").read_text(encoding="utf-8").replace("__TOKEN__", TOKEN)
            return self._send(200, html.encode(), "text/html; charset=utf-8")
        if p in ("/guia", "/guia.html", "/guide", "/guide.html"):
            f = ROOT / "docs" / "guia.html"
            return self._send(200, f.read_bytes(), "text/html; charset=utf-8") if f.is_file() else self._send(404, b"not found", "text/plain")
        if p.startswith("/static/"):
            f = (STATIC / p[len("/static/"):]).resolve()
            if STATIC.resolve() in f.parents and f.is_file():
                ct = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml",
                      ".woff2": "font/woff2", ".txt": "text/plain; charset=utf-8"}.get(f.suffix, "application/octet-stream")
                return self._send(200, f.read_bytes(), ct)
            return self._send(404, b"not found", "text/plain")
        if p == "/api/health":
            return self._json({"ok": True, "env": ENV_ID, "agents": {"claude": bool(find_claude()), "codex": bool(find_codex())}})
        if p == "/api/token":  # same-origin only (no CORS headers): lets an open tab recover after a restart
            return self._json({"token": TOKEN})
        if p == "/api/state":
            return self._json(state_payload())
        if p == "/api/progress":
            return self._json(progress_payload())
        if p == "/api/day":
            return self._json(day_payload(q.get("date", "")))
        if p == "/api/spine":
            units = bd.load_spine()
            for x in units:
                x["exists"] = bool(unit_path(x["id"]))
            return self._json(units)
        if p == "/api/unit":  # a grammar unit or a practice set
            f = exercise_path(q.get("id", ""))
            if not f:
                return self._json({"error": "missing"}, 404)
            return self._json({"id": q["id"], "md": f.read_text(encoding="utf-8"), "has_key": bool(exercise_path(q["id"], True)),
                               "practice": is_practice_id(q["id"])})
        if p == "/api/unit/key":
            f = exercise_path(q.get("id", ""), answers=True)
            if not f:
                return self._json({"error": "missing"}, 404)
            return self._json({"key": parse_key(f)})
        if p == "/api/practice/list":
            return self._json(practice_list())
        if p == "/api/doc":
            f = safe_doc(q.get("path", ""))
            if not f:
                return self._json({"error": "not allowed"}, 404)
            return self._json({"path": rel(str(f)), "md": f.read_text(encoding="utf-8")})
        if p == "/api/chat/history":
            agent = q.get("agent", "claude")
            if agent not in ("claude", "codex"):
                raise BadRequest("invalid agent")
            c = chats()[agent]
            return self._json({"messages": c.get("messages", [])[-80:], "running": agent in RUNNING})
        return self._send(404, b"not found", "text/plain")

    def _post(self):
        if not self._host_ok() or self.headers.get("X-Token") != TOKEN:
            return self._send(403, b"forbidden", "text/plain")
        p = urlparse(self.path).path
        if p == "/api/transcribe":  # raw audio body (webm/ogg/mp4) from the browser's MediaRecorder
            if not stt_available():
                return self._json({"error": "Local speech-to-text is not installed (use Docker, or pip install faster-whisper)."}, 501)
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise BadRequest("invalid Content-Length") from None
            if n <= 0 or n > MAX_AUDIO:
                raise BadRequest("audio missing or too large")
            audio = self.rfile.read(n)
            try:
                return self._json(transcribe(audio, self.headers.get("Content-Type") or ""))
            except Exception as e:  # model missing, unreadable audio, library mismatch...
                traceback.print_exc()
                return self._json({"error": f"Speech-to-text failed: {type(e).__name__}: {e}"}, 503)
        d = self._body()
        if p == "/api/tts":  # {text, slow} → audio/wav (listening scripts and "Listen" in the chat)
            if not tts_available():
                return self._json({"error": "Local text-to-speech is not installed (use Docker, or pip install piper-tts)."}, 501)
            text = str(d.get("text") or "").strip()
            if not text or len(text) > MAX_TTS_CHARS:
                raise BadRequest("text missing or too long")
            try:
                return self._send(200, synthesize(text, bool(d.get("slow"))), "audio/wav")
            except BadRequest:
                raise
            except Exception as e:  # first voice download without network, broken model file, ...
                traceback.print_exc()
                return self._json({"error": f"Text-to-speech failed: {type(e).__name__}: {e}"}, 503)
        if p == "/api/chat/send":
            agent = d.get("agent") if d.get("agent") in ("claude", "codex") else "claude"
            text = str(d.get("text") or "").strip()
            if not text:
                raise BadRequest("empty message")
            if not reserve(agent):
                return self._json({"error": "The agent is still answering."}, 409)
            try:
                # HTTP/1.1 chunked streaming: the end of the reply is an explicit zero-length chunk,
                # so browsers see a clean finish instead of an aborted request on connection close.
                self.protocol_version = "HTTP/1.1"
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self._sent = True
            except OSError:
                release(agent)
                return
            alive = {"ok": True}

            def write_chunk(data: bytes):
                self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
                self.wfile.flush()

            def emit(obj):
                if not alive["ok"]:
                    return
                try:
                    write_chunk((json.dumps(obj, ensure_ascii=False) + "\n").encode())
                except OSError:
                    alive["ok"] = False  # browser closed; keep running so the reply is saved
            try:
                run_agent(agent, text, emit)  # releases the slot itself
            finally:
                if alive["ok"]:
                    try:
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    except OSError:
                        alive["ok"] = False
                # HTTP/1.1 keep-alive unless the client asked to close or went away; the explicit
                # zero-length chunk above is what marks a complete reply.
                if not alive["ok"]:
                    self.close_connection = True
            return
        if p == "/api/chat/stop":
            return self._json({"ok": True, "stopped": stop_agent(str(d.get("agent")))})
        if p == "/api/chat/reset":
            agent = d.get("agent")
            if agent not in ("claude", "codex"):
                raise BadRequest("invalid agent")
            stop_agent(agent)
            reset_chat(agent)
            return self._json({"ok": True})
        if p == "/api/unit/result" and is_practice_id(str(d.get("id", ""))):
            pid = str(d["id"])  # practice sets never touch the grammar spine
            if not practice_path(pid):
                return self._json({"error": "missing"}, 404)
            pct = to_int(d.get("pct"), "percentage", 0, 100, None)
            if pct is None:
                raise BadRequest("missing percentage")
            items = d.get("items") if isinstance(d.get("items"), list) else []
            out = practice_result_path(pid)
            out.parent.mkdir(parents=True, exist_ok=True)
            jsave(out, {"id": pid, "date": dt.date.today().isoformat(), "pct": pct,
                        "score": d.get("score"), "total": d.get("total"), "items": items[:200]})
            return self._json({"ok": True, "status": "practice"})
        if p == "/api/practice/choices":  # what the learner picked in the Practice wizard ("Again" reuses it)
            pid = str(d.get("id", ""))
            if not practice_path(pid):
                return self._json({"error": "missing"}, 404)
            ch = d.get("choices")
            if not isinstance(ch, dict) or len(json.dumps(ch)) > 8000:
                raise BadRequest("invalid choices")
            jsave(PRACTICE / f"{pid}.json", ch)
            return self._json({"ok": True})
        if p == "/api/unit/result":
            uid = str(d.get("id", ""))
            if not unit_path(uid):
                return self._json({"error": "missing"}, 404)
            pct = to_int(d.get("pct"), "percentage", 0, 100, None)
            if pct is None:
                raise BadRequest("missing percentage")
            status = update_spine(uid, pct)
            if status is None:
                return self._json({"error": f"{uid} is not in the grammar spine"}, 404)
            out = ROOT / "progress" / "exercises"
            out.mkdir(parents=True, exist_ok=True)
            items = d.get("items") if isinstance(d.get("items"), list) else []
            jsave(out / f"{uid}-{dt.date.today().isoformat()}.json",
                  {"id": uid, "date": dt.date.today().isoformat(), "pct": pct,
                   "score": d.get("score"), "total": d.get("total"), "items": items[:200]})
            return self._json({"ok": True, "status": status})
        if p == "/api/session/close":
            return self._json(close_session(d))
        if p == "/api/settings":
            s = settings()
            for k in ("codex_model", "claude_model", "claude_bin", "codex_bin", "effort"):
                if k in d:
                    s[k] = str(d[k]).strip().strip('"')[:400]
            if s["effort"] not in EFFORTS:
                raise BadRequest("invalid effort")
            jsave(STATE / "settings.json", s)
            _CACHE.clear()  # paths/models may have changed
            return self._json(s)
        if p == "/api/git/save":
            return self._json(git_save())
        if p == "/api/git/pull":
            return self._json(git_pull())
        return self._send(404, b"not found", "text/plain")


class Server(ThreadingHTTPServer):
    daemon_threads = True               # Ctrl+C never waits for a streaming reply
    allow_reuse_address = not IS_WIN    # on Windows SO_REUSEADDR would let two servers share a port

    def server_bind(self):
        # HTTPServer.server_bind() calls socket.getfqdn(), a reverse-DNS lookup that can block
        # startup for tens of seconds on macOS (found by CI). We only need the bound address.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def main():
    for stream in (sys.stdout, sys.stderr):  # Windows consoles/redirects may not be UTF-8
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description="English Boost web app")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", PORT)))
    ap.add_argument("--host", default="127.0.0.1", help="0.0.0.0 only inside Docker (compose publishes it on 127.0.0.1)")
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()
    try:
        srv = Server((a.host, a.port), Handler)
    except OSError as e:
        if e.errno in (errno.EADDRINUSE, 10048, 10013):
            print(f"Port {a.port} is already in use (is the app already open, or is Docker running?).\n"
                  f"Open http://127.0.0.1:{a.port} or use another port: --port {a.port + 1}", file=sys.stderr)
            sys.exit(2)
        raise
    url = f"http://127.0.0.1:{a.port}"
    print(f"English Boost running at {url}  (Ctrl+C to quit)", flush=True)
    if STATE != ROOT / "app" / "state":
        print(f"  Warning: the project folder is read-only. Chat history goes to {STATE}; "
              "saving sessions and exercises will fail until the permissions are fixed.", flush=True)
    print(f"  Claude: {find_claude() or 'not found'}")
    print(f"  Codex:  {find_codex() or 'not found'}")
    print(f"  Speech-to-text: {'local Whisper (' + STT_MODEL + ')' if stt_available() else 'not installed (browser dictation only)'}", flush=True)
    if stt_available() and os.environ.get("STT_PRELOAD"):
        threading.Thread(target=stt_model, daemon=True).start()  # download/load the model in the background
    print(f"  Text-to-speech: {'local Piper voices' if tts_available() else 'not installed (browser voice only)'}", flush=True)
    if tts_available() and os.environ.get("TTS_PRELOAD") and not os.environ.get("EB_TTS_FAKE"):
        def preload_voices():
            for v in TTS_VOICES["f"] + TTS_VOICES["m"]:
                try:
                    tts_voice(v)
                except Exception as e:  # offline on first start: voices download on first Play instead
                    print(f"  Voice {v} not ready: {e}", flush=True)
                    return
        threading.Thread(target=preload_voices, daemon=True).start()
    if not a.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nSee you tomorrow!")
    finally:
        for agent in list(RUNNING):
            stop_agent(agent)
        srv.server_close()


if __name__ == "__main__":
    main()
