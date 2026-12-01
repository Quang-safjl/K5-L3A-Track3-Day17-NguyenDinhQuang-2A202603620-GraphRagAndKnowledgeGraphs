"""Part 6 — GraphRAG: answer by walking the knowledge graph, not by ranking chunks.

    seeds     entities/symbols named in the question  +  pages BM25 likes best
    expand    breadth-first walk up to `hops`, skipping structural edges and hub nodes
    textualize  typed facts  "head -[REL]-> tail  (source; evidence)"  + best chunk per reached page

Global/community summaries (Edge et al., 2024) are a stretch goal; this is the *local* variant.

    python -m kb.graph_rag "Can I use the 3D view together with map mode?"
    python -m kb.graph_rag --related "map mode"
"""
from __future__ import annotations

import argparse
import re
from collections import deque
from functools import lru_cache

from . import llm
from .flat_rag import generate
from .graph_build import canon, load
from .retriever import get_retriever, tokenize

SKIP_RELATIONS = {"IN_SECTION", "NEXT", "MEMBER_OF"}   # structural: they connect everything to everything
HUB_DEGREE = 40                                        # do not expand *through* nodes busier than this
MAX_FACTS = 40
MAX_PAGES = 6
# Product names occur in almost every question; seeding on them would pull in the whole graph.
STOP_LABELS = {"nexus", "graph nexus", "chart", "charts", "timeline", "nexus timeline", "graph", "node", "nodes",
               "link", "links", "page", "data"}


def _norm(text: str) -> str:
    """Lower-case, keep letters/digits/dots, single spaces, no sentence-final dots."""
    text = re.sub(r"[^a-z0-9.]+", " ", text.lower())
    return re.sub(r"\.(?=\s|$)", "", text).strip()


@lru_cache(maxsize=1)
def graph():
    return load()


def _label(g, n: str) -> str:
    return g.nodes[n].get("label", n)


# --------------------------------------------------------------------------- seeds
def seeds(question: str, g=None, k_pages: int = 3) -> list[str]:
    """Return seed node ids for the question, most specific first, no duplicates:
      1. every Symbol / Entity node whose canonical label occurs in the question
         (match whole words; for single-word labels require length >= 4 to avoid noise),
      2. the pages of the top-`k_pages` BM25 chunks for the question ("page:<slug>").
    """
    g = g or graph()
    by_label: dict[str, list[str]] = {}
    for n, d in g.nodes(data=True):
        if d.get("type") in ("Page", "Section", "Object"):
            continue
        lab = _norm(canon(d.get("label", "")))
        if not lab or lab in STOP_LABELS or (" " not in lab and len(lab) < 4):
            continue
        by_label.setdefault(lab, []).append(n)
    q = f" {_norm(question)} "
    out: list[str] = []
    for lab in sorted(by_label, key=len, reverse=True):          # longest first: "map mode" before "mode"
        if f" {lab} " in q:
            out += sorted(by_label[lab])
            q = q.replace(f" {lab} ", " " + " " * len(lab) + " ")  # consume the words
    for c in get_retriever().search(question, k_pages):
        out.append(f"page:{c['slug']}")
    return [n for n in dict.fromkeys(out) if n in g]


# --------------------------------------------------------------------------- expand
def expand(g, start: list[str], hops: int = 2) -> tuple[set[str], list[tuple]]:
    """Breadth-first walk from the seeds over edges in BOTH directions (g.out_edges and
    g.in_edges), up to `hops` steps. Ignore edges whose relation is in SKIP_RELATIONS.
    A node with total degree > HUB_DEGREE may be reached but is not expanded further
    (seeds are always expanded). Returns (visited nodes, list of traversed edges as
    (u, v, data) tuples, each edge once)."""
    seed_set = {s for s in start if s in g}
    visited = set(seed_set)
    seen: set = set()
    edges: list[tuple] = []
    frontier = deque((s, 0) for s in start if s in g)
    while frontier:
        n, depth = frontier.popleft()
        if depth >= hops:
            continue
        if n not in seed_set and g.degree(n) > HUB_DEGREE:
            continue                                   # reached, but do not walk through a hub
        for u, v, k, d in list(g.out_edges(n, keys=True, data=True)) + list(g.in_edges(n, keys=True, data=True)):
            if d.get("relation") in SKIP_RELATIONS:
                continue
            if (u, v, k) not in seen:
                seen.add((u, v, k))
                edges.append((u, v, d))
            other = v if u == n else u
            if other not in visited:
                visited.add(other)
                frontier.append((other, depth + 1))
    return visited, edges


# --------------------------------------------------------------------------- textualize
def _edge_score(d: dict, question_tokens: set[str], g, u, v) -> float:
    """Prefer semantic (llm) edges and edges whose endpoints share words with the question."""
    words = set(tokenize(_label(g, u) + " " + _label(g, v)))
    return {"llm": 3.0, "derived": 1.0}.get(d.get("layer"), 0.5) + len(words & question_tokens)


