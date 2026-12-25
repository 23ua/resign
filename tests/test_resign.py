import datetime as dt
import hashlib
import json
import os
import plistlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import resign as signing


APP, WIDGET = "me.23ua.execute", "me.23ua.execute.widgets"
TEAM = "83JJ24U747"
DEVICE = "00008150-0000000000000000"
NOW = 1800000000
WEEK = 7 * 24 * signing.HOUR


def profile(bundle, deadline=NOW + WEEK):
    return {
        "Entitlements": {
            "application-identifier": TEAM + "." + bundle,
            "com.apple.security.application-groups": ["group." + APP],
            "com.apple.developer.healthkit": bundle == APP,
        },
        "ExpirationDate": dt.datetime.fromtimestamp(deadline, dt.timezone.utc).replace(tzinfo=None),
        "ProvisionedDevices": [DEVICE],
    }


class RenewalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.mock("BASE", Path(tmp.name))
        self.project = signing.project("execute", {"team": TEAM, "device": DEVICE}, Path(signing.__file__).parent)
        self.root = self.project.root
        self.root.mkdir(parents=True)
        self.cache = self.root / "Profiles"
        self.cache.mkdir()
        self.mock("CACHES", [self.cache])
        self.mock("now", return_value=NOW)
        self.run = self.mock("run")
        self.info = self.mock("device_info", return_value={
            "url": "old", "version": "1.0", "bundleVersion": "1",
        })
        self.archive = self.root / ("a" * 40 + ".tar")
        self.archive.write_bytes(b"source")
        self.state = dict(commit="a" * 40, device=DEVICE, installed=self.info.return_value,
                          expires={APP: NOW + WEEK, WIDGET: NOW + signing.WINDOW},
                          sha256=hashlib.sha256(b"source").hexdigest())
        self.app = self.root / "Execute.app"
        for bundle, path in [(APP, self.app), (WIDGET, self.app / "PlugIns/ExecuteWidgets.appex")]:
            path.mkdir(parents=True)
            (path / "Info.plist").write_bytes(plistlib.dumps({
                "CFBundleIdentifier": bundle, "CFBundleShortVersionString": "1.0",
                "CFBundleVersion": "1",
            }))

    def mock(self, name, *args, **kwargs):
        context = patch.object(self.project if hasattr(signing.Project, name) else signing, name, *args, **kwargs)
        self.addCleanup(context.stop)
        return context.start()

    def test_not_due_checks_for_new_install_without_building(self):
        self.state["expires"][WIDGET] += 1
        self.project.refresh(self.state)
        self.info.assert_called_once_with(DEVICE)
        self.run.assert_not_called()

    def test_offline_waits_unless_due_or_forced(self):
        self.info.side_effect = RuntimeError("offline")
        with self.assertRaisesRegex(RuntimeError, "offline"):
            self.project.refresh(self.state)
        self.state["expires"][WIDGET] += 1
        self.project.refresh(self.state)
        with self.assertRaisesRegex(RuntimeError, "offline"):
            self.project.refresh(self.state, renew=True)
        self.run.assert_not_called()

    def test_xcode_handoff_uses_installed_number_and_keeps_exact_binary_on_renewal(self):
        self.state["expires"][WIDGET] += 1
        self.mock("AGENT", self.root / "agent").touch()
        receipt = self.root / "state.json"
        receipt.write_text(json.dumps(self.state))
        inputs = [p / "Info.plist" for _, p in self.project.parts(self.app)]
        env = dict(ACTION="build", PLATFORM_NAME="iphoneos", CONFIGURATION="Debug",
                   TARGET_BUILD_DIR=str(self.root))
        for i, path in enumerate(inputs):
            env[f"SCRIPT_INPUT_FILE_{i}"] = str(path)
            env[f"SCRIPT_OUTPUT_FILE_{i}"] = str(self.root / f"{i}.plist")
        dates = {APP: NOW + WEEK, WIDGET: NOW + WEEK}
        self.mock("verify", return_value=dates)
        self.run.return_value = b"captured"
        with patch.dict(os.environ, env, clear=True):
            self.project.stamp()
            for i, path in enumerate(inputs):
                path.write_bytes((self.root / f"{i}.plist").read_bytes())
            number = plistlib.loads(inputs[0].read_bytes())["CFBundleVersion"]
            self.assertEqual(plistlib.loads(inputs[1].read_bytes())["CFBundleVersion"], number)
            self.project.capture()
        installed = dict(self.state["installed"], url="manual", bundleVersion=number)
        self.info.return_value = installed

        def unpack(*args, **kwargs):
            if args[0] == "tar" and args[2].name == "Execute.tar":
                for i, (_, path) in enumerate(self.project.parts(args[-1] / "Execute.app")):
                    path.mkdir(parents=True)
                    (path / "Info.plist").write_bytes(inputs[i].read_bytes())

        self.run.side_effect = unpack
        build = self.mock("build", return_value=(self.root / "donor.app", dates))
        self.project.refresh(self.state)
        build.assert_not_called()
        adopted = json.loads(receipt.read_text())
        self.assertEqual(adopted["xcode"], "Debug")
        self.assertEqual(adopted["installed"], installed)
        self.assertEqual(adopted["expires"], dates)

        self.info.side_effect = [installed, installed, dict(installed, url="renewed")]
        later = {key: value + 100 for key, value in dates.items()}
        resign = self.mock("resign", return_value=later)
        self.project.refresh(adopted, renew=True)
        self.assertEqual(self.run.call_args.args[7], resign.call_args.args[0])
        self.assertEqual(resign.call_args.args[1], self.root / "donor.app")
        updated = json.loads(receipt.read_text())
        self.assertEqual(updated["productHash"], adopted["productHash"])
        self.assertEqual(updated["expires"], later)
        self.assertEqual(updated["installed"]["bundleVersion"], number)

    def test_corrupt_xcode_product_cannot_replace_previous_receipt(self):
        folder = self.root / "builds/1234.56.78"
        folder.mkdir(parents=True)
        (folder / "Execute.tar").write_bytes(b"changed")
        (folder / "build.json").write_text('{"sha256":"different"}')
        self.info.return_value = dict(self.state["installed"], url="manual", bundleVersion=folder.name)
        with self.assertRaisesRegex(RuntimeError, "product changed"):
            self.project.refresh(self.state)
        self.run.assert_not_called()
        self.assertFalse((self.root / "state.json").exists())

    def test_pruning_keeps_installed_product_and_reserved_numbers(self):
        for number in ("1234.56.78", "2222.22.22"):
            folder = self.root / "builds" / number
            folder.mkdir(parents=True)
            archive = folder / "Execute.tar"
            archive.touch()
            os.utime(archive, (1, 1))
        self.project.prune_products("1234.56.78")
        self.assertTrue((self.root / "builds/1234.56.78/Execute.tar").exists())
        self.assertTrue(folder.exists())
        self.assertFalse(archive.exists())

    def test_widget_triggers_renewal_from_pinned_archive(self):
        build = self.mock("build", return_value=(self.app, {APP: NOW + WEEK + 1, WIDGET: NOW + WEEK}))
        self.info.side_effect = [self.state["installed"], self.state["installed"],
                                 dict(self.state["installed"], url="new")]
        self.project.refresh(self.state)
        self.assertEqual(build.call_args.args[3], self.state["expires"])
        self.assertEqual(self.run.call_args.args[:5], ("xcrun", "devicectl", "device", "install", "app"))
        receipt = json.loads((self.root / "state.json").read_text())
        self.assertEqual(receipt["installed"]["url"], "new")
        self.assertEqual(receipt["commit"], "a" * 40)
        self.assertEqual(receipt["expires"][WIDGET], NOW + WEEK)

    def test_external_install_prevents_downgrade(self):
        self.info.return_value = dict(self.state["installed"], url="manual")
        with self.assertRaisesRegex(RuntimeError, "replaced"):
            self.project.refresh(self.state)
        self.run.assert_not_called()

    def test_changed_snapshot_refused(self):
        self.archive.write_bytes(b"changed")
        with self.assertRaisesRegex(RuntimeError, "source changed"):
            self.project.refresh(self.state)
        self.run.assert_not_called()

    def test_failed_install_keeps_last_confirmed_state(self):
        self.mock("build", return_value=(self.app, {APP: NOW + WEEK, WIDGET: NOW + WEEK}))
        receipt = self.root / "state.json"
        receipt.write_text(json.dumps(self.state))
        self.run.side_effect = [b"", RuntimeError("phone disconnected")]
        with self.assertRaisesRegex(RuntimeError, "disconnected"):
            self.project.refresh(self.state)
        self.assertEqual(json.loads(receipt.read_text()), self.state)

    def test_initial_renewal_uses_cached_dates_and_pins_only_after_success(self):
        prior = NOW + WEEK - 100
        self.mock("snapshot", return_value=("new", b"committed source"))
        self.mock("cached_profiles", return_value=[(None, APP, prior), (None, WIDGET, prior - 2)])
        build = self.mock("build", return_value=(self.app, {APP: NOW + WEEK, WIDGET: NOW + WEEK}))
        old = self.state["installed"]
        self.info.side_effect = [old, old, RuntimeError("disconnected"), dict(old, url="updated")]
        with patch.object(signing.time, "sleep"):
            self.project.refresh(None, device=DEVICE, renew=True)
        self.assertEqual(build.call_args.args[3], {APP: prior, WIDGET: prior - 2})
        self.assertEqual((self.root / "new.tar").read_bytes(), b"committed source")
        self.assertEqual(json.loads((self.root / "state.json").read_text())["commit"], "new")

    def test_racing_manual_install_cancels_before_device_write(self):
        self.mock("build", return_value=(self.app, {APP: NOW + WEEK, WIDGET: NOW + WEEK}))
        old = self.state["installed"]
        self.info.side_effect = [old, dict(old, url="new")]
        with self.assertRaisesRegex(RuntimeError, "changed during"):
            self.project.refresh(self.state)
        self.assertEqual(self.run.call_count, 1)
        self.assertEqual(self.run.call_args.args[0], "tar")

    def test_unchanged_installation_is_not_success(self):
        with patch.object(signing.time, "sleep"), self.assertRaisesRegex(RuntimeError, "confirm"):
            self.project.confirm_install(DEVICE, self.app, self.state["installed"])

    def test_urgent_warning_uses_earlier_expiry(self):
        with patch.object(signing.subprocess, "run") as send:
            self.project.notify("offline", self.state)
            self.assertNotIn("24h", send.call_args.args[0][-1])
            self.state["expires"][WIDGET] = NOW + 24 * signing.HOUR
            self.project.notify("offline", self.state)
            self.assertIn("24h", send.call_args.args[0][-1])

    def test_cache_excludes_other_apps_and_devices_and_restores_on_failure(self):
        entries = {"app": profile(APP, NOW), "widget": profile(WIDGET, NOW),
                   "other": profile("other"), "fresh": profile(APP),
                   "unpaired": dict(profile(APP, NOW), ProvisionedDevices=["other"])}
        for name in entries:
            (self.cache / (name + ".mobileprovision")).write_text(name)
        self.mock("decode", side_effect=lambda path: entries[path.stem])
        profiles = list(self.project.cached_profiles(DEVICE))
        with self.assertRaisesRegex(RuntimeError, "build failed"):
            with self.project.request_profiles(profiles, self.state["expires"] | {APP: NOW}):
                self.assertEqual({p.stem for p in self.cache.iterdir()}, {"fresh", "unpaired", "other"})
                raise RuntimeError("build failed")
        self.assertEqual({p.read_text() for p in self.cache.iterdir()}, set(entries))

    def test_reject_stale_or_wrong_profiles_and_missing_entitlements(self):
        deadlines = {APP: NOW + WEEK - 1, WIDGET: NOW + WEEK - 1}
        decode = self.mock("decode")
        for problem in ("stale widget", "device", "health", "app group", "bundle", None):
            with self.subTest(problem=problem):
                app, widget = profile(APP), profile(WIDGET)
                signed = [profile(b)["Entitlements"] for b in (APP, WIDGET)]
                if problem == "stale widget":
                    widget = profile(WIDGET, deadlines[WIDGET])
                elif problem == "device":
                    app["ProvisionedDevices"] = ["other"]
                elif problem == "health":
                    signed[0].pop("com.apple.developer.healthkit")
                elif problem == "app group":
                    widget["Entitlements"]["com.apple.security.application-groups"] = []
                elif problem == "bundle":
                    widget = profile(APP)
                decode.side_effect = [app, widget]
                self.run.side_effect = [b"", *map(plistlib.dumps, signed)]
                if problem:
                    with self.assertRaises(RuntimeError):
                        self.project.verify(self.app, DEVICE, deadlines)
                else:
                    self.assertEqual(self.project.verify(self.app, DEVICE, deadlines)[APP], NOW + WEEK)

    def test_scheduler_runs_installed_copy(self):
        config = signing.agent_config()
        self.assertEqual(config["StartInterval"], 21600)
        self.assertEqual(config["ProgramArguments"][1:], ["check", "--all", "--scheduled"])

    def test_wtfu_has_one_profile_and_checks_alarmkit_usage(self):
        app = signing.project("wtfu", {"team": TEAM, "device": DEVICE}, Path(signing.__file__).parent)
        self.assertNotEqual(app.root, self.root)
        self.assertNotEqual(app.stash, self.project.stash)
        self.assertEqual(app.bundles, ("me.23ua.WTFU",))
        product = app.root / "WTFU.app"
        product.mkdir(parents=True)
        info = {"CFBundleIdentifier": app.bundle_id}
        p = profile(app.bundle_id)
        p["Entitlements"] = {"application-identifier": TEAM + "." + app.bundle_id}
        self.mock("decode", return_value=p)
        self.run.return_value = plistlib.dumps(p["Entitlements"])
        (product / "Info.plist").write_bytes(plistlib.dumps(info))
        with self.assertRaisesRegex(RuntimeError, "Info.plist"):
            app.verify(product, DEVICE, None)
        info["NSAlarmKitUsageDescription"] = "Wake up"
        (product / "Info.plist").write_bytes(plistlib.dumps(info))
        self.assertEqual(app.verify(product, DEVICE, None), {app.bundle_id: NOW + WEEK})
        self.assertFalse(app.matches(profile(APP), app.bundle_id, DEVICE))

    def test_a_failure_cannot_skip_the_second_project(self):
        settings = dict(keys=["execute", "wtfu"], team=TEAM, device=DEVICE)
        args = signing.argparse.Namespace(all=True, command="check", scheduled=True)
        def load(key, settings):
            return original(key, settings, Path(signing.__file__).parent)
        original = signing.project
        with patch.object(signing, "project", side_effect=load), patch.object(
                signing, "perform", side_effect=[RuntimeError("problem"), None]) as perform:
            self.assertEqual(signing.dispatch(args, settings), 1)
            self.assertEqual([c.args[0].key for c in perform.call_args_list], settings["keys"])
            for key in settings["keys"]:
                self.assertTrue((signing.BASE / "apps" / key / "refresh.log").exists())

    def test_migration_keeps_archive_and_phone_identity_and_is_idempotent(self):
        legacy = self.mock("LEGACY", signing.BASE / "legacy")
        legacy.mkdir()
        (legacy / "state.json").write_text(json.dumps(self.state))
        old = legacy / self.archive.name
        old.write_bytes(b"wrong")
        with self.assertRaisesRegex(RuntimeError, "checksum"):
            signing.import_execute(self.project)
        old.write_bytes(b"source")
        self.archive.unlink()
        signing.import_execute(self.project)
        self.assertEqual(self.project.state(), self.state)
        self.assertEqual(self.archive.read_bytes(), old.read_bytes())
        (legacy / "state.json").write_text("bad")
        signing.import_execute(self.project)
        self.assertEqual(self.project.state(), self.state)

    def test_receipt_must_match_device_and_expected_bundles(self):
        for key, value in (("device", "other"), ("expires", {"me.23ua.WTFU": NOW})):
            (self.root / "state.json").write_text(json.dumps(self.state | {key: value}))
            with self.assertRaisesRegex(RuntimeError, "Receipt"):
                self.project.state()
