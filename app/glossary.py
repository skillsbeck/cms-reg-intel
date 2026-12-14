"""Plain-language -> CMS terminology expansion (app/glossary.json).

Transparent and auditable: every expansion is listed on the search page with the phrase that triggered it.
"""
import json
import os
import re
from functools import lru_cache

PATH = os.environ.get("CRIA_GLOSSARY", os.path.join(os.path.dirname(__file__), "glossary.json"))


@lru_cache(maxsize=1)
def _entries():
    data = json.load(open(PATH))["terms"]
    return [(e["term"], e["search"], [re.compile(a, re.I) for a in e["aliases"]]) for e in data]


def expand(q):
    """[{'term', 'search': [...], 'trigger': matched text}] for glossary entries whose aliases match q."""
    out = []
    for term, search, aliases in _entries():
        for rx in aliases:
            m = rx.search(q or "")
            if m:
                out.append({"term": term, "search": search, "trigger": m.group(0)})
                break
    return out


def search_terms(q):
    """Flat, de-duplicated CMS phrases to add to the query."""
    return list(dict.fromkeys(t for e in expand(q) for t in e["search"]))
