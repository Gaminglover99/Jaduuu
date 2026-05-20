#!/bin/bash
set -e

# Clean up stale X lock files from previous runs
rm -f /tmp/.X99-lock /tmp/.X11-unix/X99

# Start virtual framebuffer (needed for headed browser inside Docker)
Xvfb :99 -screen 0 1440x900x24 -nolisten tcp &
XVFB_PID=$!

# Give Xvfb a moment to start
sleep 1

export DISPLAY=:99

# Trap to kill Xvfb when container exits
trap "kill $XVFB_PID 2>/dev/null; exit" SIGTERM SIGINT

exec /opt/venv/bin/python -m gpt_signup_hybrid web --host 0.0.0.0 --port 8089
