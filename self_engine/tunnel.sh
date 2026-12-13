#!/usr/bin/env bash
# Starts an SSH tunnel from local port 15432 to VPS TimescaleDB (127.0.0.1:5432)
set -e

if lsof -nP -iTCP:15432 -sTCP:LISTEN >/dev/null 2>&1; then
    echo "SSH tunnel already active on 127.0.0.1:15432"
    exit 0
fi

ssh -i ~/.ssh/vps_trading -F /dev/null -f -N \
    -o ExitOnForwardFailure=yes \
    -o ServerAliveInterval=60 \
    -o ServerAliveCountMax=3 \
    -L 15432:127.0.0.1:5432 \
    root@160.250.205.128

echo "SSH tunnel started on 127.0.0.1:15432 -> VPS TimescaleDB:5432"
