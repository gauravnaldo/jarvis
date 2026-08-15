"""main.py — JARVIS HTTP server + API.

Run:  python agent/main.py          (demo vault by default)
      JARVIS_DEMO=0 python agent/main.py   (real Documents folder)

Endpoints
  GET  /                   UI
  GET  /api/status         demo/model/voice/memory state (drives badges)
  GET  /api/graph          nodes + links + counts
  GET  /api/node?id=       one note, full text
  GET  /api/path?a=&b=     shortest path between two nodes
  GET  /api/memory         list of memory files (+ ?name= for content)
  GET  /api/disks|/api/folder   drive folders for the constellation
  GET  /api/activity       what JARVIS is doing right now (UI captions)
  POST /api/chat           {text} -> {tool, spoken, card, model}
  POST /api/speak          {text} -> mp3 bytes
  POST /api/listen         multipart audio -> {text}
  POST /api/voice-clone    multipart clip -> creates an instant clone

Python standard library only. No frameworks, no build step.
"""

import json
import os
import random
import re
import sys
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import data as datalayer
import memory as memstore
import tools
import vault as vaultmod
import voice as voicemod


# ------------------------------------------------------------------- env
def load_env():
    """Tiny stdlib .env loader — no packages on this machine."""
    env = {}
    path = os.path.join(ROOT, ".env")
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                env[k.strip()] = v.strip().strip('"').strip("'")
    for k, v in env.items():
        os.environ.setdefault(k, v)


load_env()

