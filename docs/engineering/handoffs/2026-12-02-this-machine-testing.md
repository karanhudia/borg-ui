# Testing "This machine" end to end (handoff)

**For:** an agent recording a video walkthrough of the This machine feature on
a fresh environment, exercising it in several ways, and noting every UI gap.
**Spec:** `docs/engineering/specs/2026-11-20-this-machine.md`
**Code:** merged in #1587, #1614, #1622, #1630 (and #1632 for the restored-run
status). Not in a release yet, so build from `main`.

The goal of the video is to show the feature working and to make UI gaps
visible. Do not fix anything. Record, then list the gaps (see "What to note").

## 1. Ground rules

- Use a throwaway instance only. Never point it at real data or a real Borg UI.
- No outbound side effects: no notification services, no MQTT, no real cloud
  accounts. Set `ENVIRONMENT=development` and `CI=1` on the container (they
  switch off error reporting and analytics) and `ENABLE_STARTUP_LICENSE_SYNC=false`
  (the image turns license sync on otherwise). The `docker run` in 2.3 sets
  all three.
- Keep every test folder under one scratch root, for example
  `~/borg-ui-tm-test/`, and delete it at the end.
- Record at a normal desktop width, then repeat the key screens at phone width
  (about 400 px) and in dark mode.

## 2. Environment

### 2.1 Build the image from `main`

```bash
git clone https://github.com/karanhudia/borg-ui.git && cd borg-ui
docker build --target production -t borg-ui:this-machine .
```

The Dockerfile needs BuildKit (`docker buildx`). Without it, use the dev image
route in 2.4.

### 2.2 A fake host

This machine backs up "the host Borg UI runs on", which the container sees at
`/local`. Use a small fake host instead of your real `/`:

```bash
T=~/borg-ui-tm-test
mkdir -p $T/host/{etc,home/alex,opt/app,srv/site,var/backups}
echo 'ID=debian' > $T/host/etc/os-release
echo "alex's notes" > $T/host/home/alex/notes.txt
echo 'conf=1' > $T/host/opt/app/app.conf
echo '<h1>site</h1>' > $T/host/srv/site/index.html
mkdir -p $T/disk2   # a "second disk", used in scenario D
```

On macOS with Docker Desktop, keep `$T` under your home folder. Paths under
`/tmp` or `/private` are not shared and show up empty in the container.

### 2.3 Run an instance

```bash
run_instance() {   # run_instance <n> [extra docker args]
  docker run -d --name tm-$1 --restart unless-stopped \
    -p 18181:8081 \
    --cap-add DAC_READ_SEARCH \
    -v tm-data-$1:/data \
    -v $T/host:/local:rw \
    -v $T/disk2:/disk2:rw \
    -e LOCAL_MOUNT_POINTS=/local,/disk2 \
    -e ENVIRONMENT=development -e CI=1 -e ENABLE_STARTUP_LICENSE_SYNC=false \
    "${@:2}" borg-ui:this-machine
}
run_instance 1
```

- `--restart unless-stopped` matters: a restore makes Borg UI exit so Docker
  starts it again with the restored state. Without it the container just stops.
- The data lives on the named volume `tm-data-<n>` (SQLite does not like bind
  mounts on macOS).
- Open <http://localhost:18181>. A fresh install signs in with `admin` /
  `admin123` and then asks for a new password. Pick one and write it down: the
  restore scenarios check that the restored instance wants the *old* one.

### 2.4 Without BuildKit

Use the development image and mount `main`'s code over it:

```bash
docker build --target development -t borg-ui-dev-app:latest .   # or reuse one
# then add to run_instance:
#   -v $PWD/app:/app/app:ro -v $PWD/entrypoint.sh:/entrypoint.sh:ro
#   -e PORT=8081 -e ENABLE_RELOAD=false
```

`ENABLE_RELOAD=false` is required: the restore restart relies on gunicorn
stopping when its worker exits with code 3.

### 2.5 Reset between scenarios

Run the scenarios in this order: A, B.1, B.4, C, D, E, G, F, H, then B.2 and
B.3. A to D build on one instance and E restores what D left, so do **not**
reset anywhere between A and E. G runs on the instance E restored.

Two kinds of reset:

```bash
# Wipe the instance only. $T/host keeps the This machine repository, so a
# fresh install can restore from it (F, H's SECRET_KEY case).
docker rm -f tm-1 tm-2; docker volume rm tm-data-1 tm-data-2
```

