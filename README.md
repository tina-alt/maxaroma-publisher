# Skool Poster — VPS Deployment (Coolify)

Automates daily posting to the Skool community "Brotherhood Of Scent." Runs once a day,
unattended, on your Coolify-managed server.

## 1. Folder layout

Only these 4 files go to GitHub (everything else is a secret or runtime output, and is
excluded by `.gitignore`):

```
skool_poster/
├── Dockerfile
├── requirements.txt
├── skool_poster.py
└── .gitignore
```

These exist on your local machine but must **never** be uploaded to GitHub — they go into
Coolify's Environment Variables instead (Section 4):

```
skool_poster/
├── google_credentials.json     ← Google service account key
└── accounts/
    └── Antonio Centos.json     ← saved Skool login session (cookies only, no password)
```

## 2. Create the private GitHub repo (browser only, no command line)

1. Go to [github.com/new](https://github.com/new).
2. Repository name: e.g. `skool-poster`. Set visibility to **Private**. Don't initialize
   with a README (you're uploading your own files). Click **Create repository**.
3. On the empty repo page, click **"uploading an existing file"**.
4. Drag in the 4 files listed in Section 1 (`Dockerfile`, `requirements.txt`,
   `skool_poster.py`, `.gitignore`).
5. Scroll down, write a commit message (e.g. "Initial commit"), click **Commit changes**.

Double-check `google_credentials.json` and the `accounts` folder are **not** in that list —
if you don't see them in the upload box, you're fine, they were never added.

## 3. Connect the repo in Coolify

1. In Coolify, create a **New Resource** → **Application**.
2. Choose **Private Repository (with GitHub App)**. If this is your first time, Coolify
   will walk you through installing the Coolify GitHub App on your GitHub account/org and
   granting it access to the `skool-poster` repo specifically.
3. Select the repo and the branch (`main`).
4. Build pack: Coolify should auto-detect the `Dockerfile` in the repo root. If it asks for
   a Dockerfile path, it's just `Dockerfile`.
5. Don't deploy yet — set up environment variables and the persistent volume first
   (Sections 4–5), then deploy.

## 4. Environment Variables (in Coolify)

Go to the application's **Environment Variables** tab and add these:

| Key | Value |
|---|---|
| `GOOGLE_CREDENTIALS_JSON` | Open your local `google_credentials.json`, copy the **entire file content**, paste it as the value (it's one JSON object — Coolify's text field handles multi-line fine). |
| `SKOOL_SESSION_COOKIES` | Open your local `accounts/Antonio Centos.json`, copy the **entire file content**, paste it as the value. |
| `HEADLESS` | `true` (this is already the Docker image default — only set this if you ever need to override it) |

Do not paste these into the Dockerfile, into `skool_poster.py`, or commit them anywhere —
Coolify stores them as secrets attached to the app, separate from the code.

## 5. Persistent volume for logs

Each run appends one line to `/app/logs/run-YYYY-MM-DD.log` inside the container. Without a
volume, that file is wiped every time you redeploy.

1. In the app's **Storages** (or **Volumes**) tab, add a new persistent volume.
2. Source: any path Coolify manages for you (it will create one).
3. Destination (container path): `/app/logs`
4. Save, then deploy.

**To check a day's run:** open the app's **Terminal** (or file browser, depending on your
Coolify version) and look at `/app/logs/run-2026-06-26.log` (use that day's date). Each line
looks like:

```
2026-06-26 09:00:14 | SUCCESS: posted '🌳 ADP Signatures Of The Sun Quercia – 63% OFF...'
```

or, on failure:

```
2026-06-26 09:00:21 | FAILED: Not logged in to account 'Antonio Centos' and running headless/unattended...
```

No line for a given day = the Scheduled Task didn't fire — check the cron entry (Section 6).

## 6. Schedule the daily run (Coolify Scheduled Tasks)

The container itself just idles (`CMD ["sleep", "infinity"]`) — Coolify's Scheduled Tasks
feature runs the actual script inside it on a cron schedule. This fits this script well: it's
a one-shot batch job (post once, exit), not a server, so there's no long-running process to
manage beyond keeping the container alive for `exec` to reach.

1. In the app, open **Scheduled Tasks** → **Add**.
2. Command: `python skool_poster.py`
3. Cron expression: depends on **your desired time** and the **server's timezone** — these
   weren't specified yet, so work it out like this:
   - Check the server's timezone: open the Coolify terminal for this app (or SSH to the
     Lightsail box) and run `timedatectl`. Note the `Time zone:` line — Lightsail servers
     default to **UTC** unless changed.
   - Cron format is `MINUTE HOUR * * *` in the **server's** timezone, not yours. Example: if
     the server is UTC and you want it to post at **9:00 AM Eastern Time (UTC-4 in summer /
     UTC-5 in winter)**, that's `0 13 * * *` (summer) or `0 14 * * *` (winter) — DST shifts
     this by an hour twice a year, which is the one downside of a UTC server; if Coolify's
     scheduler instead accepts your local timezone directly, use your real time and skip the
     conversion.
   - Tell me your actual target time + timezone and I'll give you the exact cron string and
     flag the DST switchover dates so it doesn't quietly drift an hour.
4. Save. Leave it **disabled** until you've done the one manual test run in Section 7.

## 7. Before trusting the daily schedule — one manual test run

Run the command once by hand first (Coolify terminal → `python skool_poster.py`, or use the
Scheduled Task's "Run now" button if your Coolify version has one), then check the log file.
Two things specifically to watch for, because this server is in a different environment than
where this was built and tested:

**A. Skool may flag the new AWS IP.** The saved session was created from a home
network/VPN IP. Skool might decide a brand-new datacenter IP using that same session looks
suspicious and force a fresh login challenge. If the log shows
`FAILED: Not logged in to account 'Antonio Centos' and running headless/unattended...`,
that's what happened — the fix is to log in again (locally, with `HEADLESS=false`, in a real
browser window) to refresh the session, then update `SKOOL_SESSION_COOKIES` in Coolify with
the new cookie file content. This might need to happen more than once if Skool keeps
flagging that specific IP — it's worth knowing this is an ongoing risk, not a one-time fix.

**B. Maxaroma's bot-protection may behave differently in headless mode.** The image-fetching
step (visiting Maxaroma product pages) only works because it uses a real Chrome browser to
get past Cloudflare's bot check — this was tested and confirmed working in a *visible*
browser window on a desktop, but **not yet tested in headless mode**, which Cloudflare
sometimes detects more aggressively. If the log shows `SUCCESS` but the post that actually
went up on Skool has 0 images, that's likely why — the post itself still goes out fine, it
just won't have pictures that day. Let me know if you see this and I'll look at it.

Only enable the Scheduled Task once a manual run has gone cleanly through both image
fetching and posting.

## 8. RAM check (4 GB Lightsail + Coolify + headless Chrome)

Headless Chrome can be memory-hungry, and this box is also running Coolify itself.

1. Check current usage: open the Coolify terminal (or SSH in) and run:
   ```
   free -h
   ```
   Look at the `Mem:` row — if `available` is consistently low (under ~500MB) during a run,
   or the container gets killed mid-run, you're running out of RAM.
2. If so, add a 2GB swap file (safe, reversible, doesn't touch existing data):
   ```
   sudo fallocate -l 2G /swapfile
   sudo chmod 600 /swapfile
   sudo mkswap /swapfile
   sudo swapon /swapfile
   echo '/swapfile swap swap defaults 0 0' | sudo tee -a /etc/fstab
   ```
   Re-run `free -h` afterward — you should see a `Swap:` row with 2.0Gi total. Swap doesn't
   make Chrome itself faster, but it stops an out-of-memory crash from killing the run
   outright.

## What changed in `skool_poster.py` for the server, and why

- **Removed every `input()` prompt** — the "Type YES to post," the manual-login wait, and
  the "Press Enter to close" prompts. There's no one watching a terminal on the server, so
  the script can't pause to ask anything; it now either completes or fails outright.
- **Headless by default** (`HEADLESS` env var, defaults to `"true"`) — both browsers
  (Playwright for Skool, undetected_chromedriver for Maxaroma) now launch with
  `--headless=new --no-sandbox --disable-dev-shm-usage --disable-gpu --window-size=1920,1080`
  when headless. Locally on your desktop you can still set `HEADLESS=false` to watch it run
  in a visible window exactly like before — nothing about local testing changed.
- **Secrets moved to environment variables** — `GOOGLE_CREDENTIALS_JSON` and
  `SKOOL_SESSION_COOKIES` are read from the environment first; if absent (i.e. running
  locally without setting them), it falls back to the local `google_credentials.json` file
  and `accounts/<name>.json` exactly as before. Nothing was deleted — both paths work.
  `sys.exit(1)` calls were changed to raised exceptions so every failure path, including
  Google Sheets connection errors, reaches the same single logging point instead of exiting
  silently from three different places.
- **`main()` now returns a status string** (`"SUCCESS: ..."`, `"SKIPPED: ..."`, or
  `"FAILED: ..."`) instead of printing and returning nothing. The bottom of the file writes
  that string to the day's log file and exits with a non-zero code on failure, which is what
  Coolify's Scheduled Tasks history uses to show a run as failed.
