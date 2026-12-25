# resign

Keep development installs of Execute and WTFU signed on one paired iPhone.
One per-user LaunchAgent checks both applications every six hours, starting
at login. A failure for one application is logged separately and the other
application still gets its turn. The agent does not pull from Git or deploy
new commits on its own.

## Everyday use

```sh
resign status
resign check
resign renew execute
resign renew wtfu
resign renew --all
resign deploy --all --latest
```

- `status` prints the last confirmed version, source commit or build configuration,
  earliest expiry, time remaining and scheduler status. It works without the phone.
- `check` contacts the phone, adopts recognized Xcode installs and renews only
  when an app or one of its extensions is within 72 hours of expiring. Add an
  app key to limit a check to one project.
- `renew` forces an early renewal, for example before a trip. It still verifies
  the phone's installation and refuses unknown replacements.
- `deploy --all --latest` fetches each project's `origin/main`, builds a fresh
  Release version, signs it and installs it in place on the paired phone.
  Use `deploy execute --latest` or `deploy wtfu --latest` to update just one.
  No previous build on the Mac is required.
- Omit `--latest` to deploy the local committed HEAD of the configured checkout.
  Add `--renew` to require later expiry dates than the cached profiles.
- `disable` removes the scheduler. `enable` reloads it. Both keep all local data.

Deployment is explicit and can replace a Debug build or a build containing
uncommitted work. Both modes exclude uncommitted changes. `--latest` updates
the remote-tracking ref without switching branches or changing local commits,
the index or working files. If a fetch fails, that app is skipped. With
`--all`, the tool continues with the remaining apps and returns a nonzero exit
code if any failed. Each confirmed installation becomes that app's new renewal
snapshot. Scheduled checks never fetch new code.

For everyday updates, use **Run** in the shared Xcode scheme. The device build
phase gives the app and its extensions a common numeric build number. A scheme
post-action saves a compressed copy of the signed product. Building without
installing leaves the phone's selected version alone. Run `resign check` after
installing to pick it up immediately. An unknown install or damaged archive
blocks that app's renewal. Run the updated shared scheme again to recover.

## Installation

Use a Mac with Xcode configured for your Apple development team, Python
3.11+ on PATH, and a trusted iPhone with Developer Mode enabled. The initial
deployment expects an existing development install of each app. Back up
important data before switching builds.

1. Edit the TOML files in `projects/` for your local repositories. Use the
   filename stem as the app key. Set `path` to the Git checkout root and
   `subdir` to the optional directory containing the Xcode project. The
   `name` must match the app product basename. List every embedded extension
   and the capabilities that must survive re-signing.
2. Find the physical device UDID with `xcrun devicectl list devices` and
   your team ID in Xcode's Signing & Capabilities tab.
3. From this repository, run the following with your own identifiers.
   Include `~/.local/bin` on your shell PATH.

```sh
./install.sh --team '<TEAM_ID>' --device '<UDID>'
resign deploy execute --renew
resign deploy wtfu --renew
resign status
```

If upgrading the old Execute-only agent, add `--migrate-execute` to the
installation command and **skip the Execute deploy**. The installer imports
the receipt, verifies its archived source, copies existing Xcode products and
retires the old LaunchAgent. A backup stays in
`~/Library/Application Support/ExecuteSigning`. Do not run both agents.

Run `./install.sh` again after changing this repository or project settings.
The installed copy retains the configured team, device and app receipts.
The scheduler uses the installed copy without relying on the source checkout.
If the selected Python interpreter moves, rerun installation with Python 3.11+
available as `python3`.

## State and troubleshooting

Each app owns its receipt, log, source snapshots and captured products in
`~/Library/Application Support/Resign/apps/<key>/`. The device and team are
local to this Mac. Signing uses Xcode's existing accounts and keychain.
Keep these files private. A captured build can include uncommitted code.

```sh
base="$HOME/Library/Application Support/Resign"
tail -40 "$base/apps/execute/refresh.log"
tail -40 "$base/apps/wtfu/refresh.log"
tail -40 "$base/scheduler.log"
launchctl print "gui/$(id -u)/me.23ua.resign"
```

The Mac must be awake with a logged-in user, Xcode signed in, network access
and the phone reachable over USB or paired Wi-Fi during the renewal window.
Failures retry on the next scheduled check. The agent requests macOS
notifications on failure, with an urgent title in the last 24 hours. If
needed, unlock the iPhone, reconnect by USB, confirm account access in Xcode
and run `resign check`. The free account's seven-day limit still applies.

The tool serializes renewals with a shared lock. It temporarily sets aside
only insufficient profiles matching the current project's team, bundle and
device. It restores those files even on a failed build and recovers interrupted
work on the next check. Avoid concurrent Xcode device builds during renewal.

For a pinned deployment, the tool builds the verified Git snapshot. For an
Xcode install it uses that snapshot to obtain updated profiles and the
signing identity, then re-signs the cached product from the inside out.
Before installation it checks the signature, profile dates, extensions,
bundle IDs, device, configured capabilities and the phone's installation URL.
It never uninstalls or launches the app. The current Xcode product is retained.
Other captured products are pruned after 14 days on successful phone checks.

## Development

```sh
python3 -B -m unittest discover -s tests
```

Tests use temporary directories and simulated device and signing operations.
When adding a project, follow the WTFU single-target or Execute app-and-widget
example. The build phase calls `resign stamp <key>` once with the original
Info.plists as ordered inputs and the generated device Info.plists as outputs.
The shared scheme calls `resign capture <key>` after the signed build completes.
Keep the fallback copy step for Macs without the CLI.
