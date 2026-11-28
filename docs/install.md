# Installing QDVC Tileserver

Run these steps on the server as your regular admin user with `sudo`. The server needs package-repository access only during step 1. After that, QDVC Tileserver never contacts the internet (see "No internet access" below).

Replace `tiles.lan` and `192.168.1.50` with the server's real host name and LAN address throughout.

## 1. Install packages

The app needs only Python 3.9 or newer, Flask, gunicorn and `b3sum`, all from the distribution's own repositories. Nothing is installed from PyPI.

### Ubuntu (22.04, 24.04 or newer) and Debian (12 or newer)

```bash
sudo apt update
sudo apt install python3 python3-flask python3-gunicorn b3sum openssl
```

On Ubuntu, `python3-gunicorn` and `b3sum` are in the `universe` component. If apt can't find them, run `sudo add-apt-repository universe` first.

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

## 2. Create the service account and folders

Follow [server-setup.md](server-setup.md) steps 1 and 2.

## 3. Install the code

Copy the project to the server, for example by unzipping the release in your home folder. Then:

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

## 4. Configuration (optional)

```bash
cp /opt/qdvc-tileserver/deploy/config.ini.example /home/qdvc-tileserver/config/config.ini
```

The defaults are fine for most LANs. The file explains each setting.

## 5. Create the self-signed certificate

```bash
sudo -u qdvc-tileserver openssl req -x509 -newkey rsa:3072 -sha256 -days 825 -nodes \
  -keyout /home/qdvc-tileserver/tls/key.pem \
  -out /home/qdvc-tileserver/tls/cert.pem \
  -subj "/CN=tiles.lan" \
  -addext "subjectAltName=DNS:tiles.lan,IP:192.168.1.50"
sudo -u qdvc-tileserver chmod 600 /home/qdvc-tileserver/tls/key.pem
```

- **List every name and address in `subjectAltName`.** Include every host name and IP address that clients use to reach the server, separated by commas (e.g. `DNS:tiles.lan,DNS:tiles,IP:192.168.1.50`). Clients check only this list, not the CN.
- **Validity is 825 days,** the longest that Apple platforms accept for TLS server certificates.
- **To renew,** repeat this step, restart the service, and re-import the new certificate in your client apps.

Once the service is running, client apps can download the public certificate from `https://tiles.lan:8450/certificate.pem`. The admin dashboard shows its SHA-256 fingerprint for comparison.

## 6. Install and start the systemd service

```bash
sudo cp /opt/qdvc-tileserver/deploy/qdvc-tileserver.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now qdvc-tileserver
systemctl status qdvc-tileserver
```

## 7. Open port 8450 in the firewall

Ubuntu/Debian (ufw):

```bash
sudo ufw allow 8450/tcp
```

AlmaLinux (firewalld):

```bash
sudo firewall-cmd --permanent --add-port=8450/tcp
sudo firewall-cmd --reload
```

## 8. First run: create the admin account

1. Get the one-time setup code from the service log:
   ```bash
   sudo journalctl -u qdvc-tileserver | grep "setup code"
   ```
2. Open `https://tiles.lan:8450/admin/` in a browser and accept the certificate warning (or import the certificate first).
3. Enter the code, then choose a username and a password of at least 10 characters.

Forgotten password: run the following and follow the printed instructions. This removes the admin account and prints a new setup code.

```bash
sudo -u qdvc-tileserver env PYTHONPATH=/opt/qdvc-tileserver python3 -m qdvc_tileserver reset-password
```

## 9. Load the first build

1. Upload a `.pmtiles` build to the inbox ([server-setup.md](server-setup.md), step 4).
2. In the admin UI, paste the build's BLAKE3 hash from the Protomaps builds page and click **Check hash**.
3. When it reports **Hash OK**, choose **Switch to this build…**.

For fonts, sprites and styles, see [fonts-and-sprites.md](fonts-and-sprites.md).

## No internet access

- **The app never makes outbound connections.** There is no update check, no telemetry and no CDN content in the admin UI. Styles served to clients have their external URLs replaced with this server's own.
- **The kernel enforces it as well.** The systemd unit sets `IPAddressDeny=any`, and `IPAddressAllow=` covers loopback and the private and link-local address ranges (`10/8`, `172.16/12`, `192.168/16`, `fc00::/7`). The kernel drops traffic between the service and any other address, in both directions.
- **If your LAN uses other address ranges,** add them with `sudo systemctl edit qdvc-tileserver`:
  ```ini
  [Service]
  IPAddressAllow=100.64.0.0/10
  ```
  Then run `sudo systemctl restart qdvc-tileserver`.

## Useful commands

```bash
sudo systemctl restart qdvc-tileserver         # after editing config.ini or renewing the certificate
sudo journalctl -u qdvc-tileserver -f          # follow the log
sudo -u qdvc-tileserver env PYTHONPATH=/opt/qdvc-tileserver python3 -m qdvc_tileserver status
sudo -u qdvc-tileserver env PYTHONPATH=/opt/qdvc-tileserver python3 -m qdvc_tileserver inspect /home/qdvc-tileserver/data/20261127.pmtiles
curl -k https://localhost:8450/dataset         # -k because the certificate is self-signed
```

## Updating the app

Copy the new code over `/opt/qdvc-tileserver` as in step 3, then run `sudo systemctl restart qdvc-tileserver`. State, builds, assets and the certificate in `/home/qdvc-tileserver` are untouched.

## Troubleshooting

- **The service fails to start with `Address already in use`.** Something else is on port 8450. Check with `sudo ss -tlnp | grep 8450`.
- **The dashboard says `b3sum` is not installed.** Install it (step 1), or set its full path under `[hashing]` in `config.ini`.
- **The dashboard shows "Not readable" for an upload.** Run `chmod g+r` on the file (see [server-setup.md](server-setup.md)).
- **SELinux (AlmaLinux).** A service started this way normally runs unconfined. If access is denied anyway, check `sudo ausearch -m avc -ts recent`.
- **The service listens on IPv4 only** (`0.0.0.0:8450`).