DEMO = datalayer.demo_enabled()
VAULT = vaultmod.Vault(demo=DEMO)
VOICE = voicemod.Voice(
    api_key=os.environ.get("ELEVENLABS_API_KEY", ""),
    voice_id=os.environ.get("ELEVENLABS_VOICE_ID", ""),
    tts_model=os.environ.get("ELEVENLABS_TTS_MODEL", "eleven_turbo_v2_5"),
    stt_model=os.environ.get("ELEVENLABS_STT_MODEL", "scribe_v1"),
)
# an instant voice clone (created in the UI) overrides the default voice
VOICE_FILE = os.path.join(ROOT, ".voice.json")
if os.path.isfile(VOICE_FILE):
    try:
        with open(VOICE_FILE, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
        if cfg.get("voice_id") and cfg["voice_id"] != VOICE.voice_id:
            VOICE.voice_id = cfg["voice_id"]
            print(f"[voice] using custom voice: {cfg.get('name', cfg['voice_id'])}")
    except Exception:
        pass
MODEL_AVAILABLE = True  # the opencode free gateway needs no key
ACTIVE_PROVIDER = ""

# last ~10 turns of context for follow-up resolution
CONTEXT = []

# current tool activity, polled by the UI for honest captions
ACTIVITY = "idle"
ACTIVITY_LOCK = False

MOVIE_OPENERS = [
    "Right away, sir.",
    "At once, sir.",
    "As you wish, sir.",
    "Certainly, sir.",
    "Very good, sir.",
    "On it, sir.",
]
_OPENER_X = 0


def model_badge():
    return {"demo": DEMO, "model": MODEL_AVAILABLE, "provider": ACTIVE_PROVIDER or (_llm_providers()[0]["name"] if _llm_providers() else ""), "voice": VOICE.available, "memory": len(memstore.list_all())}


# ---------------------------------------------------------------- drive scan
def _drive_root():
    return os.path.realpath(os.environ.get("SystemDrive", "C:") + "\\")


def _drive_folders():
    """Top-level folders of the system drive — names only, read-only."""
    root = _drive_root()
    try:
        names = os.listdir(root)
    except OSError:
        return {"folders": []}
    system = {"Windows", "Program Files", "Program Files (x86)", "inetpub",
              "hp", "Intel"}
    hidden = {"$Recycle.Bin", "System Volume Information", "Documents and "
              "Settings", "Recovery", "System.Sav", "PerfLogs", "OneDriveTemp"}
    out = []
    for nm in sorted(names):
        if nm in hidden:
            continue
        p = os.path.join(root, nm)
        if not os.path.isdir(p):
            continue
        try:
            items = len(os.listdir(p))
        except OSError:
            items = -1
        out.append({"id": "f:" + p, "name": nm, "path": p, "items": items,
                    "system": nm in system})
    return {"folders": out}


def _folder_contents(path):
    """Direct children of a C-drive folder — names only, never file contents."""
    real = os.path.realpath(path) if path else ""
    if not real.startswith(_drive_root()) or not os.path.isdir(real):
        return None
    try:
        names = os.listdir(real)
    except OSError:
        return None
    names.sort()
    entries = []
    for nm in names[:300]:
        try:
            sub = os.path.join(real, nm)
            isdir = os.path.isdir(sub)
            items = len(os.listdir(sub)) if isdir else 0
        except OSError:
            isdir, items = False, 0
        entries.append({"name": nm, "dir": isdir, "items": items})
    return {"path": real, "entries": entries}


# -------------------------------------------------------------- addressing
def _to_sir(spoken):
    """Every spoken reply opens like the movie JARVIS — “Sir, …”."""
    s = spoken.strip()
    if not s:
        return s
    if s.startswith("Sir"):
        return s
    return "Sir, " + s[:1].lower() + s[1:]


# -------------------------------------------------------------- model path
def _llm_providers():
    """Ordered provider chain: opencode AI (the gateway this assistant runs
    on — free models, no key required) then DeepSeek (paid fallback).
    Any provider without the needed key is skipped, and any provider that
    errors or is rate-limited is skipped at call time — JARVIS never dies
    when one brain is exhausted."""
    out = []
    out.append({
        "name": "opencode",
        "key": os.environ.get("OPENCODE_API_KEY", "").strip(),
        "base": "https://opencode.ai/zen/v1",
        "model": "deepseek-v4-flash-free",
    })
    dk = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if dk:
        out.append({
            "name": "deepseek",
            "key": dk,
            "base": "https://api.deepseek.com/v1",
            "model": "deepseek-chat",
        })
    return out


def _llm_call(messages, timeout):
    """One chat-completions round, tried across every configured provider.
    Returns the parsed JSON dict; raises if every provider failed."""
    global ACTIVE_PROVIDER
    last = None
    for p in _llm_providers():
        try:
            headers = {
                "Content-Type": "application/json",
                # Groq/Cloudflare-style gateways 403 Python's default user-agent
                "User-Agent": "Mozilla/5.0",
            }
            if p["key"]:
                headers["Authorization"] = f"Bearer {p['key']}"
            req = urllib.request.Request(
                f"{p['base']}/chat/completions",
                data=json.dumps({"model": p["model"], "messages": messages, "temperature": 0.5}).encode(),
                headers=headers,
            )
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8"))
            content = data["choices"][0]["message"]["content"].strip()
            content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content)
            try:
                parsed = json.loads(content)
            except ValueError:
                start, end = content.find("{"), content.rfind("}")
                if start >= 0 and end > start:
                    parsed = json.loads(content[start:end + 1])
                else:
                    raise
            ACTIVE_PROVIDER = p["name"]
            return parsed
        except Exception as e:
            last = e
            print(f"[model] {p['name']} failed ({type(e).__name__}): {e}")
    raise last if last else RuntimeError("no LLM provider configured")


def _execute_tool(parsed, fallback_query):
    """Run the real tool the model asked for. Returns (spoken, card).
    Sets ACTIVITY so the UI can caption what JARVIS is actually doing."""
    tool = str(parsed.get("tool", "chat"))
    q = str(parsed.get("query") or fallback_query or "").strip()
    global ACTIVITY
    ACTIVITY = "Working…"
    try:
        if tool == "remember":
            ACTIVITY = "Writing to memory…"
            fact = q or re.sub(r"^(remember|remind me|note that|write this down)[,:]?\s*", "", fallback_query, flags=re.I).strip()
            return tools.remember(memstore, fact)
        if tool == "plan_day":
            ACTIVITY = "Reading today's schedule…"
            return tools.plan_day(VAULT)
        if tool == "brief_me":
            ACTIVITY = "Consulting memory…"
            return tools.brief_me(VAULT)
        if tool == "read_inbox":
            ACTIVITY = "Opening your inbox…"
            return tools.read_inbox(VAULT)
        if tool == "research_web":
            ACTIVITY = "Accessing the web…"
            return tools.research_web(q or fallback_query, VAULT)
        if tool == "search_brain":
            ACTIVITY = "Searching your notes…"
            qq = q or fallback_query
            hits = list(VAULT.search(qq, limit=3) or [])
            mhits = tools._memory_hits(qq, limit=2)
            if (hits and hits[0]["score"] >= 3) or mhits:
                return tools.search_brain(VAULT, qq)
            return ("Nothing in your notes on that, sir.", _card_if_any(parsed))
    except Exception as e:
        print(f"[tool] {tool} failed ({type(e).__name__}): {e}")
    return ("I couldn't run that for you, sir.", _card_if_any(parsed))


