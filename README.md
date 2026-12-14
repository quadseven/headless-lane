# headless-lane

A coding agent that clocks in, takes one ticket, proves its fix, and goes back to sleep.

`headless-lane` is a worker lane from a small fleet of coding agents, moved off a laptop
and onto a [Fly.io Sprite](https://docs.fly.io/sprites/). The Sprite sleeps (and costs
nothing) between ticks. On each tick it wakes, claims **at most one** labelled GitHub
issue, works it test-first with Claude Code, opens a pull request under its own GitHub
App identity, reports every step through a **Sprites connector**, and sleeps again.

It never merges. A person reviews and merges.

Built for Fly.io Hacksgiving 2026.

## One tick

```
  tick (cron or a knock)            Sprite wakes on the request
        |
        v
  claim the oldest issue labelled lane:sprite  ->  label lane:claimed + comment
        |
        v
  Claude Code (own unix user, no token, no key, no shell)
    1. writes a test that reproduces the issue
    2. makes the smallest fix
        |
        v
  the lane checks the agent's homework itself
    - the new tests are replayed on the base commit: they MUST fail
    - the full check runs on the change: it MUST pass
    - nothing under .github/, lane/ or deploy/ may change
        |
        v
  push a branch + open a PR as headless-lane[bot]   (Refs #N, never Closes)
        |
        v
  report through the Sprites connector, release the hold, sleep
```

Each step (claim, red, green, PR) is posted through a **Custom API connector** that
wraps a chat webhook. The webhook secret lives in the Sprites gateway; the Sprite only
knows the gateway URL and is recognised by Fly.io's request signature.

## Who can touch what

| Secret | Where it lives | Who can use it |
|---|---|---|
| Report webhook | Sprites connector (gateway) | the Sprite, through the gateway only |
| GitHub App key | `/var/lib/headless-lane/app.pem`, root, 0600 | the lane process |
| GitHub token | minted per tick, one hour, this repo only | the lane process, never on disk |
| Claude login | the agent user's home on the Sprite | Claude Code only |

The coding agent can read and edit files and nothing else: no shell, no web tools.
It never executes code. Every check runs later, as the same unprivileged user,
with no network and no Claude login on disk. The agent runs as a separate
unprivileged user with a scrubbed environment, a
fresh home for every ticket (only its Claude login is copied in), and a private mount
table in which the Sprite's management socket does not exist. It cannot read the App
key, has no sudo, and is never handed a GitHub token. It edits a plain copy of the
files (no `.git`) and stops. The lane kills every agent process, takes ownership of the
copy, snapshots it, replays the checks as the agent user in throwaway trees, and only
then commits from its own clone with git hooks disabled.

Known limit: connectors trust the Sprite, not the unix user, so the agent could reach
the report connector over the network. The worst it can do there is post to the
report channel.

## Hard stops

- One ticket per tick (a file lock makes overlapping ticks skip).
- A wall-clock cap per ticket (`LANE_MAX_MINUTES`, default 15).
- One repository: the App is installed on this repo only.
- No merges, no issue closes, ever.
- A Sprites Task holds the Sprite awake only while a ticket is in flight.

## Configuration

Everything is configuration read from the environment by `lane/config.py` and
`lane/server.py`, so the same code runs as a Sprite service or a Kubernetes Deployment.

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `LANE_REPO` | yes | — | Single GitHub repository (`<owner>/<name>`) the lane may touch |
| `LANE_APP_ID` | yes | — | GitHub App ID for the lane's identity |
| `LANE_INSTALLATION_ID` | yes | — | GitHub App installation ID for `LANE_REPO` |
| `LANE_LABEL` | no | `lane:sprite` | Issue label that marks the lane's queue |
| `LANE_CLAIMED_LABEL` | no | `lane:claimed` | Label applied when the lane claims an issue |
| `LANE_KEY_PATH` | no | `/var/lib/headless-lane/app.pem` | Path to the GitHub App private key |
| `LANE_REPORT_URL` | no | `""` (off) | Sprites connector gateway URL for progress reports |
| `LANE_WORKDIR` | no | `/var/lib/headless-lane/work` | Directory for the lane's root-owned git clones |
| `LANE_SANDBOX` | no | `/var/lib/headless-lane-sandbox` | Directory for the agent's plain-file copies |
| `LANE_LOGIN_TEMPLATE` | no | `/var/lib/headless-lane/agent-login` | Root-owned copy of the agent's Claude login |
| `LANE_CHECK_CMD` | no | `python3 -P -m unittest discover -s tests -t .` | Repository check command replayed by the lane |
| `LANE_AGENT_CMD` | no | `claude -p --output-format json --max-turns 40 --permission-mode acceptEdits --allowedTools Read,Edit,Write,Glob,Grep --disallowedTools Bash,WebFetch,WebSearch,'Read(~/**)','Edit(~/**)','Write(~/**)'` | Coding agent command, fed the prompt on stdin |
| `LANE_AGENT_USER` | no | `""` (same user; `deploy/setup.sh` defaults to `lane-agent`) | Unprivileged Unix user to run the agent and checks as |
| `LANE_MAX_MINUTES` | no | `15` | Wall-clock cap in minutes for one ticket |
| `LANE_HEARTBEAT_SECONDS` | no | `120.0` | Interval in seconds between agent heartbeat reports and status updates (`0` disables) |
| `LANE_TICK_SECRET_PATH` | no | `/var/lib/headless-lane/tick-secret` | Path to the shared secret required by `POST /tick` and `GET /status` |
| `LANE_HOST` | no | `127.0.0.1` | Bind address for `lane/server.py` (the Sprite proxy reaches loopback) |
| `LANE_PORT` | no | `8080` | Listen port for `lane/server.py` |

