# ovivio-to-babybuddy

> **AI Disclosure:** This project was developed with the assistance of [Claude](https://claude.ai) (Anthropic). All code has been fully reviewed and tested by a human developer.

Automatically syncs your child's nursery diary from [Ovivio](https://ovivio.com) into [Baby Buddy](https://github.com/babybuddy/babybuddy).

When Ovivio sends the daily diary notification email, this script detects it, extracts the auth token from the link inside, fetches the diary from the API, and imports it into Baby Buddy. No long-lived Ovivio tokens to manage — each email carries its own.

It can also download your child's golden moments, with their photos and videos, and add accident forms, reports and absences to Baby Buddy as notes. This is optional and needs your Ovivio login.

## What gets imported

| Ovivio record | Baby Buddy endpoint | Notes |
|---|---|---|
| `nappy-change` | `/api/changes/` | Maps to `wet`/`solid` booleans. Nappy rash and cream flagged in notes. |
| `sleep-record` | `/api/sleep/` | Marked as nap. Skipped if `didNotSleep`. Sleep times converted from local time to UTC. |
| `eating-record` | `/api/feedings/` | Type: `solid food`. Food names and ALL/MOST/SOME amounts in notes. Meal label (Breakfast, Lunch, etc.) included. |
| `bottle-feed-record` | `/api/feedings/` | Type configurable (default: `breast milk`). Amount converted from oz to ml. |
| `attendance-*` | `/api/notes/` | Only when staff left a comment. Tagged "Attendance". Times aren't imported. |

## Docker image

Images are published to GitHub Container Registry on every push to `main` and on version tags:

```bash
docker pull ghcr.io/joeshuff/ovivio-to-babybuddy:edge
```

Tags follow semver when you push a `v*.*.*` git tag (e.g. `v1.0.0` → `1.0.0`, `1.0`, `1`, `latest`). The `edge` tag tracks the most recent `main` build.

## Setup

### 1. Set up a Gmail filter

The script watches your Gmail inbox via IMAP for the Ovivio diary notification email. Set up a filter to automatically label those emails so the script can find them.

In Gmail:

1. Go to **Settings → See all settings → Filters and Blocked Addresses → Create a new filter**
2. Use the following search — replace `{Child Name}` with your child's name:
   ```
   from:(noreply@uk.ovivio.com) subject:({Child Name}'s)
   ```
3. Click **Create filter**
4. Tick **Apply the label** and create a new label, e.g. `Baby Diary`
5. Click **Create filter**

The label name you choose is what goes in the `folder` config item.

Enable IMAP in **Settings → See all settings → Forwarding and POP/IMAP → IMAP access**. For the password I recommend using an [app password](`myaccount.google.com/apppasswords`) if you have 2-Step Verification enabled.

### 2. Create your config

```bash
mkdir config data
cp config.yaml.example config/config.yaml
```

Edit `config/config.yaml`:

```yaml
imap:
  host: "imap.gmail.com"
  port: 993
  username: "you@gmail.com"
  password: "your-gmail-password"
  folder: "Gmail Label"        # The Gmail label you created in step 1
  poll_interval_seconds: 300   # How often to check within the window (seconds)
  window_start: "17:00"        # Start checking at this time (24h local time)
  window_end: "19:00"          # Stop checking after this time

babybuddy:
  base_url: "http://your-babybuddy-host:8000"
  token: "YOUR_BABYBUDDY_API_TOKEN_HERE"
  bottle_type: "breast milk"   # "breast milk" | "formula" | "fortified breast milk"

child_map:
  123456: 1   # Ovivio child ID → Baby Buddy child ID

apprise_urls:
  - "tgram://YOUR_BOT_TOKEN/YOUR_CHAT_ID"
```

**Finding your IDs:**

- **Ovivio child ID** — open the Ovivio parent app in your browser, DevTools → Network, inspect any diary API request and look for `child.id` in the response
- **Baby Buddy child ID** — visible in the Baby Buddy admin panel or via `/api/children/`
- **Baby Buddy token** — Admin panel → Settings → API Key

### 3. Set the container timezone

Sleep times in Ovivio are stored in local time. Add your timezone to `docker-compose.yml` so they convert correctly to UTC:

```yaml
environment:
  - TZ=Europe/London
```

### 4. Run with Docker Compose

```bash
docker compose up -d
docker compose logs -f
```

### 5. Run with plain Docker

```bash
docker run -d \
  --name ovivio-sync \
  --restart unless-stopped \
  -e TZ=Europe/London \
  -v $(pwd)/config:/config \
  -v $(pwd)/data:/data \
  ghcr.io/joeshuff/ovivio-to-babybuddy:edge
```

## How it works

1. Outside the check window the script sleeps, waking every minute to check the time. Inside the window (configurable via `window_start` and `window_end`) it connects to the IMAP inbox every `poll_interval_seconds` and checks for unread emails.
2. When it finds one, it extracts the diary date and auth token from the "View your child's diary" link inside the email.
3. It uses that token to fetch the diary from the Ovivio API for that specific date.
4. Records are processed and posted to Baby Buddy.
5. The diary JSON is written to `/data/diary_{child_id}_{date}.json` only after successful processing. If that file already exists on a future run, the day is skipped entirely.
6. You receive an Apprise notification on successful import.

## Golden moments

The token in the diary email isn't allowed to read golden moments, so this part logs in with your Ovivio parent app email and password. Add them to `config.yaml` to turn it on:

```yaml
ovivio:
  email: "you@example.com"
  password: "your-ovivio-password"
```

Once a day, at the start of the check window, the script saves any new golden moments for the children in `child_map`. It doesn't wait for a diary email. The first run downloads every past golden moment, so it can take a while.

```
/data/golden_moments/{child_id}/{date}_{id}/
  moment.json    # full details from Ovivio
  01.jpg         # photos and videos
  card.jpg       # picture with the first photo, date, time, staff name, activity and notes
  note.json      # ID of the Baby Buddy note
```

If a moment fails to download, it is tried again the next day.

Each golden moment is also added to Baby Buddy as a note, tagged "Golden Moment" and set to the date and time it happened. The note has the staff member's name, the activity and the notes, each with its header. Baby Buddy allows one image per note, so all the photos are combined into one picture. Videos and `card.jpg` aren't included. The first run adds a note for every golden moment, and later runs only add new ones. `note.json` in the moment's folder records that the note was added, so a note you delete in Baby Buddy doesn't come back.

`card.jpg` is drawn by the script itself, with no AI or online service. If there is no photo, it uses a still from the video, or a text-only layout. Cards missing or drawn with an older design are redrawn on the next run. To redraw a card, delete it.

The date taken of every photo, video and card is set to the date and time of the golden moment, so photo libraries sort them correctly when you import them. This replaces any date already in the file. The pictures and videos themselves are not re-encoded.

## Accidents, reports and absences

With the same Ovivio login, the script also adds these to Baby Buddy as notes once a day:

| Ovivio record | Tag | Date of the note |
|---|---|---|
| Accidents and incidents, at nursery and at home | `Accident` | When it happened |
| Reports, such as formative reports | `Nursery Report` | When the nursery approved it |
| Absences and holidays | `Absence` | The first day. One that hasn't started yet is added once it has |

Notes use the headers from the parent app. If an accident form has photos, they are combined into one picture. The body map isn't included.

The first run adds everything from the past, and later runs only add what's new. Each one is saved in `/data/nursery_notes/{child_id}/{kind}_{id}/`, where `note.json` records that the note was added. A note you delete in Baby Buddy doesn't come back, and later changes in Ovivio aren't copied. If one fails, it is tried again the next day.

## Nappy mapping

| Ovivio type | Baby Buddy `wet` | Baby Buddy `solid` |
|---|---|---|
| `WET` | ✓ | |
| `DIRTY` | | ✓ |
| `BOTH` | ✓ | ✓ |
| `CLEAN` | | |

## Multiple children

Not been able to test this as I only have one child in the Ovivio system right now.

Add each child to `child_map`:

```yaml
child_map:
  123456: 1   # Child A
  654321: 2   # Child B
```

Each child gets their own diary cache file and is processed independently. The diary email token appears to be scoped to the authenticated parent so should cover all children linked to your account.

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