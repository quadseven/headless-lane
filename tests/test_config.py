"""Unit tests for lane.config environment loading and validation."""

import dataclasses
import os
import unittest
import unittest.mock

from lane import config

REQUIRED_ENV = {
    "LANE_REPO": "owner/repo",
    "LANE_APP_ID": "12345",
    "LANE_INSTALLATION_ID": "67890",
}


class ConfigLoadTests(unittest.TestCase):
    def test_missing_or_blank_required_env_vars_raise_system_exit(self):
        for missing_var in ("LANE_REPO", "LANE_APP_ID", "LANE_INSTALLATION_ID"):
            for blank_value in (None, "", "   \t\n"):
                with self.subTest(var=missing_var, value=blank_value):
                    env = dict(REQUIRED_ENV)
                    if blank_value is None:
                        del env[missing_var]
                    else:
                        env[missing_var] = blank_value
                    with self.assertRaises(SystemExit) as ctx:
                        config.load(env)
                    self.assertIn(missing_var, str(ctx.exception))

    def test_loads_defaults_and_strips_required_values(self):
        cfg = config.load(
            {
                "LANE_REPO": "  owner/repo  ",
                "LANE_APP_ID": "\t12345\n",
                "LANE_INSTALLATION_ID": " 67890 ",
            }
        )
        self.assertEqual(cfg.repo, "owner/repo")
        self.assertEqual(cfg.app_id, "12345")
        self.assertEqual(cfg.installation_id, "67890")
        self.assertEqual(cfg.label, "lane:sprite")
        self.assertEqual(cfg.claimed_label, "lane:claimed")
        self.assertEqual(cfg.key_path, "/var/lib/headless-lane/app.pem")
        self.assertEqual(cfg.report_url, "")
        self.assertEqual(cfg.workdir, "/var/lib/headless-lane/work")
        self.assertEqual(cfg.sandbox, "/var/lib/headless-lane-sandbox")
        self.assertEqual(cfg.login_template, "/var/lib/headless-lane/agent-login")
        self.assertEqual(cfg.check_cmd, "python3 -P -m unittest discover -s tests -t .")
        self.assertIn("claude -p --output-format json", cfg.agent_cmd)
        self.assertEqual(cfg.agent_user, "")
        self.assertEqual(cfg.max_minutes, 15)
        self.assertEqual(cfg.tick_secret_path, "/var/lib/headless-lane/tick-secret")
        self.assertEqual(cfg.api, "https://api.github.com")
        self.assertEqual(cfg.heartbeat_seconds, 120.0)

    def test_custom_overrides_replace_all_optional_defaults(self):
        env = dict(
            REQUIRED_ENV,
            LANE_LABEL="lane:custom",
            LANE_CLAIMED_LABEL="lane:taken",
            LANE_KEY_PATH="/srv/lane/key.pem",
            LANE_REPORT_URL="https://example.com/v1/gateway/report",
            LANE_WORKDIR="/srv/lane/work",
            LANE_SANDBOX="/srv/lane/sandbox",
            LANE_LOGIN_TEMPLATE="/srv/lane/login",
            LANE_CHECK_CMD="python3 -P -m unittest",
            LANE_AGENT_CMD="agent --json",
            LANE_AGENT_USER="lane-agent",
            LANE_MAX_MINUTES="25",
            LANE_TICK_SECRET_PATH="/srv/lane/secret",
            LANE_HEARTBEAT_SECONDS="45.5",
        )
        cfg = config.load(env)
        self.assertEqual(cfg.label, "lane:custom")
        self.assertEqual(cfg.claimed_label, "lane:taken")
        self.assertEqual(cfg.key_path, "/srv/lane/key.pem")
        self.assertEqual(cfg.report_url, "https://example.com/v1/gateway/report")
        self.assertEqual(cfg.workdir, "/srv/lane/work")
        self.assertEqual(cfg.sandbox, "/srv/lane/sandbox")
        self.assertEqual(cfg.login_template, "/srv/lane/login")
        self.assertEqual(cfg.check_cmd, "python3 -P -m unittest")
        self.assertEqual(cfg.agent_cmd, "agent --json")
        self.assertEqual(cfg.agent_user, "lane-agent")
        self.assertEqual(cfg.max_minutes, 25)
        self.assertEqual(cfg.tick_secret_path, "/srv/lane/secret")
        self.assertEqual(cfg.heartbeat_seconds, 45.5)

    def test_config_is_frozen_and_reads_os_environ_when_env_omitted(self):
        with unittest.mock.patch.dict(os.environ, REQUIRED_ENV, clear=True):
            cfg = config.load()
        self.assertEqual(cfg.repo, "owner/repo")
        with self.assertRaises(dataclasses.FrozenInstanceError):
            cfg.repo = "other/repo"


if __name__ == "__main__":
    unittest.main()
