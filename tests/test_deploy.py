"""Exercise the real CLI, Git fetch and archive, with no network or Apple services."""

import contextlib
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import resign


def git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()


class DeployTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.enterContext(patch.dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull,
                                     GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="file"))
        self.enterContext(patch.object(resign, "BASE", self.base))
        self.settings = dict(keys=["execute", "wtfu"], team="TEAM", device="test-phone")
        self.enterContext(patch.object(resign, "configuration", return_value=self.settings))
        (self.base / "projects").mkdir()
        self.latest = {}
        self.local = {}
        self.installs = []
        self.builds = []
        for key in self.settings["keys"]:
            upstream = self.base / (key + "-remote")
            upstream.mkdir()
            git(upstream, "init", "-q", "-b", "main")
            subdir = "ios" if key == "execute" else ""
            source = upstream / subdir / "source"
            source.parent.mkdir(exist_ok=True)
            source.write_text("local-" + key)
            git(upstream, "add", ".")
            self.local[key] = self.commit(upstream)
            checkout = self.base / key
            git(self.base, "clone", "-q", str(upstream), str(checkout))
            git(checkout, "switch", "-q", "-c", "development")
            working = checkout / subdir / "source"
            working.write_text("staged")
            git(checkout, "add", ".")
            working.write_text("unstaged")
            source.write_text("remote-" + key)
            self.latest[key] = self.commit(upstream)
            (self.base / "projects" / (key + ".toml")).write_text(
                f'name="{key}"\npath="{checkout}"\nsubdir="{subdir}"\n'
                f'project="{key}.xcodeproj"\nscheme="{key}"\nbundle_id="test.{key}"\n')

        real_run = resign.run

        def run(*args, **kwargs):
            if args[0] in ("git", "tar"):
                return real_run(*args, **kwargs)
            self.assertEqual(args[:5], ("xcrun", "devicectl", "device", "install", "app"))
            self.installs.append(args[7].stem)

        def build(app, directory, device, profiles, deadlines):
            self.builds.append((app.key, (directory / "source").read_text(), deadlines[app.bundle_id]))
            product = directory / (app.key + ".app")
            product.mkdir()
            (product / "Info.plist").write_bytes(plistlib.dumps({
                "CFBundleVersion": "1", "CFBundleShortVersionString": "1.0",
            }))
            return product, {app.bundle_id: 700000}

        self.enterContext(patch.object(resign, "run", side_effect=run))
        self.enterContext(patch.object(resign, "now", return_value=1000))
        self.enterContext(patch.object(resign, "CACHES", []))
        self.enterContext(patch.object(resign.Project, "build", build))
        self.enterContext(patch.object(resign.Project, "device_info", return_value={"url": "old"}))
        self.enterContext(patch.object(resign.Project, "confirm_install", return_value={"url": "new"}))

    @staticmethod
    def commit(repo):
        git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qam", "test")
        return git(repo, "rev-parse", "HEAD")

    def deploy(self, *args):
        self.stderr = io.StringIO()
        with patch.object(sys, "argv", ["resign", "deploy", *args]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(self.stderr):
            return resign.main()

    def receipt(self, key):
        return self.base / "apps" / key / "state.json"

    def test_all_latest_pins_remote_commits_without_touching_local_work(self):
        self.assertEqual(self.deploy("--all", "--latest"), 0)
        self.assertEqual(self.installs, self.settings["keys"])
        for key, source, _ in self.builds:
            self.assertEqual(source, "remote-" + key)
            self.assertEqual(json.loads(self.receipt(key).read_bytes())["commit"], self.latest[key])
            repo = self.base / key
            self.assertEqual(git(repo, "branch", "--show-current"), "development")
            self.assertEqual(git(repo, "rev-parse", "HEAD"), self.local[key])
            self.assertEqual(git(repo, "rev-parse", "main"), self.local[key])
            path = "ios/source" if key == "execute" else "source"
            self.assertEqual(git(repo, "show", ":" + path), "staged")
            self.assertEqual((repo / path).read_text(), "unstaged")

    def test_failed_fetch_keeps_receipt_and_continues_without_stale_fallback(self):
        self.assertEqual(self.deploy("execute"), 0)
        before = self.receipt("execute").read_bytes()
        git(self.base / "execute-remote", "branch", "-m", "renamed")
        self.installs.clear()
        self.assertEqual(self.deploy("--latest", "--all"), 1)
        self.assertIn("execute:", self.stderr.getvalue())
        self.assertEqual(self.installs, ["wtfu"])
        self.assertEqual(self.receipt("execute").read_bytes(), before)
        self.assertEqual(json.loads(self.receipt("wtfu").read_bytes())["commit"], self.latest["wtfu"])

    def test_local_all_and_single_latest_with_renew(self):
        self.assertEqual(self.deploy("--all"), 0)
        self.assertEqual([b[1] for b in self.builds], ["local-execute", "local-wtfu"])
        with patch.object(resign.Project, "cached_profiles", return_value=[(None, "test.wtfu", 500000)]):
            self.assertEqual(self.deploy("wtfu", "--latest", "--renew"), 0)
        self.assertEqual(self.builds[-1], ("wtfu", "remote-wtfu", 500000))

    def test_target_is_explicit_and_unambiguous(self):
        for args in [(), ("--latest",), ("execute", "--all"), ("--all", "wtfu", "--latest")]:
            with self.subTest(args=args), self.assertRaises(SystemExit) as error:
                self.deploy(*args)
            self.assertEqual(error.exception.code, 2)
        self.assertFalse(self.builds)
