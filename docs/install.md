# Installing and running QDVC Tileserver

This guide covers everything on the server: packages, the service account and folders, the certificate, systemd, the firewall, the `.local` name, first run and uploading builds. It applies to Ubuntu/Debian (apt) and AlmaLinux/Rocky/RHEL (dnf).

Run the commands as your regular admin account with `sudo`. Replace `youruser` with your login name and `192.168.1.50` with the server's LAN address. The examples use `tileserver.local` for the server's mDNS name; yours is `<hostname>.local` (see step 9).

The server needs package-repository access only in step 1. After that, QDVC Tileserver never contacts the internet (see "No internet access").

## 1. Install packages

The app needs only Python 3.9 or newer, Flask, gunicorn and `b3sum` (for BLAKE3 hash checks), all from the distribution's own repositories. Nothing is installed from PyPI.

### Ubuntu (22.04, 24.04 or newer) and Debian (12 or newer)

```bash
sudo apt update
sudo apt install python3 python3-flask python3-gunicorn b3sum openssl
```

On Ubuntu, `python3-gunicorn` and `b3sum` are in the `universe` component. If apt can't find them, run `sudo add-apt-repository universe` first.

**Ubuntu 24.04: install the updated gunicorn.** The `python3-gunicorn` version 24.04 originally shipped (20.1.0-6) fails on every HTTPS connection under Python 3.12. The fix, 20.1.0-6ubuntu0.1 or later, is in `noble-updates`, which `apt update` picks up when the server is online. Check with `dpkg -s python3-gunicorn | grep Version`. QDVC Tileserver also carries a workaround for the old version, so it runs either way; updating is still recommended.

### AlmaLinux (9 or 10), also Rocky Linux and RHEL

Flask, gunicorn and `b3sum` come from EPEL, which in turn needs the CRB repository:

```bash
sudo dnf install dnf-plugins-core
sudo dnf config-manager --set-enabled crb
sudo dnf install epel-release
sudo dnf install python3 python3-flask python3-gunicorn b3sum openssl
```

AlmaLinux 9 ships Python 3.9, Flask 2.0 and gunicorn 21. The code is written to work with these versions.

### Check

```bash
python3 -c "import flask, gunicorn; print('flask', flask.__version__, 'gunicorn', gunicorn.__version__)"
python3 -m gunicorn --version
b3sum --version
```

## 2. Create the service account

`qdvc-tileserver` is a **system account with no login shell**. It runs the service and owns its folders, and nobody logs in as it. Your **regular account** joins the `qdvc-tileserver` group, so you can upload builds over SSH as yourself, straight into the service's inbox. That means no `sudo`, no second SSH key and no `mv`/`chown` between home folders.

Why not SSH into the service account itself: the account that runs a network-facing service shouldn't also be a login account. If the web app were ever compromised, it could add a key to `~/.ssh/authorized_keys` and turn that into a shell login.

```bash
sudo useradd --system --user-group \
  --create-home --home-dir /home/qdvc-tileserver \
  --shell /usr/sbin/nologin \
  --comment "QDVC Tileserver" qdvc-tileserver

sudo usermod -aG qdvc-tileserver youruser
```

- **The home folder is in `/home`,** the largest partition, which needs room for at least three builds (see step 12).
- **`--system`** gives a UID below 1000, which keeps the account off graphical login screens.
- **Group membership takes effect at your next login.** Open a new SSH session before uploading, and check with `id`.
- **`useradd` copies `.bashrc` and similar files** from `/etc/skel`. They are harmless but can be deleted.

## 3. Create the folders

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
| `data/` | 2750 | read only | read, write | Checked and activated builds (upstream files, unmodified) |
| `assets/` | 2770 | read, write | read, write | Fonts, sprites and styles, installed through the admin UI (see [fonts-and-sprites.md](fonts-and-sprites.md)) |
| `config/` | 2770 | read, write | read | `config.ini`: optional settings you edit by hand |
| `state/` | 0700 | none | read, write | `state.json`: admin password hash, session secret, hash results, current build |
| `tls/` | 0700 | none | read, write | Certificate and private key |

