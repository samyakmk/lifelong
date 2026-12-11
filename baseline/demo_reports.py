import argparse
import json
from pathlib import Path

from .fulfillment import fixture
from .lab import MAX_MEASUREMENTS, parse_report


def synthetic_report(kit_id, lab_report_id, count=MAX_MEASUREMENTS):
    if not 1 <= count <= MAX_MEASUREMENTS:
        raise ValueError(f"Use between 1 and {MAX_MEASUREMENTS} measurements.")
    sample = fixture("sample-report.json")["measurements"]
    rows = [{"reference_low": None, "reference_high": None, **row} for row in sample[:count]]
    for index in range(len(rows) + 1, count + 1):
        rows.append({
            "code": f"synthetic_{index:04d}", "name": f"Synthetic marker {index:04d}", "group": "Synthetic markers",
            "value": (index % 50) + 0.5, "unit": "demo units", "reference_low": 10, "reference_high": 40,
        })
    return {
        "schema_version": 1, "synthetic": True, "kit_id": kit_id, "lab_report_id": lab_report_id, "measurements": rows,
    }


def main():
    parser = argparse.ArgumentParser(description="Write a synthetic lab report for a demo kit.")
    parser.add_argument("output", type=Path)
    parser.add_argument("--kit", required=True)
    parser.add_argument("--report-id", required=True)
    parser.add_argument("--measurements", type=int, choices=range(1, MAX_MEASUREMENTS + 1), metavar="1–1000", default=MAX_MEASUREMENTS)
    args = parser.parse_args()
    report = synthetic_report(args.kit, args.report_id, args.measurements)
    raw = json.dumps(report, indent=2) + "\n"
    parse_report(raw.encode())
    with args.output.open("x", encoding="utf-8") as output:
        output.write(raw)
    print(f"Wrote {args.measurements} synthetic measurements to {args.output}")


if __name__ == "__main__":
    main()
