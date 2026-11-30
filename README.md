# LunaOS package repository

## Install

Install the LunaOS and Chaotic-AUR signing keys and mirror lists:

```sh
sudo pacman-key --recv-key 3056513887B78AEB 78B2BAAB82C8D511 --keyserver keyserver.ubuntu.com
sudo pacman-key --lsign-key 3056513887B78AEB 78B2BAAB82C8D511
sudo pacman -U \
  'https://github.com/lenuma-inc/lunaos-repo/releases/download/lunaos-repo/lunaos-keyring-4-1-any.pkg.tar.zst' \
  'https://github.com/lenuma-inc/lunaos-repo/releases/download/lunaos-repo/lunaos-mirrorlist-2-3-x86_64.pkg.tar.zst' \
  'https://cdn-mirror.chaotic.cx/chaotic-aur/chaotic-keyring.pkg.tar.zst' \
  'https://cdn-mirror.chaotic.cx/chaotic-aur/chaotic-mirrorlist.pkg.tar.zst'
```

Add these entries to `/etc/pacman.conf`:

```ini
[lunaos-repo]
Include = /etc/pacman.d/lunaos-mirrorlist

[chaotic-aur]
Include = /etc/pacman.d/chaotic-mirrorlist
```

Then refresh package databases with `sudo pacman -Syu`.

## Build status

[![Repository update](https://github.com/Lenuma-inc/lunaos-repo/actions/workflows/update-lunaos-repo.yml/badge.svg)](https://github.com/Lenuma-inc/lunaos-repo/actions/workflows/update-lunaos-repo.yml)

The buildbot runs every two hours. It builds changed packages and their dependents,
checks ABI compatibility, and opens issues for upstream updates or required `pkgrel`
bumps. Failed builds block their dependents; other packages are still published.

Sources and build options are listed in [`packages.tsv`](packages.tsv). The optional
`subdir` column points to the package directory relative to the source repository
root; omit it when the `PKGBUILD` is at the root. To rebuild packages manually, open **Actions → LunaOS Repo Update → Run workflow** and select
all packages or enter package directories.

Removing a source from `packages.tsv` retires its published packages. For older
archives without `.buildbot.json` metadata, also add the `pkgbase` to
[`retired-pkgbases.txt`](retired-pkgbases.txt).

## Arch mirror sync

`arch-sync.yml` syncs Arch packages to the configured S3 endpoint under
`archlinux-mirror/{core,multilib,extra}/os/x86_64/`.
The source is an Arch HTTPS mirror. Each run compares its `lastupdate` with
`archlinux-mirror/lastupdate` in S3. If they match, the run only refreshes
`archlinux-mirror/lastsync`. Otherwise it synchronizes `core`, `multilib`, and
`extra`, verifies the required package objects before publishing their databases,
and removes obsolete package objects after publishing the corresponding databases.
It saves `lastupdate` only after all three repositories succeed and the upstream
marker still matches; `lastsync` is copied from the upstream mirror.

Both S3 workflows use these GitHub Actions secrets:

- `AWS_ACCESS_KEY_ID`: S3 access key.
- `AWS_SECRET_ACCESS_KEY`: S3 secret key.
- `AWS_BUCKET_NAME`: bucket name.
- `AWS_ENDPOINT_URL`: HTTPS URL of the S3 endpoint.

For a local run, install `aws-cli`, `curl`, and Python. Set
the same four environment variables, then run
`./sync-archlinux.sh`.
