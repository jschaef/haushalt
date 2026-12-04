# Scanned receipts from a NAS inbox

A network scanner saves one JPEG per receipt into a folder on the NAS. On the
app host a user timer fetches every complete file over SFTP every five minutes,
uploads it with a personal API token and sorts it out:

```
scanner --FTPS (kassen-bon)--> NAS /Kassenbons/eingang
                                   ^ SFTP (kassen-bon, own SSH key)
app host, timer every 5 min --> POST /api/v1/receipts --> erledigt/ | fehler/
```

- A file is taken once its size stayed the same for one run (five minutes),
  so a scan still being written is left alone.
- Accepted (also "already present", the same TSE transaction) →
  `erledigt/<time>_<name>`, deleted after `keep_days` (90).
- Refused by the app (type, size) or read with an error (`not_a_receipt`,
  unreadable picture) → `fehler/<time>_<name>`, never deleted automatically.
  A receipt read with an error is still a draft in the app: check it there.
- NAS or app unreachable, token revoked: the file stays in `eingang/`, the
  next run tries again.

Only the Python standard library and OpenSSH `sftp` are needed.

## Messages

The run fails (exit 1), and so triggers `OnFailure=`, only when there is
something to tell:

- a file went to `fehler/` (once per file),
- fetching has not worked for `alert_after_minutes` (15; once per outage),
- it works again after such a message.

The drop-in `systemd/haushalt-scan-inbox.service.d/onfailure.conf` hands this
to a `notify-failure@.service` template that must exist on the host (it is
not part of this repository). The message should carry the last journal
lines: they start with `PROBLEM:`, `ALERT:` or `RECOVERED:`. A configuration
error exits 2 on every run - fix it soon or stop the timer.

## Scanner

- Scan to network folder, protocol FTPS, user `kassen-bon`, folder
  `/Kassenbons/eingang`.
- JPEG, 300 dpi, colour or greyscale. One file per page: put one receipt per
  scan, or let the scanner save every page as its own file. (The app cuts long
  JPEGs into tiles for reading; PDFs are passed on whole and get hard to read.)

## NAS (Synology DSM)

1. Shared folder `Kassenbons` (no encryption needed), with the subfolder
   `eingang`. `erledigt` and `fehler` are created by the script.
2. User `kassen-bon`, not in `administrators`, own random password (only the
   scanner needs it).
   - Permissions: read/write on `Kassenbons`, no access on every other shared
     folder.
   - Applications: allow FTP and SFTP only; deny SMB, File Station, DSM and the
     rest.
3. Control Panel → File Services: FTPS on, SFTP on. Key login needs the user
   home service (Control Panel → User → Advanced → enable user home). Put the
   public key into `homes/kassen-bon/.ssh/authorized_keys`; sshd refuses keys
   when the home or `.ssh` is writable by others (700 / 600).
4. Check from the app host with `sftp -i <key> kassen-bon@<nas>` and `ls /`.
   With access to this one shared folder only, DSM shows its content as the
   root (`/eingang`, `/#recycle`): set `base_dir = /`. If `ls /` lists
   `Kassenbons` instead, set `base_dir = /Kassenbons`.
5. The scanner logs in over FTPS with the NAS's certificate; the default one
   is self-signed (`CN=synology.com`), so either import that CA into the
   scanner or switch its certificate check off.

## App host

```bash
mkdir -p ~/.config/haushalt-scan-inbox && chmod 700 ~/.config/haushalt-scan-inbox
cd ~/.config/haushalt-scan-inbox
cp ~/git/haushalt/deployment/scan-inbox/config.example.ini config.ini   # then edit
ssh-keygen -t ed25519 -N "" -C scan-inbox -f id_ed25519                 # id_ed25519.pub goes to the NAS
ssh-keyscan -t ed25519 <nas> > known_hosts   # compare the fingerprint with the NAS
cp <caddy root CA> ca.crt
```

The token: create it in the app (settings → API access for scripts, name e.g.
"Scanner"), then on the host

```bash
(umask 077; cat > ~/.config/haushalt-scan-inbox/token)   # paste, Enter, Ctrl-D
```

so it never lands in the shell history. Then install the units (the service
expects the checkout at `~/git/haushalt`; adjust `ExecStart` otherwise):

```bash
cp -r ~/git/haushalt/deployment/scan-inbox/systemd/. ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user start haushalt-scan-inbox.service && journalctl --user -u haushalt-scan-inbox -n 20
systemctl --user enable --now haushalt-scan-inbox.timer
```

Linger must be on for user timers to run without a login
(`loginctl enable-linger`).

## Tests

```bash
python3 -m unittest discover -s deployment/scan-inbox/tests
```

They run the real SFTP commands against `tests/fake_sftp.py` (a stand-in for
`sftp -b` on a local folder) and the real upload against a local HTTP server.
