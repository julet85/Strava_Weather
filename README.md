# Strava Cycling Webhook

A small Python web service that listens for Strava activity webhooks and
automatically enriches new cycling activities with weather and ride stats
in the description. Inspired by what services like *Strava Summit* do.

Runs in Docker on a Raspberry Pi (or anywhere else).

---

## What it does

When you finish a ride and it syncs to Strava:

1. Strava POSTs a webhook event to this service.
2. The service fetches the full activity plus GPS streams (altitude, HR, cadence).
3. If it's a ride (any `*Ride` sport type), it collects data from several
   sources in parallel — all best-effort, so a single failure never blocks
   the rest:
   - **Weather** — BoM real observations first (Australian rides), falling
     back to [Open-Meteo](https://open-meteo.com/) modelled data (free,
     no API key).
   - **Reverse geocoding** — start and end suburb/city via
     [OpenStreetMap Nominatim](https://nominatim.openstreetmap.org/).
   - **Astronomy** — sunrise/sunset and moon phase computed locally
     (no API needed).
   - **Activity history** — year-to-date totals, riding streak, same-route
     comparison, fetched from your Strava activity list.
4. It builds a multi-section summary block and appends it to the
   activity's description.
5. By default, titles are left alone. Set `REWRITE_TITLE=1` to opt in to
   automatic titles.

The summary block is wrapped in stable `🚴 Ride summary` / `━━━━` markers
so re-runs replace the old block instead of stacking duplicates. Legacy
`— Ride summary —` blocks from older versions are automatically migrated.

### What goes in the summary block

| Section | Contents |
|---|---|
| **📍 Location** | Start → end suburb, route shape (Loop / Out-and-back / Point-to-point), distance, moving time, terrain label, elevation gain, highest/lowest point, landmark comparison, suburbs crossed |
| **⚡ Effort** | Avg + max speed, heart rate (avg/max), power (avg + normalised, real meter only), kJ burned, Suffer Score, PRs + achievements, HR zone distribution (Z1–Z5), cadence avg + variability |
| **🏔️ Climbs** | Categorised climbs (HC, Cat 1–4) and best efforts at common distances (5 K, 10 K, 20 K) |
| **📈 Context** | Comparison to your monthly median ride distance, same-route time comparison vs last attempt, rides this week, riding streak, year-to-date totals (rides, distance, elevation) |
| **🌤️ Weather** | Conditions, temperature + feels-like, wind speed/direction, humidity, rainfall, UV index, moon phase (night rides), sunrise/sunset timing context |
| **🚲 Personal** | Bike name + total odometer, coffee equivalent (flat whites burned) |

### Example description after enrichment

```
Felt strong on the climb out of town today.

🚴 Ride summary
━━━━━━━━━━━━━━━━━━━━

📍 South Perth → Kalamunda
   Out-and-back · 42.2 km · 1h 48m
   🏞️ Lumpy · 612 m climbed
   ⛰️ Highest 380 m · Lowest 11 m
   📐 That's 27% of the Eiffel Tower
   🗺️ Through 6 suburbs: South Perth, Karawara, Bentley, Lesmurdie, Forrestfield, Kalamunda

⚡ Effort
   Avg 23.3 km/h · Max 54.1 km/h
   ❤️ 148 avg / 178 max bpm
   🔌 192 W avg · 211 W normalized
   🔥 1 452 kJ · Effort 74 · 🏆 2 PRs
   📊 Z1 8% · Z2 22% · Z3 35% · Z4 28% · Z5 7%
   🌀 88 rpm avg · steady spin

🏔️ 1 categorized climb: 1× Cat 3

📈 Context
   📏 18% longer than your typical ride this month
   🔁 4m 12s faster than last time on this route (3 weeks ago)
   📅 4 rides this week · 9-day streak 🔥
   📊 YTD: 38 rides · 1 204.6 km · 8 340 m climbed

🌤️ Weather · Perth Metro
   Partly cloudy · 14.2°C feels 13.1°C
   💨 11.4 km/h WSW · 68% RH
   ☀️ UV 4 (Moderate)
   🌇 Started 22 min before sunset

🚲 Specialized Tarmac · 8 432.1 km total
☕ 2.9 flat whites burned

━━━━━━━━━━━━━━━━━━━━
```

---

## Architecture

```
Strava → (HTTPS) → tunnel/reverse proxy → Pi → Docker → FastAPI
                                                         │
                                                         ├── Strava API (get/update activity + history)
                                                         ├── BoM (Australian weather observations)
                                                         ├── Open-Meteo (global weather fallback)
                                                         └── OpenStreetMap Nominatim (reverse geocoding)
```

| Module | Responsibility |
|---|---|
| `app/main.py` | FastAPI routes (`/webhook`, `/healthz`) |
| `app/processor.py` | Orchestrates fetch → enrich → update |
| `app/strava_client.py` | Strava REST calls + OAuth token refresh |
| `app/weather.py` | Open-Meteo client (global weather fallback) |
| `app/bom.py` | Bureau of Meteorology client (Australian observations) |
| `app/geocoder.py` | OpenStreetMap Nominatim reverse geocoding |
| `app/astronomy.py` | Local sunrise/sunset + moon phase computation |
| `app/history.py` | In-memory activity history cache (YTD, streaks, same-route) |
| `app/polyline.py` | Strava polyline decoding for suburb route sampling |
| `app/enrichment.py` | Pure description-building logic |
| `app/state.py` | JSON-file-backed set of processed IDs |
| `app/backfill.py` | Periodic poller that catches missed activities |
| `app/config.py` | Env-var loading & validation |
| `scripts/bootstrap_token.py` | One-time: exchange auth code for refresh token |
| `scripts/subscribe.py` | One-time: register the webhook with Strava |

---

## Backfill polling

The webhook is the primary path, but in addition the service runs a
periodic sweep that lists your recent activities and processes any it
hasn't already enriched. This catches rides that arrived while:

- the container was down for an upgrade or reboot,
- the tunnel was offline,
- Strava had a webhook delivery hiccup.

How it works:

- A background task starts when the FastAPI app boots and **runs an
  immediate sweep**, then sleeps for `POLL_INTERVAL_HOURS` (default 6).
- Each sweep lists activities from the last `POLL_LOOKBACK_DAYS` (default 7).
- Each activity is run through the same processor the webhook uses, which
  short-circuits on already-enriched activities, non-rides, and IDs in the
  processed-state file. So a generous window can't cause duplicate
  enrichment.

To disable polling and rely on webhooks only, set `POLL_INTERVAL_HOURS=0`.

---

## Security model

A few things worth being explicit about, since this calls a write-capable API:

- **Scopes.** You'll grant `activity:read_all,activity:write`. The `:write`
  scope lets the service modify any of your activities. Audit it
  occasionally at <https://www.strava.com/settings/apps>.
- **Secrets stay in `.env`.** Never commit it. `.gitignore` already excludes
  it.
- **No payload signing.** Strava webhooks are unsigned, so we instead reject
  any event whose `owner_id` doesn't match your athlete ID and (once
  configured) whose `subscription_id` doesn't match the one Strava gave us.