def _with_opener(spoken, tool):
    """Command replies open the way the movie JARVIS opens an action: a
    crisp acknowledgment ("At once, sir.") before the payload."""
    if tool not in ("plan_day", "brief_me", "read_inbox", "remember", "research_web", "search_brain"):
        return spoken, False
    global _OPENER_X
    opener = MOVIE_OPENERS[_OPENER_X % len(MOVIE_OPENERS)]
    _OPENER_X += 1
    s = re.sub(r"^Sir[,:]?\s*", "", spoken.strip(), flags=re.I)
    s = s[:1].lower() + s[1:] if s[:1].isupper() else s
    return opener + " " + s if s else opener, True


def _card_if_any(parsed):
    card = parsed.get("card")
    return card if isinstance(card, dict) else {}


RESEARCH_FORCE_RE = re.compile(
    r"\b(research|look up|search the web|search on the (web|internet)|"
    r"search (it |this |that )?online|google|find (it |this |that )?online|"
    r"check (the )?(web|internet|online)|on the internet|on the web)\b", re.I)
RESEARCH_STRIP_RE = re.compile(
    r"\b(research|look up|search the web|search on the (web|internet)|"
    r"search (it |this |that )?online|google|find (it |this |that )?online|"
    r"check (the )?(web|internet|online)|on the internet|on the web|"
    r"please|can you|could you|would you|hey|jarvis|do me a favor)\b", re.I)
CONVO_RE = re.compile(
    r"\b(listen up|listen here|hey listen|alright listen|okay listen|"
    r"ok[,\s]+.*\blisten)\b|"
    r"^(what do you think|whats your take|what's your take|your opinion|"
    r"what's your opinion|give me your opinion|in your opinion|what do you say|"
    r"honestly)", re.I)
CREATIVE_RE = re.compile(
    r"\b(tell me a story|tell us a story|make up a story|write me a story|"
    r"write a story|tell me a poem|write me a poem|write a poem|"
    r"write (me )?a song|compose a song|sing me a song|make a haiku|"
    r"write a haiku|motivational speech|inspire me|roleplay|pretend (you are|"
    r"you're|to be)|tell me a joke|tell us a joke|make me laugh|"
    r"tell me a fairy tale|tell me a bedtime story)\b", re.I)


