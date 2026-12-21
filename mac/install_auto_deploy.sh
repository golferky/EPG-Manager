#!/bin/zsh
# Installs the launchd job that runs mac/auto_deploy.sh every 5 minutes.  Run once on the Mac mini:
#   ~/EPG-Manager/mac/install_auto_deploy.sh
# Remove it with:  launchctl bootout gui/$(id -u)/com.epg.auto-deploy; rm ~/Library/LaunchAgents/com.epg.auto-deploy.plist
set -e
REPO="${EPG_REPO:-$HOME/EPG-Manager}"
LABEL="com.epg.auto-deploy"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
chmod +x "$REPO/mac/auto_deploy.sh" "$REPO/mac/deploy_dashboard.sh"
mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<PLIST_EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>/bin/zsh</string><string>$REPO/mac/auto_deploy.sh</string></array>
  <key>StartInterval</key><integer>300</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardErrorPath</key><string>$REPO/auto-deploy.err.log</string>
</dict>
</plist>
PLIST_EOF
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "Installed. It checks GitHub every 5 minutes; the log is $REPO/auto-deploy.log"
