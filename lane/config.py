"""Lane configuration, read from the environment only.

Nothing is baked in, so the same code runs as a Sprite service or as a
Kubernetes Deployment: only the environment changes.
"""

import dataclasses
import os


@dataclasses.dataclass(frozen=True)
class Config:
    repo: str                 # owner/name, the ONE repository the lane may touch
    label: str                # issues carrying this label are the queue
    claimed_label: str        # set on an issue the moment the lane claims it
    app_id: str               # the lane's own GitHub App
    installation_id: str
    key_path: str             # the App's private key, on the persistent volume
    report_url: str           # Sprites connector gateway URL ('' = reports off)
    workdir: str              # the lane's root-owned clones live here
    sandbox: str              # the agent's plain-file copies live here
    login_template: str       # root-owned copy of the agent's Claude login
    check_cmd: str            # the repository's own checks
    agent_cmd: str            # the coding agent, run with the prompt on stdin
    agent_user: str           # run the agent as this user ('' = same user)
    max_minutes: int          # wall-clock cap for one ticket
    tick_secret_path: str     # shared secret the /tick caller must present
    api: str = "https://api.github.com"
    heartbeat_seconds: float = 120.0


def load(env=None) -> Config:
    e = os.environ if env is None else env

    def need(name):
        value = e.get(name, "").strip()
        if not value:
            raise SystemExit("missing required setting " + name)
        return value

    return Config(
        repo=need("LANE_REPO"),
        label=e.get("LANE_LABEL", "lane:sprite"),
        claimed_label=e.get("LANE_CLAIMED_LABEL", "lane:claimed"),
        app_id=need("LANE_APP_ID"),
        installation_id=need("LANE_INSTALLATION_ID"),
        key_path=e.get("LANE_KEY_PATH", "/var/lib/headless-lane/app.pem"),
        report_url=e.get("LANE_REPORT_URL", ""),
        workdir=e.get("LANE_WORKDIR", "/var/lib/headless-lane/work"),
        sandbox=e.get("LANE_SANDBOX", "/var/lib/headless-lane-sandbox"),
        login_template=e.get("LANE_LOGIN_TEMPLATE", "/var/lib/headless-lane/agent-login"),
        check_cmd=e.get("LANE_CHECK_CMD", "python3 -P -m unittest discover -s tests -t ."),
        agent_cmd=e.get(
            "LANE_AGENT_CMD",
            "claude -p --output-format json --max-turns 40 --permission-mode acceptEdits"
            " --allowedTools Read,Edit,Write,Glob,Grep"
            " --disallowedTools Bash,WebFetch,WebSearch,'Read(~/**)','Edit(~/**)','Write(~/**)'",
        ),
        agent_user=e.get("LANE_AGENT_USER", ""),
        max_minutes=int(e.get("LANE_MAX_MINUTES", "15")),
        tick_secret_path=e.get("LANE_TICK_SECRET_PATH", "/var/lib/headless-lane/tick-secret"),
        heartbeat_seconds=float(e.get("LANE_HEARTBEAT_SECONDS", "120")),
    )
