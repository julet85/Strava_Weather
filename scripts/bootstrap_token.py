#!/usr/bin/env python3
"""
One-time helper to exchange a Strava OAuth authorization code for tokens.

Run this once during initial setup. The README walks through the full flow;
the short version is:

1. Visit a Strava authorize URL in your browser and approve the app.
2. Strava redirects to your configured callback URL with `?code=...&scope=...`.
3. Copy that `code` and run:

       python scripts/bootstrap_token.py <code>

   (Requires STRAVA_CLIENT_ID and STRAVA_CLIENT_SECRET in the environment.)

The output gives you STRAVA_REFRESH_TOKEN and STRAVA_ATHLETE_ID to add to .env.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.parse
import urllib.request


TOKEN_URL = "https://www.strava.com/api/v3/oauth/token"


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: bootstrap_token.py <authorization_code>", file=sys.stderr)
        return 2

    code = sys.argv[1]
    client_id = os.environ.get("STRAVA_CLIENT_ID")
    client_secret = os.environ.get("STRAVA_CLIENT_SECRET")
    if not client_id or not client_secret:
        print(
            "Set STRAVA_CLIENT_ID and STRAVA_CLIENT_SECRET in your environment.",
            file=sys.stderr,
        )
        return 2

    data = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "grant_type": "authorization_code",
        }
    ).encode()

    req = urllib.request.Request(TOKEN_URL, data=data, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310 — fixed URL
        payload = json.loads(resp.read())

    athlete = payload.get("athlete") or {}
    print()
    print("Success. Add these to your .env file:")
    print()
    print(f"STRAVA_REFRESH_TOKEN={payload['refresh_token']}")
    print(f"STRAVA_ATHLETE_ID={athlete.get('id')}")
    print()
    print("Granted scopes:", payload.get("scope") or "(not returned)")
    print("Access token expires at (unix):", payload.get("expires_at"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
