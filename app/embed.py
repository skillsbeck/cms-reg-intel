"""Local semantic embeddings for paraphrased questions.

Runs fully on this machine (fastembed / ONNX, no API calls). The model is downloaded once from Hugging Face into
data/models and cached. If the model or package is unavailable, search falls back to keyword-only and says so.
NumPy and fastembed are imported only when the model loads, so ingest, keyword search and the review workflow run
on machines where those packages are missing or blocked.

    python -m app.embed            # embed any passages that have no vector yet (backfill)
"""
import os
import sys
import threading

from . import extract
from .db import DATA_DIR, connect

MODEL_NAME = os.environ.get("CRIA_EMBED_MODEL", "BAAI/bge-small-en-v1.5")
MODEL_DIR = os.environ.get("CRIA_MODEL_DIR", os.path.join(DATA_DIR, "models"))
WINDOW_CHARS = 500  # passages are embedded as short sentence windows; a passage scores as its best window
MODEL_KEY = f"{MODEL_NAME}#win{WINDOW_CHARS}"

SCHEMA = """
CREATE TABLE IF NOT EXISTS embeddings (
    passage_id INTEGER NOT NULL REFERENCES passages(id),
    model      TEXT NOT NULL,              -- model name + windowing scheme
    win        INTEGER NOT NULL,           -- window number within the passage
    dim        INTEGER NOT NULL,
    vec        BLOB NOT NULL,              -- float32, L2-normalised
    PRIMARY KEY (passage_id, model, win)
);
"""

_lock = threading.Lock()
_model = None
_model_error = None
_matrix = {}  # cache key -> (ids ndarray, matrix ndarray)
np = None  # numpy, imported by get_model(); every use below runs only after the model has loaded


def get_model():
    """The embedding model, or None (with status() explaining why)."""
    global _model, _model_error, np
    with _lock:
        if _model is None and _model_error is None:
            try:
                import numpy
                from fastembed import TextEmbedding

                np = numpy
                _model = TextEmbedding(MODEL_NAME, cache_dir=MODEL_DIR, threads=os.cpu_count())
            except Exception as e:  # package missing or blocked, no network on first run, bad model name
                lines = [ln.strip() for ln in str(e).strip().splitlines() if ln.strip()]
                _model_error = f"{type(e).__name__}: {(lines[-1] if lines else '')[:300]}"
        return _model


def status():
    return {"model": MODEL_NAME, "available": get_model() is not None, "error": _model_error}


def _norm(m):
    m = np.asarray(m, dtype=np.float32)
    n = np.linalg.norm(m, axis=-1, keepdims=True)
    return m / np.where(n == 0, 1, n)


def windows(text, max_chars=WINDOW_CHARS):
    """Consecutive sentence groups of up to ~max_chars, covering the whole passage."""
    out, cur = [], ""
    for sent in extract.sentences(text) or [text]:
        if cur and len(cur) + len(sent) + 1 > max_chars:
            out.append(cur)
            cur = sent
        else:
            cur = f"{cur} {sent}".strip()
    if cur:
        out.append(cur)
    return out or [text]


def embed_passages(con, doc_id=None, batch=64, progress=False):
    """Embed passages that have no vectors for the current model. Returns the number of passages embedded."""
    m = get_model()
    if m is None:
        return 0
    con.executescript(SCHEMA)
    sql = """SELECT p.id, p.text FROM passages p
             WHERE NOT EXISTS (SELECT 1 FROM embeddings e WHERE e.passage_id = p.id AND e.model = ?)""" + (
        " AND p.doc_id = ?" if doc_id else "")
    rows = con.execute(sql, (MODEL_KEY, doc_id) if doc_id else (MODEL_KEY,)).fetchall()
    step = max(1, batch // 4)  # ~4 windows per passage
    for i in range(0, len(rows), step):
        chunk = rows[i:i + step]
        items = [(r["id"], w, t) for r in chunk for w, t in enumerate(windows(r["text"]))]
        vecs = _norm(list(m.passage_embed([t for _, _, t in items])))
        con.executemany("INSERT OR REPLACE INTO embeddings(passage_id, model, win, dim, vec) VALUES (?,?,?,?,?)",
                        [(pid, MODEL_KEY, w, vecs.shape[1], v.tobytes()) for (pid, w, _), v in zip(items, vecs)])
        con.commit()  # per batch, so an interrupted backfill resumes where it stopped
        if progress:
            print(f"  {min(i + step, len(rows))}/{len(rows)}", file=sys.stderr, flush=True)
    _matrix.clear()
    return len(rows)


def _load(con):
    con.executescript(SCHEMA)
    key = tuple(con.execute("SELECT COUNT(*), COALESCE(MAX(passage_id),0) FROM embeddings WHERE model=?",
                            (MODEL_KEY,)).fetchone())
    if key not in _matrix:
        rows = con.execute("SELECT passage_id, vec FROM embeddings WHERE model=? ORDER BY passage_id, win",
                           (MODEL_KEY,)).fetchall()
        ids = np.array([r[0] for r in rows], dtype=np.int64)
        mat = np.vstack([np.frombuffer(r[1], dtype=np.float32) for r in rows]) if rows else np.zeros((0, 1), np.float32)
        _matrix.clear()
        _matrix[key] = (ids, mat)
    return _matrix[key]


def query_vec(q):
    m = get_model()
    return None if m is None else _norm(list(m.query_embed(q)))[0]


def rank(con, q, allowed_ids=None, limit=50):
    """[(passage_id, cosine)] best first, restricted to allowed_ids when given. [] if no model or no vectors."""
    qv = query_vec(q)
    if qv is None:
        return []
    ids, mat = _load(con)
    if not len(ids):
        return []
    if allowed_ids is not None:
        mask = np.isin(ids, np.fromiter(allowed_ids, dtype=np.int64))
        ids, mat = ids[mask], mat[mask]
        if not len(ids):
            return []
    scores = mat @ qv
    best = {}  # passage score = its best-matching window
    for pid, sc in zip(ids.tolist(), scores.tolist()):
        if sc > best.get(pid, -2.0):
            best[pid] = sc
    return sorted(best.items(), key=lambda x: -x[1])[:limit]


def sentence_scores(sentences, q):
    """Cosine similarity of each sentence to the query, or None without a model."""
    m = get_model()
    if m is None or not sentences:
        return None
    return list(_norm(list(m.passage_embed(sentences))) @ query_vec(q))


def main():
    con = connect()
    if get_model() is None:
        print(f"embedding model unavailable: {_model_error}", file=sys.stderr)
        return 1
    n = embed_passages(con, progress=True)
    con.execute("DELETE FROM embeddings WHERE model<>?", (MODEL_KEY,))  # drop vectors from older models/schemes
    con.commit()
    total = con.execute("SELECT COUNT(DISTINCT passage_id) FROM embeddings WHERE model=?", (MODEL_KEY,)).fetchone()[0]
    print(f"embedded {n} new passages; {total} passages total for {MODEL_KEY}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
