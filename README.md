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

## Run it

Everything is configuration, so the same code runs as a Sprite service or a
Kubernetes Deployment.

```sh
# on the Sprite, from a checkout of this repo
sudo LANE_REPO=owner/name LANE_APP_ID=... LANE_INSTALLATION_ID=... \
     LANE_REPORT_URL=https://api.sprites.dev/v1/gateway/... sh deploy/setup.sh
sprite-env services create lane --cmd /usr/bin/sudo \
     --args "-n,/opt/headless-lane/run.sh" --http-port 8080
```

`.github/workflows/tick.yml` knocks every 15 minutes when the repository variable
`LANE_ENABLED` is `true`. A manual knock:

```sh
curl -X POST -H "X-Tick-Secret: $SECRET" https://<sprite-url>/tick
```

## Tests

```sh
python3 -m unittest discover -s tests -t .
```

The lane's own tests cover the queue filter, the PR body format, the change-set rules,
the red-then-green proof against a real git repository, the tick secret, and the App
JWT signature. `kitchen/` is the small Thanksgiving codebase the starter issues are
about; `python3 -m kitchen 12 8` prints a thaw, roast and gravy plan.
