"""data.py — THE ONLY FILE THAT TOUCHES MY REAL DATA.

Everything else in the agent gets its documents from here. This file may read
the real Documents folder (JARVIS_DEMO=0) or the generated demo vault
(JARVIS_DEMO=1, the default). It never writes anywhere.

Read-only guarantees:
  - os.walk/read only, no writes, ever.
  - skips node_modules, .git, and files over 2 MB.
"""

import os
import re
import zlib

MAX_BYTES = 2 * 1024 * 1024
SKIP_DIRS = {"node_modules", ".git", ".venv", "__pycache__", "env", ".gitbook"}
TEXT_EXTS = {".md", ".markdown", ".txt", ".text"}


def demo_enabled():
    raw = os.environ.get("JARVIS_DEMO", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _text_paths(root):
    """Yield (path, size) for every indexable file under root."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            if size > MAX_BYTES:
                continue
            ext = os.path.splitext(fn)[1].lower()
            if ext in TEXT_EXTS or ext == ".pdf":
                yield full, ext


def extract_pdf(path):
    """Minimal stdlib PDF text extractor.

    Handles FlateDecode streams only. Returns '' for anything it cannot
    parse cleanly. Good enough for notes and lecture PDFs; complex
    documents degrade to empty text (never invented text).
    """
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
        if not raw.startswith(b"%PDF"):
            return ""
        chunks = []
        for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", raw, re.S):
            data = m.group(1)
            try:
                data = zlib.decompress(data)
            except zlib.error:
                continue
            text = []
            for tm in re.finditer(rb"\(([^()\\]*)\)\s*Tj|\[(.*?)\]\s*TJ", data, re.S):
                if tm.group(1) is not None:
                    text.append(tm.group(1))
                else:
                    parts = re.findall(rb"\(([^()\\]*)\)", tm.group(2))
                    text.extend(parts)
            chunk = b" ".join(text)
            if len(chunk) > 20:
                chunks.append(chunk)
        out = b" ".join(chunks).decode("latin-1", "ignore")
        return re.sub(r"\s+", " ", out).strip()
    except Exception:
        return ""


def documents(source_root):
    """Return a list of document dicts for the given source root.

    dict keys: path, name, rel (relative path with / separators),
               ext, text
    """
    docs = []
    for full, ext in _text_paths(source_root):
        try:
            if ext == ".pdf":
                text = extract_pdf(full)
            else:
                with open(full, "r", encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
        except OSError:
            continue
        docs.append(
            {
                "path": full,
                "name": os.path.splitext(os.path.basename(full))[0],
                "rel": os.path.relpath(full, source_root).replace("\\", "/"),
                "ext": ext.lstrip("."),
                "text": text,
            }
        )
    return docs
