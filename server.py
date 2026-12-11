#!/usr/bin/env python3
"""Hermes face — the local bridge between the holographic face page and the agent.

Serves the face page, exposes live state (voxtype dictation + agent), takes an
utterance, runs it through the same Hermes agent (own session), synthesises the
reply with edge-tts, and serves it to the page. Loopback only.

Face geometry lives in web/schema.json and web/face.js; config.json stores the
chosen values so the face looks the same after a restart.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
WEB = HERE / "web"
AUDIO = HERE / "audio"
AUDIO.mkdir(exist_ok=True)
CONFIG = HERE / "config.json"
THEME_SYNC_OFF = HERE / "theme-sync-off"      # flag: his colours beat the theme hook
TOKEN_FILE = HERE / "token"                   # per-user secret; loopback alone is not isolation
SCHEMA = WEB / "schema.json"
PRESETS_FILE = WEB / "presets.json"

HERMES_HOME = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))


def _hermes_candidates() -> list[Path]:
    """Every place an agent CLI plausibly lives on a fresh box.

    The systemd user unit runs with a default PATH (/usr/local/bin:/usr/bin:/bin), so a hermes
    installed into ~/.local/bin is invisible to `shutil.which` there — which is exactly how a box
    with a working agent ends up reporting "not found". Probe the usual prefixes explicitly, then
    fall back to PATH.
    """
    out: list[Path] = []
    for name in ("hermes", "hermes-agent"):
        found = shutil.which(name)
        if found:
            out.append(Path(found))
    for base in (Path.home() / ".local/bin", Path.home() / ".hermes/bin",
                 Path.home() / ".hermes/hermes-agent/.hermes/bin",
                 Path("/usr/local/bin"), Path("/usr/bin"), Path("/opt/hermes/bin"),
                 Path.home() / ".cargo/bin", Path.home() / ".local/share/pipx/venvs/hermes-agent/bin"):
        out.append(base / "hermes")
    return out


def _resolve_hermes() -> Path:
    """Where the agent CLI lives, without assuming this machine's layout.

    HERMES_BIN wins if set — that is also how the unit pins the answer it found at install time.
    """
    env = os.environ.get("HERMES_BIN")
    if env:
        return Path(env)
    for cand in _hermes_candidates():
        try:
            if cand.is_file() and os.access(cand, os.X_OK):
                return cand
        except OSError:
            continue
    return HERMES_HOME / "hermes-agent/.hermes/bin/hermes"


HERMES = _resolve_hermes()
HERMES_CONFIG = HERMES_HOME / "config.yaml"
VOXTYPE_STATE = Path(os.environ.get("HERMES_FACE_VOXTYPE_STATE")
                     or f"/run/user/{os.getuid()}/voxtype/state")

PORT = int(os.environ.get("HERMES_FACE_PORT", "9120"))
PEERING = HERE / "peering.json"
# A POST body is a sentence or a dictionary of numbers; anything larger is a mistake or an
# attack, and reading it whole would let one request exhaust the bridge's memory.
MAX_BODY = 1 << 20
MAX_SPOKEN = 8000           # characters /say will accept; a spoken turn is a sentence
MAX_VOICE_TEST = 400        # characters the voice sampler will read


# Fallback for a box with no network (or no edge-tts): the voices this face shipped with.
VOICES_STATIC = [
    ("en-ZA-LukeNeural", "South African — Luke"),
    ("en-ZA-LeahNeural", "South African — Leah"),
    ("en-GB-RyanNeural", "British — Ryan"),
    ("en-GB-SoniaNeural", "British — Sonia"),
    ("en-GB-ThomasNeural", "British — Thomas"),
    ("en-US-GuyNeural", "American — Guy"),
    ("en-US-AriaNeural", "American — Aria"),
    ("en-US-JennyNeural", "American — Jenny"),
    ("en-AU-WilliamNeural", "Australian — William"),
    ("en-AU-NatashaNeural", "Australian — Natasha"),
    ("en-IE-ConnorNeural", "Irish — Connor"),
]


VOICE_RE = re.compile(r"[a-z]{2,3}-[A-Za-z]{2,4}-[A-Za-z0-9]+Neural")


def _voice_label(short: str, locale: str, gender: str) -> str:
    """`en-ZA · Leah (Female)`: locale first, because that is how a human picks one."""
    name = short
    if locale and name.startswith(locale + "-"):
        name = name[len(locale) + 1:]
    if name.endswith("Neural"):
        name = name[:-6]
    name = re.sub(r"(?<=[a-z])([A-Z])", r" \1", name)      # AriaMultilingual -> Aria Multilingual
    return f"{locale} · {name}" + (f" ({gender})" if gender else "")


def load_voices() -> list[tuple[str, str]]:
    """Every voice the service knows about, English first.

    edge-tts ships ~320 of them and the list changes; hardcoding eleven was throwing away
    the whole point of the service. The module is tried first (the installer puts it in the
    venv), then the CLI, then the static list -- a face with no network still speaks.
    """
    rows: list[tuple[str, str, str]] = []
    try:
        import edge_tts
        for v in asyncio.run(edge_tts.list_voices()):
            rows.append((v.get("ShortName", ""), v.get("Locale", ""), v.get("Gender", "")))
    except Exception:                                   # noqa: BLE001
        try:
            # The venv beside this file is the one the installer built, and the unit's PATH
            # does not carry it: a PATH-only lookup lands on the static list even on a box
            # where edge-tts is installed and online.
            candidates = [shutil.which("edge-tts"),
                          str(Path(__file__).resolve().parent / ".venv" / "bin" / "edge-tts"),
                          str(Path.home() / ".local" / "bin" / "edge-tts"),
                          "/usr/bin/edge-tts"]
            cli = next((c for c in candidates if c and Path(c).exists()), "")
            if not cli:
                return list(VOICES_STATIC)
            raw = subprocess.run([cli, "--list-voices"], capture_output=True,
                                  text=True, timeout=25).stdout
            for line in raw.splitlines()[2:]:
                parts = line.split()
                if len(parts) >= 3 and parts[0].endswith("Neural"):
                    loc = "-".join(parts[0].split("-")[:2])
                    rows.append((parts[0], loc, parts[1]))
        except Exception:                               # noqa: BLE001
            return list(VOICES_STATIC)

    rows = [r for r in rows if r[0]]
    if not rows:
        return list(VOICES_STATIC)
    # English first (that is what the face speaks), then by locale, then by name
    rows.sort(key=lambda r: (not r[1].startswith("en"), r[1], r[0]))
    return [(short, _voice_label(short, loc, gen)) for short, loc, gen in rows]


VOICES = load_voices()
VOICE_SET = {v for v, _ in VOICES}

PROMPT_PREFIX = (
    "Voice interface: your answer is spoken aloud by TTS and shown on screen. "
    "Answer in English only, in one to three short sentences of plain speech. "
    "No markdown, no lists, no code blocks, no emoji. Be direct. "
    "Begin the answer with exactly one mood tag in square brackets -- one of "
    "[warm] [amused] [serious] [curious] [excited] [concerned] [dry] [neutral] -- "
    "that matches how the answer should sound. The tag is stripped before speaking "
    "and is never shown, so nothing else belongs in the brackets.\n\n"
)

# The peer layer teaches the agent what it can reach by dropping a note beside this file.
# Keeping it in a file means the bridge stays generic and a box without a sidecar simply has
# no note, rather than carrying instructions for a service that is not running.
PEER_NOTE = HERE / "peering-note.txt"
if PEER_NOTE.is_file():
    try:
        PROMPT_PREFIX = PROMPT_PREFIX + PEER_NOTE.read_text(encoding="utf-8").strip() + "\n\n"
    except OSError as _exc:
        print(f"hermes-face: peering note unreadable: {_exc}", flush=True)


MOODS = ("neutral", "warm", "amused", "curious", "excited", "serious", "concerned", "dry")
MOOD_TAG = re.compile(r"^\s*\[([a-z][a-z \-]{1,19})\]\s*", re.I)

# the tag is the model's own read of the answer; when it forgets, these words are a
# crude but adequate second opinion, and a slash-command reply always lands here
MOOD_HINTS = (
    ("amused", ("haha", "funny", "joke", "ridiculous")),
    ("concerned", ("sorry", "fail", "failed", "error", "broken", "problem", "can't",
                   "cannot", "unable", "risk", "careful", "warning")),
    ("excited", ("great", "excellent", "perfect", "brilliant", "let's go", "works")),
    ("warm", ("happy", "glad", "thanks", "thank you", "welcome", "nice")),
)


def split_mood(reply: str) -> tuple[str, str]:
    """Pull the leading mood tag out of a reply. Returns (mood, reply without it)."""
    m = MOOD_TAG.match(reply or "")
    if m:
        word = m.group(1).strip().lower().replace(" ", "")
        rest = reply[m.end():].lstrip()
        if word in MOODS and rest:
            return word, rest
    return guess_mood(reply), (reply or "").strip()


def guess_mood(text: str) -> str:
    low = (text or "").lower()
    for mood, words in MOOD_HINTS:
        if any(w in low for w in words):
            return mood
    if "?" in low:
        return "curious"
    return "neutral"


LOCK = threading.Lock()
# The live turn's process, so /interrupt can kill the agent and not just the display.
# Each turn is started in its own session, so TERM to the group takes the CLI and
# anything it spawned with it.
RUN = {"proc": None, "seq": 0}
RUN_LOCK = threading.Lock()
STATE = {
    "agent": "idle",        # idle | thinking | speaking
    "voxtype": "idle",      # idle | recording | transcribing
    "mood": "neutral",      # drives the expression while it speaks
    "heard": "",
    "reply": "",
    "audio": None,
    "audio_parts": [],      # every spoken chunk of the live turn, in order
    "session": "",
    "seq": 0,
    "error": "",
    "since": 0.0,           # when the agent state last changed (watchdog input)
}


SID_LINE = re.compile(r"^\s*session_id:\s*(\S+)\s*$", re.M)
RE_SID = re.compile(r"[0-9A-Za-z_\-]{6,64}")
FACE_SESSION = os.environ.get("HERMES_FACE_SESSION") or "hermes-face"


_CAPS: dict[str, bool] = {}


def hermes_caps() -> dict[str, bool]:
    """Which `hermes chat` flags this machine's CLI actually has.

    The face ran on 0.21 and broke on 0.19 in the same project: `--query-file` and
    `--create-if-missing` are new, and passing an unknown flag is a hard argparse
    failure, not a warning. Probe once, cache, and build the command from the
    result so one copy of the code drives every box.
    """
    if _CAPS:
        return _CAPS
    caps = {"query_file": False, "create_if_missing": False, "stream_json": False}
    try:
        out = subprocess.run([str(HERMES), "chat", "--help"], capture_output=True,
                             text=True, timeout=20).stdout
    except Exception:                              # noqa: BLE001  (old CLI, no binary)
        out = ""
    caps["query_file"] = "--query-file" in out
    caps["create_if_missing"] = "--create-if-missing" in out
    # A substring in `--help` is not proof: 0.21.1 prints "stream-json" somewhere in its help
    # while rejecting the flag outright, and the face then answers every turn with argparse's
    # complaint and an empty reply. Ask argparse to judge the flag instead -- an invalid *value*
    # means the flag exists, an unrecognised *argument* means it does not. The probe exits
    # non-zero either way and runs no turn.
    caps["stream_json"] = False
    try:
        # Only ask argparse when the help text mentions the flag at all: a CLI that accepts an
        # arbitrary --format value would otherwise START A REAL TURN with an empty prompt just
        # to discover that the flag exists, which is not a side effect a probe may have.
        if "--format" not in out:
            raise LookupError("no --format flag in help")
        probe = subprocess.run([str(HERMES), "chat", "--format", "__face_probe__",
                                "--query-file", os.devnull],
                               capture_output=True, text=True, timeout=20)
        said = ((probe.stderr or "") + (probe.stdout or "")).lower()
        caps["stream_json"] = ("invalid choice" in said or "choose from" in said)
    except Exception:                              # noqa: BLE001
        caps["stream_json"] = False
    if os.environ.get("HERMES_FACE_FORCE_OLD_CLI") == "1":
        # Test hook: exercise the pre-0.20 command line on a modern CLI.
        caps = {"query_file": False, "create_if_missing": False, "stream_json": False}
    _CAPS.update(caps)
    return _CAPS



def parse_quiet(out: str) -> tuple[str, str]:
    """Split `hermes chat -Q` output into (reply, session_id)."""
    text = out or ""
    m = SID_LINE.search(text)
    sid = m.group(1) if m else ""
    body = SID_LINE.sub("", text).strip()
    return body, sid


def parse_stream(out: str, err: str) -> tuple[str, str]:
    """Reply and session id out of `--format stream-json` JSONL.

    Text mode puts tool output on stdout as well, so a tool that prints (the patch diff is
    the worst offender) landed in `/state.reply` and the face spoke the code at him. The
    JSONL protocol carries the answer in the `result` record and tool output in
    `tool_result` records, which are ignored here on purpose.
    """
    final, chunks, sid = "", [], ""
    for line in (out or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        kind = ev.get("type")
        if kind == "text" and isinstance(ev.get("text"), str):
            chunks.append(ev["text"])
        elif kind == "result":
            if isinstance(ev.get("text"), str) and ev["text"].strip():
                final = ev["text"]
            sid = sid or str(ev.get("session_id") or "")
        elif kind == "system" and not sid:
            sid = str(ev.get("session_id") or "")
    if not sid:
        m = SID_LINE.search(err or "")
        sid = m.group(1) if m else ""
    return (final or "".join(chunks)).strip(), sid


def _kill_turn(wait: float = 3.0) -> bool:
    """Signal the live turn's process group and wait until it is actually gone.

    Returning before the PID is reaped is what breaks the *next* turn: Hermes
    refuses a second run with "session already has a live owner" while the dead
    run's lock file lingers. So this polls for the exit, then escalates to KILL.
    """
    with RUN_LOCK:
        proc = RUN["proc"]
    if proc is None or proc.poll() is not None:
        return False
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return False
    deadline = time.time() + wait
    while time.time() < deadline:
        if proc.poll() is not None:
            return True
        time.sleep(0.05)
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    for _ in range(40):
        if proc.poll() is not None:
            break
        time.sleep(0.05)
    try:
        proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        pass
    return True


# --------------------------------------------------------------------- face spec
def load_schema() -> dict:
    data: dict = {}
    try:
        data = json.loads(SCHEMA.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {"groups": [], "presets": {}}
    # Presets live in their own file so the parameter schema stays a stable contract:
    # three agents rewriting one schema.json to change a look is a merge conflict by
    # construction. A schema that still carries presets keeps working -- the file wins.
    try:
        presets = json.loads(PRESETS_FILE.read_text(encoding="utf-8"))
        if isinstance(presets, dict) and isinstance(presets.get("presets"), dict):
            data["presets"] = presets["presets"]
    except (OSError, json.JSONDecodeError):
        pass
    return data


SCHEMA_DATA = load_schema()
# key -> (default, min, max, choices) ; choices is None for a numeric slider and
# the number of options for a select, so the same clamp serves both.
PARAM_SPEC: dict[str, tuple[float, float, float, int | None]] = {}
for _g in SCHEMA_DATA.get("groups", []):
    for _p in _g.get("params", []):
        try:
            if _p.get("kind") == "select":
                n = len(_p.get("options", []))
                PARAM_SPEC[_p["key"]] = (float(_p.get("default", 0)), 0.0,
                                         float(max(0, n - 1)), n)
            else:
                # min/max are required for a slider: inventing 0..1 would silently clamp a
                # hand-edited param to a range nobody chose, so an incomplete one is skipped.
                PARAM_SPEC[_p["key"]] = (float(_p.get("default", 0.0)),
                                         float(_p["min"]), float(_p["max"]), None)
        except (KeyError, TypeError, ValueError) as _exc:
            # One malformed param used to raise KeyError at import, which means no bridge and
            # no face at all — a hand-edited or half-upgraded schema bricked the boot. Skip it
            # and say so once: the remaining sliders still work and the journal names the key.
            print(f"schema: skipping param {_p.get('key')!r}: {_exc}", flush=True)


def coerce(key: str, value) -> float | int | None:
    """Clamp one value to its schema range; selects round to an option index."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    default, lo, hi, choices = PARAM_SPEC[key]
    v = min(hi, max(lo, float(value)))
    return int(round(v)) if choices is not None else v


