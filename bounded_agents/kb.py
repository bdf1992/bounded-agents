"""Knowledge-base retrieval: BM25 over markdown articles, no dependencies.

Each article has front matter with an `id` and `title`. Results carry the id
so drafted replies can cite exactly what they used.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path

TOKEN = re.compile(r"[a-z0-9]+")
STOP = set("a an the and or to of in on for is it my i we you your our be can with at as by this that do does not".split())


def stem(t: str) -> str:
    """Tiny suffix stripper: refunds/refund, charged/charge, leaking/leak."""
    for suf in ("ing", "ed", "es", "s"):
        if len(t) > len(suf) + 2 and t.endswith(suf):
            return t[: -len(suf)]
    return t


def tokens(text: str) -> list[str]:
    return [stem(t) for t in TOKEN.findall(text.lower()) if t not in STOP]


@dataclass
class Article:
    id: str
    title: str
    body: str


@dataclass
class Hit:
    id: str
    title: str
    score: float
    snippet: str


class KnowledgeBase:
    def __init__(self, articles: list[Article], k1: float = 1.4, b: float = 0.75):
        self.articles = articles
        self.k1, self.b = k1, b
        self.docs = [tokens(a.title + " " + a.title + " " + a.body) for a in articles]
        self.avgdl = sum(map(len, self.docs)) / max(len(self.docs), 1)
        df: dict[str, int] = {}
        for d in self.docs:
            for t in set(d):
                df[t] = df.get(t, 0) + 1
        n = len(self.docs)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}

    @classmethod
    def load(cls, folder: Path) -> "KnowledgeBase":
        arts = []
        for p in sorted(folder.glob("*.md")):
            raw = p.read_text(encoding="utf-8")
            meta, body = {}, raw
            if raw.startswith("---"):
                _, head, body = raw.split("---", 2)
                for line in head.strip().splitlines():
                    k, _, v = line.partition(":")
                    meta[k.strip()] = v.strip()
            arts.append(Article(meta.get("id", p.stem), meta.get("title", p.stem), body.strip()))
        return cls(arts)

    def search(self, query: str, k: int = 3, min_score: float = 0.5) -> list[Hit]:
        q = tokens(query)
        scored = []
        for art, doc in zip(self.articles, self.docs):
            tf: dict[str, int] = {}
            for t in doc:
                tf[t] = tf.get(t, 0) + 1
            s = 0.0
            for t in q:
                if t in tf:
                    f = tf[t]
                    s += self.idf[t] * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * len(doc) / self.avgdl))
            if s >= min_score:
                first = art.body.split("\n\n")[0]
                scored.append(Hit(art.id, art.title, round(s, 3), first[:240]))
        scored.sort(key=lambda h: h.score, reverse=True)
        # Keep only hits close to the best one, so weak matches aren't cited.
        if scored:
            top = scored[0].score
            scored = [h for h in scored if h.score >= 0.6 * top]
        return scored[:k]

    def get(self, article_id: str) -> Article | None:
        return next((a for a in self.articles if a.id == article_id), None)
