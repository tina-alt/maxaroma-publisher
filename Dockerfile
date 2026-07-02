FROM python:3.12-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive

# System packages + Google Chrome. Google Chrome is needed by undetected_chromedriver
# to get past Maxaroma's Cloudflare bot-check when fetching product images (plain
# requests/Playwright get a 403 "Attention Required" block page there). Playwright's
# own Chromium build, installed below via `playwright install`, is used separately
# for the actual Skool posting.
RUN apt-get update && apt-get install -y --no-install-recommends \
        wget \
        gnupg \
        ca-certificates \
        fonts-liberation \
    && wget -q -O - https://dl.google.com/linux/linux_signing_key.pub | gpg --dearmor -o /usr/share/keyrings/google-chrome.gpg \
    && echo "deb [arch=amd64 signed-by=/usr/share/keyrings/google-chrome.gpg] http://dl.google.com/linux/chrome/deb/ stable main" > /etc/apt/sources.list.d/google-chrome.list \
    && apt-get update && apt-get install -y --no-install-recommends google-chrome-stable \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir "setuptools<81" \
    && pip install --no-cache-dir -r requirements.txt

# Playwright's own Chromium build + the OS libraries it needs to run headless.
RUN python -m playwright install --with-deps chromium

COPY skool_poster.py .

# Defaults — override these in Coolify's "Environment Variables" screen (see README).
ENV HEADLESS=true
ENV LOG_DIR=/app/logs

# This script is a one-shot batch job, not a server — it runs once and exits.
# The container just needs to stay alive so Coolify's Scheduled Tasks feature can
# `exec` "python skool_poster.py" into it once a day on the cron schedule you set there.
CMD ["sleep", "infinity"]
