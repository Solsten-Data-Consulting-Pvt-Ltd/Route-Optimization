"""READ-ONLY audit of the geocode_cache collection (local CLI).

The audit itself lives in app/services/cache_audit.py (also run weekly by
POST /internal/cache-audit).

Reads every geocode_cache document once and reports duplicates, stale data and
the data-shape symptoms of the bugs listed in the cache analysis of 8 Dec 2026.
It never writes to Firestore.

    cd Route-Optimization
    python scratch/cache_audit.py                 # project from app.config
    python scratch/cache_audit.py --out audit.json

Uses the same Firestore client (and so the same credentials) as the service.
"""
import argparse
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# app.config requires these; the audit never calls Google or BigQuery.
# FIRESTORE_PROJECT must be set to the real project (dev or prod).
for _name in ("GOOGLE_MAPS_API_KEY", "BQ_PROJECT", "BQ_DATASET", "BQ_TABLE", "BQ_STRUCTURED_TABLE"):
    os.environ.setdefault(_name, "unused-by-audit")

from app.services.cache_audit import audit, review_rows, summary as _summary  # noqa: E402


def _write_review_csv(rows, path):
    import csv
    if not rows:
        return
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print(f"review list ({len(rows)} entries): {path}")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", default=f"cache_audit_{datetime.now():%Y%m%d}.json")
    args = p.parse_args()
    from app.db.clients import get_fs_client
    entries = [(doc.id, doc.to_dict() or {}) for doc in get_fs_client().collection("geocode_cache").stream()]
    report = audit(entries)
    report["review_entries"] = review_rows(report, dict(entries))
    _write_review_csv(report["review_entries"], os.path.splitext(args.out)[0] + "_review.csv")
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2, default=str)
    print(_summary(report))
    print(f"\nfull lists: {args.out}")


if __name__ == "__main__":
    main()