- **The `2` (setgid) bit** on the group-writable folders makes new files inherit the `qdvc-tileserver` group, whoever creates them.
- **The service only needs to read an uploaded build,** which the group gives it. Moving a build from `inbox/` to `data/` is a rename on the same filesystem, so it is instant even at 130 GB.
- **Directory permissions also let the service delete old builds,** even though you own those files.

## 4. Install the code

Copy the project to the server, for example by unzipping it in your home folder. Then:

```bash
cd ~/qdvc-tileserver            # the unpacked project
sudo mkdir -p /opt/qdvc-tileserver
sudo cp -r qdvc_tileserver tests deploy docs README.md /opt/qdvc-tileserver/
sudo chown -R root:root /opt/qdvc-tileserver
sudo chmod -R u=rwX,go=rX /opt/qdvc-tileserver
```

The code is owned by root and read-only to the service.

Optional self-test, as the service user. It takes about 10 seconds and uses a temporary folder:

```bash
cd /opt/qdvc-tileserver
sudo -u qdvc-tileserver env PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests
```

## 5. Configuration (optional)

```bash
cp /opt/qdvc-tileserver/deploy/config.ini.example /home/qdvc-tileserver/config/config.ini
```

The defaults are fine for most LANs. The file explains each setting.

## 6. Create the self-signed certificate

Clients only accept the certificate for names and addresses listed in its subjectAltName (SAN) field. List **every** name clients will use, **including the `.local` name**; a missing `.local` name is the usual reason the server works by IP but not by name.

```bash
NAME=$(hostname -s)        # Avahi publishes this as $NAME.local (check in step 9)
IP=192.168.1.50            # the server's LAN address
sudo -u qdvc-tileserver openssl req -x509 -newkey rsa:3072 -sha256 -days 825 -nodes \
  -keyout /home/qdvc-tileserver/tls/key.pem \
  -out /home/qdvc-tileserver/tls/cert.pem \
  -subj "/CN=$NAME.local" \
  -addext "subjectAltName=DNS:$NAME.local,DNS:$NAME,IP:$IP"
sudo -u qdvc-tileserver chmod 600 /home/qdvc-tileserver/tls/key.pem
sudo -u qdvc-tileserver openssl x509 -in /home/qdvc-tileserver/tls/cert.pem -noout -ext subjectAltName
```

- **Add other names or addresses with commas,** e.g. `,DNS:maps.lan,IP:fd12:3456::50`.
- **Validity is 825 days,** the longest that Apple platforms accept for TLS server certificates. The dashboard warns 30 days before expiry.
- **To change names or renew:** re-run the commands (they overwrite the old files), run `sudo systemctl restart qdvc-tileserver`, and re-import the new certificate in client apps.
- **The dashboard shows which names the certificate covers.** It also warns when you've opened it under a name the certificate doesn't cover.
- **Client apps can download the public certificate** from `https://tileserver.local:8450/certificate.pem`. The dashboard shows its SHA-256 fingerprint for comparison.

## 7. Install and start the systemd service

```bash
sudo cp /opt/qdvc-tileserver/deploy/qdvc-tileserver.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now qdvc-tileserver
systemctl status qdvc-tileserver
sudo ss -tlnp | grep 8450
```

The service listens on port 8450 over **IPv6 and IPv4** when the host has IPv6 (`[::]:8450` in `ss`), and IPv4 only otherwise (`0.0.0.0:8450`). This matters for `.local` names, because Avahi publishes IPv6 addresses too.

## 8. Open the firewall: port 8450, plus mDNS for `.local` names

Two things must be allowed in:

- **TCP 8450:** the tileserver itself.
- **mDNS (UDP 5353):** lets Avahi answer other machines asking for `tileserver.local`. Without it, Avahi runs but nobody else can resolve the name.

### AlmaLinux: Cockpit (preferred)

AlmaLinux's default firewall zone (`public`) allows only `ssh`, `dhcpv6-client` and `cockpit`, so mDNS is blocked until you add it.

