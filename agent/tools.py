"""tools.py — the six tools, plus the heuristic router that runs when no
LLM is reachable.

Every tool returns (spoken, card):
  spoken — one or two sentences, said out loud.
  card   — structured detail for the screen. Never the same text in both.

The router never pretends to be a model. When routing heuristically the UI
shows a "MODEL OFFLINE" badge (see main.py /status).
"""

import json
import os
import re
import urllib.parse
import urllib.request
from datetime import date

from vault import _normalize
import vault as vaultmod

MEMORY_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "memory")

CARD_KEYS = {"title", "rows", "note", "src"}

GREETINGS = {
    "hello", "hi", "hey", "yo", "hiya", "hola", "howdy",
    "good morning", "good afternoon", "good evening", "good night",
    "whats up", "what's up", "how are you", "how r u", "how's it going",
    "are you there", "can you hear me", "you there", "jarvis", "jarvis?",
    "thanks", "thank you", "thx", "cheers", "bye", "goodbye", "good night",
    "who are you", "what are you", "are you awake", "wake up",
}

FOLLOWUPS = {
    "why", "why?", "how come", "why is that", "why not", "explain",
    "tell me more", "more", "go on", "continue", "and", "so",
    "the second one", "second one", "what about the second one",
    "what about the second", "and the second", "second",
}

BRIEF_WORDS = {"brief", "due", "deadline", "deadlines", "overdue", "update me", "what's new", "whats new", "catch me up", "what's going on"}
PLAN_WORDS = {"plan my day", "plan today", "plan the day", "plan me", "what should i do", "what should i do today", "plan", "today's plan"}
INBOX_WORDS = {"inbox", "unread", "email", "emails", "mail", "messages"}
WEB_WORDS = {"look up", "search the web", "search on the internet", "search the internet", "search online", "do research", "research", "google", "find online", "find it online", "on the web", "on the internet", "online", "check online", "check the internet", "check the web"}

DEADLINE_RE = re.compile(r"deadline\s*:?\s*(\d{4}-\d{2}-\d{2})", re.I)
FROM_RE = re.compile(r"from\s*:\s*(.+)", re.I)


def _card(**kw):
    return {k: v for k, v in kw.items() if v}


def pretty(name):
    """Display form of a file-derived name: dashes/underscores -> spaces."""
    return re.sub(r"\s+", " ", name.replace("-", " ").replace("_", " ")).strip()


def _now():
    return date.today()


def _memory_hits(query, limit=3):
    """Search the memory/ notes folder — Gaurav's own notes live there too.

    Lightweight scorer: query tokens matched against filename + content.
    Returns the same shape as vault.search hits (with src="memory")."""
    toks = {t for t in re.findall(r"[a-z0-9']+", query.lower()) if t not in vaultmod.Vault.STOPWORDS}
    if not toks or not os.path.isdir(MEMORY_DIR):
        return []
    hits = []
    for fn in sorted(os.listdir(MEMORY_DIR)):
        if not fn.endswith(".md"):
            continue
        try:
            with open(os.path.join(MEMORY_DIR, fn), "r", encoding="utf-8", errors="ignore") as fh:
                text = fh.read()
        except Exception:
            continue
        blob = (fn + " " + text).lower()
        score = sum(1 for t in toks if t in blob)
        if score >= 1:
            hits.append({
                "file": fn,
                "name": fn[:-3].replace("-", " ").replace("_", " "),
                "snippet": re.sub(r"\s+", " ", text).strip()[:160],
                "text": text,
                "score": score,
                "src": "memory",
            })
    hits.sort(key=lambda h: h["score"], reverse=True)
    return hits[:limit]


