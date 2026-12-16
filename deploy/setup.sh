#!/bin/sh
# Installs the lane on a Sprite. Run as the Sprite's admin user from the repo root:
#   sudo LANE_REPO=owner/name LANE_APP_ID=... LANE_INSTALLATION_ID=... \
#        LANE_REPORT_URL=... sh deploy/setup.sh
# Expects the App key at /var/lib/headless-lane/app.pem (root, 0600) and Claude
# Code signed in for the agent user. Prints nothing secret.
set -eu
: "${LANE_REPO:?}" "${LANE_APP_ID:?}" "${LANE_INSTALLATION_ID:?}"
AGENT_USER="${LANE_AGENT_USER:-lane-agent}"
SETUP_ROOT="${SETUP_ROOT:-}"
STATE="$SETUP_ROOT/var/lib/headless-lane"
SANDBOX="$SETUP_ROOT/var/lib/headless-lane-sandbox"
APP="$SETUP_ROOT/opt/headless-lane"
ETC="$SETUP_ROOT/etc"

install -d -m 700 "$STATE" "$STATE/work"
install -d -m 755 "$SANDBOX"
[ -d "$ETC" ] || install -d -m 755 "$ETC"
[ -s "$STATE/app.pem" ] || { echo "put the App key at $STATE/app.pem first" >&2; exit 1; }
chmod 600 "$STATE/app.pem"
[ -s "$STATE/tick-secret" ] || (umask 077; openssl rand -hex 24 > "$STATE/tick-secret")

id "$AGENT_USER" >/dev/null 2>&1 || useradd -m -s /bin/bash "$AGENT_USER"
# No way for the agent user to leave anything running after its turn.
for f in "$ETC/cron.deny" "$ETC/at.deny"; do grep -qx "$AGENT_USER" "$f" 2>/dev/null || echo "$AGENT_USER" >> "$f"; done
crontab -r -u "$AGENT_USER" 2>/dev/null || true
# The agent's Claude login, kept root-owned; each ticket gets a fresh home with a copy.
install -d -m 700 "$STATE/agent-login" "$STATE/agent-login/.claude"
AH=$(getent passwd "$AGENT_USER" | cut -d: -f6)
# Read the login AS the agent user, so root never follows a path it controls.
for f in .claude/.credentials.json .claude.json; do
  [ -s "$STATE/agent-login/$f" ] && continue
  sudo -n -u "$AGENT_USER" cat -- "$AH/$f" > "$STATE/agent-login/$f.new" 2>/dev/null &&
    chmod 600 "$STATE/agent-login/$f.new" && mv "$STATE/agent-login/$f.new" "$STATE/agent-login/$f" ||
    rm -f "$STATE/agent-login/$f.new"
done
[ -s "$STATE/agent-login/.claude/.credentials.json" ] || { echo "log the agent user in to Claude first" >&2; exit 1; }
rm -rf "$APP"; install -d -m 755 "$APP"
cp -R lane "$APP/lane"
cp -R deploy "$APP/deploy"
umask 077
cat > "$ETC/headless-lane.env" <<ENV
LANE_REPO=$LANE_REPO
LANE_APP_ID=$LANE_APP_ID
LANE_INSTALLATION_ID=$LANE_INSTALLATION_ID
LANE_REPORT_URL=${LANE_REPORT_URL:-}
LANE_AGENT_USER=$AGENT_USER
LANE_WORKDIR=$STATE/work
LANE_SANDBOX=$SANDBOX
LANE_MAX_MINUTES=${LANE_MAX_MINUTES:-15}
ENV
umask 022
cat > "$APP/run.sh" <<RUN
#!/bin/sh
set -a; . "$ETC/headless-lane.env"; set +a
cd "$APP"
exec python3 -m "\${1:-lane.server}"
RUN
chmod 755 "$APP/run.sh"
echo "installed for $LANE_REPO as agent user $AGENT_USER"
