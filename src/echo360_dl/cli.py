"""Command line entry point for echo360-dl."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import __version__
from .cookies import read_echo360_cookies
from .core import (
    download_course, make_session, require_tools, section_uuid,
)


def parse_cookie_arg(value: str) -> list[dict]:
    """Accept either a raw Cookie header or a path to a JSON cookie list."""
    p = Path(value)
    if p.exists():
        try:
            data = json.loads(p.read_text())
            if isinstance(data, list) and data and "name" in data[0]:
                return data
        except Exception:
            pass
    cookies = []
    for part in value.split(";"):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            raise SystemExit(f"error: bad --cookie value: {value!r}")
        name, val = part.split("=", 1)
        cookies.append({"name": name.strip(), "value": val.strip()})
    return cookies


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="echo360-dl",
        description="Download lecture videos from Echo360 course sections.",
    )
    ap.add_argument("courses", nargs="+",
                    help="Echo360 section URL (https://echo360.org/section/<uuid>/home) or section UUID")
    ap.add_argument("-o", "--out", default="./lectures",
                    help="output directory (default: ./lectures)")
    ap.add_argument("-t", "--threads", type=int, default=16,
                    help="parallel segment download threads (default: 16)")
    ap.add_argument("--list", action="store_true",
                    help="only list lessons and available video sources; do not download")
    ap.add_argument("--browser", default="auto",
                    choices=["auto", "chrome", "brave", "edge", "chromium", "arc", "firefox"],
                    help="browser to read the logged-in Echo360 cookie from (default: auto)")
    ap.add_argument("--cookie", default="",
                    help="explicit cookie: raw 'PLAY_SESSION=...' header, or a JSON cookie file path")
    ap.add_argument("--no-skip", action="store_true",
                    help="re-download files that already exist")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    require_tools()

    if args.cookie:
        cookies = parse_cookie_arg(args.cookie)
    elif os.environ.get("ECHO360_PLAY_SESSION"):
        cookies = [{"name": "PLAY_SESSION", "value": os.environ["ECHO360_PLAY_SESSION"]}]
    elif (Path.home() / ".config/echo360-dl/cookie").exists():
        cookies = parse_cookie_arg(
            (Path.home() / ".config/echo360-dl/cookie").read_text().strip())
    else:
        cookies = read_echo360_cookies(args.browser)
        if not any(c["name"] == "PLAY_SESSION" for c in cookies):
            raise SystemExit(
                "error: the extracted cookies do not include PLAY_SESSION. "
                "Log in to echo360.org in your browser and try again."
            )

    session = make_session(cookies)
    out_root = Path(args.out).expanduser()
    all_failures = []
    for course_arg in args.courses:
        uuid = section_uuid(course_arg)
        done, failures = download_course(
            session, uuid, out_root,
            threads=args.threads,
            skip_existing=not args.no_skip,
            list_only=args.list,
        )
        all_failures.extend(failures)
        if not args.list:
            print(f"     downloaded {done}, failures {len(failures)}")

    if all_failures:
        print("FAILURES:")
        for name, err in all_failures:
            print(f"  {name} -> {err}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
