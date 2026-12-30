"""Explicit local development or the production WSGI server."""

import argparse
import os
import sys
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--dev", action="store_true", help="Isolated loopback-only shop with test networks"
    )
    parser.add_argument(
        "--faucet",
        action="store_true",
        help="Use Signet and Stagenet with public test nodes in local development",
    )
    args = parser.parse_args()
    if args.faucet and not args.dev:
        parser.error("--faucet requires --dev")
    if args.dev:
        from app import create_app

        app = create_app(development=True, faucet=args.faucet)
        app.run(host="127.0.0.1", port=app.config["PORT"], debug=False, use_reloader=False)
    else:
        os.chdir(Path(__file__).resolve().parent)
        os.execv(
            sys.executable,
            [sys.executable, "-m", "gunicorn", "-c", "gunicorn.conf.py", "app:create_app()"],
        )


if __name__ == "__main__":
    main()
