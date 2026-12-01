import json
import os
import tempfile
import unittest
from pathlib import Path

from cccswitcher import proxy


def usage(*windows):
    return {"windows": [{"kind": k, "name": n, "pct": p, "resets_at": r} for k, n, p, r in windows]}


class Decide(unittest.TestCase):
    config = {"caps": {"claude": 95.0, "codex": 99.0}, "short_cap": 98.0}

    def test_under_every_cap_stays_on(self):
        want = proxy.decide("claude", usage(("week", "week", 94.9, 100), ("short", "5h", 97, 50)), self.config)
        self.assertEqual((want["disable"], want["exclude"]), (False, []))

    def test_week_cap_turns_the_account_off_until_the_reset(self):
        want = proxy.decide("claude", usage(("week", "week", 95, 1000)), self.config)
        self.assertTrue(want["disable"])
        self.assertEqual(want["until"], 1000)

    def test_codex_uses_its_own_cap(self):
        self.assertFalse(proxy.decide("codex", usage(("week", "week", 98, 1)), self.config)["disable"])
        self.assertTrue(proxy.decide("codex", usage(("week", "week", 99, 1)), self.config)["disable"])

    def test_short_window_has_its_own_cap(self):
        self.assertFalse(proxy.decide("claude", usage(("short", "5h", 97.9, 1)), self.config)["disable"])
        self.assertTrue(proxy.decide("claude", usage(("short", "5h", 98, 1)), self.config)["disable"])

    def test_model_cap_only_excludes_that_model(self):
        want = proxy.decide("claude", usage(("week", "week", 40, 1), ("model", "Fable", 96, 1)), self.config)
        self.assertFalse(want["disable"])
        self.assertEqual(want["exclude"], ["claude-fable-*"])

    def test_model_pattern(self):
        self.assertEqual(proxy.model_pattern("Fable 5"), "claude-fable-*")
        self.assertEqual(proxy.model_pattern(""), "")


