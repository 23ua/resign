#!/usr/bin/env python3
"""Renew local Xcode installs on a paired iPhone. Requires Python 3.11+ and Xcode."""

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass, field


HOME = Path.home()
BASE = HOME / "Library/Application Support/Resign"
TOOL = BASE / "resign.py"
CLI = HOME / ".local/bin/resign"
LABEL = "me.23ua.resign"
LEGACY = HOME / "Library/Application Support/ExecuteSigning"
OLD_LABEL = "me.23ua.execute.refresh-signing"
OLD_AGENT = HOME / "Library/LaunchAgents" / (OLD_LABEL + ".plist")
AGENT = HOME / "Library/LaunchAgents" / (LABEL + ".plist")
DOMAIN = f"gui/{os.getuid()}"
CACHES = [
    HOME / "Library/Developer/Xcode/UserData/Provisioning Profiles",
    HOME / "Library/MobileDevice/Provisioning Profiles",
]
HOUR = 3600
WINDOW = 72 * HOUR
BUILD_NUMBER = re.compile(r"[1-9][0-9]{3}\.[1-9][0-9]\.[1-9][0-9]")


def now():
    return int(dt.datetime.now().timestamp())


def date(timestamp):
    return dt.datetime.fromtimestamp(timestamp).astimezone().strftime("%Y-%m-%d %H:%M %Z")


def run(*args, timeout=60):
    result = subprocess.run(args, capture_output=True, timeout=timeout)
    if result.returncode:
        message = (result.stdout + result.stderr).decode(errors="replace").strip()
        raise RuntimeError(f"{args[0]} failed ({result.returncode}): {message[-3000:]}")
    return result.stdout


def write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        file.write(data)
    os.replace(file.name, path)


def decode(path):
    return plistlib.loads(run("security", "cms", "-D", "-i", path))


def expiry(profile):
    return int(profile["ExpirationDate"].replace(tzinfo=dt.timezone.utc).timestamp())


