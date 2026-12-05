"""Incident knowledge base: store past incidents, retrieve similar ones (signature match + TF-IDF cosine)
and learn which runbook worked for which fault signature."""
from __future__ import annotations

import math
import re
from collections import Counter

_TOKEN = re.compile(r"[a-z0-9_]+")


def tokens(text: str) -> list[str]:
    return [t for t in _TOKEN.findall((text or "").lower()) if len(t) > 1]


def make_signature(svc: str, fault: str, metrics: list[str]) -> str:
    return f"svc={svc} fault={fault} metrics={'+'.join(sorted(set(metrics)))}"


def parse_signature(sig: str) -> dict:
    out = {}
    for part in (sig or "").split():
        if "=" in part:
            k, v = part.split("=", 1)
            out[k] = v
    return out


def _doc(row: dict) -> str:
    return " ".join(str(row.get(k, "")) for k in ("signature", "title", "root_cause", "resolution"))


def tfidf_rank(query: str, docs: list[str]) -> list[float]:
    toks = [Counter(tokens(d)) for d in docs]
    n = len(docs)
    df: Counter = Counter()
    for t in toks:
        df.update(set(t))
    idf = {w: math.log((1 + n) / (1 + c)) + 1 for w, c in df.items()}

    def vec(c: Counter) -> dict[str, float]:
        return {w: f * idf.get(w, math.log(1 + n) + 1) for w, f in c.items()}

    q = vec(Counter(tokens(query)))
    qn = math.sqrt(sum(v * v for v in q.values())) or 1.0
    scores = []
    for c in toks:
        v = vec(c)
        dot = sum(q[w] * v.get(w, 0.0) for w in q)
        vn = math.sqrt(sum(x * x for x in v.values())) or 1.0
        scores.append(dot / (qn * vn))
    return scores


class KnowledgeBase:
    def __init__(self, db):
        self.db = db

    def add(self, signature: str, title: str, root_cause: str, resolution: str, outcome: str) -> int:
        return self.db.add_kb(signature, title, root_cause, resolution, outcome)

    def similar(self, query: str, signature: str | None = None, k: int = 3, min_score: float = 0.1) -> list[dict]:
        rows = self.db.list_kb()
        if not rows:
            return []
        scores = tfidf_rank(query + " " + (signature or ""), [_doc(r) for r in rows])
        sig = parse_signature(signature or "")
        out = []
        for r, s in zip(rows, scores):
            rs = parse_signature(r.get("signature", ""))
            if sig and rs.get("fault") == sig.get("fault") and sig.get("fault") not in (None, "unknown"):
                s += 0.3
            if sig and rs.get("svc") == sig.get("svc"):
                s += 0.1
            if s >= min_score:
                out.append({**r, "score": round(s, 3)})
        out.sort(key=lambda r: (-r["score"], -r["id"]))
        return out[:k]

    def runbook_stats(self, fault: str, svc: str | None = None) -> dict[str, dict]:
        """resolution kind -> {success, fail, rate} learned from past outcomes for this fault."""
        stats: dict[str, dict] = {}
        for r in self.db.list_kb():
            rs = parse_signature(r.get("signature", ""))
            if rs.get("fault") != fault:
                continue
            for step in (r.get("resolution") or "").split(";"):
                step = step.strip()
                if not step:
                    continue
                kind = step.split()[0]
                ok = "succeeded" in step or (r.get("outcome") == "success" and "failed" not in step)
                s = stats.setdefault(kind, {"success": 0, "fail": 0})
                s["success" if ok else "fail"] += 1
        for s in stats.values():
            s["rate"] = round((s["success"] + 1) / (s["success"] + s["fail"] + 2), 3)  # Laplace smoothing
        return stats

    def rank_runbooks(self, fault: str, candidates: list[str]) -> list[str]:
        """Reorder candidate action kinds using learned success rates (stable for ties/no data)."""
        stats = self.runbook_stats(fault)
        if not stats:
            return candidates
        prior = {c: 1.0 - i * 0.05 for i, c in enumerate(candidates)}  # catalogue order as weak prior
        return sorted(candidates, key=lambda c: -(stats.get(c, {}).get("rate", 0.5) * prior[c]))