def hermes_voice() -> str:
    """The voice Hermes itself speaks with, so the face is the same agent."""
    try:
        text = HERMES_CONFIG.read_text(encoding="utf-8")
    except OSError:
        return "en-ZA-LukeNeural"
    block = re.search(r"^tts:\s*$((?:\n[ \t]+.*)+)", text, re.M)
    if block:
        body = block.group(1)
        edge = re.search(r"^\s+edge:\s*$((?:\n[ \t]+.*)+)", body, re.M)
        for scope in ([edge.group(1)] if edge else []) + [body]:
            m = re.search(r"^\s+voice:\s*[\"']?([A-Za-z0-9\-]+)", scope, re.M)
            if m:
                return m.group(1)
    return "en-ZA-LukeNeural"


# --------------------------------------------------------------------- config
VOICE_SET.add(hermes_voice())


def refresh_voices() -> None:
    """Re-fetch the voice list when the service booted holding only the shipped fallback.

    load_voices() runs once at import, so a boot before the network (or before the unit's
    PATH could see edge-tts) pinned the picker to eleven voices for the process lifetime.
    /voices calls this, so the picker heals as soon as the box is online.
    """
    global VOICES, VOICE_SET
    rows = load_voices()
    if len(rows) <= len(VOICES_STATIC):
        return
    VOICES = rows
    VOICE_SET = {v for v, _ in VOICES}
    VOICE_SET.add(hermes_voice())


