"""memory.py — writes to memory/ and nowhere else.

One markdown file per remembered fact, dated. Every write is logged to the
server console and echoed back out loud by the caller (never write silently).
"""

import os
import re
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MEMORY_DIR = os.path.join(ROOT, "memory")


def _slug(fact, maxlen=48):
    slug = re.sub(r"[^a-z0-9]+", "-", fact.lower()).strip("-")
    return slug[:maxlen] or "fact"


def write(fact):
    """Persist one fact as memory/YYYY-MM-DD-slug.md. Returns (path, content)."""
    os.makedirs(MEMORY_DIR, exist_ok=True)
    today = date.today().isoformat()
    base = os.path.join(MEMORY_DIR, f"{today}-{_slug(fact)}")
    path = base + ".md"
    n = 2
    while os.path.exists(path):
        path = f"{base}-{n}.md"
        n += 1
    content = f"# {fact}\n\nRecorded: {today}\n"
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    print(f"[memory] wrote {path}")
    return path, content


def list_all():
    if not os.path.isdir(MEMORY_DIR):
        return []
    out = []
    for fn in sorted(os.listdir(MEMORY_DIR), reverse=True):
        if fn.lower().endswith(".md"):
            out.append({"name": fn, "date": fn[:10]})
    return out


def read(name):
    if not name or ".." in name or "/" in name or "\\" in name:
        return None
    path = os.path.join(MEMORY_DIR, name)
    if not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()
