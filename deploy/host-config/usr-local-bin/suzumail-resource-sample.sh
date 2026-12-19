#!/bin/bash
ts=$(date -Is)
mem=$(awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo)
rss=$(docker stats --no-stream --format '{{.MemUsage}}' suzumail-sales suzumail-sales-worker 2>/dev/null | awk -F/ '{gsub(/[^0-9.]/,"",$1); s+=$1} END {printf "%.0f", s}')
echo "$ts MemAvailableMiB=$mem SalesRSSMiB=$rss" >> /srv/suzumail/obs/resource.log
