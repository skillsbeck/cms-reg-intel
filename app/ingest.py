"""Fetch, version and index official CMS documents.

Usage:
    python -m app.ingest                       # ingest inventory.json
    python -m app.ingest --inventory other.json
"""
import argparse
import hashlib
import io
import json
import os
import sys
import urllib.request
import zipfile
from urllib.parse import urlparse

from . import embed, extract
from .db import DATA_DIR, connect, now

ALLOWED_HOSTS = {"www.cms.gov", "cms.gov"}
FAMILIES = {"rate_notice", "model_software", "hpms_memo", "manual_radv"}
STATUSES = {"advance", "final", "memo", "draft", "guidance"}
CACHE = os.path.join(DATA_DIR, "files")
DOWNLOADS = os.path.join(DATA_DIR, "downloads")  # raw downloads, reused on re-runs unless --refresh


class IngestError(ValueError):
    pass


def check_source(url):
    u = urlparse(url)
    if u.scheme != "https" or u.hostname not in ALLOWED_HOSTS:
        raise IngestError(f"Rejected source (official cms.gov HTTPS only): {url}")


def fetch(url):
    check_source(url)
    req = urllib.request.Request(url, headers={"User-Agent": "cms-reg-intel-prototype/0.1"})
    with urllib.request.urlopen(req, timeout=120) as r:
        final = r.geturl()
        check_source(final)  # redirects must stay on cms.gov too
        return r.read()


def fetch_cached(url, refresh=False):
    """Download once to data/downloads; weekly HPMS zips hold many memos and are large."""
    os.makedirs(DOWNLOADS, exist_ok=True)
    path = os.path.join(DOWNLOADS, hashlib.sha256(url.encode()).hexdigest()[:24])
    if not refresh and os.path.exists(path):
        with open(path, "rb") as f:
            return f.read()
    data = fetch(url)
    with open(path + ".part", "wb") as f:
        f.write(data)
    os.replace(path + ".part", path)
    return data


def open_member(blob, member_path):
    """member_path 'a.zip!b.docx' walks nested zips."""
    for part in member_path.split("!"):
        blob = zipfile.ZipFile(io.BytesIO(blob)).read(part)
    return blob


def ingest_bytes(con, item, raw):
    """Add one document version. Returns (doc_id, action) where action is 'new' | 'unchanged' | 'new_version'."""
    for k in ("series", "family", "title", "version_label", "issued_status", "source_url"):
        if not item.get(k):
            raise IngestError(f"inventory item missing '{k}': {item.get('title')}")
    check_source(item["source_url"])
    if item["family"] not in FAMILIES:
        raise IngestError(f"unknown family {item['family']}")
    if item["issued_status"] not in STATUSES:
        raise IngestError(f"unknown issued_status {item['issued_status']}")

    data = open_member(raw, item["member_path"]) if item.get("member_path") else raw
    name = (item.get("member_path") or item["source_url"]).lower()
    try:
        ftype = extract.sniff_type(data, name)
    except ValueError as e:
        raise IngestError(str(e))
    published = item.get("published_date")
    if ftype == "html":
        # Version HTML on its extracted text, so site-template/navigation changes do not create new versions.
        chunks, last_mod = extract.html_passages(data)
        published = published or last_mod
        sha = hashlib.sha256("\n".join(t for _, _, t in chunks).encode()).hexdigest()
    else:
        sha = hashlib.sha256(data).hexdigest()

    prior = con.execute(
        "SELECT * FROM documents WHERE series=? AND version_label=? ORDER BY version_no DESC LIMIT 1",
        (item["series"], item["version_label"]),
    ).fetchone()
    if prior and prior["sha256"] == sha:
        # same file: keep it, but take metadata (title, dates, status) from the inventory, which may have been corrected
        con.execute("UPDATE documents SET title=?, payment_year=?, issued_status=?, published_date=?, family=? WHERE id=?",
                    (item["title"], item.get("payment_year"), item["issued_status"], published, item["family"], prior["id"]))
        recompute_supersession(con, item["series"])
        con.commit()
        return prior["id"], "unchanged"
    version_no = prior["version_no"] + 1 if prior else 1

    os.makedirs(CACHE, exist_ok=True)
    local = os.path.join(CACHE, f"{sha[:16]}.{ftype}")
    with open(local, "wb") as f:
        f.write(data)

    if ftype == "pdf":
        chunks = list(extract.pdf_passages(local))
        pages = extract.pdf_page_count(local)
    elif ftype == "html":
        pages = None
    elif ftype == "doc":
        chunks = list(extract.doc_passages(local))
        pages = None
    else:
        chunks = list(extract.docx_passages(local))
        pages = None
    if not chunks:
        raise IngestError(f"no text extracted from {item['title']}")

    cur = con.execute(
        """INSERT INTO documents(series, family, payment_year, title, version_label, version_no, issued_status,
               source_url, member_path, published_date, sha256, local_path, file_type, page_count, ingested_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (item["series"], item["family"], item.get("payment_year"), item["title"], item["version_label"], version_no,
         item["issued_status"], item["source_url"], item.get("member_path"), published, sha, local,
         ftype, pages, now()),
    )
    doc_id = cur.lastrowid
    for page, loc, text in chunks:
        pid = con.execute("INSERT INTO passages(doc_id, page, loc, text) VALUES (?,?,?,?)",
                          (doc_id, page, loc, text)).lastrowid
        con.execute("INSERT INTO passages_fts(rowid, text) VALUES (?,?)", (pid, text))
    recompute_supersession(con, item["series"])
    con.commit()
    embed.embed_passages(con, doc_id)  # no-op if the embedding model is unavailable; backfill with `python -m app.embed`
    return doc_id, ("new_version" if prior else "new")


def recompute_supersession(con, series):
    """Latest document in a series (published_date, then version_no, then id) supersedes all others."""
    rows = con.execute(
        "SELECT id FROM documents WHERE series=? ORDER BY COALESCE(published_date,''), version_no, id", (series,)
    ).fetchall()
    if not rows:
        return
    latest = rows[-1]["id"]
    con.execute("UPDATE documents SET superseded_by=NULL WHERE id=?", (latest,))
    con.execute("UPDATE documents SET superseded_by=? WHERE series=? AND id<>?", (latest, series, latest))


def ingest_item(con, item):
    return ingest_bytes(con, item, fetch(item["source_url"]))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--inventory", default=os.path.join(os.path.dirname(os.path.dirname(__file__)), "inventory.json"))
    ap.add_argument("--refresh", action="store_true", help="download every source again (default: reuse data/downloads)")
    args = ap.parse_args(argv)
    con = connect()
    items = json.load(open(args.inventory))["documents"]
    failed = 0
    last_url, raw = None, None
    for item in items:
        try:
            url = item["source_url"]
            if url != last_url:  # inventory keeps members of one zip together; hold one download in memory
                raw, last_url = fetch_cached(url, args.refresh), url
            doc_id, action = ingest_bytes(con, item, raw)
            n = con.execute("SELECT COUNT(*) FROM passages WHERE doc_id=?", (doc_id,)).fetchone()[0]
            print(f"[{action:11}] #{doc_id:<3} {n:4} passages  {item['title'][:80]}")
        except Exception as e:  # keep going; report at the end
            failed += 1
            print(f"[FAILED     ] {item.get('title')}: {e}", file=sys.stderr)
    print(f"done: {len(items) - failed} ok, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