1. If the web console isn't running yet, enable it:
   ```bash
   sudo systemctl enable --now cockpit.socket
   ```
2. Open `https://192.168.1.50:9090` and log in as your admin user, with administrative access turned on.
3. Go to **Networking**. In the **Firewall** panel, click **Edit rules and zones**.
4. In the active zone (usually **public**), click **Add services**:
   - Choose **Services**, search for **mdns**, tick it, and confirm with **Add services**.
5. Click **Add services** again:
   - Choose **Custom ports**.
   - Enter **8450** in the **TCP** field, `qdvc-tileserver` as the **ID** and "QDVC Tileserver" as the description.
   - Confirm with the dialog's add button.
6. The zone now lists `mdns` and `8450/tcp`. Cockpit saves firewall changes permanently.

### AlmaLinux: firewalld command line (alternative)

```bash
sudo firewall-cmd --permanent --add-port=8450/tcp
sudo firewall-cmd --permanent --add-service=mdns
sudo firewall-cmd --reload
sudo firewall-cmd --list-all
```

### Ubuntu/Debian (ufw)

ufw is inactive by default on Ubuntu; check with `sudo ufw status`. If it's active:

```bash
sudo ufw allow 8450/tcp
sudo ufw allow 5353/udp comment 'mDNS'
```

## 9. Reach the server by its `.local` name (mDNS via Avahi)

Avahi (assumed already installed and running) publishes the server as `<hostname>.local`. QDVC Tileserver needs nothing special for this, as long as these three things are right:

1. **The firewall allows mDNS** (step 8).
2. **The certificate lists the `.local` name** (step 6).
3. **The client can resolve `.local` names.**
   - **macOS, iOS and Windows 10/11:** built in.
   - **Linux desktops:** need `nss-mdns` (`libnss-mdns` on Debian/Ubuntu), usually installed with Avahi. Its common `mdns4_minimal` setting resolves IPv4 addresses only.
   - **Android:** support varies by version and app.

Check the name Avahi is actually publishing, on the server:

```bash
avahi-resolve -n "$(hostname -s).local"
sudo journalctl -u avahi-daemon | grep -i "conflict\|established"
```

If another device on the LAN already uses the name, Avahi renames the server (e.g. `tileserver-2.local`) and logs a host name conflict. Either rename one of the devices, or put the name Avahi chose in the certificate.

### Optional: advertise the service (DNS-SD)

This lets Zeroconf/Bonjour browsers, and your own apps, discover the tileserver without being told its name or port:

```bash
sudo cp /opt/qdvc-tileserver/deploy/avahi/qdvc-tileserver.service /etc/avahi/services/
sudo systemctl reload avahi-daemon
avahi-browse -rt _qdvc-tiles._tcp      # should list "QDVC Tileserver on <hostname>"
```

It advertises two service types on port 8450:

- **`_https._tcp`:** generic.
- **`_qdvc-tiles._tcp`:** for QDVC apps. Its TXT records give the paths: `dataset=/dataset`, `tilejson=/tiles.json` and `styles=/styles/`.

## 10. First run: create the admin account

1. Get the one-time setup code from the service log:
   ```bash
   sudo journalctl -u qdvc-tileserver | grep "setup code"
   ```
2. Open `https://tileserver.local:8450/admin/` (or the IP address) in a browser and accept the certificate warning, or import the certificate first.
3. Enter the code, then choose a username and a password of at least 10 characters.

Forgotten password: run the following and follow the printed instructions. This removes the admin account and prints a new setup code.

```bash
sudo -u qdvc-tileserver env PYTHONPATH=/opt/qdvc-tileserver python3 -m qdvc_tileserver reset-password
```

## 11. Upload and activate a build

From your desktop, as your regular user:

```bash
rsync -t --perms --chmod=F640 --partial-dir=.rsync-partial --progress \
  20261127.pmtiles youruser@tileserver.local:/home/qdvc-tileserver/inbox/
```

