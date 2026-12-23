# Always-on deployment (systemd user timer)

Run the WebDAV poller every 2 minutes on an always-on Linux box (a
small home server, NAS, Raspberry Pi, or a desktop that stays awake),
using a systemd **user** timer. No root, no system service, no
webhooks: the timer starts a oneshot service that runs
`boox-planner-sync poll --once` and exits.

Files in this directory:

- `boox-planner-sync.service` — oneshot poll. Contains the placeholder
  path `/home/YOURUSER/boox-planner-sync`; `install.sh` rewrites it to
  your checkout's actual path.
- `boox-planner-sync.timer` — every 2 minutes (`OnCalendar=*:0/2`),
  `Persistent=true` so a poll missed while the machine slept or was
  off runs once as soon as it is back.
- `boox-planner-sync-gui.service` — long-running LAN web GUI
  (`boox-planner-sync gui`, default `http://<host>:8766/`; find the
  address with `hostname -I`). `BPS_GUI_TOKEN` in `.env` turns on
  token auth (page prompts once, keeps it in browser localStorage);
  restart the unit after changing it. LAN only, plain HTTP, never
  port-forward — future remote access is via VPN (Tailscale/
  WireGuard) to the host's VPN address, not a public port.
- `install.sh` — installs all units, enables timer + GUI, runs one
  poll to verify.

## Prerequisites

From the repo root:

```bash
python3 -m venv .venv
.venv/bin/pip install -e .
cp .env.example .env
chmod 600 .env        # it holds your WebDAV app password
```

Edit `.env` and fill in the `BPS_*` values (see `.env.example`).
Notes on the format, because systemd reads this file, not a shell:

- One `NAME=value` per line, no `export`, no shell expansion.
- Quote values containing spaces or `#`, e.g.
  `BPS_OCR_CMD="tesseract stdin stdout --psm 8"`.

Test one poll by hand before installing the timer, so configuration
problems surface interactively:

```bash
set -a; . ./.env; set +a
.venv/bin/boox-planner-sync poll --once
```

(`no change` or `processed N day(s)` means it works. The first ever
poll just initializes the baseline and uploads nothing.)

## Install

```bash
deploy/install.sh
```