def load_config() -> dict:
    """The whole document, not just the two keys this module reads.

    Saved presets live under "presets", and every /params save rewrites the file
    from whatever this returned: rebuilding the dict here dropped them, so moving
    a slider after saving a preset silently deleted the preset.
    """
    try:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    params = cfg.get("params")
    if not isinstance(params, dict):
        params = {}
    merged = {}
    for key, (default, _lo, _hi, _choices) in PARAM_SPEC.items():
        v = coerce(key, params.get(key, default))
        merged[key] = default if v is None else v
    cfg["params"] = merged
    saved = cfg.get("voice")
    # A retired voice still synthesises but drops out of the catalogue, and the picker then
    # quietly replaced Pierre's chosen voice with Hermes's own. Keep any name shaped like an
    # edge voice, and fall back only for junk.
    if isinstance(saved, str) and (saved in VOICE_SET or VOICE_RE.fullmatch(saved)):
        cfg["voice"] = saved
        VOICE_SET.add(saved)
    else:
        cfg["voice"] = hermes_voice()
    return cfg


def custom_presets(cfg: dict) -> dict:
    raw = cfg.get("presets")
    if not isinstance(raw, dict):
        return {}
    out = {}
    for name, over in raw.items():
        if not isinstance(over, dict):
            continue
        clean = {}
        for k, v in over.items():
            if k in PARAM_SPEC:
                cv = coerce(k, v)
                if cv is not None:
                    clean[k] = cv
        out[str(name)[:40]] = clean
    return out


def save_config(cfg: dict) -> None:
    """Write through a temp file: a truncate-in-place write can be observed
    half-finished by a concurrent GET /params, which then falls back to schema
    defaults and silently replaces the tuned look.

    The temp file is created 0600 explicitly: `write_text` would take the process umask
    (0644) and the rename carries that mode onto config.json, so every slider move quietly
    re-opened a file the install promises is owner-only.
    """
    tmp = CONFIG.with_suffix(".json.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    # O_CREAT's mode applies only when the file is created; a temp file left behind by an older
    # build keeps its 0644 through every later save. fchmod makes the mode true, not assumed.
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(cfg, indent=2) + "\n")
    os.replace(tmp, CONFIG)