- **Container hardening.** The compose file runs the container as a
  non-root UID, drops all Linux capabilities, mounts the root FS read-only,
  and binds the port to `127.0.0.1` only — public exposure must go through
  a tunnel or reverse proxy so the Pi never directly accepts traffic from
  the internet.
- **Refresh-token rotation.** If Strava rotates your refresh token, the
  service logs a `WARNING` with the new value. Update `.env` to survive a
  restart.

---

## Setup

### 1. Create a Strava API application

Visit <https://www.strava.com/settings/api> and create an application.

- **Authorization Callback Domain:** set this to something simple like
  `localhost` for now. You can change it later if you want, but it doesn't
  affect webhook routing.
- After saving, note the **Client ID** and **Client Secret**.

### 2. Clone and configure

```bash
git clone <this repo> strava-webhook
cd strava-webhook
cp .env.example .env
```

Fill in `STRAVA_CLIENT_ID` and `STRAVA_CLIENT_SECRET`.

Generate a verify token (anything random, treated as a password):

```bash
echo "STRAVA_VERIFY_TOKEN=$(openssl rand -hex 32)" >> .env
```

### 3. Get a refresh token

This is the one-time OAuth dance:

**a.** Open this URL in your browser (substitute your client ID):

```
https://www.strava.com/oauth/authorize?client_id=244168&response_type=code&redirect_uri=http://localhost/exchange&approval_prompt=force&scope=activity:read_all,activity:write
```

**b.** Approve. Strava redirects to a URL like
`http://localhost/exchange?state=&code=ABC123...&scope=read,activity:write,activity:read_all`.
The page won't load (that's fine — `localhost` isn't running anything); just
copy the `code` parameter out of the address bar.

**c.** Run the bootstrap script:

```bash
export STRAVA_CLIENT_ID=...
export STRAVA_CLIENT_SECRET=...
python scripts/bootstrap_token.py <the-code-you-copied>
```

It prints two lines — copy them into your `.env`:

```
STRAVA_REFRESH_TOKEN=...
STRAVA_ATHLETE_ID=...
```

### 4. Expose the service to the internet

Strava needs to reach your Pi over HTTPS. Pick one:

#### Option A — Cloudflare Tunnel (recommended)

Free, no port forwarding required, gives you a stable HTTPS URL.