That copies the units to `~/.config/systemd/user/` (with the
placeholder path replaced by this checkout's path), runs
`systemctl --user daemon-reload`, enables and starts the timer and the GUI, and
runs one poll immediately.

Manual equivalent, if you prefer: replace every
`/home/YOURUSER/boox-planner-sync` in `boox-planner-sync.service` with
your checkout path, copy all three units to `~/.config/systemd/user/`, then:

```bash
systemctl --user daemon-reload
systemctl --user enable --now boox-planner-sync.timer boox-planner-sync-gui.service
```

Re-running `install.sh` overwrites the installed units. To tweak the
installed units without losing changes on reinstall, use a drop-in
override instead of editing the installed files, e.g. to poll every
5 minutes:

```bash
systemctl --user edit boox-planner-sync.timer
```

```ini
[Timer]
OnCalendar=
OnCalendar=*:0/5
```

(The empty `OnCalendar=` clears the inherited schedule first;
`OnCalendar` is additive.) `systemctl --user revert
boox-planner-sync.timer` removes the override.

## Status and logs

```bash
systemctl --user status boox-planner-sync.timer boox-planner-sync.service boox-planner-sync-gui.service
journalctl --user -u boox-planner-sync-gui.service -n 50  # GUI stuck loading?
systemctl --user list-timers boox-planner-sync.timer   # next/last run
systemctl --user start boox-planner-sync.service       # poll right now
journalctl --user -u boox-planner-sync.service -f      # follow logs
journalctl --user -u boox-planner-sync.service --since today
journalctl --user -u boox-planner-sync.service -n 100  # last 100 lines
journalctl --user -u boox-planner-sync.timer --since today
```

Expect one log line per poll (`no change` most of the time), i.e.
roughly 720 lines a day. A failed poll logs the error, leaves state
untouched, and is retried at the next tick; the service shows as
`failed` until a poll succeeds.

### Log rotation (journald)

Logs go to the systemd journal, which rotates itself — there is no
log file to manage. Check how much space your user journal uses:

```bash
journalctl --user --disk-usage
```

Whether logs survive a reboot depends on journald storage: with
persistent storage they live under `/var/log/journal/`, otherwise in
`/run/log/journal/` and are lost on reboot. To cap size or retention
system-wide, edit `/etc/systemd/journald.conf` (needs root), e.g.:

```ini
[Journal]
Storage=persistent
SystemMaxUse=500M
MaxRetentionSec=3day
```

then `sudo systemctl restart systemd-journald`. To reclaim space
immediately: `sudo journalctl --vacuum-size=500M` or
`sudo journalctl --vacuum-time=3d`. These settings affect the whole
machine's journal, not just this tool — the per-poll line above is
small, so defaults are usually fine.

## Keeping it running: logout, boot, and suspend

Three separate things can stop the polls. In order of preference:

### 1. Logged out / reboot: enable linger

By default a user manager (and its timers) starts at login and stops
at logout. On an always-on box you want it from boot, logged in or
not:

```bash
loginctl enable-linger "$USER"
loginctl show-user "$USER" -p Linger     # verify: Linger=yes
```

Undo with `loginctl disable-linger "$USER"`. On some systems linger
needs admin approval; `sudo loginctl enable-linger YOURUSER` if the
plain command is refused.

### 2. Suspend: let it sleep, catch up on wake

Often the right answer is to do nothing. While the machine is
suspended nothing polls, but the planner file just waits on the
WebDAV server. `Persistent=true` runs one catch-up poll on wake/boot,
and because the poller compares ETags, one catch-up poll processes
everything that changed meanwhile. You only need the options below
if extracts must appear within minutes even while nobody is using
the machine.

### 3. Prevent suspend

Pick the narrowest option that fits; all of these trade power/heat
for availability, and on a laptop they can drain the battery or cook
it in a bag.

- **Desktop power settings / logind (preferred).** Turn off automatic
  suspend in your desktop's power settings, or set it in
  `/etc/systemd/logind.conf` (root): `IdleAction=ignore` stops
  idle-suspend; `HandleLidSwitch=ignore` keeps a laptop running with
  the lid closed (mind the heat). Apply with
  `sudo systemctl restart systemd-logind` — careful, restarting
  logind can disrupt active sessions; a reboot is safer.
- **`systemd-inhibit` (temporary, no root).** Hold a sleep inhibitor
  for as long as a command runs:

  ```bash
  systemd-inhibit --what=sleep:idle --who="boox-planner-sync" \
      --why="planner polling" --mode=block sleep infinity
  ```

  Ctrl-C releases it. Check active inhibitors with
  `systemd-inhibit --list`. To make it permanent, run that command
  from your own user service — but at that point the logind/desktop
  setting above is usually cleaner.
- **Mask the sleep targets (system-wide, root, blunt).**

  ```bash
  sudo systemctl mask sleep.target suspend.target \
      hibernate.target hybrid-sleep.target
  ```

  Nothing on the machine can suspend/hibernate until you undo it
  with the same command using `unmask`. This affects every user and
  can make desktop power menus report errors. Use only on a
  dedicated always-on box.

## Uninstall

```bash
systemctl --user disable --now boox-planner-sync.timer boox-planner-sync-gui.service
rm ~/.config/systemd/user/boox-planner-sync.{service,timer} ~/.config/systemd/user/boox-planner-sync-gui.service
systemctl --user daemon-reload
loginctl disable-linger "$USER"   # only if you enabled it for this
```

State (`state/` in the checkout) and `.env` are left alone; delete
them by hand if you want a clean slate. Deleting `state/` means the
next poll re-initializes the baseline and emits nothing for ink that
is already in the planner.