## HTTP endpoints

`lane/server.py` exposes three JSON endpoints:

- `GET /healthz`: requires no secret and reveals nothing sensitive. Returns `200` with
  `{"ok": true, "busy": <bool>}`.
- `GET /status`: requires `X-Tick-Secret` matching the secret stored at
  `LANE_TICK_SECRET_PATH` (`401` with `{"error": "bad secret"}` if missing or wrong).
  Returns `200` with the disk-backed JSON status snapshot loaded by `lane/status.py`
  from `$LANE_WORKDIR/status.json` (with `"busy": true` while a tick is running).
- `POST /tick`: requires `X-Tick-Secret` matching the secret stored at
  `LANE_TICK_SECRET_PATH` (`401` with `{"error": "bad secret"}` if missing or wrong).
  Starts one tick in the background and answers immediately with `202`
  (`{"started": true}`), or `409` (`{"started": false}`) if a tick is already running.

Any other path returns `404` (`{"error": "not found"}`).

## Run it

Create the lane's GitHub App from `deploy/app-manifest.json` (which requests
`contents: write`, `issues: write`, `pull_requests: write`, `metadata: read`, and no
webhook events), install it on the single target repository, and generate a private key.

Before running `deploy/setup.sh` on the Sprite, two prerequisites must be in place:

1. Place the GitHub App private key at `/var/lib/headless-lane/app.pem` (non-empty;
   `deploy/setup.sh` enforces mode `0600`).
2. Sign the agent user (`lane-agent` by default, or `LANE_AGENT_USER`) in to Claude so
   `~/.claude/.credentials.json` (and `~/.claude.json` if present) can be copied into
   the root-owned `/var/lib/headless-lane/agent-login`.

Then install the lane and register the Sprite service:

```sh
# on the Sprite, from a checkout of this repo
sudo LANE_REPO=owner/name LANE_APP_ID=... LANE_INSTALLATION_ID=... \
     LANE_REPORT_URL=https://api.sprites.dev/v1/gateway/... sh deploy/setup.sh
sprite-env services create lane --cmd /usr/bin/sudo \
     --args "-n,/opt/headless-lane/run.sh" --http-port 8080
```

`deploy/setup.sh` checks both prerequisites, generates
`/var/lib/headless-lane/tick-secret` (mode `0600`) if it does not already exist,
denies `cron`/`at` for the agent user, copies `lane/` and `deploy/` into
`/opt/headless-lane/`, writes `/etc/headless-lane.env` (mode `0600`), and installs
`/opt/headless-lane/run.sh` to load `/etc/headless-lane.env` and start `lane/server.py`.

To create the lane's labels (`lane:sprite`, `lane:claimed`, `size:XS`) and starter
issues as the lane's own GitHub App, run `deploy/seed.py` (idempotent: existing labels
and open issues with the same title are skipped; starter issues are filed without
`lane:sprite`, so add `lane:sprite` to one to queue it):

```sh
sudo sh -c 'set -a; . /etc/headless-lane.env; cd /opt/headless-lane && python3 -m deploy.seed'
```

`.github/workflows/tick.yml` knocks every 15 minutes when the repository variable
`LANE_ENABLED` is `true`, using repository variable `LANE_TICK_URL` and repository
secret `LANE_TICK_SECRET` (matching `/var/lib/headless-lane/tick-secret`). A manual
knock and health check:

```sh
curl -X POST -H "X-Tick-Secret: $SECRET" https://<sprite-url>/tick
curl https://<sprite-url>/healthz
```

## Tests

```sh
python3 -m unittest discover -s tests -t .
```

The lane's own tests cover the queue filter, the PR body format, the change-set rules,
the red-then-green proof against a real git repository, the tick secret, the App JWT
signature, and keeping `README.md` and `AGENTS.md` in sync with `lane/`, `deploy/`, and
the repository tree (`tests/test_readme_doc.py` and `tests/test_agents_doc.py`).
`kitchen/` is the small Thanksgiving codebase the starter issues are about;
`python3 -m kitchen 12 8` prints a thaw, roast and gravy plan.
