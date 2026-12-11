"""Value metrics: time to approved assessment, citation accuracy, material omissions, rework."""
from datetime import datetime
from statistics import median


def _hours(a, b):
    f = "%Y-%m-%dT%H:%M:%SZ"
    return (datetime.strptime(b, f) - datetime.strptime(a, f)).total_seconds() / 3600


def compute(con):
    by_status = {r[0]: r[1] for r in con.execute("SELECT status, COUNT(*) FROM findings GROUP BY status")}
    approved = con.execute("SELECT created_at, approved_at, rework_count FROM findings WHERE status='approved'").fetchall()
    hrs = [_hours(r["created_at"], r["approved_at"]) for r in approved]
    d = con.execute("""SELECT COUNT(*) n, COALESCE(SUM(citations_total),0) ct, COALESCE(SUM(citations_correct),0) cc,
                              COALESCE(SUM(omission_flag),0) om FROM decisions""").fetchone()
    f = con.execute("""SELECT COUNT(*) n, COALESCE(SUM(rework_count),0) rw,
                              COALESCE(SUM(CASE WHEN rework_count>0 THEN 1 ELSE 0 END),0) fw
                       FROM findings WHERE status IN ('submitted','approved','rejected')""").fetchone()
    return {
        "by_status": by_status,
        "approved": len(approved),
        "median_hours_to_approval": round(median(hrs), 2) if hrs else None,
        "max_hours_to_approval": round(max(hrs), 2) if hrs else None,
        "decisions": d["n"],
        "citations_reviewed": d["ct"],
        "citation_accuracy": round(d["cc"] / d["ct"], 3) if d["ct"] else None,
        "omission_decisions": d["om"],
        "omission_rate": round(d["om"] / d["n"], 3) if d["n"] else None,
        "rework_total": f["rw"],
        "findings_with_rework": f["fw"],
        "rework_rate": round(f["fw"] / f["n"], 3) if f["n"] else None,
    }