def chat_with_model(text):
    """LLM path with REAL tool execution.

    Phase 1: the model answers or requests a tool (with query). Phase 2:
    the server runs the actual tool — live web lookups for research_web,
    real file scans, real memory writes — then, for web/file answers, the
    real result is handed back to the model for a natural one-line phrasing.
    The model can never invent tool results: what it didn't fetch for real
    is never presented as fetched.

    Falls back to the heuristic router on ANY failure — routing must work
    without a model, and the UI badge reflects whether a model is present.
    """
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompt.md"), "r", encoding="utf-8") as fh:
        system = fh.read()
    msgs = [{"role": "system", "content": system}]
    for turn in CONTEXT[-10:]:
        msgs.append({"role": "user", "content": turn.get("query", "")})
        if turn.get("spoken"):
            msgs.append({"role": "assistant", "content": turn["spoken"]})
    msgs.append({"role": "user", "content": text})

    # humour gauge: when sir is funny, slip ONE dry aside into the reply
    # ~30% of the time — the rest stays professional
    if tools._has_humor(text) and random.random() < 0.3:
        msgs[-1] = {
            "role": "user",
            "content": text + (
                "\n\n(Sir is in a playful mood — slip ONE dry, witty JARVIS-style "
                "aside into your reply. One line only. Still answer his actual "
                "question completely.)"
            ),
        }

    # sir's own notes are ALWAYS in play: whatever he asks, the vault and
    # the memory store get searched first and the real hits ride along as
    # context - he never has to ask "have I written about this?"
    note_ctx = ""
    try:
        hits = VAULT.search(text, limit=3)
        if hits:
            chunks = [f"· {h['file']}: {(h.get('snippet') or h.get('text') or '')[:220]}" for h in hits]
            note_ctx += "\n\nYour notes contain:\n" + "\n".join(chunks)
    except Exception:
        pass
    try:
        mdir = os.path.join(ROOT, "memory")
        files = sorted(os.listdir(mdir))[-3:] if os.path.isdir(mdir) else []
        if files:
            bits = []
            for fn in files:
                with open(os.path.join(mdir, fn), "r", encoding="utf-8", errors="ignore") as fh:
                    bits.append(f"· {fn}: {fh.read(300)}")
            note_ctx += "\n\nRecent memory:\n" + "\n".join(bits)
    except Exception:
        pass
    if note_ctx:
        msgs[-1] = {
            "role": "user",
            "content": msgs[-1]["content"] + note_ctx,
        }

    # sir asked for a DETAILED answer -> give him the long form
    wants_detail = bool(re.search(
        r"\b(detail|details|in detail|in depth|in-depth|elaborate|big paragraph|"
        r"long answer|long reply|explain everything|full explanation|thorough)\b",
        text, re.I,
    ))
    if wants_detail:
        msgs[-1] = {
            "role": "user",
            "content": msgs[-1]["content"] + (
                "\n\n(Sir asked for a DETAILED answer - this overrides the "
                "one-two-sentence rule: put the full answer in the spoken "
                "field, several complete paragraphs, structured and thorough. "
                "Long means complete, not rambling.)"
            ),
        }

    # explicit internet research -> the web, always. "ok ... listen" and
    # opinion asks -> conversation, never a tool. Creative asks (stories,
    # poems, jokes) -> JARVIS makes it up himself, never a web search.
    low = text.lower()
    research_force = bool(RESEARCH_FORCE_RE.search(low))
    creative_force = bool(CREATIVE_RE.search(low)) and not research_force
    convo_force = bool(CONVO_RE.search(low)) and not research_force
    if research_force:
        msgs[-1] = {
            "role": "user",
            "content": msgs[-1]["content"] + (
                "\n\n(Sir explicitly asked for internet research - use the "
                "research_web tool with query = the exact topic. Do NOT use "
                "search_brain.)"
            ),
        }
    elif creative_force:
        msgs[-1] = {
            "role": "user",
            "content": msgs[-1]["content"] + (
                "\n\n(This is a creative ask - do NOT use any tool and do NOT "
                "search anything. Create the story, poem or joke yourself, "
                "from your own imagination, in your JARVIS voice.)"
            ),
        }
    elif convo_force:
        msgs[-1] = {
            "role": "user",
            "content": msgs[-1]["content"] + (
                "\n\n(This is a conversational moment - no tools, no "
                "note-searching. Give sir your own direct view, JARVIS-style.)"
            ),
        }

    try:
        parsed = _llm_call(msgs, 35)
    except Exception as e:
        print(f"[model] phase 1 failed ({type(e).__name__}), falling back to local router")
        return None

    tool = str(parsed.get("tool", "chat"))
    spoken = str(parsed.get("spoken", "")).strip()
    fallenback = dict(parsed)

    # enforce sir's explicit intent even if the model drifted
    if research_force and tool != "research_web":
        tool = "research_web"
        if not parsed.get("query"):
            q = RESEARCH_STRIP_RE.sub(" ", text)
            q = re.sub(r"\s+", " ", q).strip().strip("?:")
            parsed["query"] = q or text
    elif (convo_force or creative_force) and tool not in ("chat", ""):
        tool = "chat"

    # not a tool turn: the model's own answer is fine
    if tool in ("chat", "") or tool not in (
        "search_brain", "research_web", "read_inbox",
        "brief_me", "remember", "plan_day"):
        if not spoken:
            return None
        return {"tool": tool, "spoken": spoken, "card": _card_if_any(parsed)}

    # real tool execution — the model never fabricates results
    real_spoken, real_card = _execute_tool(parsed, text)
    if not real_spoken:
        return None

    # phrase live results naturally (web + files); other tools already speak
    # in JARVIS voice and their spoken text IS the honest record
    if tool in ("research_web", "search_brain"):
        relay_note = (
            "Relay its findings to sir in 1-2 spoken sentences starting with Sir."
            if not wants_detail
            else (
                "Sir asked for DETAIL - relay the findings in a full, multi-paragraph "
                "answer starting with Sir. Complete, structured, no padding."
            )
        )
        try:
            phrased = _llm_call([
                {"role": "system", "content": system + (
                    "\n\nThe lookup has ALREADY been executed - the live result "
                    f"is below. {relay_note} Do NOT say you need to search, that "
                    "nothing was found, or add facts the result does not contain. "
                    "Return ONLY JSON: {\"spoken\": \"...\"}")},
                {"role": "user", "content": f"Real result:\n{real_spoken}\n\nOriginal question: {text}"},
            ], 30)
            if phrased and str(phrased.get("spoken", "")).strip():
                real_spoken = str(phrased["spoken"]).strip()
        except Exception as e:
            print(f"[model] phrasing pass failed ({type(e).__name__}), keeping real result")

    return {"tool": tool, "spoken": real_spoken, "card": real_card}


