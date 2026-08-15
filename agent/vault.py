"""vault.py — folders -> searchable graph.

Builds the node/edge index from documents supplied by data.py. The only
filesystem access happens inside data.py; vault.py sees plain dicts.

To narrow the live index, change SOURCE_ROOT below (one line) — e.g. to
r"C:\\Users\\Gaurav\\Documents\\School" or r"C:\\Users\\Gaurav\\Documents\\Notes".
"""

import os
import re

import data as datalayer

# The real-life source folder, used only when JARVIS_DEMO=0.
SOURCE_ROOT = r"C:\Users\Gaurav\Documents"

# Folder-name -> type mapping, applied to the FIRST path segment after root.
FOLDER_TYPES = {
    "people": "people",
    "contacts": "people",
    "inbox": "inbox",
    "emails": "inbox",
    "projects": "projects",
    "project": "projects",
    "courses": "courses",
    "course": "courses",
    "school": "notes",
    "notes": "notes",
    "pdf": "pdf",
}
DEFAULT_TYPE = "uncategorized"

WIKILINK_RE = re.compile(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]")


def _normalize(s):
    return re.sub(r"[^a-z0-9]+", " ", s.strip().lower())


class Vault:
    def __init__(self, demo, source_root=None):
        self.demo = demo
        self.root = source_root or SOURCE_ROOT
        self.docs = []
        self.nodes = {}          # id -> node dict
        self.links = []          # list of (source_id, target_id)
        self.adj = {}            # id -> set of neighbour ids
        self.by_name = {}        # lowercased note name -> id
        self._load()

    # ------------------------------------------------------------------ load
    def _load(self):
        root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "demo") if self.demo else self.root
        if not self.demo and not os.path.isdir(root):
            # Degrade loudly: report, then fall back to an empty vault
            print(f"[vault] WARNING: live folder not found: {root} (JARVIS_DEMO=0)")
            root = None
        if root and os.path.isdir(root):
            self.docs = datalayer.documents(root)
        self._build_nodes()
        self._build_links()
        self._build_names()

    def _type_of(self, rel):
        # scan all path segments; more specific folders win over "school"
        segments = [s.lower() for s in rel.split("/")]
        for seg in reversed(segments):
            if seg in FOLDER_TYPES:
                return FOLDER_TYPES[seg]
        return DEFAULT_TYPE

    def _build_nodes(self):
        for d in self.docs:
            nid = d["rel"]
            self.nodes[nid] = {
                "id": nid,
                "name": d["name"],
                "rel": d["rel"],
                "type": self._type_of(d["rel"]),
                "ext": d["ext"],
                "text": d["text"],
                "conns": 0,
                "norm": _normalize(d["name"]),
                "search_index": d["text"].lower(),
            }
            self.adj[nid] = set()

    def _build_names(self):
        for nid, n in self.nodes.items():
            self.by_name.setdefault(n["name"].lower(), nid)

    def _resolve_wikilink(self, target):
        t = _normalize(target)
        if not t:
            return None
        # 1) exact name match
        for nid, n in self.nodes.items():
            if n["norm"] == t:
                return nid
        # 2) a note whose name sits inside the link text ("Course — Topic")
        best, best_len = None, -1
        for nid, n in self.nodes.items():
            if n["norm"] and n["norm"] in t and len(n["norm"]) > best_len:
                best, best_len = nid, len(n["norm"])
        if best:
            return best
        # 3) the link text is a shorter alias of a note name ("Linear Algebra")
        cands = [nid for nid, n in self.nodes.items() if t and t in n["norm"]]
        if cands:
            return min(cands, key=lambda x: len(self.nodes[x]["norm"]))
        return None

    def _build_links(self):
        seen = set()
        for nid, n in self.nodes.items():
            for m in WIKILINK_RE.finditer(n["text"]):
                tgt = self._resolve_wikilink(m.group(1))
                if tgt is None or tgt == nid:
                    continue
                pair = tuple(sorted((nid, tgt)))
                if pair in seen:
                    continue
                seen.add(pair)
                self.links.append(list(pair))
                self.adj[nid].add(tgt)
                self.adj[tgt].add(nid)
        for nid in self.nodes:
            self.nodes[nid]["conns"] = len(self.adj[nid])

    # ---------------------------------------------------------------- graph
    def graph_payload(self, type_filter=None, min_conns=0, limit=None):
        nodes, links = [], []
        for nid, n in self.nodes.items():
            if type_filter and n["type"] not in type_filter:
                continue
            if n["conns"] < min_conns:
                continue
            nodes.append(
                {
                    "id": nid,
                    "name": n["name"],
                    "type": n["type"],
                    "conns": n["conns"],
                    "file": n["rel"].split("/")[-1],
                }
            )
        keep = {n["id"] for n in nodes}
        for s, t in self.links:
            if s in keep and t in keep:
                links.append({"source": s, "target": t})
        return {"nodes": nodes, "links": links}

    # ------------------------------------------------------------- counting
    def counts(self):
        out = {}
        for n in self.nodes.values():
            out[n["type"]] = out.get(n["type"], 0) + 1
        return dict(sorted(out.items()))

    def hubs(self, k=10):
        ranked = sorted(self.nodes.values(), key=lambda n: n["conns"], reverse=True)
        return [
            {"name": n["name"], "type": n["type"], "conns": n["conns"], "id": n["id"]}
            for n in ranked[:k]
        ]

    def report(self):
        lines = []
        lines.append(f"Demo mode: {self.demo}")
        lines.append(f"Documents indexed: {len(self.docs)}")
        counts = self.counts()
        for t in sorted(counts):
            lines.append(f"  {t:14s} {counts[t]}")
        lines.append(f"Links (wikilink edges): {len(self.links)}")
        lines.append("Top 10 hubs by connection count:")
        for i, h in enumerate(self.hubs(10), 1):
            lines.append(f"  {i:2d}. {h['name']:42s} {h['type']:14s} {h['conns']} links")
        return "\n".join(lines)

    # ---------------------------------------------------------------- search
    STOPWORDS = {"what", "is", "are", "was", "were", "an", "a", "the", "do", "does", "did", "my", "me", "i", "in", "on", "at", "of", "for", "to", "can", "you", "tell", "about", "one", "two", "there", "it", "its", "with", "and", "or", "but", "how"}

    def search(self, query, limit=8):
        """Score documents against the query. Returns [] when nothing matches.

        Term-frequency scoring with a title boost and stopwords stripped;
        stops pretending to be clever. Perfect precision is not the goal —
        honesty is.
        """
        q = [t for t in re.findall(r"[a-z0-9]+", query.lower()) if t not in self.STOPWORDS and len(t) > 1]
        if not q:
            return []
        scored = []
        for nid, n in self.nodes.items():
            idx = n["search_index"]
            score = 0.0
            for tok in q:
                score += idx.count(tok)
                if tok in n["name"].lower():
                    score += 3
            if score > 0:
                scored.append((score, nid))
        scored.sort(reverse=True)
        out = []
        for score, nid in scored[:limit]:
            n = self.nodes[nid]
            out.append(
                {
                    "id": nid,
                    "name": n["name"],
                    "type": n["type"],
                    "conns": n["conns"],
                    "file": n["rel"],
                    "score": score,
                    "snippet": self._snippet(n["text"], query),
                    "text": n["text"],
                }
            )
        return out

    @staticmethod
    def _snippet(text, query, width=240):
        t = re.sub(r"\s+", " ", text).strip()
        pos = t.lower().find(query.lower())
        if pos < 0:
            pos = 0
        start = max(0, pos - width // 3)
        snip = t[start:start + width]
        if start > 0:
            snip = "…" + snip
        return snip

    def shortest_path(self, a, b):
        """BFS shortest path between two node ids; None when disconnected."""
        if a == b:
            return [a]
        prev = {a: None}
        queue = [a]
        while queue:
            cur = queue.pop(0)
            for nxt in self.adj[cur]:
                if nxt not in prev:
                    prev[nxt] = cur
                    queue.append(nxt)
        if b not in prev:
            return None
        path = []
        cur = b
        while cur is not None:
            path.append(cur)
            cur = prev[cur]
        return path[::-1]

    def node(self, nid):
        n = self.nodes.get(nid)
        if n is None:
            return None
        return {
            "id": nid,
            "name": n["name"],
            "type": n["type"],
            "file": n["rel"].split("/")[-1],
            "conns": n["conns"],
            "text": n["text"][:8000],
            "neighbours": sorted(self.nodes[x]["name"] for x in self.adj[nid]),
        }

    def people_names(self):
        return [n["name"] for n in self.nodes.values() if n["type"] == "people"]
