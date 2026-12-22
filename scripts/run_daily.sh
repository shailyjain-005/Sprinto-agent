#!/bin/sh
# Called by cron at 8 AM on weekdays. Writes a log per day to logs/.
cd "$(dirname "$0")/.." || exit 1
mkdir -p logs
.venv/bin/python -m scraper.run >> "logs/$(date +%F).log" 2>&1