class Guard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = {k: os.environ.get(k) for k in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "CCC_PROXY_FILE")}
        os.environ["HOME"] = self.tmp.name
        for key in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "CCC_PROXY_FILE"):
            os.environ.pop(key, None)
        self.auth = Path(self.tmp.name) / "auth"
        self.auth.mkdir()
        self.config = {**proxy.DEFAULTS, "auth_dir": str(self.auth)}
        self.calls = []
        self.readings = {}

    def tearDown(self):
        for k, v in self.saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.tmp.cleanup()

    def account(self, name, provider="claude", **extra):
        (self.auth / name).write_text(json.dumps({"type": provider, "email": name, "access_token": "t", **extra}))

    def apply(self, config, path, body):
        """The fake management API: record the call and change the auth file as the proxy does."""
        self.calls.append((path, body))
        file = self.auth / body["name"]
        data = json.loads(file.read_text())
        data.update({k: v for k, v in body.items() if k != "name"})
        file.write_text(json.dumps(data))

    def round(self, now):
        return proxy.guard_round(self.config, now=now, fetch=lambda a: self.readings[a["name"]], apply=self.apply)

    def test_off_at_the_cap_and_on_after_the_reset(self):
        self.account("a.json")
        self.readings["a.json"] = usage(("week", "week", 96, 5000))
        state = self.round(1000)
        self.assertEqual(self.calls, [("auth-files/status", {"name": "a.json", "disabled": True})])
        self.assertTrue(state["accounts"]["a.json"]["disabled_by_guard"])
        self.round(1100)
        self.assertEqual(len(self.calls), 1)  # already off: nothing more to do
        self.readings["a.json"] = usage(("week", "week", 0, 9000))
        state = self.round(6000)
        self.assertEqual(self.calls[-1], ("auth-files/status", {"name": "a.json", "disabled": False}))
        self.assertFalse(state["accounts"]["a.json"]["disabled"])

    def test_an_account_turned_off_by_hand_stays_off(self):
        self.account("a.json", disabled=True)
        self.readings["a.json"] = usage(("week", "week", 1, 5000))
        self.round(1000)
        self.assertEqual(self.calls, [])

    def test_model_limit_excludes_and_restores(self):
        self.account("a.json")
        self.readings["a.json"] = usage(("week", "week", 10, 5000), ("model", "Fable", 99, 5000))
        self.round(1000)
        self.assertEqual(self.calls, [("auth-files/fields", {"name": "a.json", "excluded_models": ["claude-fable-*"]})])
        self.readings["a.json"] = usage(("week", "week", 10, 5000), ("model", "Fable", 2, 9000))
        self.round(2000)
        self.assertEqual(self.calls[-1], ("auth-files/fields", {"name": "a.json", "excluded_models": []}))

    def test_exclusions_set_by_someone_else_are_left_alone(self):
        self.account("a.json", excluded_models=["claude-opus-*"])
        self.readings["a.json"] = usage(("model", "Fable", 99, 5000))
        self.round(1000)
        self.assertEqual(self.calls, [])

    def test_unknown_usage_turns_the_account_off_only_after_the_wait(self):
        self.account("x.json", provider="codex")
        self.readings["x.json"] = usage(("week", "week", 10, 5000))
        self.round(1000)
        self.readings["x.json"] = {"error": "usage read failed"}
        self.round(1000 + 600)
        self.assertEqual(self.calls, [])
        state = self.round(1000 + 901)
        self.assertEqual(self.calls, [("auth-files/status", {"name": "x.json", "disabled": True})])
        self.assertEqual(state["accounts"]["x.json"]["reason"], "usage unknown")
        self.readings["x.json"] = usage(("week", "week", 10, 5000))
        self.round(3000)
        self.assertEqual(self.calls[-1], ("auth-files/status", {"name": "x.json", "disabled": False}))

    def test_find_account_needs_a_provider_when_the_email_has_two(self):
        self.account("claude-a.json", email="a@x.io")
        self.account("codex-a.json", provider="codex", email="a@x.io")
        with self.assertRaises(ValueError):
            proxy.find_account(self.config, "a@x.io", None)
        self.assertEqual(proxy.find_account(self.config, "a@x.io", "codex")["name"], "codex-a.json")
        with self.assertRaises(ValueError):
            proxy.find_account(self.config, "b@x.io", None)

    def test_rate_limited_read_uses_the_last_reading_and_waits(self):
        self.account("a.json")
        self.readings["a.json"] = usage(("week", "week", 10, 99999), ("model", "Fable", 20, 99999))
        self.round(1000)
        fetched = []
        def limited(account):
            fetched.append(account["name"])
            return {"error": "usage read rate limited", "rate_limited": True, "retry_after": 3000}
        proxy.guard_round(self.config, now=2000, fetch=limited, apply=self.apply)
        state = proxy.guard_round(self.config, now=2000 + 2000, fetch=limited, apply=self.apply)
        self.assertEqual(fetched, ["a.json"])  # no second read inside retry-after
        self.assertEqual(self.calls, [])        # still on: the last reading is under every cap
        self.assertFalse(state["accounts"]["a.json"]["disabled"])
        proxy.guard_round(self.config, now=2000 + 3001, fetch=limited, apply=self.apply)
        self.assertEqual(len(fetched), 2)       # read again after retry-after

    def test_rate_limited_account_turned_off_as_unknown_comes_back(self):
        self.account("a.json", disabled=True)
        state = proxy.read_json(proxy.state_path(), {}) or {}
        proxy.atomic_write_json(proxy.state_path(), {"accounts": {"a.json": {
            "disabled_by_guard": True, "read_at": 0, "error": "usage read failed (HTTP 429)",
            "windows": [{"kind": "week", "name": "week", "pct": 99.0, "resets_at": 500}]}}})
        self.readings["a.json"] = {"error": "usage read rate limited", "rate_limited": True, "retry_after": 60}
        self.round(1000)  # the 99 % window reset at 500, so it counts as 0 %
        self.assertEqual(self.calls, [("auth-files/status", {"name": "a.json", "disabled": False})])

    def test_long_expired_login_is_turned_off_as_needs_login(self):
        self.account("a.json", expired="1970-01-01T00:00:10Z")
        self.readings["a.json"] = usage(("week", "week", 1, 99999))
        state = self.round(10 + proxy.DEAD_LOGIN_AFTER + 1)
        self.assertEqual(self.calls, [("auth-files/status", {"name": "a.json", "disabled": True})])
        self.assertTrue(state["accounts"]["a.json"]["error"].startswith("needs login"))

    def test_a_renewed_login_comes_back_on(self):
        self.account("a.json", expired="1970-01-01T00:00:10Z")
        self.readings["a.json"] = usage(("week", "week", 1, 99999))
        self.round(5000)                       # dead login: turned off by the guard
        (self.auth / "a.json").unlink()        # the login from the app replaces the file
        state = self.round(5100)
        self.assertNotIn("a.json", state["accounts"])
        self.account("a.json", disabled=True)  # new file, still off
        state = self.round(5200)
        self.assertEqual(self.calls[-1], ("auth-files/status", {"name": "a.json", "disabled": False}))
        self.assertFalse(state["accounts"]["a.json"]["disabled"])
        self.assertEqual(state["missing"], {})

    def test_off_by_hand_stays_off_even_after_the_guard_turned_it_off(self):
        self.account("a.json")
        self.readings["a.json"] = usage(("week", "week", 96, 99999))
        self.round(1000)                                    # off by the guard (cap)
        self.apply(self.config, "auth-files/status", {"name": "a.json", "disabled": True})
        proxy.mark_by_hand("a.json")                        # `ccc proxy disable`
        self.readings["a.json"] = usage(("week", "week", 1, 99999))
        state = self.round(2000)                            # under the cap again
        self.assertTrue(state["accounts"]["a.json"]["disabled"])

    def test_state_file_holds_no_token(self):
        self.account("a.json")
        self.readings["a.json"] = usage(("week", "week", 10, 5000))
        self.round(1000)
        self.assertNotIn("access_token", proxy.state_path().read_text())
        self.assertIn("a.json", proxy.render(json.loads(proxy.state_path().read_text()), now=1010))


