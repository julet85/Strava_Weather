#!/usr/bin/env python3
"""
Create, list, or delete the Strava push-subscription for this app.

Usage:
    python scripts/subscribe.py create <callback_url>
    python scripts/subscribe.py list
    python scripts/subscribe.py delete <subscription_id>

Requires STRAVA_CLIENT_ID, STRAVA_CLIENT_SECRET, and STRAVA_VERIFY_TOKEN
in the environment.

When creating, Strava will immediately call GET <callback_url>/webhook with
the verify token. The service must already be running and reachable from
the internet at that URL.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.parse
import urllib.request

SUBSCRIPTIONS_URL = "https://www.strava.com/api/v3/push_subscriptions"


def _env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        print(f"Missing env var: {name}", file=sys.stderr)
        sys.exit(2)
    return value


def _client_creds() -> tuple[str, str]:
    return _env("STRAVA_CLIENT_ID"), _env("STRAVA_CLIENT_SECRET")


def cmd_create(callback_url: str) -> int:
    client_id, client_secret = _client_creds()
    verify_token = _env("STRAVA_VERIFY_TOKEN")

    data = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "callback_url": callback_url,
            "verify_token": verify_token,
        }
    ).encode()
    req = urllib.request.Request(SUBSCRIPTIONS_URL, data=data, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
            payload = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        print(f"Error: {exc.code} {exc.read().decode(errors='replace')}", file=sys.stderr)
        return 1

    print(json.dumps(payload, indent=2))
    print()
    print(f"Add to your env: STRAVA_SUBSCRIPTION_ID={payload['id']}")
    return 0


def cmd_list() -> int:
    client_id, client_secret = _client_creds()
    qs = urllib.parse.urlencode(
        {"client_id": client_id, "client_secret": client_secret}
    )
    with urllib.request.urlopen(  # noqa: S310
        f"{SUBSCRIPTIONS_URL}?{qs}", timeout=15
    ) as resp:
        print(json.dumps(json.loads(resp.read()), indent=2))
    return 0


def cmd_delete(sub_id: str) -> int:
    client_id, client_secret = _client_creds()
    qs = urllib.parse.urlencode(
        {"client_id": client_id, "client_secret": client_secret}
    )
    req = urllib.request.Request(
        f"{SUBSCRIPTIONS_URL}/{sub_id}?{qs}", method="DELETE"
    )
    with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310
        print(f"HTTP {resp.status}")
    return 0


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    action = sys.argv[1]
    if action == "create" and len(sys.argv) == 3:
        return cmd_create(sys.argv[2])
    if action == "list" and len(sys.argv) == 2:
        return cmd_list()
    if action == "delete" and len(sys.argv) == 3:
        return cmd_delete(sys.argv[2])
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