- **`--chmod=F640`** makes sure the file arrives group-readable. Without it, `rsync --perms` copies the desktop file's mode, and a `0600` file would be unreadable to the service.
- **`--partial-dir=.rsync-partial`** lets an interrupted transfer resume while keeping the partial file in a hidden folder. Plain `--partial` would leave a truncated file under the real name, where it looks like a finished upload.
- **Do not use `--inplace`.**
- **`scp` also works,** but has no resume. It writes under the final name, so the web UI treats the file as "uploading" until it has been unchanged for 60 seconds.

Then, in the admin UI:

1. Paste the build's BLAKE3 hash and click **Check hash** (see below for what to paste).
2. When it reports **Hash OK**, choose **Switch to this build…** and confirm. The switch is instant and needs no restart.

### What to paste as the hash

The Protomaps builds page shows only the **first 8 characters** of each hash, for example:

```
20261128.pmtiles   4,5   4.15.2   130.27 GiB   md5:a52ab90b b3:d78ac30a
```

The admin UI accepts:

- **The full 64-character hash (preferred).** This is an exact check. To get it from the builds page:
  1. Right-click the `b3:` value and choose **Inspect** (or **Inspect Element**).
  2. The browser's developer tools open with that element highlighted, something like `<span title="d78ac30a…">`.
  3. Double-click the `title` value to select it, copy it, and paste it into the admin UI.

  The same full value is in the builds list the page loads, `https://build-metadata.protomaps.dev/builds.json`. On a computer with internet access:
  ```bash
  curl -s https://build-metadata.protomaps.dev/builds.json | python3 -c \
    'import json,sys; print(next(b["b3sum"] for b in json.load(sys.stdin) if b["key"]=="20261128.pmtiles"))'
  ```
- **The `b3:` value, or the whole row.** The UI picks out the `b3:` part and checks that the file's BLAKE3 hash **starts with** those 8 characters. The odds of a corrupted or incomplete file matching by chance are about 1 in 4 billion, so this is a sound check that the upload arrived intact. It isn't proof against deliberate tampering, and the dashboard labels it as a short check.

Either way, the dashboard records the full hash computed on the server. It appears in `/dataset` so client apps can see exactly which file is being served.

If the web UI reports a file as **Not readable**, fix it on the server as yourself. The service can't do this itself because it doesn't own the file:

```bash
chmod g+r /home/qdvc-tileserver/inbox/20261127.pmtiles
```

For fonts, sprites and styles (uploaded through the admin UI), see [fonts-and-sprites.md](fonts-and-sprites.md).

## 12. Disk space

Keep room under `/home` for at least three builds: the live one, an incoming one and one kept for rollback. Check with `df -h /home`. The dashboard shows free space and lets you delete superseded builds.

## 13. Offline regions for client apps

Client apps can ask the server to cut regional `.pmtiles` files out of the live build, so they can download an area while on the LAN and use it offline. The server also offers a small world overview, and a one-download style bundle with fonts and sprites. The request that introduced this, with the client-side flow and API, is in `inbound-requests/2026-11-28-for-qdvc-tileserver/README.md`. There is nothing to set up: it's on by default.

- **Where prepared files go:** `/home/qdvc-tileserver/.cache/qdvc-tileserver/regions/`. This follows `$XDG_CACHE_HOME`, which systemd doesn't set, so the default `~/.cache` applies. It shares the `/home` disk with the planet builds; the existing systemd unit already allows writing there.
- **It's a disposable cache.** Every entry can be rebuilt identically from the live build at any time, and nothing in it needs backing up. An entry is removed when:
  - the client confirms it has the file;
  - another build goes live;
  - nobody has asked for it for `cache_days`;
  - the cache exceeds `cache_max_gb`;
  - you click **Clear cache** on the dashboard.
- **Disk-space guard.** A cut that would leave less than `min_free_gb` (default 10 GB) free under `/home` is refused with "not enough disk space", so a burst of large requests can't fill the disk the next planet upload needs. A single region larger than `cache_max_gb` is refused too.
- **Load.** Cuts run one at a time, on a background thread of the service:
  - a region of about 3.4 million tiles took about 30 s of CPU, plus the time to copy its bytes, and peaked at about 360 MB of RAM;
  - while a cut runs, tile requests stay fast (99th percentile about 1.3 ms extra);
  - a size estimate takes at most a few seconds.
