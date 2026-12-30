#!/usr/bin/env python3
"""Check the production health contract for Local SEO Console.

Usage:
  python scripts/check-health.py --vercel-url https://<real-project>.vercel.app
  VERCEL_URL=https://<real-project>.vercel.app python scripts/check-health.py

The custom domain is checked by default. Every checked endpoint must return
HTTP 200, JSON ``ok: true`` and ``driver: psycopg``.
"""
import argparse
import json
import os
import sys
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

CUSTOM_DEFAULT = "https://kwresearch.webmediagency.it"


def check(base_url):
    endpoint = base_url.rstrip("/") + "/api/health"
    request = Request(endpoint, headers={"Accept": "application/json"})
    try:
        with urlopen(request, timeout=20) as response:
            status = response.status
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        raise RuntimeError(f"{endpoint}: HTTP {exc.code}") from exc
    except (URLError, TimeoutError, ValueError) as exc:
        raise RuntimeError(f"{endpoint}: {exc}") from exc
    if status != 200:
        raise RuntimeError(f"{endpoint}: HTTP {status}")
    if payload.get("ok") is not True or payload.get("driver") != "psycopg":
        raise RuntimeError(f"{endpoint}: payload inatteso {payload}")
    print(f"OK {endpoint} driver={payload['driver']} ok={payload['ok']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vercel-url", default=os.environ.get("VERCEL_URL"), help="URL del progetto .vercel.app")
    parser.add_argument("--custom-url", default=CUSTOM_DEFAULT, help="Dominio custom da verificare")
    args = parser.parse_args()
    urls = []
    if args.vercel_url:
        urls.append(args.vercel_url)
    else:
        print("SKIP .vercel.app: passa --vercel-url o imposta VERCEL_URL", file=sys.stderr)
    urls.append(args.custom_url)
    failures = []
    for url in urls:
        try:
            check(url)
        except RuntimeError as exc:
            failures.append(str(exc))
            print(f"FAIL {exc}", file=sys.stderr)
    if failures:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