def textualize(g, question: str, nodes: set[str], edges: list[tuple]) -> tuple[str, list[str]]:
    """Turn the subgraph into LLM context. Returns (context text, page slugs used).

    * Facts: keep llm-layer and RELATED/LINKS_TO/MENTIONS edges, rank them with _edge_score,
      keep the top MAX_FACTS, one line each:
          Chart.layout -[REQUIRES]-> chart.load   [graph-nexus-api-chart-layout] "evidence..."
      (llm edges carry an evidence quote; other edges just the source slug).
    * Passages: for the reached pages (page:<slug> nodes), rank them by how many kept facts
      cite them, keep MAX_PAGES, and add the best BM25 chunk *from that page* for the question.
      Format passages as "[slug] text" so generate() can cite them.
    """
    qt = set(tokenize(question))
    keep = [(u, v, d) for u, v, d in edges
            if d.get("layer") == "llm" or d.get("relation") in ("RELATED", "LINKS_TO", "MENTIONS")]
    keep.sort(key=lambda e: -_edge_score(e[2], qt, g, e[0], e[1]))
    facts = keep[:MAX_FACTS]

    lines, cites = [], {}
    for u, v, d in facts:
        src = d.get("source", "")
        pages_here = [x[5:] for x in (u, v) if x.startswith("page:")]
        if src and f"page:{src}" in g:
            pages_here.append(src)
        tag = src if f"page:{src}" in g else (", ".join(dict.fromkeys(pages_here)) or src)
        line = f"{_label(g, u)} -[{d['relation']}]-> {_label(g, v)}   [{tag}]"
        if d.get("evidence"):
            line += f' "{d["evidence"]}"'
        lines.append(line)
        for p in dict.fromkeys(pages_here):
            cites[p] = cites.get(p, 0) + 1

    # best BM25 chunk of each page for this question
    r = get_retriever()
    scores = r.bm25.scores(tokenize(question))
    best: dict[str, int] = {}
    for i, c in enumerate(r.chunks):
        if c["slug"] not in best or scores[i] > scores[best[c["slug"]]]:
            best[c["slug"]] = i
    reached = [n[5:] for n in nodes if n.startswith("page:") and n[5:] in best]
    reached.sort(key=lambda s: (-cites.get(s, 0), -scores[best[s]], s))
    top = reached[:MAX_PAGES]
    passages = [f"[{s}] {r.chunks[best[s]]['text']}" for s in top]

    context = "Facts from the knowledge graph:\n" + ("\n".join(lines) or "(none)") \
              + "\n\nPassages:\n" + "\n\n".join(passages)
    # Report only the pages whose passages were attached (same budget as flat top-6), so gold-page
    # recall stays comparable across systems; fact lines may still cite other slugs.
    return context, top


# --------------------------------------------------------------------------- answer
def answer(question: str, hops: int = 2, hybrid: bool = False) -> dict:
    """GraphRAG answer. hybrid=True also appends the flat-RAG top-4 chunks (graph + text)."""
    g = graph()
    start = seeds(question, g)
    nodes, edges = expand(g, start, hops)
    context, pages = textualize(g, question, nodes, edges)
    if hybrid:
        extra = [c for c in get_retriever().search(question, 4) if c["slug"] not in pages]
        context += "\n\n" + "\n\n".join(f"[{c['slug']}] {c['text']}" for c in extra)
        pages += list(dict.fromkeys(c["slug"] for c in extra))
    return {"answer": generate(question, context), "pages": pages, "seeds": start[:10],
            "subgraph": {"nodes": len(nodes), "edges": len(edges)},
            "context_tokens": llm.approx_tokens(context)}


def related(entity: str, g=None) -> list[str]:
    """Every semantic (llm-layer) edge touching an entity, for exploration in class."""
    g = g or graph()
    key = canon(entity)
    nodes = [n for n, d in g.nodes(data=True) if canon(d.get("label", "")) == key]
    out = []
    for n in nodes:
        for u, v, d in list(g.out_edges(n, data=True)) + list(g.in_edges(n, data=True)):
            if d.get("layer") == "llm":
                out.append(f"{_label(g, u)} -[{d['relation']}]-> {_label(g, v)}  [{d['source']}]")
    return sorted(set(out))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("question", nargs="*")
    ap.add_argument("--related")
    ap.add_argument("--hybrid", action="store_true")
    args = ap.parse_args()
    if args.related:
        print("\n".join(related(args.related)) or "(no semantic edges: did you build with the LLM layer?)")
    else:
        q = " ".join(args.question) or "Can I use the 3D view together with map mode?"
        out = answer(q, hybrid=args.hybrid)
        print(out["answer"], "\n\npages:", ", ".join(out["pages"]))
        print("seeds:", out["seeds"], "| subgraph:", out["subgraph"])
