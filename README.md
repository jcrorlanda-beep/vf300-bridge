# VF300 Attendance Viewer & Cloud Sync Bridge

A standalone desktop app **and** headless LAN-to-Cloud sync agent for the **ZKTeco VF300** biometric time-attendance terminal (TCP/UDP port `4370`).

Because standard VF300 firmware does not include ADMS / Cloud Server push, this tool runs on any PC, mini-PC, local server, or Raspberry Pi on the same LAN to:
1. **View & Export locally** — Browse, search, filter, and export attendance logs to **Excel (.xlsx)** or **CSV** in a modern dark/light desktop UI.
2. **Push to your Online Webapp** — Pull punches over LAN on a schedule, deduplicate and queue them in a local SQLite database (`sync_state.db`), and `POST` only **new** punches over HTTPS to your online webapp with Bearer token authentication and automatic offline retry.

The app is **strictly read-only** on the terminal: it never clears logs, deletes users, or modifies the VF300.

**Recent punches only (v1.5):** the terminal always sends its whole log, but the bridge uploads only punches from the last **30 days** (Cloud Sync tab, "Send punches from the last (days, 0 = all)"); older ones are already on the site from the timesheet files. It also rests 1 second between batches so the site's disk keeps up. To send the full history on purpose, set 0, press Reset Queue, then Sync Now.

**Admin lock (v1.4):** the window opens on a basic dashboard (terminal, last sync, punches waiting, Sync now). **Admin login** asks for the admin PIN; the first time, it creates one. Unlocked, the full window shows settings, the punch table and exports; it locks again after 5 minutes without use, on **Lock**, or when closed to the tray. Quitting needs the PIN. The PIN is kept as a salted hash in `config.json`; if it is forgotten, press **Forgot PIN** (v1.6), paste a Bearer token newly generated on the site (Settings, Timesheets: VF-300 terminal; admins only) and choose a new PIN. The bridge keeps that token. From v1.7 the bridge also sends the PIN to the site when it is set or used to log in, where an admin can look it up on the same Settings card (stored encrypted there). Without internet: end the app in Task Manager, empty `admin_pin_hash` in `config.json` and set a new one.

**Updates (v1.3):** with **Install updates automatically** ticked (Cloud Sync tab), the Windows app checks this repository's latest release a minute after it starts and every 6 hours. When the terminal is idle it downloads the new `VF300Attendance.exe`, checks it against the release's SHA-256, swaps it in (keeping the old one as `VF300Attendance.old.exe`) and restarts in the tray. **Check for updates** does the same on demand, asking first. To publish a version: set `APP_VERSION` in `main.py`, commit, then push a tag `vX.Y.Z`.

**Tray and start-up (v1.2, Dec 2026):** with **Keep running in the tray when closed** ticked, the window's X only hides it; Auto-Sync keeps running and the tray icon (right-click) has Open, Sync now and Quit. **Start with Windows** adds the app to this Windows user's start-up list, starting hidden in the tray. Auto-Sync runs on the clock: **Every** 15 at minute 5 runs at :05, :20, :35 and :50, clear of another reader at :40.

**Keeping reads short (Dec 2026):** by default the terminal is **not** locked while it is read, so staff can still clock in (a punch made during a read is picked up on the next one); set `"lock_keypad": true` in `config.json` to lock it as before. The staff list is saved in `users_cache.json` and re-read only once a day (`users_refresh_hours`, 0 = every time) or when the terminal's user count changes. Leave **Force UDP** off unless the firmware needs it, and use a cable rather than Wi-Fi.

---

## Project Layout

```
VF-300/
├── main.py           # CustomTkinter desktop GUI (+ --daemon / --sync-once flags)
├── cloud_sync.py     # SQLite deduplication queue + HTTPS JSON batch pusher
├── sync_agent.py     # Headless CLI background sync daemon (for servers / cron / Task Scheduler)
├── zk_client.py      # Read-only pyzk wrapper, mock device, punch-code mapping
├── records.py        # Filtering, summary, Excel/CSV export
├── config.py         # config.json persistence & validation
├── build.py          # PyInstaller single-file build script
├── requirements.txt
└── tests/            # pytest suite (no physical VF300 or internet needed)
```

---

## Setup

Requires Python 3.10+ (Tk is included in standard python.org installers).

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

---

## Option 1: Desktop GUI (Interactive + Scheduled Auto-Sync)

```bash
python main.py            # connect to a real VF300 using config.json
python main.py --mock     # test everything with a simulated VF300
```

