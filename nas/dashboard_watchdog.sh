#!/bin/sh
# Runs ON THE QNAP every 2 minutes from the NAS's own cron (see CLAUDE.md "Dashboard watchdog on the QNAP").
# If the dashboard does not answer twice in a row it starts it again with start.sh (which waits 30 s, then runs
# start_epg_server.sh as GaryAdmin).  It needs no other computer.  This also brings the dashboard back after a NAS
# reboot, because cron runs after boot even when the autorun hook does not.
#   - one miss is ignored; two in a row restart it
#   - after a restart it waits 15 minutes (the guide takes minutes to load)
#   - after 3 restarts in a row that did not help it stops until the dashboard answers again
# Settings for tests: EPG_WD_URL, EPG_WD_START, EPG_WD_STATE, EPG_WD_LOG, EPG_WD_COOLDOWN.
DIR="${EPG_WD_DIR:-/share/CACHEDEV1_DATA/EPG-Manager}"
URL="${EPG_WD_URL:-http://127.0.0.1:5001/epg-web}"
START="${EPG_WD_START:-$DIR/start.sh}"
STATE="${EPG_WD_STATE:-$DIR/watchdog.state}"
LOG="${EPG_WD_LOG:-$DIR/watchdog.log}"
COOLDOWN="${EPG_WD_COOLDOWN:-900}"
say() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*" >> "$LOG"; }

CODE=$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 "$URL" 2>/dev/null)
[ -z "$CODE" ] && CODE=000
FAILS=0; LASTSTART=0; TRIES=0
[ -f "$STATE" ] && read -r FAILS LASTSTART TRIES < "$STATE"
if [ "$CODE" != "000" ]; then
  if [ "$FAILS" != "0" ] || [ "$TRIES" != "0" ]; then say "the dashboard answers again (HTTP $CODE)"; fi
  echo "0 $LASTSTART 0" > "$STATE"
  exit 0
fi
FAILS=$((FAILS + 1))
NOW=$(date +%s)
if [ "$FAILS" -lt 2 ]; then
  echo "$FAILS $LASTSTART $TRIES" > "$STATE"
  exit 0
fi
if [ $((NOW - LASTSTART)) -lt "$COOLDOWN" ]; then
  echo "$FAILS $LASTSTART $TRIES" > "$STATE"
  exit 0
fi
if [ "$TRIES" -ge 3 ]; then
  [ "$TRIES" = "3" ] && say "started it 3 times without success; not trying again until it answers (look at epg_server.log and boot.log)"
  echo "$FAILS $LASTSTART 4" > "$STATE"
  exit 0
fi
TRIES=$((TRIES + 1))
say "the dashboard has not answered for 2 checks; starting it (attempt $TRIES)"
echo "$FAILS $NOW $TRIES" > "$STATE"
if [ -n "$EPG_WD_START" ]; then
  sh -c "$START" >> "$LOG" 2>&1
else
  "$START" >> "$LOG" 2>&1
fi
say "start command finished (exit $?)"
