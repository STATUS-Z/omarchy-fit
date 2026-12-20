# Recovering from a snapshot boot

The machine can boot from a snapper snapshot. When it does, `/` is a read-only
btrfs snapshot with a **RAM-backed overlay** on top:

```
rootflags=subvol=/@/.snapshots/18/snapshot
/  overlay  upperdir=/ramdir_iaX/upper
```

Consequences, confirmed on 2026-12-19:

| Path | Persistence |
|---|---|
| `/usr`, `/etc`, `/var`, `/opt` | **RAM overlay — lost on reboot** |
| `/home` | persistent, `btrfs[/@home]` |
| `/boot` | persistent vfat partition, `/dev/sda1` |

So anything installed with `pacman`, `apply.sh`, or written to `/etc` from a
snapshot boot does not survive. It also means a large package update has to fit
in the RAM overlay — a 505-package update against 2.9 GB is what killed the
previous attempt at 424/517, not a shortage of machine RAM.

## What is durable from that session

- `/boot/EFI/Linux/omarchy_linux-omarchy.efi`, rebuilt with `vfat.ko.zst` inside,
  and referenced by `limine.conf`. This closes the emergency-boot failure mode
  where `/boot` could not mount because `vfat` was missing from the initramfs.
- The repository under `/home`, pushed to GitHub.
- `/etc/mkinitcpio.conf` with `MODULES=(vfat)` was written to the overlay, so it
  is **not** durable; the rebuilt UKI is.

## To make the install durable

Boot a normal entry, not a snapshot, then:

```sh
cd /home/zanta/Work/omarchy-fit-delta
git pull
sudo ./apply.sh
sudo ./bpf/build.sh          # optional: enables NPC observation
sudo systemctl restart omarchy-fit
```

`apply.sh` derives its module list from the tree, so it installs every `.py`
without a hand-maintained list. Before that change it silently skipped four
modules (`deadline_workload.py`, `dht_backend.py`, `policy.py`, `power.py`) while
reporting success.

## Verify the install

```sh
python3 /usr/local/lib/omarchy-fit/verify.py
systemctl is-active omarchy-fit
cat /var/lib/omarchy-fit/bundle.json | python3 -m json.tool | head -40
```

A healthy bundle has a non-default `scheduler_backend`, an `npc` block with
`pinned: true`, a `fabric` block with a measured peer count, and `plane_reasons`
naming any producer that could not run.

## Confirm you are not on a snapshot

```sh
cat /proc/cmdline | tr ' ' '\n' | grep rootflags
findmnt -no FSTYPE,OPTIONS /
```

`rootflags=...snapshot...` and `FSTYPE=overlay` together mean the session is
volatile. Neither line means a normal boot.

## Enabling CI

`.github/workflows/verify.yml` cannot be pushed with the `gh` token used here: it
has scopes `gist`, `read:org`, `repo`, and GitHub refuses any push that creates a
workflow file without `workflow` scope.

The file is kept at `docs/verify.yml.ci`. To enable it:

```sh
gh auth refresh -s workflow          # add the scope, once
mkdir -p .github/workflows
cp docs/verify.yml.ci .github/workflows/verify.yml
git add .github/workflows/verify.yml
git commit -m "Add CI"
git push
```

The workflow runs `verify.py`, `verify_delta.py`, `verify_all.py all`, and
`verify_full.py --check-readme`. All four were confirmed to exit 0 locally, and
the unprivileged suite has no hard dependency on `/sys/fs/bpf` or cgroups, so a
stock runner can execute it.

Until it is enabled, staleness is caught by running the check by hand:

```sh
python3 verify_full.py --check-readme
```