- **Device Tab:** Set **Device IP** (default `192.168.1.201`), **Port** (`4370`), **Comm Key** (`0`), and **Force UDP** (for older VF300 firmware). Click **Test Connection** or **Fetch Logs**.
- **Cloud Sync Tab:**
  1. Enter your **Webapp Webhook URL** (e.g. `https://yourapp.com/api/attendance/sync`) and **Bearer API Token**.
  2. Set a **Device Label** (e.g. `VF300-Main`) and **Every (min)** interval (default `5`).
  3. Click **Test Webhook** to send a test ping and verify HTTP 2xx + token auth.
  4. Click **Sync Now (Pull & Push)** or switch on **Auto-Sync on Schedule**, then click **Save Settings**.

---

## Option 2: Headless Background Agent (No GUI Needed)

Run `sync_agent.py` on any machine on the same LAN as the VF300. It reads the same `config.json` and logs to both stdout and `sync_agent.log`.

```bash
# Continuous background daemon (polls every sync_interval_minutes, default 5m)
python sync_agent.py

# Single pull + push cycle (ideal for cron or Windows Task Scheduler)
python sync_agent.py --once

# Override URL / token / interval from the command line
python sync_agent.py --url https://yourapp.com/api/attendance --token YOUR_SECRET --interval 5

# Verify webhook connectivity & auth
python sync_agent.py --test-webhook

# Inspect local SQLite queue (total tracked, synced, pending, last sync)
python sync_agent.py --status

# Re-queue all previously synced records to push full history again
python sync_agent.py --reset
```

The bundled PyInstaller executable also supports headless flags directly:
```bash
./dist/VF300Attendance --daemon
./dist/VF300Attendance --sync-once
```

---

## Online Webapp Webhook Specification

Match your webapp's `POST` endpoint to this format.

### HTTP Request Headers
| Header | Value |
|---|---|
| `Content-Type` | `application/json; charset=utf-8` |
| `Authorization` | `Bearer <api_token>` *(sent whenever Bearer API Token is configured)* |
| `X-Idempotency-Key` | `<32-char sha256 hex>` *(sent on `attendance.batch` requests)* |
| `User-Agent` | `VF300-SyncBridge/1.1` |

Respond with any **HTTP `200`–`299`** status code once saved. If your server returns `4xx`/`5xx` or the internet is down, records remain queued locally in `sync_state.db` and retry automatically on the next cycle.

### JSON Payload (`event: "attendance.batch"`)
```json
{
  "event": "attendance.batch",
  "sent_at": "2026-12-15T09:30:00Z",
  "device": {
    "label": "VF300-Main",
    "ip": "192.168.1.201",
    "port": 4370,
    "serial": "SN12345678",
    "name": "VF300",
    "firmware": "Ver 6.60"
  },
  "batch": {
    "index": 1,
    "total_batches": 1,
    "count": 2
  },
  "records": [
    {
      "record_id": "a1b2c3d4e5f60718293a4b5c",
      "user_id": "1",
      "employee_name": "Alice Johnson",
      "timestamp": "2026-12-15T08:01:23",
      "date": "2026-12-15",
      "time": "08:01:23",
      "punch_code": 0,
      "punch_type": "Check-In",
      "status_code": 15
    },
    {
      "record_id": "f9e8d7c6b5a4321098765432",
      "user_id": "1",
      "employee_name": "Alice Johnson",
      "timestamp": "2026-12-15T17:04:10",
      "date": "2026-12-15",
      "time": "17:04:10",
      "punch_code": 1,
      "punch_type": "Check-Out",
      "status_code": 15
    }
  ]
}
```

- **Test Webhook Ping:** Sends the exact same JSON structure with `"event": "webhook.test"` and `"records": []`.
- **Idempotency Tip:** `record_id` is a deterministic 24-character SHA-256 hash of `device_serial_or_ip | user_id | timestamp | punch_code`. Make `record_id` a `UNIQUE` column in your webapp database (`ON CONFLICT (record_id) DO NOTHING` / `UPSERT`) so retries or queue resets never create duplicate attendance rows.

### Punch Codes
| `punch_code` | `punch_type` |
|---|---|
| `0` | `Check-In` |
| `1` | `Check-Out` |
| `2` | `Break-Out` |
| `3` | `Break-In` |
| `4` | `Overtime-In` |
| `5` | `Overtime-Out` |

---

## Tests & Packaging

```bash
# Run full automated test suite
python -m pytest -q

# Build single-file standalone executable in dist/VF300Attendance(.exe)
python build.py --clean
```
