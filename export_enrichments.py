"""
export_enrichments.py  —  read-only review export of the enrichment archive

    python export_enrichments.py --format csv --out enrichments.csv
    python export_enrichments.py --format json > enrichments.json

Opens the database read-only, so it is safe while the server runs. The output
contains archive content: keep it out of Git.
"""

import argparse
import csv
import json
import sqlite3
import sys

CSV_COLUMNS = [
    "job_id", "url", "finished_at", "status", "attempts", "primary_category",
    "secondary_categories", "content_type", "topics", "tags", "confidence",
    "key_points", "claims", "recommendations", "entities", "model",
    "prompt_version", "enrichment_version", "last_error", "updated_at",
]


def load(db_path: str) -> list:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT e.*, s.url, s.finished_at
            FROM enrichments e JOIN summaries s ON s.job_id = e.job_id
            ORDER BY e.rowid
            """).fetchall()
    finally:
        conn.close()
    records = []
    for row in rows:
        record = dict(row)
        record["payload"] = json.loads(record["payload"]) if record["payload"] else None
        records.append(record)
    return records


def _csv_row(record: dict) -> dict:
    payload = record["payload"] or {}
    joined = lambda key: "; ".join(payload.get(key, []))
    texts = lambda key: " | ".join(
        f"{p.get('text')} [{p.get('segment')}, {p.get('match')}]" for p in payload.get(key, []))
    row = {k: record.get(k) for k in CSV_COLUMNS if k in record}
    row.update(
        secondary_categories=joined("secondary_categories"), topics=joined("topics"),
        tags=joined("tags"), key_points=texts("key_points"), claims=texts("claims"),
        recommendations=texts("recommendations"),
        entities="; ".join(f"{e.get('name')} ({e.get('type')})" for e in payload.get("entities", [])),
    )
    return row


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", default="reeldigest.db")
    parser.add_argument("--format", choices=("json", "csv"), default="json")
    parser.add_argument("--out", help="output file (default: stdout)")
    args = parser.parse_args(argv)
    records = load(args.db)
    out = open(args.out, "w", newline="", encoding="utf-8") if args.out else sys.stdout
    try:
        if args.format == "json":
            json.dump(records, out, indent=2, ensure_ascii=False)
            out.write("\n")
        else:
            writer = csv.DictWriter(out, fieldnames=CSV_COLUMNS)
            writer.writeheader()
            for record in records:
                writer.writerow(_csv_row(record))
    finally:
        if args.out:
            out.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