```bash
# Full reset: also removes the repositories (B.2, B.3, the smoke in I).
docker rm -f tm-1 tm-2; docker volume rm tm-data-1 tm-data-2
rm -rf $T/host/var/backups/borg-ui* $T/disk2/*
```

## 3. Scenarios to record

Each scenario lists what to do and what you should see. Narrate what you
expect before each step so a mismatch is obvious on the recording.

### A. First start, Start fresh

1. Fresh instance (2.3). Sign in and set a new password.
2. Dashboard opens **Welcome to Borg UI** with two choices.
   - **Start fresh** shows a size estimate ("About ... to start"). With the
     fake host it is tiny.
   - The info line about snapshots sitting in Borg UI's own data folder must
     **not** show (the host is detected).
3. Pick **Start fresh**, press **Protect this machine**.
   - The button shows "Starting...", then Quick Start opens.
4. Close Quick Start. The **This machine** card is at the top of the dashboard:
   "Taking a snapshot", then **Protected** with last snapshot "less than a
   minute ago", next snapshot within the hour, space used, a bar in the
   timeline.
5. Click the bar and **Browse snapshots**: the archive lists `etc`, `home`,
   `opt`, `srv` under `/local`, and `self-backup/staging` under `/data`.

Variants worth a short clip:
- **Not now** on the welcome screen: it does not come back on reload, the card
  offers **Protect this machine** instead.
- A user without system settings permission on an empty install gets Quick
  Start, not the welcome screen.

### B. The card's states and nudges

B.1 and B.4 run on the instance from A. B.2 and B.3 come last: each starts
from a full reset (2.5) with a different `docker run`, and the new instance
has no This machine yet. Sign in, pick **Start fresh** on the welcome screen,
**Protect this machine**, and wait for the first snapshot to finish before
looking at the card.

1. **Same disk nudge:** with only the local repository, the card says the
   snapshots are on the same disk, with **Add a second disk**, **Add a NAS or
   server**, **Copy to cloud**, **Remind me in 30 days**. Do not press remind
   yet: D.1 starts from this nudge (remind is D.6).
2. **No read-all access:** start the instance without `--cap-add
   DAC_READ_SEARCH`. The card shows **Needs attention** and a "Grant full read
   access" link.
3. **Skipped folders:** on a Linux host, make a root-only folder in the fake
   host (`sudo mkdir -m 700 $T/host/root`) and start the container as in 2.3
   but without `--cap-add DAC_READ_SEARCH`, without `--privileged` (the
   repository's `docker-compose.yml` sets `privileged: true`; use `docker run`
   instead) and with `PUID` left at its non-root default. The card lists the
   skipped folders. As root, or privileged, Borg UI can read the folder and
   nothing is skipped.
4. **System chips:** Plans and Repositories show a **System** chip on This
   machine. Try deleting either: an extra confirmation names what is lost.

### C. Restore files (the existing restore flow)

1. Delete `$T/host/home/alex/notes.txt`.
2. From the card, **Browse snapshots**, pick the snapshot, restore
   `home/alex/notes.txt` to its original place.
3. The file is back. On Linux, a root-owned file is restored next to the
   original as `<name>.restored-<date>` with a copy command on the result.

### D. Off-machine copy and the recovery kit

1. From the nudge, **Add a second disk**. Create a repository at
   `/disk2/borg-ui` (any passphrase). It joins the This machine plan.
   - On Docker Desktop both mounts may sit on the same device, so the card can
     still call it "same disk". Note it, and use an SSH repository instead if
     you have one handy (any SSH server you control with Borg installed).
2. When the plan has an off-machine copy, **Save your recovery kit** opens on
   its own (or the card shows "Save recovery kit").
   - The code is shown once, in large monospace, with a copy button.
   - **Download recovery kit** is disabled until "I saved the code somewhere
     off this machine" is ticked.
   - The file is `borg-ui-recovery-kit-<host>-<date>.borgkit`.
3. **Settings > Export/Import > Recovery kit** shows "Last saved ... It's up to
   date" and **Download a new kit** (each download has a new code).
4. Guided change: edit the **This machine (local)** repository, change its
   passphrase. A confirmation explains old kits stop working; after it, the kit
   dialog opens. The Settings section now says the last kit is out of date.
5. Save the kit file and the code for scenario E.
6. If the card still shows the same-disk nudge (see D.1 on Docker Desktop),
   press **Remind me in 30 days**: it goes away.

### E. Restore Borg UI on a fresh install, with the kit (the main path)

1. Before wiping, add something recognisable to instance 1: a second user
   (`restore-proof`), and note your admin password.
