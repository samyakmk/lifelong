import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from math import ceil
from statistics import median
from time import perf_counter
from uuid import uuid4

from psycopg import sql

from baseline.accounts import Signup, create_member
from baseline.db import initialize_postgres
from baseline.demo_reports import synthetic_report
from baseline.lab import import_lab_report, parse_report, publish_lab_report, receive_kit
from baseline.orders import latest_member_order
from baseline.postgres import connect, settings_from_env
from baseline.results import published_reports

ACTOR = "benchmark@example.test"


def new_case(db, index):
    member_id = create_member(
        db, Signup(f"bench-{index}@example.test", "Benchmark Member", uuid4().hex, "establish_baseline", "no"),
        f"benchmark:{index}",
    )
    order_id = latest_member_order(db, member_id)["id"]
    kit_id = f"DEMO-KIT-{index:03d}"
    receive_kit(db, member_id, order_id, kit_id, ACTOR)
    raw = json.dumps(synthetic_report(kit_id, f"DEMO-REPORT-{index:03d}")).encode()
    return member_id, order_id, raw


def measure(settings, operation, *args):
    started = perf_counter()
    with connect(settings) as db:
        operation(db, *args)
    return 1000 * (perf_counter() - started)


def import_panel(db, member_id, order_id, raw):
    import_lab_report(db, member_id, order_id, parse_report(raw), ACTOR)


def read_panel(db, member_id):
    report, = published_reports(db, member_id)
    if len(report["measurements"]) != 1000:
        raise RuntimeError("Published report was incomplete.")


def summarize(samples):
    return {
        "samples": len(samples), "p50_ms": round(median(samples), 1),
        "p95_ms": round(sorted(samples)[ceil(len(samples) * 0.95) - 1], 1),
    }


def run(settings, panels, workers):
    # Only the new, randomly named schema is used for workload data.
    schema = f"lab_benchmark_{uuid4().hex}"
    scoped = {**settings, "options": f"-c search_path={schema}"}
    with connect(settings) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            with connect(scoped) as setup:
                initialize_postgres(setup)
                reader_id, reader_order, raw = new_case(setup, 0)
                import_panel(setup, reader_id, reader_order, raw)
                publish_lab_report(setup, reader_id, reader_order, ACTOR)
                cases = [new_case(setup, index) for index in range(1, panels + 1)]

            with ThreadPoolExecutor(max_workers=workers) as executor:
                imports, reads = [], []
                for case in cases:
                    imports.append(executor.submit(measure, scoped, import_panel, *case))
                    reads.append(executor.submit(measure, scoped, read_panel, reader_id))
                timings = {
                    "workers": workers, "measurements_per_panel": 1000,
                    "imports": summarize([task.result() for task in imports]),
                    "reads": summarize([task.result() for task in reads]),
                }
            with connect(scoped) as db:
                imported = db.execute("SELECT COUNT(*) AS count FROM report_measurements").fetchone()["count"]
                if imported != 1000 * (panels + 1):
                    raise RuntimeError("Unexpected total of stored measurements.")
            return timings
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def main():
    parser = argparse.ArgumentParser(description="Measure concurrent synthetic panel imports and report reads in PostgreSQL.")
    parser.add_argument("--panels", type=int, choices=range(1, 501), default=24, metavar="1–500")
    parser.add_argument("--workers", type=int, choices=range(1, 9), default=6, metavar="1–8")
    args = parser.parse_args()
    print(json.dumps(run(settings_from_env(), args.panels, args.workers), indent=2))


if __name__ == "__main__":
    main()
