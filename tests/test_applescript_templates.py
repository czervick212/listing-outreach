"""Render every Apple Mail AppleScript template with dummy inputs and check the f-string
didn't leak a Python literal into it. An undoubled `{"a", "b"}` inside an f-string is a set
literal, so Python interpolates its repr — `{'a', 'b'}`, single quotes — and AppleScript
rejects the whole script (-2741). That broke every Apple Mail follow-up in 0.8.0.

Run from the repo root:  python3 -m unittest discover tests
Nothing is sent: subprocess.run is replaced, so osascript never runs."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "listing-outreach", "lib"))
import lo_mail  # noqa: E402

SEND = {"subject": "Retail space — 123 Main St", "body": "Hi Pat,\nSee attached.",
        "email": "pat@example.com", "to": "pat@example.com", "sent_mid": "<abc@example.com>"}


def render(fn, *args, **kw):
    """Call fn with osascript stubbed out; return every script it would have run."""
    scripts = []

    def fake_run(cmd, *a, **k):
        scripts.append(cmd[cmd.index("-e") + 1])
        return mock.Mock(returncode=0, stdout="ok", stderr="")

    with mock.patch.object(lo_mail.subprocess, "run", fake_run):
        fn(*args, **kw)
    return scripts


class AppleScriptTemplates(unittest.TestCase):
    def check(self, scripts):
        self.assertTrue(scripts, "no AppleScript was rendered")
        for s in scripts:
            self.assertNotIn("{'", s, "a Python literal leaked into the AppleScript:\n" + s)

    def test_open_draft(self):
        self.check(render(lo_mail._mac_open_one, SEND, "/tmp/flyer.pdf", "me@example.com"))

    def test_send_now(self):
        self.check(render(lo_mail._mac_send_one, SEND, "/tmp/flyer.pdf", "me@example.com"))

    def test_cleanup(self):
        self.check(render(lo_mail._mac_cleanup, "Retail space", "2026-10-12", "Exchange"))
        self.check(render(lo_mail._mac_cleanup, "Retail space", "2026-10-12", "Exchange",
                          all_dates=True))

    def test_followup(self):
        for flyer in (None, "/tmp/flyer.pdf"):
            scripts = render(lo_mail._mac_followup, SEND, "Circling back.", "me@example.com",
                             flyer=flyer)
            self.check(scripts)
            self.assertIn('{"Sent Items", "Sent Messages", "Sent", "Sent Mail"}', scripts[0])


if __name__ == "__main__":
    unittest.main()