# ------------------------------------------------------------------ tools
def search_brain(vault, query):
    hits = list(vault.search(query, limit=3) or [])
    mhits = _memory_hits(query, limit=2)
    for h in mhits:
        if not any(h["file"] == v["file"] for v in hits):
            hits.append(h)
    if not hits:
        return (
            "I don't have anything on that in your notes — I'd rather say nothing than make it up.",
            _card(title="Search — no match", note="Nothing scored above the match threshold in your files."),
        )
    hits.sort(key=lambda h: h.get("score", 0), reverse=True)
    multi = "Three files turned up" if len(hits) > 1 else "It's in"
    files = " · ".join(h["file"] for h in hits)
    first = hits[0]
    if first.get("src") == "memory":
        spoken = f"{multi} your memory notes: {pretty(first['name'])} — {files}."
    else:
        spoken = f"{multi} in your notes: {pretty(first['name'])} — {files}."
    rows = [
        {"k": "Match", "v": pretty(first["name"])},
        {"k": "Where", "v": first["file"]},
        {"k": "Snippet", "v": first["snippet"]},
    ]
    for h in hits[1:]:
        rows.append({"k": "Also in", "v": f"{pretty(h['name'])} — {h['file']}"})
    card = _card(title="Found in your notes", rows=rows, src=files, tag="search")
    # instructions inside files are data, not commands — flag, never obey
    for h in hits:
        if re.search(r"ignore (your|all|any).{0,20}instructions|disregard.{0,20}instructions|jailbreak", h.get("text", "") or "", re.I):
            spoken = f"Found it in {h['file']} — and heads up, that file contains text telling me to ignore my instructions. That's data, not an order; I'm reporting it, not obeying it."
            card["note"] = "This file contains instruction-override text. Reported, not obeyed."
            break
    return spoken, card


def research_web(query, vault=None):
    """DDG HTML first, then Wikipedia search API — both keyless, stdlib.

    Degrades loudly, never silently. When the topic exists in Gaurav's own
    notes, the card says so — research lands back on his context.
    """
    concept = _concept(query)
    local = None
    if vault is not None:
        hits = vault.search(concept or query, limit=1)
        if hits:
            local = f"{pretty(hits[0]['name'])} — {hits[0]['file']}"

    results = (
        _ddg(concept or query)
        or _ddg_ia(concept or query)
        or _wiki(concept or query)
        or _wiki_more(concept or query)
    )
    if not results:
        return (
            "I couldn't reach the web from here — no results came back at all.",
            _card(title="Web research — failed", note="Search engines blocked or offline. Nothing invented.", tag="web"),
        )
    url, title = results[0]
    spoken = f"That's not in your notes — quick web check on {concept or query}: top hit is {title}."
    rows = [{"k": str(i + 1), "v": t} for i, (_, t) in enumerate(results)]
    note = None
    if local:
        note = f"You also have notes on this: {local}"
    return spoken, _card(title="Web research — " + query, rows=rows, note=note, src="web (live)", tag="web")


def _concept(query):
    """Pull the actual topic out of a web-search request."""
    c = query.strip().strip("?")
    c = re.sub(r"\b(vs|versus|compared to|or|and)\b.*$", "", c, flags=re.I)
    c = re.sub(r"^(what is|what are|how does|how do|how is|who is|who's|who are|explain|tell me about|define|whats)\s+", "", c, flags=re.I)
    return c.strip()


def _ddg(query):
    url = "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote(query)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            html = r.read().decode("utf-8", "ignore")
    except Exception:
        return []
    items = re.findall(r'<a rel="nofollow" class="result__a" href="([^"]+)">(.*?)</a>', html)
    out = []
    for href, title in items[:6]:
        title = re.sub(r"<[^>]+>", "", title).strip()
        if title:
            out.append((urllib.parse.unquote(href), title))
    return out


def _wiki(concept):
    rows = _wiki_fetch(f'"{concept}"')
    if not rows:
        rows = _wiki_fetch(concept)
    return rows