def config_rev() -> int:
    try:
        return int(CONFIG.stat().st_mtime_ns // 1000)
    except OSError:
        return 0


# The face's launch settings live in config.json like every other parameter, but their
# effect is outside the page: which window mode the launcher opens, and whether a desktop
# autostart entry exists at all. Both are applied here, on save, so a setting never sits
# in the file claiming something the machine is not doing.
AUTOSTART = Path.home() / ".config" / "autostart" / "hermes-face.desktop"


def launcher_path() -> Path:
    """The launcher the autostart entry should call: the user copy the installer
    places on PATH, falling back to the one shipped beside this server."""
    for cand in (Path.home() / ".local" / "bin" / "hermes-face-kiosk", HERE / "bin" / "hermes-face-kiosk"):
        if cand.exists():
            return cand
    return HERE / "bin" / "hermes-face-kiosk"


def apply_launch_settings(cfg: dict) -> None:
    """Reconcile the autostart entry with launchAtStartup.

    The window mode needs no file here -- the kiosk launcher reads launchMode from
    config.json itself, which keeps one source of truth and means a hand-run of the
    launcher behaves the same as the login one.
    """
    try:
        want = int(cfg.get("launchAtStartup") or 0) == 1
    except (TypeError, ValueError):
        want = False
    try:
        if want:
            AUTOSTART.parent.mkdir(parents=True, exist_ok=True)
            entry = (
                "[Desktop Entry]\n"
                "Type=Application\n"
                "Name=Hermes Face\n"
                "Comment=The holographic head, opened the way the Launch settings say\n"
                f"Exec={launcher_path()}\n"
                "Terminal=false\n"
                "X-GNOME-Autostart-enabled=true\n"
            )
            tmp = AUTOSTART.with_suffix(".desktop.tmp")
            tmp.write_text(entry, encoding="utf-8")
            os.replace(tmp, AUTOSTART)
        elif AUTOSTART.exists():
            AUTOSTART.unlink()
    except OSError as exc:
        print(f"launch: could not apply autostart setting: {exc}", flush=True)


def voxtype_state() -> str:
    try:
        raw = VOXTYPE_STATE.read_text(encoding="utf-8", errors="replace").strip().lower()
    except OSError:
        return "idle"
    return raw if raw in ("idle", "recording", "transcribing") else "idle"


def set_state(**kw) -> None:
    with LOCK:
        STATE.update(kw)


def set_if_current(seq: int, **kw) -> bool:
    """Only let the turn that owns `seq` write: an abandoned turn finishing
    late must not overwrite the live one and re-speak an answer nobody wants."""
    with LOCK:
        if STATE["seq"] != seq:
            return False
        STATE.update(kw)
        if "agent" in kw:
            STATE["since"] = time.time()     # the watchdog measures from here
        return True


def page_build() -> int:
    """mtime of the renderer: a running page reloads itself when the code moves."""
    newest = 0
    for name in ("face.js", "ui.js", "index.html", "schema.json"):
        try:
            newest = max(newest, int((WEB / name).stat().st_mtime_ns // 1000))
        except OSError:
            pass
    return newest


def snapshot() -> dict:
    with LOCK:
        s = dict(STATE)
    s["voxtype"] = voxtype_state()
    s["rev"] = config_rev()
    s["build"] = page_build()
    s["theme_sync"] = not THEME_SYNC_OFF.exists()
    # The face cannot think without its agent, and that is a prerequisite the user has to install
    # themselves. Say so in the state so the bar can, instead of showing a silent idle face.
    s["agent_cli"] = hermes_available()
    s["agent_cmd"] = str(HERMES)
    return s


def hermes_available() -> bool:
    try:
        return HERMES.is_file() and os.access(HERMES, os.X_OK)
    except OSError:
        return False


# --------------------------------------------------------------------- speech
def clean_for_speech(text: str) -> str:
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"[*_`#>]+", "", text)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


def synth(text: str, out: Path, voice: str | None = None) -> None:
    """Speak, with the module or the CLI -- a systemd unit's PATH often has neither.

    The venv install gives the module. On a box where edge-tts came from uv/pipx the
    module is not importable by the service's interpreter, and the CLI is the only
    thing that exists; without this fallback every reply is silent with a
    ModuleNotFoundError in the journal.
    """
    said = voice or load_config()["voice"]
    try:
        import edge_tts
    except ImportError:
        # The CLI fallback writes the spoken text to a private file first: passing it as
        # --text would put the conversation in the process arguments, where any local
        # account can read it with ps.
        cli = shutil.which("edge-tts") or str(Path.home() / ".local/bin/edge-tts")
        snippet = AUDIO / f".tts-{os.getpid()}-{int(time.time() * 1000)}.txt"
        try:
            fd = os.open(snippet, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            subprocess.run([cli, "--voice", said, "--rate=+4%", "--file", str(snippet),
                            "--write-media", str(out)],
                           check=True, capture_output=True, timeout=120)
        finally:
            snippet.unlink(missing_ok=True)
        return

    async def run() -> None:
        await edge_tts.Communicate(text, said, rate="+4%").save(str(out))

    # Edge's websocket rejects the security token now and then (a bare
    # `403 Invalid response status` that succeeds on the next attempt). One retry
    # keeps a single bad token from silencing a whole reply.
    last: Exception | None = None
    # Five attempts, not three: Edge answers NoAudioReceived in bursts of a few seconds (seen
    # twice in a row on one box, then six clean turns), and the old 0.8/1.6/2.4 s tail gave up
    # inside ~5 s -- long enough to lose the sentence, short enough that the face went silent for
    # no fault of its own. The tail is only paid when the service is already failing.
    for attempt in range(5):
        try:
            asyncio.run(run())
            if out.is_file() and out.stat().st_size > 0:
                _clear_voice_error()
                return
        except Exception as exc:                   # noqa: BLE001
            last = exc
        time.sleep(0.8 * (attempt + 1) if attempt < 3 else 2.0 * (attempt - 1))
    if last:
        raise last
    raise RuntimeError("edge-tts wrote no audio")


def _clear_voice_error() -> None:
    """A working synth retires the boot-time 'voice unavailable' note.

    A box that boots before its network is up fails the self-check and then speaks perfectly,
    so the note has to be able to go away on its own.
    """
    with LOCK:
        if str(STATE.get("error", "")).startswith("voice unavailable"):
            STATE["error"] = ""


SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def _strip_leading_mood(text: str) -> str:
    """Drop the `[mood]` prefix before the first sentence is spoken."""
    return re.sub(r"^\s*\[[A-Za-z ]{2,12}\]\s*", "", text, count=1)


def _touch_progress(seq: int) -> None:
    """Any sign of life resets the watchdog clock: a working turn is not a stalled one."""
    with LOCK:
        if STATE["seq"] == seq:
            STATE["since"] = time.time()


def _speak_chunk(text: str, seq: int, index: int) -> int:
    """Synthesise one early chunk and publish it; returns the next chunk index.

    The page plays `audio_parts` in order, so a chunk that finishes synthesising while he is
    still hearing the previous one simply queues behind it.
    """
    speech = clean_for_speech(text).strip()
    if not speech:
        return index
    out = AUDIO / f"reply-{seq}-{index}.mp3"
    try:
        synth(speech, out)
        if out.stat().st_size == 0:
            raise RuntimeError("edge-tts wrote an empty file")
    except Exception as exc:                       # noqa: BLE001
        set_if_current(seq, error=f"speech failed: {exc}")
        return index + 1
    with LOCK:
        if STATE["seq"] != seq:
            return index + 1
        STATE["audio_parts"].append(f"/audio/{out.name}")
        STATE["audio"] = f"/audio/{out.name}"
        STATE["agent"] = "speaking"
    return index + 1


def prune_audio(keep_seq: int | None) -> None:
    """Remove the speech of every turn older than `keep_seq`.

    The streaming path writes `reply-<seq>-<n>.mp3` and nothing ever deleted them, so the
    spoken replies piled up in the prefix for as long as the face was in use — his voice on
    disk forever, and a directory that only grows. A file belonging to the live turn is kept;
    the page's queue for a finished turn is dead by the time a new one starts.

    `keep_seq=None` means nothing is live — the boot sweep — and every reply goes. Comparing
    against 0 would not do it: the numbers are per-run, so a prefix that last spoke in turn 40
    keeps `reply-40-*.mp3` forever if the comparison assumes the next turn is 1.
    """
    for f in AUDIO.glob("*.mp3"):
        m = re.match(r"reply-(\d+)", f.name)
        try:
            # Keep the live turn and the two before it, and never delete anything younger than
            # two minutes. Deleting the previous reply the instant a new turn starts is how a
            # face shows but says nothing: the page had the path and the file was already gone.
            fresh = time.time() - f.stat().st_mtime < 120
            if m and not fresh and (keep_seq is None or int(m.group(1)) < keep_seq - 2):
                f.unlink(missing_ok=True)
            elif not m and time.time() - f.stat().st_mtime > 86400:
                f.unlink(missing_ok=True)      # voice-test and boot leftovers
        except OSError:
            pass
    # `q-<ms>.txt` is the prompt handed to the agent, which means his own words on disk, and
    # nothing ever removed them: the sweep only looked at *.mp3. A turn's prompt is dead the
    # moment the turn ends, so age them out on the same pass.
    for f in AUDIO.glob("q-*.txt"):
        try:
            if time.time() - f.stat().st_mtime > 86400:
                f.unlink(missing_ok=True)
        except OSError:
            pass


def _stream_turn(proc, seq: int, prompt_text: str, timeout: float = 240.0) -> tuple[str, str, str, int]:
    """Read a `--format stream-json` turn as it arrives, speaking sentence groups early.

    Returns (raw stdout, raw stderr, unturned text, next chunk index). The caller keeps its
    normal parsing path, and whatever text is left over is spoken as the final chunk.
    """
    out_lines: list[str] = []
    err_lines: list[str] = []

    # Feed the prompt over stdin and close it so hermes chat knows the input is complete.
    def feed_stdin() -> None:
        try:
            proc.stdin.write(prompt_text)
            proc.stdin.close()
        except (BrokenPipeError, OSError, ValueError):
            pass

    stdin_thread = threading.Thread(target=feed_stdin, daemon=True)
    stdin_thread.start()

    def drain_err() -> None:
        try:
            for line in proc.stderr:
                err_lines.append(line)
        except Exception:                          # noqa: BLE001
            pass

    err_thread = threading.Thread(target=drain_err, daemon=True)
    err_thread.start()
    pending = ""
    index = 0
    first = True
    deadline = time.time() + timeout
    try:
        for line in proc.stdout:
            out_lines.append(line)
            if time.time() > deadline:
                _kill_turn()
                break
            stripped = line.strip()
            if not stripped.startswith("{"):
                continue
            try:
                ev = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict) or ev.get("type") != "text":
                _touch_progress(seq)      # tool use and results count as progress too
                continue
            _touch_progress(seq)
            pending += str(ev.get("text") or "")
            while True:
                m = SENTENCE_END.search(pending)
                if not m:
                    break
                head, pending = pending[:m.end()], pending[m.end():]
                if first:
                    head = _strip_leading_mood(head)
                    first = False
                index = _speak_chunk(head, seq, index)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            _kill_turn()
    finally:
        stdin_thread.join(timeout=2)
        err_thread.join(timeout=2)
    return "".join(out_lines), "".join(err_lines), pending.strip(), index


def watchdog_loop() -> None:
    """A silent turn is the failure he cannot see, so force every stall into a readable error.

    A long turn is not a stalled one: every streamed event touches `since`, so this only fires
    when the agent has produced nothing at all for five minutes. Killing busy turns was the
    first version of this and it cut real work mid-sentence.
    """
    while True:
        time.sleep(5)
        with LOCK:
            agent = STATE.get("agent")
            since = float(STATE.get("since") or 0.0)
            seq = STATE["seq"]
        if agent == "thinking" and since and time.time() - since > 300:
            _kill_turn()
            set_if_current(seq, agent="idle",
                           error="that turn went silent for five minutes, so I stopped it")
        elif agent == "speaking" and since and time.time() - since > 900:
            set_if_current(seq, agent="idle", error="the speech never finished playing")


def voice_self_check() -> None:
    """Speak a syllable at boot so a broken voice is visible before the first turn.

    This box boots before the network is up, so the first attempt routinely fails and the
    voice is fine a minute later: retry before claiming anything, and let any later successful
    synth clear the note (see `_clear_voice_error`).
    """
    probe = AUDIO / "boot-check.mp3"
    last: Exception | None = None
    for attempt in range(6):
        try:
            synth("Ready.", probe)
            probe.unlink(missing_ok=True)
            return
        except Exception as exc:                   # noqa: BLE001
            last = exc
            time.sleep(5 * (attempt + 1))
    with LOCK:
        STATE["error"] = f"voice unavailable: {last}"


def _load_token() -> str:
    """The per-user secret that every request has to carry.

    Binding to 127.0.0.1 does not isolate users: any local account can reach the loopback
    port and read the conversation, submit turns to the agent, or clear the history. The token
    lives in the prefix with mode 0600, so only the desktop user (and root) can read it.
    """
    try:
        tok = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if len(tok) >= 20:
            return tok
    except OSError:
        pass
    tok = secrets.token_urlsafe(24)
    try:
        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(tok + "\n")
    except OSError:
        pass
    return tok


TOKEN = _load_token()


def _auto_idle_after(seconds: float, seq: int) -> None:
    """If the browser never reports playback (blocked autoplay, quiet sink, crash)
    the state must not stay 'speaking' and lock out the next turn."""
    def run() -> None:
        time.sleep(seconds)
        with LOCK:
            if STATE["seq"] == seq and STATE["agent"] == "speaking":
                STATE.update(agent="idle", audio=None)
    threading.Thread(target=run, daemon=True).start()


# ------------------------------------------------------------------ history
HISTORY = HERE / "history.json"
HIST_LOCK = threading.Lock()
HIST_SESSIONS = 12
HIST_TURNS = 80


def load_history() -> dict:
    try:
        h = json.loads(HISTORY.read_text(encoding="utf-8"))
        if isinstance(h, dict) and isinstance(h.get("sessions"), list):
            return h
    except (OSError, json.JSONDecodeError):
        pass
    return {"sessions": []}


def save_history(h: dict) -> None:
    tmp = HISTORY.with_suffix(".json.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)          # a temp file from an older build keeps its old mode otherwise
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(h, indent=1))
    os.replace(tmp, HISTORY)


def record_turn(heard: str, reply: str, sid: str) -> None:
    """One entry per completed turn, grouped by the Hermes session it belongs to."""
    with HIST_LOCK:
        h = load_history()
        sessions = h.setdefault("sessions", [])
        sid = sid or ""
        if not sessions or sessions[-1].get("sid") != sid:
            sessions.append({"sid": sid, "started": time.time(), "turns": []})
        turns = sessions[-1].setdefault("turns", [])
        turns.append({"ts": time.time(), "heard": heard, "reply": reply})
        sessions[-1]["turns"] = turns[-HIST_TURNS:]
        del sessions[:-HIST_SESSIONS]
        save_history(h)


def handle_command(text: str) -> str:
    """Slash commands typed into the face's own chat line.

    The voice path speaks the returned string, so these read as sentences rather than
    as shell output. Anything unrecognised is answered, never forwarded to the model:
    a leading slash means the user is talking to Hermes, not to the assistant.
    """
    cmd, _, rest = text[1:].partition(" ")
    cmd = cmd.strip().lower()
    rest = rest.strip()

    if cmd in ("help", "?"):
        return ("Commands: slash new for a fresh conversation, slash status for this "
                "session, slash history for what we have said, slash stop to interrupt, "
                "slash help for this list.")
    if cmd in ("new", "clear", "reset"):
        with LOCK:
            STATE.update(session="", heard="", reply="", audio=None)
        return "New conversation. Nothing before this is carried forward."
    if cmd == "status":
        with LOCK:
            sid, agent, seq = STATE["session"], STATE["agent"], STATE["seq"]
        h = load_history()
        turns = sum(len(s.get("turns", [])) for s in h.get("sessions", []))
        # a command is answered while the turn that carries it is still "thinking", so
        # report the state it is about to be rather than confusing the speaker
        shown = "ready" if agent == "thinking" else agent
        return (f"{shown}, turn {seq}. Session {sid[:12] if sid else 'new'}. "
                f"Voice {load_config()['voice']}. {turns} turns in history.")
    if cmd == "history":
        h = load_history()
        sessions = h.get("sessions", [])
        turns = sum(len(s.get("turns", [])) for s in sessions)
        last = ""
        if sessions and sessions[-1].get("turns"):
            last = sessions[-1]["turns"][-1].get("heard", "")[:60]
        return (f"{len(sessions)} conversation{'s' if len(sessions) != 1 else ''}, "
                f"{turns} turns. Last thing heard: {last or 'nothing yet'}.")
    if cmd in ("stop", "cancel"):
        with LOCK:
            STATE.update(agent="idle", audio=None)
        return "Stopped."
    return f"Unknown command {cmd}. Try slash help."


def _claim_turn(timeout: float = 180.0) -> int | None:
    """Reserve the face for one turn, or give up and say so.

    The old sequence -- wait for idle, then set thinking -- was two steps with a gap, so three
    callers arriving together all saw `idle`, all incremented `seq`, and two of the three turns
    were killed by the third's sequence number. The face answered once and dropped two questions
    with a 200. Check and claim happen under the same lock here, which makes "who speaks next"
    a fact rather than a race.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        with LOCK:
            if str(STATE.get("agent") or "idle") == "idle":
                STATE["seq"] += 1
                seq = STATE["seq"]
                STATE.update(agent="thinking", reply="", error="", audio=None, audio_parts=[])
                STATE["since"] = time.time()
                return seq
        time.sleep(0.2)
    return None


def _wait_idle(seconds: float = 45.0) -> bool:
    """Wait for the current turn to finish instead of talking over it.

    A peer line used to call _kill_turn() outright, so an arriving message cut the answer
    Pierre was listening to mid-sentence. Waiting is the polite order; killing is the last
    resort after the deadline.
    """
    deadline = time.time() + seconds
    while time.time() < deadline:
        with LOCK:
            if STATE["agent"] == "idle":
                return True
        time.sleep(0.25)
    return False


def _speak_fixed(seq: int, text: str) -> None:
    """Speak a line that needs no agent turn: synthesis, then the usual idle timer."""
    try:
        speech = clean_for_speech(text).strip()
        out = AUDIO / f"reply-{seq}-0.mp3"
        synth(speech, out)
        if out.stat().st_size == 0:
            raise RuntimeError("edge-tts wrote an empty file")
    except Exception as exc:                           # noqa: BLE001
        set_if_current(seq, agent="idle", error=f"speech failed: {exc}")
        return
    with LOCK:
        if STATE["seq"] != seq:
            return
        STATE["audio_parts"].append(f"/audio/{out.name}")
        STATE["audio"] = f"/audio/{out.name}"
        STATE["agent"] = "speaking"
    _auto_idle_after(out.stat().st_size / 6000.0 + 4.0, seq)


PEER_URL = os.environ.get("HERMES_FACE_PEER") or "http://127.0.0.1:9910"


def peer_route(text: str) -> str:
    """Ask the peer layer whether this sentence is addressed to another face.

    Returns the acknowledgement to speak, or "" when the sentence is for this face. A missing
    sidecar is a normal state, not an error: the face then simply answers as itself.
    """
    if not text.strip():
        return ""
    try:
        req = urllib.request.Request(
            PEER_URL.rstrip("/") + "/route",
            data=json.dumps({"text": text}).encode(),
            headers={"Content-Type": "application/json", "User-Agent": "hermes-face/peer-route"},
        )
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            out = json.loads(resp.read() or b"{}")
    except Exception:                                  # noqa: BLE001
        return ""
    if not out.get("handled"):
        return ""
    return str(out.get("ack") or "")


def run_turn(text: str, seq: int, origin: str = "local") -> None:
    heard = text.strip()
    if not heard:
        set_if_current(seq, agent="idle")
        return

    with LOCK:
        sid = STATE["session"]

    if heard.startswith("/"):
        # A leading slash is addressed to Hermes, not to the model: answer it locally so
        # commands work in the chat line without a round trip through the agent.
        reply = handle_command(heard)
        with LOCK:
            new_sid = STATE["session"]
    else:
        # A sentence that names another face is not for this agent: the sidecar takes it, this
        # face says one line, and the named face answers where it stands.
        # Only a sentence the human spoke may be routed: a prompt built for a peer turn
        # begins with that peer's name, and routing it again ping-pongs forever.
        ack = "" if origin == "peer" else peer_route(heard)
        if ack:
            with LOCK:
                STATE.update(reply=ack, mood=guess_mood(ack), heard=heard, audio=None, audio_parts=[])
            _speak_fixed(seq, ack)
            record_turn(heard, ack, sid or FACE_SESSION)
            return
        # `--query-file -` reads the prompt from stdin: no temporary file to race with, and his
        # spoken words never touch the disk. A file was deleted from under the CLI on one box and
        # the turn died with "cannot read --query-file" -- a race with no upside to keep.
        qfile = None
        prompt_text = PROMPT_PREFIX + heard
        # -Q used to be the only programmatic mode, but it still lets a tool's own print
        # (a patch diff) onto stdout, and the face then spoke the code at him. Where the
        # CLI has --format stream-json, the turn speaks the protocol instead and the answer
        # comes from the result record alone.
        if not hermes_available():
            # The agent is a prerequisite, not a dependency we can install: say which binary is
            # missing rather than failing inside Popen with a traceback in the log.
            if qfile is not None:
                qfile.unlink(missing_ok=True)
            reply = ("I have no Hermes agent to think with. Install Hermes, or point HERMES_BIN at "
                     "its command, and I will answer.")
            record_turn(heard, reply, sid or FACE_SESSION)
            set_if_current(seq, agent="idle", reply=reply, mood="concerned",
                           error="Hermes agent not found")
            return

        inline_prompt = False
        cmd = [str(HERMES), "chat"]
        caps = hermes_caps()
        use_stdin = bool(caps["query_file"])
        if use_stdin:
            cmd += ["--query-file", "-"]
        else:
            # A CLI without --query-file can only take the prompt inline, where another local
            # account can read it out of the process list. That is not a trade to make silently, so
            # it happens only when he has explicitly asked for it; otherwise the face refuses and
            # says why. (`--query-file -` is the modern route: stdin, nothing in argv.)
            if os.environ.get("HERMES_FACE_ALLOW_INLINE_PROMPT") == "1":
                cmd += ["-q", PROMPT_PREFIX + heard]
                inline_prompt = True
            else:
                reply = ("This Hermes cannot take a query from a file, so answering would put your "
                         "spoken words in the process list where other accounts can read them. "
                         "Update Hermes, or set HERMES_FACE_ALLOW_INLINE_PROMPT=1 to accept that.")
                record_turn(heard, reply, sid or FACE_SESSION)
                set_if_current(seq, agent="idle", reply=reply, mood="concerned",
                               error="hermes chat lacks --query-file")
                return
        if inline_prompt:
            print("hermes-face: this Hermes CLI has no --query-file, so the spoken words appear in "
                  "the process list; update Hermes to stop that", flush=True)
        if caps["stream_json"]:
            cmd += ["--format", "stream-json", "--safe-mode"]
        else:
            cmd += ["-Q", "--safe-mode"]
        if RE_SID.fullmatch(sid or "") and sid != FACE_SESSION:
            cmd += ["--resume", sid]
        elif caps["create_if_missing"]:
            # A named session is the durable half of the trick: a fresh conversation
            # per turn would forget the last thing that was said to the face.
            cmd += ["--continue", FACE_SESSION, "--create-if-missing"]
        # else: no --create-if-missing in this CLI, so the first turn opens a fresh
        # session and every later turn resumes the id parsed out of it.

        reply, new_sid, interrupted = "", sid, False
        streamed_left, chunk_index = "", 0
        # The previous killed run can still hold the session lock for a moment, so a
        # turn that fails on "live owner" is retried rather than reported as an error.
        for attempt in range(4):
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        text=True,
                                        stdin=subprocess.PIPE if use_stdin else subprocess.DEVNULL,
                                        start_new_session=True)
            except Exception as exc:               # noqa: BLE001
                # The prompt file holds his spoken words: do not leave it behind when the
                # agent cannot even be spawned.
                if qfile is not None:
                    qfile.unlink(missing_ok=True)
                reply = f"I hit an error: {exc}"
                break
            with RUN_LOCK:
                RUN["proc"] = proc
                RUN["seq"] = seq
            try:
                if caps["stream_json"]:
                    out, err, streamed_left, chunk_index = _stream_turn(proc, seq, prompt_text)
                else:
                    # Pass the prompt directly to communicate(); writing/closing stdin first
                    # and then calling communicate() races a fast-exiting hermes chat and
                    # crashes with "I/O operation on closed file".
                    out, err = proc.communicate(input=prompt_text if use_stdin else None,
                                                timeout=240)
            except (ValueError, OSError) as exc:
                # stdin pipe closed before communicate() could use it; treat as agent error.
                out, err = "", str(exc)
                reply = "The agent pipe closed early."
            except subprocess.TimeoutExpired:
                _kill_turn()
                out, err = "", ""
                reply = "That took too long, so I stopped."
            finally:
                with RUN_LOCK:
                    if RUN["proc"] is proc:
                        RUN["proc"] = None
                if qfile is not None:
                    qfile.unlink(missing_ok=True)

            # interrupted: the seq moved on, so this turn's answer is not wanted
            with LOCK:
                abandoned = STATE["seq"] != seq
            if abandoned:
                interrupted = True
                break

            # `hermes chat -Q` prints the reply on stdout and `session_id: ...` on
            # stderr, so both streams have to be read to keep the thread.
            if caps["stream_json"]:
                reply, got_sid = parse_stream(out, err)
            else:
                reply, got_sid = parse_quiet(out)
            if not got_sid:
                _, got_sid = parse_quiet(err)
            new_sid = got_sid or new_sid or sid or FACE_SESSION

            if reply or proc.returncode == 0:
                break
            tail = (err or "").strip().splitlines()
            last = tail[-1][:200] if tail else ""
            # The session is still held by the previous run: retry rather than reporting a
            # failure. The phrase can be anywhere in stderr -- taking only the last line missed
            # it whenever the CLI appended its session id afterwards.
            held = any(("live owner" in ln) or ("is live" in ln) or ("locked" in ln) for ln in tail)
            if held and attempt < 3:
                time.sleep(0.6 * (attempt + 1))     # the dead run's lock is clearing
                continue
            # A resume that produced nothing but a session id means that session is unusable
            # (usually still owned by the process that just wrote it). Start a fresh face
            # session instead of failing: a lost thread is better than a dead face.
            if attempt < 2 and (not reply or "session:" in last.lower()):
                cut = len(cmd)
                for flag in ("--resume", "--continue"):
                    if flag in cmd:
                        cut = min(cut, cmd.index(flag))
                base = cmd[:cut]
                if caps["create_if_missing"]:
                    base += ["--continue", FACE_SESSION, "--create-if-missing"]
                cmd = base
                new_sid = FACE_SESSION
                time.sleep(0.4)
                continue
            reply = "The agent did not return an answer." + (f" ({last[:160]})" if last else "")
            break

        if interrupted:
            reply = "[INTERRUPTED]"

    if reply == "[INTERRUPTED]":
        set_if_current(seq, agent="idle", audio=None, audio_parts=[])
        return
    mood, reply = split_mood(reply)
    record_turn(heard, reply, new_sid or "")
    if not set_if_current(seq, reply=reply, mood=mood, session=new_sid or ""):
        return                                     # this turn was abandoned

    # Early chunks already spoke part of the answer; only the tail is left. With no early
    # chunks (older CLI, or nothing streamed) the whole reply is spoken as one file.
    if chunk_index:
        speech = clean_for_speech(streamed_left)[:1200]
        if speech:
            chunk_index = _speak_chunk(speech, seq, chunk_index)
        with LOCK:
            parts = list(STATE["audio_parts"]) if STATE["seq"] == seq else []
        if not parts:
            set_if_current(seq, agent="idle",
                           error="speech failed: no audio for this turn")
            return
        total = 0.0
        for url in parts:
            p = AUDIO / Path(url).name
            try:
                total += p.stat().st_size / 6000.0
            except OSError:
                pass
        _auto_idle_after(total + 4.0, seq)
        return

    speech = clean_for_speech(reply)[:1200]
    if not set_if_current(seq, agent="speaking"):
        return
    if not speech:
        set_if_current(seq, agent="idle", error="nothing to say for this turn")
        return

    out = AUDIO / f"reply-{seq}.mp3"
    try:
        synth(speech, out)
        # The file used to be deleted the instant the next reply was ready -- sometimes while the
        # page was still fetching or playing it, which is a face that shows and says nothing. Age
        # them out instead: prune_audio keeps anything younger than two minutes.
        if not set_if_current(seq, audio=f"/audio/{out.name}", audio_parts=[f"/audio/{out.name}"]):
            return
        _auto_idle_after(out.stat().st_size / 6000.0 + 4.0, seq)
    except Exception as exc:                       # noqa: BLE001
        set_if_current(seq, error=f"speech failed: {exc}", agent="idle")


# --------------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # The default banner is "BaseHTTP/0.6 Python/3.14.7": the interpreter patch level is a free
    # hint about which stdlib bugs apply to this box, and the bridge gains nothing by saying it.
    server_version = "hermes-face"
    sys_version = ""
    head_only = False

    def log_message(self, fmt, *args):            # keep the journal quiet
        pass

    def version_string(self) -> str:
        return self.server_version

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if self.close_connection:
            # A refusal that did not read the body must end the connection: the unread bytes
            # stay in the socket, and the next request on it is parsed starting inside the
            # abandoned body. Reproduced: a 2 MB POST answered 413 put a
            # "Request-URI Too Long" traceback in the journal on the following request.
            self.send_header("Connection", "close")
        # Nothing here wants to be sniffed, framed or to leak a referrer: the page is a local
        # appliance, and a mis-typed content type must not turn a JSON error into HTML that a
        # browser renders.
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        if ctype.startswith("text/html"):
            # The page loads two same-origin scripts and nothing else, so the policy can be
            # strict: no inline script, no remote origin, no plugins. `unsafe-inline` is
            # needed only for the <style> block and the two inline style attributes.
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; script-src 'self'; "
                             "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                             "media-src 'self'; connect-src 'self'; object-src 'none'; "
                             "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        self.end_headers()
        if not self.head_only:
            try:
                self.wfile.write(body)
            except BrokenPipeError:
                # Client closed the connection before reading the body; nothing to recover.
                pass

    def do_HEAD(self) -> None:                     # noqa: N802
        """Same routing and headers as GET, body suppressed.

        Without this the base class answers 501 to every HEAD, and a monitor that polls with
        `curl -I` reads the bridge as dead while it is serving. HEAD is also the cheapest probe
        a stranger can make, so it goes through the same authorisation as GET.
        """
        self.head_only = True
        try:
            self.do_GET()
        finally:
            self.head_only = False

    def _json(self, obj, code: int = 200) -> None:
        try:
            self._send(code, json.dumps(obj).encode(), "application/json")
        except BrokenPipeError:
            pass

    def _authorised(self) -> bool:
        """Is this request from the desktop user's own connection?

        Two earlier answers were wrong in instructive ways. A shared token leaked through argv
        and browser URLs. Then checking only the local port and the socket's uid was foolable:
        an attacker bound 127.0.0.2:9120 and connected, and the *server's own* accepted socket
        (local 127.0.0.1:9120, our uid) matched that test. So the match is the whole 4-tuple —
        the peer's address and port as we see them, the address and port we accepted on, and
        the uid — which is the client's socket and nobody else's.
        """
        if self._peer_is_me():
            return True
        given = self.headers.get("X-Face-Token", "")
        if not given and "?" in self.path:
            for part in self.path.split("?", 1)[1].split("&"):
                if part.startswith("t="):
                    given = part[2:]
                    break
        return bool(given) and hmac.compare_digest(given, TOKEN)

    @staticmethod
    def _tcp_hex(ip: str, port: int) -> str:
        """`/proc/net/tcp` spells an address as little-endian hex words, then the port."""
        try:
            parts = [int(p) for p in ip.split(".")]
        except ValueError:
            return ""
        if len(parts) != 4:
            return ""
        # /proc prints each 32-bit word little-endian: 127.0.0.1 -> 0100007F
        return "".join(f"{b:02X}" for b in reversed(parts)) + f":{port:04X}"

    def _peer_is_me(self) -> bool:
        """Full 4-tuple lookup of the client socket in /proc/net/tcp{,6}."""
        try:
            peer_ip, peer_port = self.client_address[0], int(self.client_address[1])
            local_ip, local_port = self.connection.getsockname()[0], int(self.connection.getsockname()[1])
        except (TypeError, ValueError, IndexError, AttributeError, OSError):
            return False
        me = os.getuid()
        local = self._tcp_hex(peer_ip, peer_port)      # the client's own endpoint
        remote = self._tcp_hex(local_ip, local_port)   # the endpoint it connected to
        if not local or not remote:
            return False
        for path in ("/proc/net/tcp", "/proc/net/tcp6"):
            try:
                lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()[1:]
            except OSError:
                continue
            for line in lines:
                f = line.split()
                if len(f) < 8 or f[3] != "01":         # 01 = ESTABLISHED
                    continue
                if not f[1].upper().endswith(local) or not f[2].upper().endswith(remote):
                    continue
                try:
                    if int(f[7]) == me:
                        return True
                except ValueError:
                    continue
        return False

    def _deny(self) -> None:
        self._json({"error": "unauthorised",
                    "hint": "open the face through its launcher so it can pass the token"}, 401)

    def do_GET(self) -> None:                      # noqa: N802
        path = self.path.split("?")[0]
        # Only the health probe and the page's own static files are open; everything that
        # carries his words, his speech or his agent needs the token.
        if path not in ("/health", "/face", "/face/") and not path.startswith("/face/"):
            if not self._authorised():
                return self._deny()
        if path == "/face":
            self.send_response(302)
            self.send_header("Location", "/face/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/face/":
            html = (WEB / "index.html").read_text(encoding="utf-8")
            for name in ("face.js", "ui.js"):
                try:
                    v = int((WEB / name).stat().st_mtime_ns // 1000)
                except OSError:
                    v = 0
                html = html.replace(f'src="/face/{name}"', f'src="/face/{name}?v={v}"')
            return self._send(200, html.encode(), "text/html; charset=utf-8")
        if path.startswith("/face/"):
            rel = path[len("/face/"):]
            if ".." not in rel and "\x00" not in rel:
                f = (WEB / rel).resolve()
                # `is_relative_to`, not a string prefix: a sibling directory whose name starts
                # with "web" would otherwise pass the old startswith() test.
                if f.is_file() and f.is_relative_to(WEB.resolve()):
                    ctype = {".png": "image/png", ".json": "application/json",
                             ".html": "text/html; charset=utf-8",
                             ".js": "text/javascript; charset=utf-8",
                             ".css": "text/css; charset=utf-8",
                             ".ttf": "font/ttf"}.get(f.suffix, "application/octet-stream")
                    return self._send(200, f.read_bytes(), ctype)
            return self._json({"error": "not found"}, 404)
        if path == "/params":
            return self._json(load_config()["params"])
        if path == "/config":
            return self._json(load_config())
        if path == "/presets":
            cfg = load_config()
            return self._json({"builtin": SCHEMA_DATA.get("presets", {}),
                                "custom": custom_presets(cfg)})
        if path == "/voices":
            if len(VOICES) <= len(VOICES_STATIC):
                refresh_voices()
            return self._json({"voices": VOICES, "current": load_config()["voice"]})
        if path == "/state":
            return self._json(snapshot())
        if path == "/history":
            return self._json(load_history())
        if path == "/health":
            # Readiness only. This endpoint is open to every local account, so it must not
            # answer "which binary" or "every path we probed for one": the agent's location is
            # a map of the box, and the authed /state already carries it.
            return self._json({"ok": True, "agent": hermes_available()})
        if path == "/identity":
            try:
                cfg = json.loads(PEERING.read_text(encoding="utf-8"))
                if not isinstance(cfg, dict):
                    cfg = {}
            except (OSError, json.JSONDecodeError):
                cfg = {}
            return self._json({"name": cfg.get("name") or "",
                               "aliases": cfg.get("aliases") or []})

        if path.startswith("/audio/"):
            name = os.path.basename(path)
            f = AUDIO / name
            if f.is_file() and name.endswith(".mp3"):
                return self._send(200, f.read_bytes(), "audio/mpeg")
        return self._json({"error": "not found"}, 404)

    def _refuse(self, obj, code: int) -> None:
        """Answer without reading the body, and end the connection.

        The unread body is the whole hazard: keeping the connection alive means the next
        request line is parsed from inside it. Closing is the only honest option, because the
        bytes are already on the wire and reading them is exactly what the cap exists to avoid.
        """
        self.close_connection = True
        self._json(obj, code)

    def handle_expect_100(self) -> bool:
        """Refuse an oversized upload before the client sends it.

        `curl -T` and browsers ask permission first with `Expect: 100-continue`. Saying no here
        costs one response; saying yes and then refusing costs the whole body over the wire.
        """
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._refuse({"error": "bad Content-Length"}, 400)
            return False
        if length < 0 or length > MAX_BODY:
            self._refuse({"error": "body too large"}, 413)
            return False
        self.send_response_only(100)
        self.end_headers()
        return True

    def do_POST(self) -> None:                     # noqa: N802
        path = self.path.split("?")[0]
        if not self._authorised():
            return self._refuse({"error": "unauthorised",
                                 "hint": "open the face through its launcher so it can pass the token"}, 401)
        # Socket ownership says the browser is his; it does not say the request came from *his*
        # page. A cross-site form post would otherwise reach /history/clear and /say, so require
        # a JSON body (a form cannot send one) and, when the browser tells us, a same-origin
        # referrer.
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            return self._refuse({"error": "content-type must be application/json"}, 403)
        origin = self.headers.get("Origin") or self.headers.get("Referer") or ""
        if origin and not re.match(rf"^https?://(127\.0\.0\.1|localhost):{PORT}(/|$)", origin):
            return self._refuse({"error": "cross-origin POST refused"}, 403)
        length = 0
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._refuse({"error": "bad Content-Length"}, 400)
        if length < 0 or length > MAX_BODY:
            # An unbounded read is a one-request memory exhaustion, and a body this size is
            # never a face command: /say takes a sentence, /params a dictionary of numbers.
            return self._refuse({"error": "body too large"}, 413)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            payload = {}

        if path == "/say":
            text = str(payload.get("text") or "")
            if not text.strip():
                return self._json({"error": "empty"}, 400)
            if len(text) > MAX_SPOKEN:
                return self._json({"error": f"text too long (limit {MAX_SPOKEN} characters)"}, 413)
            # A second conversation used to kill the first: the arriving turn took the bridge and
            # the older one died mid-sentence, which the peer read as an empty answer. Wait for the
            # live turn instead, and refuse honestly when it outlasts the ceiling.
            seq = _claim_turn(180.0)
            if seq is None:
                with LOCK:
                    busy = STATE.get("agent")
                return self._json({"error": "busy", "agent": busy,
                                   "hint": "a turn is still running; retry when it is idle"}, 409)
            with LOCK:
                STATE.update(mood="curious", heard=text.strip())
            prune_audio(seq)
            origin = str(payload.get("origin") or "local")
            threading.Thread(target=run_turn, args=(text, seq, origin), daemon=True).start()
            return self._json({"ok": True, "seq": seq})

        if path == "/speak":
            # Verbatim speech for the peer layer: the text is spoken as written, with no
            # agent turn behind it, so a face can deliver a line that is not its own answer.
            # The sequence number is shared with /say, so an arriving peer line cancels a
            # turn in progress exactly as a new spoken command does.
            text = str(payload.get("text") or "").strip()
            if not text:
                return self._json({"error": "empty"}, 400)
            if len(text) > MAX_SPOKEN:
                return self._json({"error": f"text too long (limit {MAX_SPOKEN} characters)"}, 413)
            if not _wait_idle():
                _kill_turn()
            with LOCK:
                STATE["seq"] += 1
                seq = STATE["seq"]
                STATE.update(agent="thinking", mood=guess_mood(text),
                             heard=str(payload.get("from") or "peer")[:60],
                             reply=text, error="", audio=None, audio_parts=[])
            prune_audio(seq)
            out = AUDIO / f"peer-{seq}.mp3"

            def speak_peer_line() -> None:
                try:
                    speech = clean_for_speech(text).strip()
                    if not speech:
                        raise RuntimeError("nothing left to say")
                    synth(speech, out)
                    if out.stat().st_size == 0:
                        raise RuntimeError("edge-tts wrote an empty file")
                except Exception as exc:               # noqa: BLE001
                    set_if_current(seq, agent="idle", error=f"speech failed: {exc}")
                    return
                with LOCK:
                    if STATE["seq"] != seq:
                        return
                    STATE["audio"] = f"/audio/{out.name}"
                    STATE["audio_parts"].append(STATE["audio"])
                    STATE["agent"] = "speaking"
                _auto_idle_after(out.stat().st_size / 6000.0 + 4.0, seq)

            threading.Thread(target=speak_peer_line, daemon=True).start()
            return self._json({"ok": True, "seq": seq})

        if path == "/play":
            # Play audio this bridge already holds, without synthesising anything: the peer
            # layer relays another face's own voice here, and re-synthesising its words in
            # this voice would be a different person talking.
            name = str(payload.get("file") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}\.mp3", name):
                return self._json({"error": "bad file name"}, 400)
            src = AUDIO / name
            try:
                if not src.is_file() or src.stat().st_size == 0:
                    return self._json({"error": "no such audio"}, 404)
                size = src.stat().st_size
            except OSError as exc:
                return self._json({"error": f"unreadable: {exc}"}, 500)
            if not _wait_idle():
                _kill_turn()
            with LOCK:
                STATE["seq"] += 1
                seq = STATE["seq"]
                STATE.update(agent="speaking", heard=str(payload.get("from") or "peer")[:60],
                             reply=str(payload.get("text") or "")[:MAX_SPOKEN] or STATE["reply"],
                             mood=guess_mood(str(payload.get("text") or "")),
                             error="", audio=f"/audio/{name}", audio_parts=[f"/audio/{name}"])
            _auto_idle_after(size / 6000.0 + 4.0, seq)
            return self._json({"ok": True, "seq": seq, "audio": f"/audio/{name}"})

        if path == "/identity":
            # This face's spoken name, written where face-peer reads it. The panel is the place a
            # person looks, so the panel must be able to change it: a file-only setting is the
            # reason "where do I put the name" had no answer.
            name = str(payload.get("name") or "").strip()[:40]
            aliases = payload.get("aliases")
            if not name:
                return self._json({"error": "name required"}, 400)
            cfg = {}
            try:
                cfg = json.loads(PEERING.read_text(encoding="utf-8"))
                if not isinstance(cfg, dict):
                    cfg = {}
            except (OSError, json.JSONDecodeError):
                cfg = {}
            cfg["name"] = name
            if isinstance(aliases, list):
                cfg["aliases"] = [str(a).strip()[:40] for a in aliases if str(a).strip()][:12]
            elif isinstance(aliases, str):
                cfg["aliases"] = [a.strip()[:40] for a in aliases.split(",") if a.strip()][:12]
            cfg.setdefault("aliases", [name.lower()])
            tmp = HERE / ".peering.tmp"
            try:
                tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                os.replace(tmp, PEERING)
            except OSError as exc:
                return self._json({"error": f"cannot write peering.json: {exc}"}, 500)
            return self._json({"ok": True, "name": cfg["name"], "aliases": cfg["aliases"]})

        if path == "/history/clear":
            with HIST_LOCK:
                save_history({"sessions": []})
            return self._json({"ok": True})

        if path == "/history/resume":
            sid = str(payload.get("sid") or "")
            with LOCK:
                STATE.update(session=sid, heard="", reply="", audio=None)
            return self._json({"ok": True, "session": sid})

        if path == "/params":
            with LOCK:                             # read-modify-write must be one step
                cfg = load_config()
                if isinstance(payload.get("voice"), str):
                    if payload["voice"] in VOICE_SET:
                        cfg["voice"] = payload["voice"]
                changed = False
                for key, value in payload.items():
                    if key not in PARAM_SPEC:
                        continue
                    v = coerce(key, value)
                    if v is None:
                        continue
                    cfg["params"][key] = v
                    changed = True
                if changed or "voice" in payload:
                    save_config(cfg)
                    apply_launch_settings(cfg.get("params") or {})
                # Colours changed by hand stay changed, but they do not switch the theme hook
                # off: on the next theme change the hook nudges the hues again, and he can put
                # his own back afterwards. `hermes-face-theme-sync off` is the real opt-out —
                # this used to be documented the other way round, which no code ever did.
                out = {"ok": True, "params": cfg["params"],
                       "voice": cfg["voice"], "theme_sync": not THEME_SYNC_OFF.exists(),
                       "rev": config_rev()}
            return self._json(out)

        if path == "/presets":
            name = str(payload.get("name") or "").strip()[:40]
            if not name:
                return self._json({"error": "name required"}, 400)
            with LOCK:                             # same one-step rule as /params
                cfg = load_config()
                store = cfg.get("presets")
                if not isinstance(store, dict):
                    store = {}
                if payload.get("delete"):
                    store.pop(name, None)
                else:
                    # save exactly what the face is showing, clamped to the schema
                    saved = {}
                    for k, v in cfg["params"].items():
                        cv = coerce(k, v)
                        if cv is not None:
                            saved[k] = cv
                    store[name] = saved
                cfg["presets"] = store
                save_config(cfg)
                out = {"ok": True, "custom": custom_presets(cfg)}
            return self._json(out)

        if path == "/voice-test":
            sample = str(payload.get("text")
                         or "This is how I sound. Say the word and I will change it.")[:MAX_VOICE_TEST]
            out = AUDIO / f"voice-test-{int(time.time() * 1000)}.mp3"
            try:
                synth(sample, out)
                # No `?t=` here: it used to carry a bare timestamp, which is not the token, so
                # the page's own `withToken()` appended a second `t=` and the bridge read the
                # useless first one. The socket check authorises the browser already.
                return self._json({"ok": True, "audio": f"/audio/{out.name}"})
            except Exception as exc:               # noqa: BLE001
                return self._json({"ok": False, "error": str(exc)}, 500)

        if path == "/interrupt":
            killed = _kill_turn()
            with LOCK:
                # Clear the caption and the spoken chunks too: the killed turn cannot report
                # its own end, and `audio_parts` surviving into the new seq made the page
                # reset its index and replay the reply he just stopped.
                STATE.update(agent="idle", audio=None, audio_parts=[], reply="", mood="neutral",
                             seq=STATE["seq"] + 1)
            return self._json({"ok": True, "killed": killed})

        if path == "/spoken":
            with LOCK:
                want = payload.get("seq")
                if want is not None:
                    try:
                        stale = int(want) != STATE["seq"]
                    except (TypeError, ValueError):
                        return self._json({"ok": True, "ignored": "unreadable seq"})
                    if stale:
                        return self._json({"ok": True, "ignored": "stale seq"})
                if STATE["agent"] == "thinking":
                    return self._json({"ok": True, "ignored": "turn in flight"})
                STATE.update(agent="idle", audio=None, audio_parts=[])
            return self._json({"ok": True})

        return self._json({"error": "not found"}, 404)


def harden_permissions() -> None:
    """Keep the prefix private to its owner.

    history.json holds his conversations, config.json his tuned face, and the audio is his
    speech; with a default umask and a traversable prefix those are readable by other local
    accounts. This runs at every start so an install made under a looser umask gets fixed rather
    than staying open.
    """
    for d in (HERE, AUDIO, WEB):
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
    for f in (CONFIG, HISTORY, TOKEN_FILE, THEME_SYNC_OFF):
        try:
            os.chmod(f, 0o600)
        except OSError:
            pass
    try:
        for f in AUDIO.glob("*"):
            if f.is_file():
                os.chmod(f, 0o600)
    except OSError:
        pass


def main() -> None:
    harden_permissions()
    # Sweep once at boot, not only when a new turn starts: a prefix that has not spoken for a
    # week still holds a week of his replies and prompts until something else triggers a turn.
    # No turn is live at boot, so nothing is kept: None means every reply goes.
    try:
        prune_audio(None)
    except OSError:
        pass
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    srv.daemon_threads = True
    print(f"hermes-face on http://127.0.0.1:{PORT}/face/ (voice {load_config()['voice']})", flush=True)
    threading.Thread(target=watchdog_loop, daemon=True).start()
    threading.Thread(target=voice_self_check, daemon=True).start()
    srv.serve_forever()


if __name__ == "__main__":
    main()