# ------------------------------------------------------------------ server
STEAM_BASES = [
    r"C:\Program Files (x86)\Steam",
    r"C:\Steam",
    r"D:\Steam",
    r"E:\Steam",
]


def _steam_games():
    """Installed Steam games (appid, name) from appmanifest_*.acf files,
    following libraryfolders.vdf out to every library drive."""
    apps = {}
    for base in STEAM_BASES:
        vdf = os.path.join(base, "steamapps", "libraryfolders.vdf")
        libs = [base]
        try:
            with open(vdf, "r", encoding="utf-8", errors="ignore") as fh:
                for m in re.finditer(r'"path"\s+"([^"]+)"', fh.read()):
                    libs.append(m.group(1).replace("\\\\", "\\"))
        except Exception:
            pass
        for lib in libs:
            sa = os.path.join(lib, "steamapps")
            try:
                files = os.listdir(sa)
            except Exception:
                continue
            for fn in files:
                m = re.match(r"appmanifest_(\d+)\.acf$", fn)
                if not m:
                    continue
                appid = m.group(1)
                try:
                    with open(os.path.join(sa, fn), "r", encoding="utf-8", errors="ignore") as fh:
                        text = fh.read()
                except Exception:
                    continue
                nm = re.search(r'"name"\s+"([^"]+)"', text)
                name = nm.group(1) if nm else appid
                if re.search(r"Steamworks|Redistribut|Proton|Linux Runtime|Shared Content", name, re.I):
                    continue
                apps.setdefault(appid, name)
    return [{"appid": a, "name": n} for a, n in sorted(apps.items(), key=lambda kv: kv[1].lower())]


def _device_apps():
    """App launchers discovered on this machine: NVIDIA App (exe),
    Xbox Game Bar and OMEN Gaming Hub (Store apps via shell:AppsFolder).
    Only entries that exist are returned."""
    apps = [
        {"id": "nvidia", "name": "NVIDIA App", "kind": "exe",
         "path": r"C:\Program Files\NVIDIA Corporation\NVIDIA App\CEF\NVIDIA App.exe"},
        {"id": "xbox", "name": "Xbox", "kind": "shell",
         "path": r"shell:AppsFolder\Microsoft.GamingApp_8wekyb3d8bbwe!Microsoft.Xbox.App"},
        {"id": "omen", "name": "OMEN Gaming Hub", "kind": "shell",
         "path": r"shell:AppsFolder\AD2F1837.OMENCommandCenter_v10z8vjag6ke6!App"},
    ]
    out = []
    for a in apps:
        if a["kind"] == "exe" and not os.path.isfile(a["path"]):
            continue
        out.append(a)
    return out