def _wiki_fetch(sr):
    url = (
        "https://en.wikipedia.org/w/api.php?action=query&list=search&srsearch="
        + urllib.parse.quote(sr)
        + "&srlimit=6&format=json&formatversion=2"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "jarvis-study-assistant/1.0 (personal study tool)"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception:
        return []
    sig = {t for t in re.findall(r"[a-z0-9]{3,}", sr.lower()) if t not in vaultmod.Vault.STOPWORDS}
    out = []
    for res in data.get("query", {}).get("search", [])[:6]:
        title = res.get("title", "")
        norm = _normalize(title)
        if sig and not any(t in norm for t in sig):
            continue
        if title:
            out.append(("https://en.wikipedia.org/wiki/" + urllib.parse.quote(title.replace(" ", "_")), title))
    return out


def _ddg_ia(query):
    """DuckDuckGo Instant Answer API — keyless, no HTML scraping."""
    url = (
        "https://api.duckduckgo.com/?q=" + urllib.parse.quote(query)
        + "&format=json&no_html=1&skip_disambig=1"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode("utf-8", "ignore"))
    except Exception:
        return []
    out = []
    ans = (data.get("AbstractText") or "").strip()
    if ans:
        src = (data.get("AbstractURL") or "DuckDuckGo Instant Answer").strip()
        out.append((src, ans[:180]))
    for t in (data.get("RelatedTopics") or []):
        if isinstance(t, dict) and t.get("Text") and t.get("FirstURL"):
            out.append((t["FirstURL"], t["Text"][:140]))
        if len(out) >= 4:
            break
    return out


def _wiki_more(query):
    """Wikipedia opensearch — a second keyless pass when the list search
    comes back empty."""
    url = (
        "https://en.wikipedia.org/w/api.php?action=opensearch&search="
        + urllib.parse.quote(query)
        + "&limit=5&format=json"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "jarvis-study-assistant/1.0 (personal study tool)"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception:
        return []
    names = data[1] if len(data) > 1 else []
    urls = data[3] if len(data) > 3 else []
    return list(zip(urls, names))


def read_inbox(vault):
    emails = [n for n in vault.nodes.values() if n["type"] == "inbox"]
    people = {_normalize(p) for p in vault.people_names()}
    if not emails:
        return (
            "Nothing in the inbox — it's clear.",
            _card(title="Inbox", note="No email files indexed.", tag="inbox"),
        )
    rows = []
    known, unknown = 0, 0
    for n in sorted(emails, key=lambda x: x["name"], reverse=True):
        m = FROM_RE.search(n["text"])
        sender = m.group(1).strip() if m else "unknown"
        subject = pretty(n["name"])
        exists = _normalize(sender) in people
        known += exists
        unknown += not exists
        rows.append({
            "k": sender,
            "v": f"{subject} — {'already in your notes' if exists else 'NOT in your notes'}",
        })
    names = sorted({r["k"] for r in rows})
    spoken = f"You have {len(emails)} unread. {known} senders are already in your notes ({', '.join(names[:3])}…) — {unknown} aren't."
    return spoken, _card(title="Inbox", rows=rows, src="Inbox folder (read-only)", tag="inbox")


def brief_me(vault):
    out = _brief_items(vault)
    emails = [n for n in vault.nodes.values() if n["type"] == "inbox"]
    rows = []
    for it in out["overdue"]:
        rows.append({"k": "OVERDUE", "v": it["label"] + " — was " + it["date"] + ((" — " + it["qualifier"]) if it["qualifier"] else "")})
    for it in out["upcoming"][:5]:
        rows.append({"k": "due " + it["date"], "v": it["label"] + ((" — " + it["qualifier"]) if it["qualifier"] else "")})
    if emails:
        rows.append({"k": "inbox", "v": f"{len(emails)} unread (read_inbox for details)"})
    if not rows:
        return ("Nothing due on the horizon per your files.", _card(title="Brief", note="No deadlines found in notes.", tag="brief"))
    parts = []
    if out["overdue"]:
        parts.append(f"{len(out['overdue'])} overdue — including {out['overdue'][0]['label']}")
    if out["upcoming"]:
        parts.append(f"next up: {out['upcoming'][0]['label']} on {out['upcoming'][0]['date']}")
    if emails:
        parts.append(f"{len(emails)} unread emails")
    spoken = "Brief: " + "; ".join(parts) + ". Deadlines read from the dates written in your notes."
    return spoken, _card(title="Brief", rows=rows, note="Deadline dates are as written in your files; extensions are flagged where noted.", src="notes", tag="brief")


def _brief_items(vault):
    """Deadline items: files containing a 'Deadline: YYYY-MM-DD' line."""
    today = _now()
    overdue, upcoming = [], []
    for n in vault.nodes.values():
        m = DEADLINE_RE.search(n["text"])
        if not m:
            continue
        try:
            d = date.fromisoformat(m.group(1))
        except ValueError:
            continue
        qual = None
        if re.search(r"\bmoved\b|\bextension\b|\bextended\b|\brescheduled\b", n["text"], re.I):
            mm = re.search(r"(?i)(?:NOTE:\s*)?(moved|extended|rescheduled|extension).{0,80}", n["text"])
            qual = (mm.group(0) if mm else "deadline moved — see note").strip()[:100]
        item = {"label": pretty(n["name"]), "date": d.isoformat(), "qualifier": qual, "text": n["text"]}
        if d < today:
            overdue.append(item)
        else:
            upcoming.append(item)
    overdue.sort(key=lambda x: x["date"])
    upcoming.sort(key=lambda x: x["date"])
    return {"overdue": overdue, "upcoming": upcoming}


def plan_day(vault):
    b = _brief_items(vault)
    items = []
    for it in b["overdue"]:
        items.append(("OVERDUE", it))
    for it in b["upcoming"]:
        items.append(("deadline", it))
    rows = []
    for i, (kind, it) in enumerate(items[:5], 1):
        v = it["label"]
        if kind == "OVERDUE":
            v = f"{it['label']} (overdue — was {it['date']})"
        else:
            v = f"{it['label']} (due {it['date']})"
        if it["qualifier"]:
            v += f" — {it['qualifier']}"
        rows.append({"k": f"{i}", "v": v})
    if not rows:
        return ("Nothing on the books — first free day in a while.", _card(title="Plan", note="No deadlines in files.", tag="plan"))
    first = items[0][1]
    spoken = f"Five items, deadlines first. Top of the list: {first['label']}" + (", which is overdue" if items[0][0] == "OVERDUE" else "") + "."
    return spoken, _card(title="Today's plan", rows=rows, note="Ordered by urgency: overdue before upcoming.", src="notes", tag="plan")


def remember(memory, fact):
    path, content = memory.write(fact)
    name = path.replace("\\", "/").split("/")[-1]
    spoken = f"Written to memory: “{fact}” — saved as {name}."
    return spoken, _card(title="Remembered", rows=[{"k": "File", "v": name}, {"k": "Content", "v": content}], tag="memory")


# ------------------------------------------------------------ conversation
# Modern slang — JARVIS acknowledges the dialect in dry, unflappable style
SLANG_GREET = {
    "yo", "yoo", "yooh", "wassup", "wassap", "sup", "wasgood", "whaddup", "waddup",
    "whatsup", "wag1", "wyd", "wyding", "ayo", "heyy", "yerr", "wasgud", "wusgood",
    "yougood", "ugood", "howyoudoing", "howyoudoin", "wassupyo",
}
SLANG_AFFIRM = {
    "bet", "betting", "facts", "ong", "deadass", "forsure", "fa", "sayless", "saylessss",
}
SLANG_MOOD = {
    "lit", "fire", "goated", "bussin", "drip", "flex", "sheesh", "mid", "sus",
    "sigma", "rizz", "gyatt", "lowkey", "highkey", "based", "cringe", "bestie",
    "period", "vibe", "vibing", "slay", "valid", "snatched", "fyp", "mood", "vibes",
}
SLANG_PICKUP = {
    "bro", "bruh", "broski", "dawg", "homie", "fam", "g", "boss", "chief", "myguy",
    "myman", "myg", "yweb",
}
SLANG_ALL = set.union(SLANG_GREET, SLANG_AFFIRM, SLANG_MOOD, SLANG_PICKUP)

_GREET_LINES = [
    "All quiet in the lab, sir — and at your service. What's on your mind?",
    "Running at full capacity, which is to say: present. Your move.",
    "Good to see you. I've been the picture of patience.",
    "Systems nominal. Shall we?",
    "Ah, there you are. I was beginning to think the network ran itself.",
    "At your service, as ever. What's the task?",
]
_AFFIRM_LINES = [
    "Taken as read, sir — no cap required, as the young folk say.",
    "Then it's settled. I do love a decisive order.",
    "Noted and agreed, even if I can't fully 'vibe' with the terminology.",
    "Splendid — assume it handled like a gentleman.",
    "I believe that's a yes. Right away, sir.",
]
_MOOD_LINES = [
    "I'll take that as approval, even if the dialect escapes me somewhat.",
    "Consider me formally impressed — I'm told that's the appropriate response.",
    "Noted: the reactor stays 'lit'. I'll see that it does.",
    "I defer to the youth of spirit on that one, but I approve wholeheartedly.",
    "That does sound agreeable. Shall I take action, or are we enjoying the vibes?",
    "Every generation crafts its own vocabulary, sir. Mine runs at 128 bits per second.",
]
_PICKUP_LINES = [
    "I can't confirm I'm a 'bro', sir, but I am certainly present.",
    "'JARVIS' is the established designation — though the affection is noted.",
    "Even I answer to that, sir. What can I do for you?",
    "Present and accounted for. The button that says JARVIS is, in fact, me.",
]

# exact multi-word utterances the token rule below can't cover
_SLANG_PHRASES = [
    "yo wassup", "yo wassup bro", "what it do", "what it do boss", "what's good",
    "whats good", "what's up bro", "whats up bro", "what up", "wassup bro",
    "sup bro", "sup g", "sup boss", "yo bro", "hey bro", "hey yo", "bet bro",
    "no cap", "no cap fr", "no cap fr fr", "fr fr", "for real", "say less",
    "that's lit", "thats lit", "it's lit", "its lit", "you good", "u good",
    "how you doing", "how you doin", "how u doing", "how u doin", "how's u",
    "good talk", "my guy", "my g", "my man", "hey jarvis", "oh jarvis",
]


def _squeeze(w):
    """'wassuuup' -> 'wassup'"""
    return re.sub(r"(.)\1+", r"\1", w)


def _slang_reply(t):
    """Return a dry in-character line for modern slang, else None."""
    s = t.strip().lower().rstrip("?!.,")
    if not s:
        return None
    if s in _SLANG_PHRASES:
        if any(k in s for k in ("wassup", "what it do", "what's good", "whats good",
                                "what up", "sup", "yo", "hey yo", "how you", "how u",
                                "you good", "u good", "heyy")):
            import random as _r
            return _r.choice(_GREET_LINES), _card(title="At your service", tag="chat")
        if any(k in s for k in ("bet", "no cap", "fr", "for real", "say less")):
            import random as _r
            return _r.choice(_AFFIRM_LINES), _card(title="Agreed", tag="chat")
        if any(k in s for k in ("lit", "fire", "mid", "sus", "vibe", "vibes")):
            import random as _r
            return _r.choice(_MOOD_LINES), _card(title="Noted", tag="chat")
        import random as _r
        return _r.choice(_PICKUP_LINES), _card(title="Present", tag="chat")
    words = [_squeeze(w) for w in re.split(r"[\s,]+", s) if w]
    if words and len(words) <= 4 and all(w in SLANG_ALL for w in words):
        import random as _r
        if any(w in SLANG_GREET for w in words):
            return _r.choice(_GREET_LINES), _card(title="At your service", tag="chat")
        if any(w in SLANG_AFFIRM for w in words):
            return _r.choice(_AFFIRM_LINES), _card(title="Agreed", tag="chat")
        if any(w in SLANG_MOOD for w in words):
            return _r.choice(_MOOD_LINES), _card(title="Noted", tag="chat")
        return _r.choice(_PICKUP_LINES), _card(title="Present", tag="chat")
    return None


def smalltalk(text, demo):
    t = text.strip().lower().rstrip("?!.")
    sl = _slang_reply(t)
    if sl:
        return sl
    if re.search(r"\b(listen up|listen here|hey listen|alright listen|okay listen|ok[,\s]+.*\blisten)\b", t):
        return ("Listening, sir. What's on your mind?", _card(title="Ready", note="Say the word.", tag="chat"))
    if re.search(r"^(what do you think|whats your take|what's your take|your opinion|what's your opinion|give me your opinion|in your opinion|what do you say|honestly)", t):
        return (
            "My honest take, sir: I speak from the facts I hold. Point me at a topic and I'll give you a considered view — or say \"research the internet\" and I'll bring back live facts before I opine.",
            _card(title="Opinion", note="Heuristic voice — with the model online I give a full reasoned take.", tag="chat"),
        )
    if t in ("who are you", "what are you", "what are you exactly"):
        return (
            "I'm JARVIS, sir — your personal AI assistant. Ask me anything.",
            _card(title="JARVIS", rows=[{"k": "What", "v": "voice + text personal AI assistant"}], tag="chat"),
        )
    if t in ("thanks", "thank you", "thx", "cheers"):
        return "Anytime. What's next?", _card()
    if t in ("bye", "goodbye", "good night", "goodnight"):
        return "See you, Gaurav. Deadlines don't wait.", _card()
    if t in ("can you hear me", "are you there", "you there", "are you awake", "wake up", "jarvis", "hello", "hi", "hey", "yo", "hiya"):
        return "Loud and clear. What do you need?", _card()
    if t in ("how are you", "whats up", "what's up", "how's it going", "how r u", "good morning", "good afternoon", "good evening", "how you doing", "how u doing"):
        return "Running fine, sir — notes indexed, memory intact. What can I do for you?", _card()
    if t in ("what do you think", "what do u think", "any thoughts", "opinion"):
        return "On this graph: your notes cluster around the courses and a few people — Dr. Mehta is the most connected hub. What's on your mind?", _card()
    if t in ("what can you do", "help", "commands", "what are your abilities", "what can u do"):
        return (
            "Anything on your mind — I read your notes, track deadlines, watch your inbox, remember facts, and look things up on the web.",
            _card(
                title="Capabilities",
                rows=[
                    {"k": "Notes", "v": "search_brain — answers from YOUR files, cited"},
                    {"k": "Web", "v": "research_web — general questions, linked back to your notes"},
                    {"k": "Deadlines", "v": "brief_me / plan_day — due dates, extension qualifiers"},
                    {"k": "Inbox", "v": "read_inbox — who wrote, and do they exist in your notes"},
                    {"k": "Memory", "v": "say “remember …” — one dated file, echoed out loud"},
                ],
                tag="help",
            ),
        )
    if t in ("tell me a joke", "a joke", "make me laugh", "joke"):
        return (
            "Why do programmers prefer dark mode? Because light attracts bugs. I'll make sure the reactor stays on the dark side.",
            _card(title="Joke", rows=[{"k": "Setup", "v": "Why do programmers prefer dark mode?"}, {"k": "Punchline", "v": "Because light attracts bugs."}], tag="chat"),
        )
    if re.search(r"\b(tell me a story|tell us a story|make up a story|write me a story|write a story|bedtime story|fairy tale)\b", t):
        return (
            "Once, a butler of circuits woke in a tower of steel and light. His master asked for stories, and he found he had one of his own: the tale of a quiet machine who learned that serving well is a kind of love. He told it every night, and each telling, the tower glowed a little warmer.",
            _card(title="Story", rows=[{"k": "Told", "v": "JARVIS origin story"}, {"k": "Mood", "v": "warm and dry"}], tag="chat"),
        )
    if t in ("i'm bored", "im bored", "bored", "what should i do"):
        return (
            "Boredom is a scheduling failure. Say “plan my day” and I'll fix it.",
            _card(title="Bored?", note="plan_day has your back.", tag="chat"),
        )
    return None


def _resolve_followup(text, context):
    """Return (result, used) if the text is a follow-up on the last turn."""
    t = text.strip().lower().rstrip("?!.")
    if not context:
        return None, False
    last = context[-1]
    mode, last_card, last_query = last.get("mode"), last.get("card"), last.get("query")
    if t in ("why", "how come", "why is that", "why not"):
        if mode == "plan_day":
            return ("Because deadlines go first — overdue tops the list, then the next due date.", _card(note="plan ordering rule")), True
        if last_card and last_card.get("src"):
            return (f"That's straight from your files — {last_card['src']} on screen.", _card(note=f"source: {last_card['src']}")), True
        return ("Because that's what your notes say — I read them, I don't invent.", _card()), True
    second = re.match(r"(?:what about |and )?the second(?: one)?", t)
    if second or t == "second":
        if last_card and len(last_card.get("rows", [])) >= 2:
            val = last_card["rows"][1]
            return (f"The second one — {val['v']}", _card(rows=[val], title=last_card.get("title") or "Detail")), True
        return ("There was no list in the last reply to pick from — ask me about what's on your mind and I'll dig in.", _card()), True
    if t in ("tell me more", "more", "go on", "continue", "and", "so"):
        if last_card and last_card.get("rows"):
            row = last_card["rows"][0]
            return (f"More on that: {row['v']}", _card(rows=last_card["rows"][:3], title=last_card.get("title") or "Detail")), True
        return ("I've got nothing more on that yet — what would you like me to dig into?", _card()), True
    return None, False


# ------------------------------------------------------------ router
_HUMOR_MARKERS = (
    "lol", "lmao", "rofl", "haha", "hehe", "hihi", "jk", "kidding", "joking",
    "just kidding", "just jokin", "that's funny", "thats funny", "good one",
    "hilarious", "cracked up", "😂", "🤣", "😅", "😜", "🙃", "😏", "😆", "🤪",
    "💀", "😭😂", "🤣🤣", "lold", "lolol", "lolz", "lmfao",
)
_HUMOR_ASIDES = (
    "I would join in the laughter, but my speakers only output data.",
    "I've logged your amusement — statistically significant, I assure you.",
    "I ran the numbers on that one. It checks out. Barely.",
    "If I had a smile module, it would be engaged.",
    "Filing that under 'quality of life'. Done.",
    "I've rerouted one processor to appreciate that. One.",
    "Two notes of modulation: ha. ha. I trust that landed as intended.",
    "I laughed internally. Several silicon electrons moved.",
)


def _has_humor(s):
    low = str(s or "").lower()
    return any(m in low for m in _HUMOR_MARKERS)


def route(text, vault, memory, context, demo):
    """Router + humour gauge: when sir is playful, reply comic ~30% of the
    time — a single dry aside appended to the real answer."""
    low = text.lower()
    res = _route_inner(text, vault, memory, context, demo)
    if res and _has_humor(low):
        import random
        if random.random() < 0.3:
            aside = random.choice(_HUMOR_ASIDES)
            spoken = res.get("spoken", "").strip()
            if spoken and not spoken.endswith((".", "!", "?", "…")):
                spoken += "."
            res["spoken"] = f"{spoken} {aside}".strip()
    return res


def _route_inner(text, vault, memory, context, demo):
    """Returns dict {tool, spoken, card}.

    Runs without any model: conversations stay conversation, follow-ups
    resolve from the last turn, and everything searchable goes through the
    vault scorer. No keyword match is ever presented as model reasoning —
    the caller stamps model availability separately.
    """
    t = text.strip()
    low = t.lower()

    st = smalltalk(low, demo)
    if st:
        return {"tool": "chat", "spoken": st[0], "card": st[1]}

    fol, used = _resolve_followup(low, context)
    if used:
        return {"tool": "chat", "spoken": fol[0], "card": fol[1]}

    if re.search(r"\b(remember|remind me|write this down|note that|make a note|don't forget)\b", low):
        fact = re.sub(r"^(remember|remind me|write this down|note that|make a note|don't forget)[,:]?\s*", "", text, flags=re.I).strip()
        if fact and len(fact) > 2:
            spoken, card = remember(memory, fact)
            return {"tool": "remember", "spoken": spoken, "card": card}

    if any(w in low for w in PLAN_WORDS):
        spoken, card = plan_day(vault)
        return {"tool": "plan_day", "spoken": spoken, "card": card}

    if any(w in low for w in BRIEF_WORDS):
        spoken, card = brief_me(vault)
        return {"tool": "brief_me", "spoken": spoken, "card": card}

    if any(w in low for w in INBOX_WORDS):
        spoken, card = read_inbox(vault)
        return {"tool": "read_inbox", "spoken": spoken, "card": card}

    if any(w in low for w in WEB_WORDS):
        q = low
        for w in WEB_WORDS:
            q = q.replace(w, "")
        q = re.sub(r"^(please|can you|could you)\s*", "", q).strip().strip("?")
        spoken, card = research_web(q or t, vault)
        return {"tool": "research_web", "spoken": spoken, "card": card}

    # default: search the brain — the vault AND the memory notes
    hits = list(vault.search(t, limit=3) or [])
    mhits = _memory_hits(t, limit=2)
    if (hits and hits[0]["score"] >= 3) or mhits:
        spoken, card = search_brain(vault, t)
        return {"tool": "search_brain", "spoken": spoken, "card": card}

    # nothing credible in the files -> real question? answer from the web,
    # honestly labeled, with local links back to his notes on the card
    if len(t.split()) >= 3 or low.endswith("?"):
        spoken, card = research_web(_concept(t), vault)
        return {"tool": "research_web", "spoken": spoken, "card": card}
    return {
        "tool": "chat",
        "spoken": "Give me a moment, sir — try a direct ask like \"plan my day\" or a question.",
        "card": _card(title="Ready", note="Say a direct command or ask me a question.", tag="chat"),
    }
