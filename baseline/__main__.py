import argparse
import os
import tempfile
from pathlib import Path

from dotenv import dotenv_values

from . import create_app, instance_directory


def main():
    parser = argparse.ArgumentParser(description="Run the local Lifelong website.")
    parser.add_argument("--port", type=int, default=5050)
    parser.add_argument("--fresh", action="store_true", help="Start with a separate empty database.")
    parser.add_argument("--seed", action="store_true", help="Seed the prepared member without starting the server.")
    parser.add_argument("--init-postgres", action="store_true", help="Initialize the hosted database and reference data.")
    options = parser.parse_args()

    if options.init_postgres:
        if options.fresh or options.seed:
            parser.error("--init-postgres cannot be combined with local demo flags.")
        from .db import initialize_postgres
        from .postgres import connect, settings_from_env

        with connect(settings_from_env()) as db:
            initialize_postgres(db)
        print("Initialized Lifelong PostgreSQL database.")
        return

    directory = instance_directory()
    if options.fresh:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = Path(tempfile.mkdtemp(prefix="demo-", dir=directory))
    chat_key = None
    dotenv_settings = {}
    if not options.seed:
        dotenv_path = Path(__file__).resolve().parent.parent / ".env"
        dotenv_settings = dotenv_values(dotenv_path, interpolate=False)
        chat_key = os.environ.get("CHATGPT_API_KEY") or dotenv_settings.get("CHATGPT_API_KEY")
    app = create_app(directory, chat_api_key=chat_key, staff_google_settings=dotenv_settings)
    if app.config["DEPLOYMENT"] != "local":
        parser.error("Run hosted deployments with Gunicorn.")
    print(f"Lifelong database: {app.config['DATABASE']}", flush=True)
    if options.seed:
        from .db import get_db
        from .seed import seed_prepared_member

        with app.app_context():
            member_id = seed_prepared_member(get_db())
        print(f"Prepared case: /staff/members/{member_id}")
        return
    app.run(host="127.0.0.1", port=options.port, debug=False, load_dotenv=False)


if __name__ == "__main__":
    main()