@dataclass
class Project:
    key: str
    team: str
    device: str
    name: str
    path: str
    project: str
    scheme: str
    bundle_id: str
    subdir: str = ""
    group: str = ""
    healthkit: bool = False
    extensions: dict = field(default_factory=dict)
    required_info: list = field(default_factory=list)

    @property
    def root(self):
        return BASE / "apps" / self.key

    @property
    def bundles(self):
        return (self.bundle_id, *self.extensions.values())

    @property
    def archive_name(self):
        return self.name + ".tar"

    @property
    def stash(self):
        return ".resign-" + self.key

    def state(self):
        path = self.root / "state.json"
        if not path.exists():
            return None
        data = json.loads(path.read_bytes())
        if data["device"] != self.device or set(data["expires"]) != set(self.bundles):
            raise RuntimeError("Receipt does not match the configured device or bundle IDs.")
        if not re.fullmatch("[0-9a-f]{40,64}", data["commit"]):
            raise RuntimeError("Invalid snapshot revision.")
        return data

    def recording(self):
        return (AGENT.exists() and (self.root / "state.json").exists()
                and os.getenv("PLATFORM_NAME") == "iphoneos"
                and os.getenv("ACTION") == "build"
                and os.getenv("CODE_SIGNING_ALLOWED") != "NO"
                and os.getenv("RESIGN_RENEWAL") != "YES")

    def stamp(self):
        # Generate all plist inputs once so embedded extensions have the same number.
        number = None
        if self.recording():
            while True:
                # Keep all three components numeric with no leading zeroes.
                number = ".".join(str(low + secrets.randbelow(9 * low)) for low in (1000, 10, 10))
                try:
                    (self.root / "builds" / number).mkdir(parents=True)
                    break
                except FileExistsError:
                    continue
        for i in range(len(self.bundles)):
            data = Path(os.environ[f"SCRIPT_INPUT_FILE_{i}"]).read_bytes()
            if number:
                info = plistlib.loads(data)
                info["CFBundleVersion"] = number
                data = plistlib.dumps(info)
            write(Path(os.environ[f"SCRIPT_OUTPUT_FILE_{i}"]), data)

    def parts(self, app):
        return [(self.bundle_id, app), *((bundle, app / "PlugIns" / name) for name, bundle in self.extensions.items())]

    def capture(self):
        if not self.recording():
            return
        app = Path(os.environ["TARGET_BUILD_DIR"]) / (self.name + ".app")
        number = plistlib.loads((app / "Info.plist").read_bytes())["CFBundleVersion"]
        if not BUILD_NUMBER.fullmatch(number):
            raise RuntimeError(f"Missing {self.name} device build number.")
        folder = self.root / "builds" / number
        if not folder.is_dir() or (folder / "build.json").exists():
            raise RuntimeError(f"Unreserved or duplicate {self.name} device build number.")
        state = self.state()
        dates = self.verify(app, state["device"], None)
        data = run("tar", "-czf", "-", "-C", app.parent, app.name)
        write(folder / self.archive_name, data)
        write(folder / "build.json", json.dumps(dict(
            sha256=hashlib.sha256(data).hexdigest(), expires=dates,
            configuration=os.environ["CONFIGURATION"], timestamp=now(),
        )).encode())

    def prune_products(self, current):
        # Keep the current product indefinitely. Retain reservations to prevent ID reuse.
        for archive in (self.root / "builds").glob("*/" + self.archive_name):
            number = archive.parent.name
            if (BUILD_NUMBER.fullmatch(number) and number != current
                    and archive.stat().st_mtime < now() - 14 * 24 * HOUR):
                archive.unlink()

    def read_build(self, installed, directory, device):
        number = installed["bundleVersion"]
        folder = self.root / "builds" / number
        if (not BUILD_NUMBER.fullmatch(number) or not (folder / "build.json").is_file()
                or not (folder / self.archive_name).is_file()):
            raise RuntimeError(f"{self.name} was replaced by an unknown build. Run the updated {self.name} scheme or deploy.")
        metadata = json.loads((folder / "build.json").read_bytes())
        archive = folder / self.archive_name
        if hashlib.sha256(archive.read_bytes()).hexdigest() != metadata["sha256"]:
            raise RuntimeError("Saved Xcode product changed. Reinstall from Xcode.")
        run("tar", "-xf", archive, "-C", directory)
        app = directory / (self.name + ".app")
        for _, path in self.parts(app):
            info = plistlib.loads((path / "Info.plist").read_bytes())
            if (info["CFBundleVersion"] != number
                    or info["CFBundleShortVersionString"] != installed["version"]):
                raise RuntimeError("Xcode product does not match the installed version.")
        if self.verify(app, device, None) != metadata["expires"]:
            raise RuntimeError("Saved profile dates disagree with the signed product.")
        return app, metadata

    def resign(self, app, donor, device, deadlines):
        # Only borrow the development identity and profiles from the trusted build.
        # Retain the installed product's code, resources, build number and entitlements.
        prefix = app.parent / "signer"
        run("codesign", "-d", "--extract-certificates=" + str(prefix), donor)
        identity = hashlib.sha1((app.parent / "signer0").read_bytes()).hexdigest()
        for (_, target), (_, source) in zip(reversed(self.parts(app)), reversed(self.parts(donor))):
            shutil.copyfile(source / "embedded.mobileprovision", target / "embedded.mobileprovision")
            run("codesign", "--force", "--sign", identity, "--preserve-metadata=identifier,entitlements,flags",
                "--generate-entitlement-der", target)
        return self.verify(app, device, deadlines)

    def follow_install(self, state, installed):
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            _, metadata = self.read_build(installed, Path(tmp), state["device"])
        if self.device_info(state["device"]) != installed:
            raise RuntimeError(f"{self.name} changed while checking the installed build. Will retry.")
        state = dict(state, installed=installed, expires=metadata["expires"], timestamp=now(),
                     xcode=metadata["configuration"], productHash=metadata["sha256"])
        write(self.root / "state.json", json.dumps(state, indent=2).encode())
        print(f'Following Xcode {state["xcode"]} build {installed["bundleVersion"]}.')
        return state

    def device_info(self, device):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "apps.json"
            run("xcrun", "devicectl", "device", "info", "apps", "--device", device,
                "--bundle-id", self.bundle_id, "--json-output", output, "--timeout", "30")
            apps = json.loads(output.read_bytes())["result"]["apps"]
        if len(apps) != 1 or apps[0]["bundleIdentifier"] != self.bundle_id or not apps[0]["builtByDeveloper"]:
            raise RuntimeError(f"Expected an existing development install of {self.name}. Check the device and Xcode.")
        app = apps[0]
        # The installation URL changes even when Xcode reuses the same version number.
        return {key: app[key] for key in ("url", "version", "bundleVersion")}

    def confirm_install(self, device, app, installed):
        info = plistlib.loads((app / "Info.plist").read_bytes())
        # Wireless discovery can briefly drop while iOS replaces the bundle.
        for attempt in range(3):
            try:
                updated = self.device_info(device)
                if (updated["url"] != installed["url"]
                        and updated["version"] == info["CFBundleShortVersionString"]
                        and updated["bundleVersion"] == info["CFBundleVersion"]):
                    return updated
            except (RuntimeError, subprocess.TimeoutExpired):
                if attempt == 2:
                    raise
            if attempt < 2:
                time.sleep(3)
        raise RuntimeError("Could not confirm the new installation. Check the phone and run deploy again.")

    def matches(self, profile, bundle, device):
        return (profile.get("Entitlements", {}).get("application-identifier") == self.team + "." + bundle
                and device in profile.get("ProvisionedDevices", []))

    def cached_profiles(self, device):
        for directory in CACHES:
            for path in directory.glob("*.mobileprovision"):
                if path.is_symlink() or not path.is_file():
                    continue
                try:
                    profile = decode(path)
                except (RuntimeError, plistlib.InvalidFileException):
                    continue
                for bundle in self.bundles:
                    if self.matches(profile, bundle, device):
                        yield path, bundle, expiry(profile)

    def restore_profiles(self):
        for directory in CACHES:
            for backup in (directory.parent / self.stash).glob("*.mobileprovision"):
                original = directory / backup.name
                if not original.exists():
                    os.link(backup, original)
                # Never overwrite a profile that Xcode created during the build.
                if original.samefile(backup) or original.read_bytes() == backup.read_bytes():
                    backup.unlink()

    @contextlib.contextmanager
    def request_profiles(self, profiles, deadlines):
        # Xcode reuses locally valid profiles even with -allowProvisioningUpdates.
        # Only set aside matching, insufficient profiles. Also recover after interruption.
        try:
            for path, bundle, expires in profiles:
                if expires <= deadlines[bundle]:
                    stash = path.parent.parent / self.stash
                    stash.mkdir(mode=0o700, exist_ok=True)
                    os.link(path, stash / path.name)
                    path.unlink()
            yield
        finally:
            self.restore_profiles()

    def verify(self, app, device, deadlines):
        run("codesign", "--verify", "--deep", "--strict", app)
        if {path.name for path in (app / "PlugIns").glob("*.appex")} != set(self.extensions):
            raise RuntimeError("Unexpected or missing app extensions.")
        dates = {}
        for bundle, path in self.parts(app):
            profile = decode(path / "embedded.mobileprovision")
            info = plistlib.loads((path / "Info.plist").read_bytes())
            if info["CFBundleIdentifier"] != bundle or not self.matches(profile, bundle, device):
                raise RuntimeError(f"Incorrect bundle, team or device for {bundle}")
            if bundle == self.bundle_id and any(not info.get(k) for k in self.required_info):
                raise RuntimeError(f"Missing required Info.plist keys for {bundle}")
            signed = plistlib.loads(run("codesign", "-d", "--entitlements", ":-", path))
            for entitlements in (signed, profile["Entitlements"]):
                if (entitlements["application-identifier"] != self.team + "." + bundle
                        or (self.group and self.group not in entitlements.get("com.apple.security.application-groups", []))
                        or (bundle == self.bundle_id and self.healthkit and not entitlements.get("com.apple.developer.healthkit"))):
                    raise RuntimeError(f"Incorrect signing entitlements for {bundle}")
            dates[bundle] = expiry(profile)
            if deadlines is not None and dates[bundle] <= max(deadlines[bundle], now() + WINDOW):
                raise RuntimeError(f"Xcode did not renew {bundle} sufficiently. Expiry {date(dates[bundle])}.")
        return dates

    def build(self, directory, device, profiles, deadlines):
        derived = directory / "DerivedData"
        app = derived / "Build/Products/Release-iphoneos" / (self.name + ".app")
        with self.request_profiles(profiles, deadlines):
            run("xcodebuild", "-quiet", "-project", directory / self.project,
                "-scheme", self.scheme, "-configuration", "Release",
                "-destination", "platform=iOS,id=" + device, "-derivedDataPath", derived,
                "-allowProvisioningUpdates", "-allowProvisioningDeviceRegistration",
                "RESIGN_RENEWAL=YES", "EXECUTE_RENEWAL=YES", "build", timeout=1200)
        return app, self.verify(app, device, deadlines)

    def snapshot(self, *, latest=False):
        repo = Path(self.path).expanduser()
        ref = "HEAD"
        if latest:
            # Fetch only main. Never switch branches, merge, or use a stale ref on failure.
            print(f"Fetching {self.name} origin/main...", flush=True)
            ref = "refs/remotes/origin/main"
            run("git", "-C", repo, "fetch", "--no-tags", "--no-prune", "--no-recurse-submodules",
                "--no-write-fetch-head", "origin", f"refs/heads/main:{ref}", timeout=180)
        commit = run("git", "-C", repo, "rev-parse", "--verify", ref + "^{commit}").decode().strip()
        tree = f"{commit}:{self.subdir}" if self.subdir else commit
        data = run("git", "-C", repo, "archive", "--format=tar", tree)
        return commit, data

    def refresh(self, state, device=None, renew=False, *, latest=False):
        self.restore_profiles()
        deploying = device is not None
        if not deploying:
            if not state:
                raise RuntimeError(f"Run resign deploy {self.key} first.")
            device = state["device"]
            try:
                installed = self.device_info(device)
            except (RuntimeError, subprocess.TimeoutExpired):
                if renew or min(state["expires"].values()) <= now() + WINDOW:
                    raise
                print("Device unavailable. Will check again next interval.")
                return
            if installed != state["installed"]:
                state = self.follow_install(state, installed)
            self.prune_products(installed["bundleVersion"])
            due = min(state["expires"].values())
            if due > now() + WINDOW and not renew:
                print(f"Next renewal window opens {date(due - WINDOW)}.")
                return

        if deploying:
            installed = self.device_info(device)
            commit, data = self.snapshot(latest=latest)
        else:
            commit = state["commit"]
            data = (self.root / (commit + ".tar")).read_bytes()
            if hashlib.sha256(data).hexdigest() != state["sha256"]:
                raise RuntimeError("Saved source changed. Run deploy again.")

        profiles = list(self.cached_profiles(device))
        deadlines = {bundle: now() + WINDOW for bundle in self.bundles}
        if not deploying:
            for bundle, previous in state["expires"].items():
                deadlines[bundle] = max(deadlines[bundle], previous)
        elif renew:
            for _, bundle, previous in profiles:
                deadlines[bundle] = max(deadlines[bundle], previous)

        xcode = not deploying and state.get("xcode")
        print(f"Preparing signing with Release {commit[:12]} for {device}...", flush=True)
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            directory = Path(tmp)
            if xcode:
                product_dir = directory / "product"
                product_dir.mkdir()
                product, metadata = self.read_build(installed, product_dir, device)
                if metadata["sha256"] != state["productHash"]:
                    raise RuntimeError("Xcode product differs from the confirmed installation.")
            directory = directory / "source"
            directory.mkdir()
            archive = directory / "source.tar"
            archive.write_bytes(data)
            run("tar", "-xf", archive, "-C", directory)
            app, dates = self.build(directory, device, profiles, deadlines)
            if xcode:
                print(f'Re-signing Xcode {xcode} build {installed["bundleVersion"]}.')
                dates = self.resign(product, app, device, deadlines)
                app = product
            for bundle, expiry_time in dates.items():
                print(f"{bundle} expires {date(expiry_time)}.", flush=True)
            if self.device_info(device) != installed:
                raise RuntimeError(f"{self.name} changed during the build. Installation cancelled.")
            if deploying:
                write(self.root / (commit + ".tar"), data)
            run("xcrun", "devicectl", "device", "install", "app", "--device", device,
                app, "--timeout", "120", timeout=150)
            updated = self.confirm_install(device, app, installed)
            receipt = dict(device=device, commit=commit, sha256=hashlib.sha256(data).hexdigest(),
                           expires=dates, installed=updated, timestamp=now())
            if xcode:
                receipt.update(xcode=xcode, productHash=metadata["sha256"])
            write(self.root / "state.json", json.dumps(receipt, indent=2).encode())
            print(f"Installed and verified {self.name}.", flush=True)

    def status(self, state):
        if not state:
            print(f"{self.name}: no confirmed install. Run resign deploy {self.key}.")
            return
        app = state["installed"]
        source = state.get("xcode") or state["commit"][:10]
        deadline = min(state["expires"].values())
        hours = max(0, (deadline - now()) // HOUR)
        health = "expired" if deadline <= now() else "due" if deadline <= now() + WINDOW else "healthy"
        print(f'{self.name:<10} {app["version"]} ({app["bundleVersion"]})  {source:<10}  '
              f'{date(deadline)}  {hours // 24}d {hours % 24}h  {health}')
        error = self.root / "last-error.txt"
        if error.exists():
            print(f"  Last error: {error.read_text()[:240]}")

    def notify(self, message, state):
        urgent = state and min(state["expires"].values()) <= now() + 24 * HOUR
        title = self.name + (" expires within 24h or has expired" if urgent else " renewal failed")
        script = """on run argv
            display notification (item 1 of argv) with title (item 2 of argv)
        end run"""
        subprocess.run(["osascript", "-e", script, message[:180], title], timeout=15)


def configuration(directory=BASE):
    return json.loads((directory / "settings.json").read_bytes())


def project(key, settings, directory=None):
    if not re.fullmatch(r"[a-z0-9_-]+", key):
        raise ValueError("Invalid project key")
    path = (directory or BASE) / "projects" / (key + ".toml")
    config = tomllib.loads(path.read_text())
    return Project(key, settings["team"], settings["device"], **config)


def agent_config():
    return {
        "Label": LABEL,
        "ProgramArguments": [str(CLI), "check", "--all", "--scheduled"],
        "RunAtLoad": True,
        "StartInterval": 6 * HOUR,
        "StandardOutPath": str(BASE / "scheduler.log"),
        "StandardErrorPath": str(BASE / "scheduler.log"),
    }


def active(label=LABEL):
    return subprocess.run(["launchctl", "print", DOMAIN + "/" + label],
                          capture_output=True).returncode == 0


def disable():
    if active():
        run("launchctl", "bootout", DOMAIN + "/" + LABEL)
    AGENT.unlink(missing_ok=True)


def enable():
    if not TOOL.is_file() or not CLI.is_file():
        raise RuntimeError("Run ./install.sh first.")
    previous = AGENT.read_bytes() if AGENT.exists() else None
    if active():
        run("launchctl", "bootout", DOMAIN + "/" + LABEL)
    AGENT.parent.mkdir(parents=True, exist_ok=True)
    write(AGENT, plistlib.dumps(agent_config()))
    try:
        run("launchctl", "bootstrap", DOMAIN, AGENT)
        if not active():
            raise RuntimeError("launchd did not load the new agent.")
    except Exception:
        if previous:
            write(AGENT, previous)
            run("launchctl", "bootstrap", DOMAIN, AGENT)
        else:
            AGENT.unlink(missing_ok=True)
        raise


def import_execute(app):
    # Keep the original directory intact for rollback. Never overwrite a newer receipt.
    if (app.root / "state.json").exists():
        return
    receipt = (LEGACY / "state.json").read_bytes()
    data = json.loads(receipt)
    if (data["device"] != app.device or set(data["expires"]) != set(app.bundles)
            or not re.fullmatch("[a-f0-9]{40}", data["commit"])):
        raise RuntimeError("The old Execute receipt does not match this configuration.")
    archive = LEGACY / (data["commit"] + ".tar")
    if hashlib.sha256(archive.read_bytes()).hexdigest() != data["sha256"]:
        raise RuntimeError("Execute source archive checksum mismatch.")
    app.root.mkdir(parents=True, exist_ok=True)
    shutil.copy2(archive, app.root)
    if (LEGACY / "builds").is_dir():
        shutil.copytree(LEGACY / "builds", app.root / "builds", dirs_exist_ok=True)
    write(app.root / "state.json", receipt)


def install(args):
    source = Path(__file__).resolve().parent
    if source == BASE:
        raise RuntimeError("Run ./install.sh in the resign checkout.")
    previous = configuration() if (BASE / "settings.json").exists() else {}
    settings = dict(team=args.team or previous.get("team"), device=args.device or previous.get("device"),
                    keys=sorted(p.stem for p in (source / "projects").glob("*.toml")))
    if not settings["team"] or not settings["device"] or not settings["keys"]:
        raise ValueError("Specify --team and --device and add at least one project.")
    if previous and any(previous[k] != settings[k] for k in ("team", "device")):
        raise ValueError("Existing receipts belong to another team or device.")
    projects = {key: project(key, settings, source) for key in settings["keys"]}
    ids = [bundle for app in projects.values() for bundle in app.bundles]
    if len(set(ids)) != len(ids):
        raise ValueError("Duplicate bundle ID across projects.")
    if CLI.exists() and b"# Managed by resign" not in CLI.read_bytes()[:100]:
        raise RuntimeError(f"Refusing to overwrite {CLI}")
    with contextlib.ExitStack() as stack:
        if args.migrate_execute:
            lock = stack.enter_context((LEGACY / "lock").open("a"))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            import_execute(projects["execute"])
        elif OLD_AGENT.exists() or active(OLD_LABEL):
            raise RuntimeError("Use --migrate-execute to retire the previous agent.")
        (BASE / "projects").mkdir(exist_ok=True)
        for key in settings["keys"]:
            name = key + ".toml"
            write(BASE / "projects" / name, (source / "projects" / name).read_bytes())
        write(BASE / "settings.json", json.dumps(settings, indent=2).encode())
        write(TOOL, Path(__file__).read_bytes())
        CLI.parent.mkdir(parents=True, exist_ok=True)
        command = f'#!/bin/sh\n# Managed by resign\nexec "{sys.executable}" "{TOOL}" "$@"\n'
        write(CLI, command.encode())
        CLI.chmod(0o700)
        enable()
        if args.migrate_execute:
            try:
                if active(OLD_LABEL):
                    run("launchctl", "bootout", DOMAIN + "/" + OLD_LABEL)
                if OLD_AGENT.exists():
                    OLD_AGENT.replace(LEGACY / OLD_AGENT.name)
            except Exception:
                disable()
                if OLD_AGENT.exists() and not active(OLD_LABEL):
                    run("launchctl", "bootstrap", DOMAIN, OLD_AGENT)
                raise
    print(f"Installed {CLI}. Checking every six hours: {', '.join(settings['keys'])}.")


def perform(app, args):
    app.root.mkdir(parents=True, exist_ok=True)
    state = None
    error_file = app.root / "last-error.txt"
    try:
        state = app.state()
        if args.command == "status":
            app.status(state)
            return
        print(f"{date(now())}  {app.name}", flush=True)
        if not state and args.command == "check":
            print(f"Waiting for first deployment: resign deploy {app.key}")
            return
        if args.command == "deploy":
            app.refresh(state, device=app.device, renew=args.renew, latest=args.latest)
        else:
            app.refresh(state, renew=args.command == "renew")
        error_file.unlink(missing_ok=True)
    except Exception as exc:
        if args.command != "status":
            write(error_file, str(exc).encode())
            if getattr(args, "scheduled", False):
                with contextlib.suppress(Exception):
                    app.notify(str(exc), state)
        raise


def dispatch(args, settings):
    keys = settings["keys"] if args.all else [args.app]
    failed = False
    for key in keys:
        try:
            if key not in settings["keys"]:
                raise ValueError(f"Unknown project {key}.")
            app = project(key, settings)
            if getattr(args, "scheduled", False):
                app.root.mkdir(parents=True, exist_ok=True)
                with (app.root / "refresh.log").open("a") as log, contextlib.redirect_stdout(log):
                    try:
                        perform(app, args)
                    except Exception as exc:
                        print(exc)
                        raise
            else:
                perform(app, args)
        except Exception as exc:
            failed = True
            print(f"{key}: {exc}", file=sys.stderr)
    return int(failed)


def main():
    parser = argparse.ArgumentParser(prog="resign", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("install", help="Install from the standalone source repository")
    setup.add_argument("--team")
    setup.add_argument("--device")
    setup.add_argument("--migrate-execute", action="store_true")
    for name in ("enable", "disable"):
        commands.add_parser(name, help=f"{name.capitalize()} the shared LaunchAgent")
    for name in ("stamp", "capture", "deploy", "status", "check", "renew"):
        action = commands.add_parser(name)
        if name in ("stamp", "capture"):
            action.add_argument("app")
            action.set_defaults(all=False)
        else:
            action.add_argument("app", nargs="?")
            action.add_argument("--all", action="store_true", help="Process every configured app in sequence")
        if name == "deploy":
            action.description = "Build and install a Release version from committed local HEAD or origin/main."
            action.add_argument("--latest", action="store_true",
                                help="Fetch and deploy origin/main without changing the checked-out branch")
            action.add_argument("--renew", action="store_true",
                                help="Require fresh provisioning profiles during deployment")
        if name == "check":
            action.add_argument("--scheduled", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    os.umask(0o077)
    if args.command in ("check", "renew", "status", "deploy"):
        if args.app and args.all:
            parser.error("Select either a project or --all.")
        if not args.app and not args.all:
            if args.command in ("renew", "deploy"):
                parser.error(f"Specify a project or use --all to {args.command} every app.")
            args.all = True
    if args.command in ("stamp", "capture"):
        app = project(args.app, configuration())
        return app.stamp() if args.command == "stamp" else app.capture()
    if args.command == "status":
        cfg = configuration()
        print(f'Device {cfg["device"]}   Scheduler: {"active" if active() else "inactive"}')
        return dispatch(args, cfg)
    BASE.mkdir(parents=True, exist_ok=True)
    with (BASE / "lock").open("a") as lock:
        # Serialize manual operations and scheduled checks across Xcode's shared cache.
        fcntl.flock(lock, fcntl.LOCK_EX)
        if args.command == "install":
            return install(args)
        if args.command == "enable":
            return enable()
        if args.command == "disable":
            return disable()
        return dispatch(args, configuration())


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        sys.exit(f"resign: {exc}")
