"""Excel export of approved findings as work items. Unapproved findings never leave the tool."""
import io

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from .workflow import citations

HEAD = Font(bold=True, color="FFFFFF")
FILL = PatternFill("solid", fgColor="1F4E79")


def _sheet(ws, headers, rows, widths):
    ws.append(headers)
    for c in ws[1]:
        c.font, c.fill = HEAD, FILL
    for r in rows:
        ws.append(r)
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[ws.cell(1, i).column_letter].width = w
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")
    ws.freeze_panes = "A2"


def build(con):
    wb = Workbook()
    items = con.execute("SELECT * FROM findings WHERE status='approved' ORDER BY approved_at").fetchall()
    rows, crow = [], []
    for f in items:
        cits = citations(con, f["id"])
        ref = "; ".join(f"{c['title']} [{c['version_label']} v{c['version_no']}], {c['loc']}" for c in cits)
        rows.append([f"RI-{f['id']:04d}", f["title"], f["requirement_text"], f["effective_date"], f["applicability"],
                     f["impact_area"], f["severity"], ref, f["analyst"], f["reviewer"], f["approved_at"],
                     f["rework_count"], "yes" if f["ai_assisted"] else "no"])
        for c in cits:
            crow.append([f"RI-{f['id']:04d}", c["title"], f"{c['version_label']} v{c['version_no']}", c["loc"],
                         c["quote"], c["source_url"], "yes" if c["correct"] else "no"])
    ws = wb.active
    ws.title = "Work items"
    _sheet(ws, ["Work item ID", "Title", "Requirement (approved interpretation)", "Effective date", "Applicability",
                "Impact area", "Severity", "Citations", "Analyst", "Approver", "Approved (UTC)", "Rework cycles",
                "AI-assisted requirement"],
           rows, [12, 40, 60, 16, 30, 18, 10, 60, 14, 14, 20, 8, 10])
    _sheet(wb.create_sheet("Citations"),
           ["Work item ID", "Source document", "Version", "Location", "Verbatim quote", "Source URL", "Reviewer: correct"],
           crow, [12, 50, 22, 12, 80, 50, 10])
    ids = [f["id"] for f in items] or [-1]
    aud = con.execute(f"SELECT * FROM audit WHERE finding_id IN ({','.join('?' * len(ids))}) ORDER BY id", ids).fetchall()
    _sheet(wb.create_sheet("Audit"), ["Work item ID", "At (UTC)", "User", "Role", "Action", "From", "To", "Detail"],
           [[f"RI-{a['finding_id']:04d}", a["at"], a["user"], a["role"], a["action"], a["from_status"], a["to_status"],
             a["detail"]] for a in aud], [12, 20, 14, 10, 14, 10, 10, 60])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue(), len(items)
