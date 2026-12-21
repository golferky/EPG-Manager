#!/bin/zsh
# Runs every few minutes from launchd (see mac/install_auto_deploy.sh).  When main on GitHub has a newer
# commit that changed server.py, sd_guide.py or episode_match.py, it runs mac/deploy_dashboard.sh.
# It never touches the recorder (recording_agent.py needs mac/safe_restart.sh by hand).
# A failed deploy is NOT retried until main changes again, so a broken build cannot restart the dashboard in a loop.
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
REPO="${EPG_REPO:-$HOME/EPG-Manager}"
STATE="$HOME/.epg_autodeploy_last"
LOG="$REPO/auto-deploy.log"
say() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*" >> "$LOG"; }

cd "$REPO" || exit 1
git fetch -q origin main 2>/dev/null || exit 0
NEW=$(git rev-parse origin/main)
LAST=$(cat "$STATE" 2>/dev/null)
[ "$NEW" = "$LAST" ] && exit 0
if [ -z "$LAST" ]; then
  # First run: remember where main is now, deploy nothing.
  echo "$NEW" > "$STATE"
  say "started watching main at ${NEW[1,8]}"
  exit 0
fi
if git diff --quiet "$LAST" "$NEW" -- server.py sd_guide.py episode_match.py 2>/dev/null; then
  echo "$NEW" > "$STATE"
  exit 0
fi
say "main moved ${LAST[1,8]} -> ${NEW[1,8]} with dashboard changes; deploying"
if ./mac/deploy_dashboard.sh >> "$LOG" 2>&1; then
  say "deploy finished"
else
  say "deploy FAILED (not retried until main changes again); run ~/EPG-Manager/mac/deploy_dashboard.sh by hand"
fi
echo "$NEW" > "$STATE"
