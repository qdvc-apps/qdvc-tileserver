# Server setup: service account, folders and uploads

These instructions assume a Debian or Ubuntu server with systemd. Run the commands as your regular admin account using `sudo`. Replace `youruser` with your regular login name.

The permission scheme below was tested on Ubuntu 24.04 with a stand-in user (uploads, reads, moves and deletes all behaved as described). The `rsync` commands were not tested there because `rsync` was not installed in the test environment.

## Approach

- `qdvc-tileserver` is a **system account with no login shell**. It runs the service and owns its folders. Nobody logs in as it.
- Your **regular account** is added to the `qdvc-tileserver` group. You upload over SSH as yourself, straight into the service's `inbox/`. No `sudo`, no second SSH key and no cross-home `mv`/`chown` are needed for routine updates.
- The service only needs to **read** the uploaded file, which group permissions provide. Moving it from `inbox/` to `data/` is a rename on the same filesystem, so it is instant whatever the file size. Directory permissions also let the service delete old files, even though you own them.

Why not SSH into the service account itself: the account that runs a network-facing service should not also be a login account. If the web app were ever compromised, it could add a key to `~/.ssh/authorized_keys` and turn that into a shell login.

## 1. Create the account and group

```bash
sudo useradd --system --user-group \
  --create-home --home-dir /home/qdvc-tileserver \
  --shell /usr/sbin/nologin \
  --comment "QDVC Tileserver" qdvc-tileserver

sudo usermod -aG qdvc-tileserver youruser
```

- `--system` gives a UID below 1000, which keeps the account off graphical login screens.
- Group membership takes effect at your **next login**. Open a new SSH session before uploading, and check with `id`.
- `useradd` copies `.bashrc` and similar files from `/etc/skel`. They are harmless but can be deleted.

## 2. Create the folder structure

```bash
H=/home/qdvc-tileserver
sudo chmod 0750 "$H"
sudo install -d -o qdvc-tileserver -g qdvc-tileserver -m 2770 "$H/inbox"
sudo install -d -o qdvc-tileserver -g qdvc-tileserver -m 2750 "$H/data"
sudo install -d -o qdvc-tileserver -g qdvc-tileserver -m 2770 "$H/assets"
sudo install -d -o qdvc-tileserver -g qdvc-tileserver -m 2770 "$H/config"
sudo install -d -o qdvc-tileserver -g qdvc-tileserver -m 0700 "$H/state"
sudo install -d -o qdvc-tileserver -g qdvc-tileserver -m 0700 "$H/tls"
```

| Folder | Mode | You (group) | Service | Contents |
|---|---|---|---|---|
| `inbox/` | 2770 | read, write | read, write | New `.pmtiles` uploads waiting to be checked |
| `data/` | 2750 | read only | read, write | Checked and activated `.pmtiles` files (upstream files, unmodified) |
| `assets/` | 2770 | read, write | read, write | Fonts, sprites and styles (see [fonts-and-sprites.md](fonts-and-sprites.md)) |
| `config/` | 2770 | read, write | read | `config.ini`: optional settings you edit by hand (see `deploy/config.ini.example`) |
| `state/` | 0700 | none | read, write | `state.json`: admin password hash, session secret, hash-check results, current dataset |
| `tls/` | 0700 | none | read, write | Certificate and private key |

The `2` (setgid) on the group-writable folders makes new files and subfolders inherit the `qdvc-tileserver` group, whoever creates them.

`config/` and `state/` are kept apart on purpose. You edit `config.ini` and the app only reads it. The app writes `state.json` and you never need to touch it. The config is INI rather than TOML because Python's TOML reader only arrived in 3.11, and AlmaLinux 9 ships Python 3.9.

## 3. Install the hash tool

```bash
sudo apt install b3sum
```

Protomaps publishes BLAKE3 hashes for its daily builds. `b3sum` is packaged in Ubuntu 22.04 and later and in Debian 12 and later. On an off-grid server it has to come from your local mirror or a copied `.deb`.

## 4. Uploading a new build

From your desktop, as your regular user:

```bash
rsync -t --perms --chmod=F640 --partial-dir=.rsync-partial --progress \
  20261127.pmtiles youruser@server:/home/qdvc-tileserver/inbox/
```

- `--chmod=F640` makes sure the file arrives group-readable. Without it, `rsync --perms` copies the desktop file's mode, and a `0600` file would be unreadable to the service.
- `--partial-dir=.rsync-partial` lets an interrupted transfer resume while keeping the partial file in a hidden folder. Plain `--partial` would leave a truncated file under the real name, where it looks like a finished upload.
- Do not use `--inplace`.

`scp` also works but has no resume. It writes directly under the final name, so the web UI treats a file whose size is still changing as "uploading".

If the web UI reports a file as **not readable**, fix it on the server as yourself:

```bash
chmod g+r /home/qdvc-tileserver/inbox/20261127.pmtiles
```

The service cannot do this itself because it does not own the file.

## 5. Disk space

Keep room for at least three builds under `/home`: the live one, an incoming one and one kept for rollback. Check with `df -h /home`. The web UI will show free space and offer to delete superseded builds.
