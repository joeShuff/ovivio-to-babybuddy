# ovivio-to-babybuddy

Automatically syncs your child's nursery diary from [Ovivio](https://ovivio.com) into [Baby Buddy](https://github.com/babybuddy/babybuddy) every hour.

## What gets imported

| Ovivio record | Baby Buddy endpoint | Notes |
|---|---|---|
| `nappy-change` | `/api/changes/` | Maps to `wet`/`solid` booleans. Nappy rash and cream flagged in notes. |
| `sleep-record` | `/api/sleep/` | Marked as nap. Skipped if `didNotSleep`. |
| `eating-record` | `/api/feedings/` | Type: `solid food`. Food names and ALL/MOST/SOME amounts in notes. Meal label (Breakfast, Lunch, etc.) included. |
| `bottle-feed-record` | `/api/feedings/` | Type configurable (default: `breast milk`). Amount converted from oz to ml. |
| `attendance-*` | _(skipped)_ | |

## Docker image

Images are published to GitHub Container Registry on every push to `main` and on version tags:

```bash
docker pull ghcr.io/joeShuff/ovivio-to-babybuddy:latest
```

Tags follow semver when you push a `v*.*.*` git tag (e.g. `v1.0.0` → `1.0.0`, `1.0`, `1`, `latest`). The `edge` tag tracks the most recent `main` build.

## Setup

### 1. Create your config

```bash
mkdir config data
cp config.yaml.example config/config.yaml
```

Edit `config/config.yaml`:

```yaml
ovivio:
  token: "YOUR_OVIVIO_TOKEN_HERE"

babybuddy:
  base_url: "http://your-babybuddy-host:8000"
  token: "YOUR_BABYBUDDY_API_TOKEN_HERE"
  bottle_type: "breast milk"   # "breast milk" | "formula" | "fortified breast milk"

child_map:
  123456: 1   # Ovivio child ID → Baby Buddy child ID

poll_interval_seconds: 3600

apprise_urls:
  - "tgram://YOUR_BOT_TOKEN/YOUR_CHAT_ID"
```

**Finding your IDs:**

- **Ovivio child ID** — visible in the diary JSON (`child.id`), or intercept a request in browser DevTools
- **Ovivio token** — open the Ovivio parent app in your browser, DevTools → Network, look for any request to `api.workspace.uk.ovivio.com` and copy the value after `Bearer ` in the Authorization header
- **Baby Buddy child ID** — visible in the Baby Buddy admin panel or API (`/api/children/`)
- **Baby Buddy token** — Admin panel → Settings → API Key

### 2. Run with Docker Compose

```bash
docker compose up -d
docker compose logs -f
```

### 3. Run with plain Docker

```bash
docker run -d \
  --name ovivio-sync \
  --restart unless-stopped \
  -v $(pwd)/config:/config \
  -v $(pwd)/data:/data \
  ghcr.io/joeShuff/ovivio-to-babybuddy:latest
```

## How it works

1. Every hour (configurable via `poll_interval_seconds`) the script fetches today's diary from Ovivio for each child in `child_map`.
2. If the diary is empty (no records yet — normal early in the day), it waits and retries next cycle.
3. Once records are present, they are processed and posted to Baby Buddy.
4. The diary JSON is written to `/data/diary_{child_id}_{date}.json` **only after successful processing**. On subsequent runs that file's existence means the day is done — the script skips entirely rather than reprocessing.
5. You receive an Apprise notification on successful import and immediately on a 401 token expiry.

## Nappy mapping

| Ovivio type | Baby Buddy `wet` | Baby Buddy `solid` |
|---|---|---|
| `WET` | ✓ | |
| `DIRTY` | | ✓ |
| `BOTH` | ✓ | ✓ |
| `CLEAN` | | |

## Token refresh

Ovivio tokens expire periodically. When they do you'll get an Apprise alert straight away. To refresh:

1. Log into the Ovivio parent app in your browser.
2. Open DevTools → Network tab.
3. Find any request to `api.workspace.uk.ovivio.com` and copy the value after `Bearer ` in the Authorization header.
4. Update `ovivio.token` in `config/config.yaml`.
5. Restart the container: `docker compose restart`

## Multiple children
Not been able to test this as I only have one child in the Ovivio system right now.

Add each child to `child_map`:

```yaml
child_map:
  123456: 1   # Child A
  654321: 2   # Child B
```

Each child gets their own diary cache file and is processed independently.

## Notifications

[Apprise](https://github.com/caronc/apprise/wiki) supports dozens of services. Examples:

```yaml
apprise_urls:
  - "tgram://BOT_TOKEN/CHAT_ID"           # Telegram
  - "gotify://hostname/token"              # Gotify
  - "slack://TokenA/TokenB/TokenC/"       # Slack
  - "mailto://user:pass@gmail.com?to=you@example.com"
```

## Building locally

```bash
docker build -t ovivio-sync .
```

## Releasing a new version

```bash
git tag v1.0.0
git push origin v1.0.0
```

GitHub Actions will build multi-arch images (`amd64` + `arm64`) and push them to GHCR automatically.