def _launch_app(app_id):
    """Launch a discovered app. Only ids from _device_apps() are allowed —
    no arbitrary paths."""
    for a in _device_apps():
        if a["id"] == app_id:
            os.startfile(a["path"])
            return True
    return False


class Handler(BaseHTTPRequestHandler):
    server_version = "JARVIS/1.0"

    # ------------------------------------------------------------ helpers
    def _json(self, obj, code=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _err(self, message, code=400):
        self._json({"error": message}, code)

    def _read_body(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        return self.rfile.read(length) if length else b""

    def _static(self, path):
        rel = path.lstrip("/")
        if not rel or rel == "favicon.ico":
            rel = "index.html"
        full = os.path.realpath(os.path.join(os.path.join(ROOT, "ui"), rel))
        if not full.startswith(os.path.realpath(os.path.join(ROOT, "ui"))):
            return self._err("forbidden", 403)
        if not os.path.isfile(full):
            return self._err("not found", 404)
        ctype = "text/plain"
        if full.endswith(".html"):
            ctype = "text/html; charset=utf-8"
        elif full.endswith(".js"):
            ctype = "application/javascript; charset=utf-8"
        elif full.endswith(".css"):
            ctype = "text/css; charset=utf-8"
        elif full.endswith(".mp3"):
            ctype = "audio/mpeg"
        elif full.endswith(".wav"):
            ctype = "audio/wav"
        elif full.endswith(".m4a"):
            ctype = "audio/mp4"
        elif full.endswith(".ogg"):
            ctype = "audio/ogg"
        with open(full, "rb") as fh:
            body = fh.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    # ------------------------------------------------------------- routes
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path.startswith("/api/"):
            if path == "/api/status":
                return self._json(model_badge())
            if path == "/api/graph":
                g = VAULT.graph_payload()
                return self._json({**g, "counts": VAULT.counts(), "demo": DEMO})
            if path == "/api/node":
                nid = qs.get("id", [""])[0]
                n = VAULT.node(nid)
                return self._json(n if n else {"error": "not found"}, 200 if n else 404)
            if path == "/api/path":
                a, b = qs.get("a", [""])[0], qs.get("b", [""])[0]
                path_ids = VAULT.shortest_path(a, b)
                if path_ids is None:
                    return self._json({"path": None})
                return self._json({"path": [{"id": i, "n": VAULT.nodes.get(i, {}).get("name", i)} for i in path_ids]})
            if path == "/api/games":
                return self._json({"games": _steam_games()})
            if path == "/api/apps":
                return self._json({"apps": _device_apps()})
            if path == "/api/memory":
                name = qs.get("name", [""])[0]
                if name:
                    content = memstore.read(name)
                    return self._json({"content": content} if content is not None else {"error": "not found"}, 200 if content else 404)
                return self._json({"files": memstore.list_all()})
            if path == "/api/disks":
                return self._json(_drive_folders())
            if path == "/api/activity":
                return self._json({"activity": ACTIVITY})
            if path == "/api/folder":
                p = qs.get("path", [""])[0]
                data = _folder_contents(p)
                return self._json(data if data else {"error": "invalid path"}, 200 if data else 404)
            return self._err("unknown api", 404)
        return self._static(path)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/chat":
            try:
                payload = json.loads(self._read_body().decode("utf-8") or "{}")
            except ValueError:
                return self._err("bad json")
            text = str(payload.get("text", "")).strip()
            if not text:
                return self._err("empty text")
            result = None
            if MODEL_AVAILABLE:
                result = chat_with_model(text)
            if result is None:
                result = tools.route(text, VAULT, memstore, CONTEXT, DEMO)
            result = dict(result)
            spoken, opening = _with_opener(result.get("spoken", ""), str(result.get("tool", "")))
            if not opening:
                spoken = _to_sir(spoken)
            result["spoken"] = spoken
            global ACTIVITY
            ACTIVITY = "idle"
            CONTEXT.append({"query": text, "spoken": result.get("spoken"), "mode": result.get("tool"), "card": result.get("card", {})})
            CONTEXT[:] = CONTEXT[-10:]
            return self._json({**result, "model": MODEL_AVAILABLE, "provider": ACTIVE_PROVIDER or (_llm_providers()[0]["name"] if _llm_providers() else "")})

        if path == "/api/speak":
            try:
                payload = json.loads(self._read_body().decode("utf-8") or "{}")
                text = str(payload.get("text", ""))[:6000]
            except ValueError:
                return self._err("bad json")
            if not text:
                return self._err("empty text")
            try:
                mp3 = VOICE.tts(text)
            except voicemod.VoiceError as e:
                return self._err(str(e), 503)
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Length", str(len(mp3)))
            self.end_headers()
            return self.wfile.write(mp3)

        if path == "/api/listen":
            body = self._read_body()
            mime = "audio/webm"
            mm = re.search(r"filename=\"[^\"]*\.(webm|m4a|mp4|wav|ogg)\"", body.decode("utf-8", "ignore"))
            if mm:
                mime = {"webm": "audio/webm", "m4a": "audio/mp4", "mp4": "audio/mp4", "wav": "audio/wav", "ogg": "audio/ogg"}[mm.group(1)]
            audio = self._extract_multipart(body)
            if not audio:
                return self._err("no audio in request", 400)
            try:
                transcript = VOICE.stt(audio, mime)
            except voicemod.VoiceError as e:
                return self._err(str(e), 503)
            return self._json({"text": transcript})

        if path == "/api/launch":
            body = self._read_body()
            try:
                app_id = str(json.loads(body.decode("utf-8", "ignore") or "{}").get("id") or "").strip()
            except Exception:
                app_id = ""
            if not _launch_app(app_id):
                return self._err("unknown app id", 400)
            return self._json({"ok": True})

        if path == "/api/voice-clone":
            body = self._read_body()
            audio = self._extract_multipart(body)
            if not audio:
                return self._err("no audio in request", 400)
            name = "JARVIS custom"
            mm = re.search(r"name=\"name\"\r\n\r\n([^\r\n]*)", body.decode("utf-8", "ignore"))
            if mm and mm.group(1).strip():
                name = mm.group(1).strip()[:60]
            try:
                vid, display = VOICE.clone_voice(name, audio)
                with open(VOICE_FILE, "w", encoding="utf-8") as fh:
                    json.dump({"voice_id": vid, "name": display}, fh)
                VOICE.voice_id = vid
                print(f"[voice] instant clone active: {display}")
                return self._json({"voice_id": vid, "name": display})
            except voicemod.VoiceError as e:
                return self._err(str(e), 503)

        return self._err("unknown api", 404)

    @staticmethod
    def _extract_multipart(body):
        start = body.find(b'name="file"; filename="')
        if start < 0:
            return None
        header_end = body.find(b"\r\n\r\n", start)
        if header_end < 0:
            return None
        data = body[header_end + 4:]
        # closing boundary: first CRLF+-- after the file data
        close = data.find(b"\r\n--")
        if close > 0:
            data = data[:close]
        return data

    def log_message(self, fmt, *args):
        print(f"[http] {self.address_string()} {fmt % args}")


def main():
    print("=" * 60)
    print(VAULT.report())
    print("=" * 60)
    print(f"Voice: {'ElevenLabs connected' if VOICE.available else 'ELEVENLABS_API_KEY missing — voice endpoints will 503 loudly'}")
    print(f"Model: {'LLM configured (' + os.environ.get('OPENAI_MODEL', 'openai-compatible') + ' @ ' + os.environ.get('OPENAI_BASE_URL', 'default') + ')' if MODEL_AVAILABLE else 'no LLM — heuristic router + MODEL OFFLINE badge'}")
    port = int(os.environ.get("PORT", "8000"))
    print(f"JARVIS on http://localhost:{port}  (JARVIS_DEMO={'1' if DEMO else '0'})")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