class Clients(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = {k: os.environ.get(k) for k in ("HOME", "CLAUDE_CONFIG_DIR", "CODEX_HOME")}
        home = Path(self.tmp.name)
        os.environ.update(HOME=str(home), CLAUDE_CONFIG_DIR=str(home / ".claude"), CODEX_HOME=str(home / ".codex"))
        (home / ".claude").mkdir()
        (home / ".codex").mkdir()
        self.settings, self.toml = home / ".claude" / "settings.json", home / ".codex" / "config.toml"

    def tearDown(self):
        for k, v in self.saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.tmp.cleanup()

    def test_on_then_off_restores_both_files(self):
        self.settings.write_text(json.dumps({"model": "m", "env": {"KEEP": "1"}}))
        before = 'model = "gpt"\n\n[features]\ngoals = true\n'
        self.toml.write_text(before)
        proxy.point_on("http://127.0.0.1:8317/", "secret-key")
        settings = json.loads(self.settings.read_text())
        self.assertEqual(settings["env"], {"KEEP": "1", "ANTHROPIC_BASE_URL": "http://127.0.0.1:8317",
                                           "ANTHROPIC_AUTH_TOKEN": "secret-key"})
        text = self.toml.read_text()
        self.assertTrue(text.startswith('model_provider = "cliproxyapi"'))  # before the first table
        self.assertIn('base_url = "http://127.0.0.1:8317/v1"', text)
        self.assertEqual(proxy.pointed(), {"claude": "http://127.0.0.1:8317", "codex": True})
        proxy.point_on("http://other:1", "key2")  # a second `on` replaces, never doubles
        self.assertEqual(self.toml.read_text().count("[model_providers.cliproxyapi]"), 1)
        proxy.point_off()
        self.assertEqual(json.loads(self.settings.read_text()), {"model": "m", "env": {"KEEP": "1"}})
        self.assertEqual(self.toml.read_text().strip(), before.strip())
        self.assertEqual(proxy.pointed(), {"claude": None, "codex": False})

    def test_an_own_model_provider_is_not_overwritten(self):
        self.toml.write_text('model_provider = "mine"\n')
        with self.assertRaises(ValueError):
            proxy.patch_codex(self.toml.read_text(), "http://x", "k")

    def test_login_command_tunnels_the_callback_port(self):
        argv = proxy.login_command({**proxy.DEFAULTS, "host": "box"}, "claude")
        self.assertEqual(argv[:4], ["ssh", "-t", "-L", "54545:127.0.0.1:54545"])
        self.assertIn("-claude-login -no-browser", argv[-1])
        self.assertNotIn("-no-browser", proxy.login_command(dict(proxy.DEFAULTS), "codex")[-1])


if __name__ == "__main__":
    unittest.main()