- **Settings** (all optional), in the `[regions]` section of `config.ini`: `enabled`, `max_tiles`, `max_queue`, `cache_days`, `cache_max_gb` and `min_free_gb`. See `deploy/config.ini.example` for what each does.

To switch it off, set `enabled = false` under `[regions]` and restart the service. The region URLs then return 404 and no cache folder is created.

## No internet access

- **The app never makes outbound connections.** There is no update check, no telemetry and no CDN content in the admin UI. Styles served to clients have their external URLs replaced with this server's own.
- **The kernel enforces it as well.** The systemd unit sets `IPAddressDeny=any`, and `IPAddressAllow=` covers loopback, link-local and the private ranges `10/8`, `172.16/12`, `192.168/16` and `fc00::/7`. The kernel drops traffic between the service and any other address, in both directions.
- **mDNS isn't affected.** Avahi answers name queries itself, as a separate service.
- **If your LAN uses other address ranges** (for example global IPv6 addresses), add them:
  ```bash
  sudo systemctl edit qdvc-tileserver
  ```
  ```ini
  [Service]
  IPAddressAllow=2001:db8:1234::/48
  ```
  Then run `sudo systemctl restart qdvc-tileserver`.

## Useful commands

```bash
sudo systemctl restart qdvc-tileserver         # after editing config.ini or renewing the certificate
sudo journalctl -u qdvc-tileserver -f          # follow the log
sudo -u qdvc-tileserver env PYTHONPATH=/opt/qdvc-tileserver python3 -m qdvc_tileserver status
sudo -u qdvc-tileserver env PYTHONPATH=/opt/qdvc-tileserver python3 -m qdvc_tileserver inspect /home/qdvc-tileserver/data/20261127.pmtiles
sudo curl --cacert /home/qdvc-tileserver/tls/cert.pem https://tileserver.local:8450/dataset
```

## Updating the app

Copy the new code over `/opt/qdvc-tileserver` as in step 4, then run `sudo systemctl restart qdvc-tileserver`. Builds, state, assets and the certificate in `/home/qdvc-tileserver` are untouched. If the systemd unit has changed, copy it again as in step 7 and run `sudo systemctl daemon-reload` first.

## Troubleshooting

### The IP address works but `tileserver.local` doesn't

Work through these in order:

1. **Does the name resolve on the client?** Try `ping tileserver.local`. On Linux you can also use `avahi-resolve -n tileserver.local`, and on macOS `dns-sd -G v4v6 tileserver.local`.
   - **If it doesn't resolve:**
     - Check the firewall allows mDNS (step 8; on AlmaLinux it's blocked by default).
     - Check `avahi-daemon` is running on the server.
     - Check the published name, which may differ after a conflict (step 9).
     - Check the client can resolve `.local` names at all (step 9).
2. **If it resolves but the browser or app reports a certificate error,** the certificate doesn't list the `.local` name. Open the dashboard by IP address to see the names it covers, then re-create it (step 6). The dashboard also shows a red warning when opened under an uncovered name.
3. **If it resolves to an IPv6 address and the connection hangs:**
   - Check `sudo ss -tlnp | grep 8450` shows `[::]:8450`.
   - If the address is a global IPv6 address, add its range to `IPAddressAllow` (see "No internet access").

### Other problems

- **The service fails with `Address already in use`.** Something else is on port 8450 (`sudo ss -tlnp | grep 8450`). To choose the listening addresses yourself, run `sudo systemctl edit qdvc-tileserver` and set `Environment=QDVC_TILESERVER_BIND=0.0.0.0:8450`.
- **The dashboard says `b3sum` is not installed.** Install it (step 1), or set its full path under `[hashing]` in `config.ini`.
- **The dashboard shows "Not readable" for an upload.** Run `chmod g+r` on the file (step 11).
- **SELinux (AlmaLinux).** A service started this way normally runs unconfined. If access is denied anyway, check `sudo ausearch -m avc -ts recent`.
