# CMS Regulatory Intelligence Assistant (prototype)

Risk Adjustment Analytics and Compliance. A local web app that searches a curated, versioned collection of official
CMS documents and turns cited evidence into compliance-approved work items. The scope and acceptance tests are in
`spec.json`.

## Run
```
pip install -r requirements.txt
python -m app.ingest                 # fetch + index the sources in inventory.json (cms.gov only)
uvicorn app.main:app --port 8000     # open http://localhost:8000
python -m pytest -q tests            # acceptance tests (run on a temp copy of the database)
```

## Workflow
1. **Search** (analyst): BM25 keyword search over page-level passages. Filter by payment year, document type and
   status. Superseded versions are hidden by default. Every result shows the document, version, page, a rule-based
   effective date (with how it was derived), and applicability tags.
2. **Draft finding**: pick passages. The evidence summary is built only from verbatim sentences, each with a document,
   version and page citation. Analysts can trim or remove quotes. Any quote that isn't verbatim in its passage is
   rejected. The *Requirement* field holds the analyst's interpretation, kept apart from the quotes.
3. **Compliance review** (reviewer): mark each citation correct or incorrect, flag material omissions, then approve
   or reject. A rejection needs a reason. Reviewers can't decide on findings they drafted, and a finding with an
   incorrect citation or an omission can't be approved.
4. **Export**: `/export.xlsx` holds approved findings only (Work items, Citations and Audit sheets).
5. **Metrics**: median hours from draft to approval, citation accuracy, material-omission rate and rework cycles.

## Sources and versioning
- `inventory.json` is the seed list: PY2026 and PY2027 Advance Notices and Rate Announcements, the CMS-HCC V28 model
  software descriptions (PY2026 midyear/final, PY2027 initial) and four HPMS risk adjustment memos. Replace it with
  the team's official inventory.
- Supported formats: PDF (cited by page), DOCX (cited by paragraph range) and HTML pages (cited by section, e.g.
  `sec. 2: Related Links`). The file type comes from the content, not the URL. HTML text is taken from the page's
  `<main>` element, with scripts, navigation, header, footer and hidden elements left out. An HTML page with no
  `published_date` takes its "Page Last Modified" date. HTML is versioned on its extracted text, so template or menu
  changes don't create a new version. Cached pages are served with a `sandbox` CSP, so scripts never run.
- Only `https://www.cms.gov` URLs are accepted, including after redirects. Files inside zips are addressed as
  `member_path`, with nested zips joined by `!`.
- `series` groups the versions of one publication line, and the latest publication in a series supersedes the rest.
  Re-ingesting a `(series, version_label)` with changed bytes adds version N+1 and keeps the old one. Every file is
  stored with its SHA-256.

## Limits (prototype)
- Keyword search, not semantic: questions worded differently from the source text can miss.
- Effective dates and applicability come from regex rules and always need verifying.
- Sign-in is a name and role with no password; don't expose the app beyond localhost.
- No PHI, no LLM-generated text, no automatic implementation.
- Most CMS risk adjustment HTML pages are link indexes with little prose; the key guidance is in the linked files.

## Layout
`app/ingest.py` fetch/version/index · `app/extract.py` chunking, dates, tags · `app/search.py` retrieval ·
`app/workflow.py` lifecycle rules · `app/metrics.py` · `app/export.py` · `app/main.py` routes · `tests/`