1. Install `cloudflared` on the Pi.
2. `cloudflared tunnel login`
3. `cloudflared tunnel create strava-webhook`
4. Point a hostname at the tunnel (e.g. `strava.yourdomain.com`) pointing to
   `http://localhost:8000`.
5. `cloudflared tunnel run strava-webhook`

Your callback URL is `https://strava.yourdomain.com/webhook`.

#### Option B — Tailscale Funnel

If you already use Tailscale and have a custom MagicDNS name:

```bash
tailscale funnel 8000
```

Callback URL: `https://<your-tailnet-host>.ts.net/webhook`.

#### Option C — Port forwarding + DDNS

If you control your router:

1. Forward port 443 to your Pi.
2. Set up a reverse proxy (Caddy, Traefik) with HTTPS via Let's Encrypt.
3. Use a dynamic DNS provider (DuckDNS, etc.) for a stable hostname.

This is the most fragile option — only go this route if the others don't
work for you.

### 5. Start the service

```bash
docker compose up -d --build
docker compose logs -f
```

Sanity check from the Pi:

```bash
curl http://127.0.0.1:8000/healthz
# {"status":"ok"}
```

And from the internet (via your tunnel):

```bash
curl https://strava.yourdomain.com/healthz
```

### 6. Register the Strava webhook

Now that the service is reachable, tell Strava to send events:

```bash
export STRAVA_CLIENT_ID=...
export STRAVA_CLIENT_SECRET=...
export STRAVA_VERIFY_TOKEN=...   # same value as in .env
python scripts/subscribe.py create https://strava.yourdomain.com/webhook
```

Strava will immediately hit `GET /webhook` to verify the token. If
successful, it prints something like:

```json
{ "id": 123456 }

Add to your env: STRAVA_SUBSCRIPTION_ID=123456
```

Add `STRAVA_SUBSCRIPTION_ID=123456` to `.env` and restart:

```bash
docker compose up -d
```

The subscription ID will now also be verified on each incoming event,
closing the spoofing window.

---

## Usage

Just ride. Within a few seconds of an activity uploading to Strava, you'll
see it processed in the logs:

```
docker compose logs -f
```

To re-process an activity (e.g. after a code change), delete its ID from
the state volume:

```bash
docker compose exec webhook sh -c 'cat /data/processed.json'
docker compose down
docker volume rm strava-webhook_strava_state
docker compose up -d
```

---

## Managing the subscription

You can only have **one** active webhook subscription per Strava
application at a time. Useful commands:

```bash
python scripts/subscribe.py list
python scripts/subscribe.py delete <subscription_id>
```

---

## Development

Run tests locally:

```bash
pip install -r requirements.txt
pytest
```

The repo is structured so the pure logic (`app/enrichment.py`,
`app/astronomy.py`) and the I/O layers (`app/strava_client.py`,
`app/weather.py`, `app/bom.py`, `app/geocoder.py`) can be tested
independently. Tests use `httpx.MockTransport` rather than hitting the
network.

---

## Troubleshooting

**The handshake fails when I run `subscribe.py create`.**
Strava must be able to reach `GET /webhook` on your callback URL within a
couple of seconds, and the response must echo the `hub.challenge`. Check:

- Is the service actually running? (`docker compose ps`)
- Does `curl https://your-public-url/webhook?hub.mode=subscribe&hub.verify_token=YOURS&hub.challenge=test` return `{"hub.challenge":"test"}`?
- Is `STRAVA_VERIFY_TOKEN` the same in `.env` and in your environment when
  you ran the script?

**My rides aren't being enriched.**
Common causes:

- The activity isn't a ride. Runs, swims, etc. are skipped.
- The activity description already contains an enrichment block — by
  design, we don't re-process those.
- The OAuth scope doesn't include `activity:write`. Look at the granted
  scopes printed by `bootstrap_token.py`; re-run the OAuth flow if needed.
- Strava rotated your refresh token. Check the logs for a `WARNING` and
  update `.env`.

**Weather is missing from some rides.**
Indoor rides have no GPS, so no weather lookup happens. That's intentional.

**Weather shows "Open-Meteo (modelled)" instead of a station name.**
BoM observations are only available for the last ~72 hours and only for
configured Australian stations. Older activities (backfilled from more than
three days ago) and non-Perth rides automatically fall back to Open-Meteo
modelled data.

**Location / suburb information is missing.**
Reverse geocoding via Nominatim is best-effort. Check the logs for geocoder
warnings. Nominatim's usage policy limits requests to 1 per second — the
client respects this automatically.

**YTD, streak, or same-route data is missing.**
The activity history cache is populated lazily on first use. If the service
just started, the first enrichment request triggers a one-off fetch. Check
the logs for `History cache refreshed`. If Strava list calls are failing,
you'll see a `WARNING` there.

---

## License

MIT. Use at your own risk; this service has write access to your Strava
account.