2. Run the plan once more (Plans > This machine > Run), wait for Protected.
3. Wipe: `docker rm -f tm-1 && docker volume rm tm-data-1`. Keep `$T/host` (it
   holds the This machine repository).
4. `run_instance 2`. Sign in with `admin` / `admin123`, set any password.
5. **Welcome to Borg UI** > **Restore from a Borg UI backup** > **Continue**.
6. Kit step: choose the kit file, type a **wrong** code first.
   - Expect "That code doesn't open this recovery kit."
   Then the right code: **Next** lists snapshots, newest selected, with the
   Borg UI version that made each.
7. Confirm step: two notices (everything including users and passwords is
   replaced; turn off the old Borg UI first). **Restore and restart** is red.
8. "Restarting Borg UI": the container exits and Docker starts it again
   (`docker ps` shows it restarting). The page reloads to sign-in by itself.
9. Sign in with the **old** admin password. The new one must not work.
   - `restore-proof` is in Settings > Users. The This machine plan and its
     repositories are back. A toast says "Borg UI was restored from a backup".
   - The card should read **Protected** with the snapshot's time (#1632). For
     up to about a minute after the restart it may say "Taking a snapshot".
10. `docker logs tm-2` shows `Worker failed to boot` (expected: that is how the
    restart is triggered) and then `Restored Borg UI from a backup`.

### F. Restore without a kit

Run it after G. Wipe the instance only (2.5, keeps `$T/host`), `run_instance 2`,
sign in with `admin` / `admin123` and set any password. Then follow E.5 to
E.10, but on the kit step pick **I don't have a kit, enter a repository
instead** and give `/local/var/backups/borg-ui` and its passphrase. Borg UI
generates that passphrase at setup and does not show it, so use the one you
set yourself in D.4 (the guided passphrase change). Without D.4, skip F.

### G. Restore from a running instance

1. On a set-up instance, the card has **Restore Borg UI settings**.
2. It opens the wizard straight on the snapshot list (no kit step).
3. Restore and restart as in E. Files on disk are not touched by this.

### H. Things that must be refused

These need the kit step, which only the welcome screen of a fresh install
shows (G skips it). Wipe the instance only (2.5, keeps `$T/host` and its
snapshots), `run_instance 2 -e SECRET_KEY=other`, sign in with `admin` /
`admin123`, set any password, then **Welcome to Borg UI** > **Restore from a
Borg UI backup** > **Continue**. Record each refusal and its message:

- **Wrong code:** already recorded in E.6.
- **Not a kit:** choose any other file as the kit. "That file isn't a Borg UI
  recovery kit."
- **Unreachable repository:** pick **I don't have a kit, enter a repository
  instead** and give a path that does not exist. "Couldn't open the
  repository: ..."
- **SECRET_KEY override:** go back, choose the kit from D.5 with its code and
  restore. Expect a refusal that explains SECRET_KEY must match or be removed.
- **Second restore while one is staged:** wipe the instance only again,
  `run_instance 2` without the override, open the same restore path in two
  tabs up to the confirm step, then press **Restore and restart** in both
  quickly. The second gets "A restore is already under way."

### I. API smoke (no video needed)

Run it on a fresh instance: full reset (2.5), then `run_instance 1`. On an
instance where This machine is already set up it logs "This machine is
already set up here; skipping" and exits 0 without running any check.

`tests/smoke/test_this_machine_smoke.py --url http://localhost:18181` runs the
setup, snapshot, kit, wrong code, inspect and stale-restore checks against a
running instance and removes what it created. It stops before the actual
restore, because that restarts the server.

## 4. What to note (UI gaps)

For every scenario, write down with a timestamp in the video:

- Copy that is unclear, too long, or wrong for the situation.
- Anything that looks stuck or gives no feedback (spinners without text, a
  button that does nothing visible, a long wait with no message).
- Layout problems: wrapping, alignment against neighbouring text, overflow at
  phone width, contrast in dark mode.
- States that should exist but do not (for example after a failed restore, or
  while the first snapshot runs).
- Places where the next step is not obvious (where to find the kit later, what
  to do with the code, how to add an off-machine copy).

Deliver: the video(s), and a list of gaps as
`scenario / step / what you saw / what you expected / screenshot timestamp`.

## 5. Clean up

```bash
docker rm -f tm-1 tm-2 2>/dev/null
docker volume rm tm-data-1 tm-data-2 2>/dev/null
rm -rf ~/borg-ui-tm-test
```
