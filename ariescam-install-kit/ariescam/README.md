# 🚁 ARIES CAM

A lightweight aerial-photography platform for the **Raspberry Pi Zero 2 W**: a Flask web app that drives a Pi Camera 3, geo-tags every shot from an on-board GPS, serves a HUD-style control UI over its own Wi-Fi hotspot, and runs fully headless and offline in the field.

---

## ⚠️ Read this first — platform note

> **This project was built and verified on a Raspberry Pi Zero 2 W (512 MB) running 32-bit Raspberry Pi OS Lite (Bookworm).**
>
> **The hotspot setup (Part 7) is specific to this OS/version.** Bookworm uses **NetworkManager** as its default network stack, which actively manages `wlan0` and will fight `hostapd` for it — so NetworkManager must be told to leave `wlan0` unmanaged (see `setup/99-unmanaged-wlan0.conf`). On older Raspberry Pi OS (Bullseye/`dhcpcd`) or other distros, that step differs or isn't needed.
>
> Everything else in this guide (camera, GPS/serial, the app, the service) is **general** and should port to other Pi models and OS versions with little or no change. 32-bit Lite was chosen deliberately for the Zero 2 W's 512 MB of RAM.

---

## ⚠️ CAUTION — Wi-Fi hotspot setup on the Pi Zero 2 W (Bookworm)

**Read this before you do the hotspot step (Part 6).** This is the one part of the install that is **not** generic, and it is the single most common reason a fresh build "won't make a hotspot."

On 32-bit Raspberry Pi OS **Bookworm**, the default network stack is **NetworkManager**, and it actively manages `wlan0`. If you start `hostapd` without first telling NetworkManager to release `wlan0`, the two fight over the interface: `hostapd` flips it into access-point mode, then NetworkManager immediately reconnects it to your home Wi-Fi. The result is a hotspot that **silently never appears** — and, confusingly, `systemctl is-active hostapd` still reports `active`.

**How to recognise it:** the `ARIESCAM_Drone` SSID isn't visible, and on the Pi `ip -4 addr show wlan0` shows a `192.168.x` address from your **home router** instead of `192.168.4.1`.

**The fix (this is Part 6c):** install the provided drop-in and reboot —
```bash
sudo cp setup/99-unmanaged-wlan0.conf /etc/NetworkManager/conf.d/99-unmanaged-wlan0.conf
sudo reboot
```
That tells NetworkManager to leave `wlan0` alone so `hostapd` can own it as the access point.

**Two things to know:**
- It's a **one-way switch for `wlan0`.** Once unmanaged, the Pi no longer joins your home Wi-Fi — from then on you reach it only over the `ARIESCAM_Drone` hotspot (intended for a field drone). Deleting that one file hands `wlan0` back to home Wi-Fi.
- **Other Pis / OS versions differ.** On older Raspberry Pi OS (Bullseye, `dhcpcd`-based) this conflict doesn't arise the same way and the file isn't needed; on non-Bookworm systems, adapt this step to that OS's network manager.

Also remember (Part 6): `hostapd` ships **masked** on Bookworm — run `sudo systemctl unmask hostapd` — and `/etc/default/hostapd` must contain `DAEMON_CONF="/etc/hostapd/hostapd.conf"` or hostapd won't find its config.

---

## What it does

- **Manual + interval capture** with the Pi Camera 3 (imx708), full-resolution JPEGs into per-session folders.
- **GPS geo-tagging** — reads NMEA on the hardware UART, caches a fix in a background thread, and writes GPS EXIF (`piexif`) at the shutter.
- **Self-hosted Wi-Fi hotspot** (`hostapd` + `dnsmasq`) — the UI is at **`http://ariescam.drone`** (a local DNS alias for `192.168.4.1`; port 80 is redirected to Flask on 5000). No internet or router needed in the field.
- **Live HUD web UI** — camera status, GPS telemetry, storage gauge, system temp/RAM, gallery, session download/delete.
- **Clock without an RTC** — the Zero has no real-time clock, so the app sets the system time from a connecting browser (instant) and from GPS once it locks (authoritative), persisting it with `fake-hwclock`.
- **Safe power-off button** in the UI (clean `shutdown` — important: unclean power-cuts are what corrupt SD cards).
- **Storage guardrails** — a warning at 90% used ("please delete old photos") and a hard **95% cap** that pauses capture so the card never fills completely.
- **Over-temperature warning** — telemetry turns orange above 60 °C, red with a pop-up at 68 °C.
- **Light/dark theme** toggle (light is default), embedded font so the UI renders fully offline.

## Hardware

| Part | Used here |
|------|-----------|
| Board | Raspberry Pi Zero 2 W (512 MB) |
| Camera | Pi Camera 3 / `imx708_wide` (CSI, mini-to-standard ribbon) |
| GPS | u-blox NEO-7M on the PL011 UART (`/dev/serial0` → `ttyAMA0`, 9600 baud) |
| Storage | 32 GB microSD |
| Status LED | external LED on **GPIO17 (pin 11)** → 330 Ω → GND (pin 9); heartbeat indicator |
| Power | drone power module **5.3 V / 3 A** channel soldered to the 5 V/GND pads behind the PWR micro-USB, with a **supercap hold-up** for clean shutdown (see *Power & field safety*) |

## Repository layout

```
ariescam/
├── app.py                 # Flask backend (capture, GPS, status, time-sync, shutdown, storage cap)
├── camera.py              # Picamera2 wrapper
├── capture.py             # capture/session helpers
├── start_hotspot.sh       # brings wlan0 up as the 192.168.4.1 AP at boot
├── wifi_manager.sh        # manual hotspot/client switch helper
├── boot_setup.sh          # intentional no-op (referenced by @reboot cron)
├── requirements.txt       # pure-Python deps (picamera2 comes from apt, NOT pip)
├── static/
│   ├── index.html         # the HUD web UI (self-contained: embedded font, themes)
│   ├── aries_logo.png
│   └── drone.png
└── setup/                 # config templates — copied into place during setup
    ├── config-additions.txt      # lines to append to /boot/firmware/config.txt
    ├── 99-gps-serial.rules       # udev: ttyAMA0 -> group dialout
    ├── ariescam.service          # systemd unit
    ├── hostapd.conf.example      # AP config TEMPLATE (set your own password!)
    ├── dnsmasq.conf              # DHCP for the hotspot
    ├── 99-unmanaged-wlan0.conf   # NetworkManager: leave wlan0 alone (Bookworm-specific)
    └── crontab.txt               # @reboot hotspot bring-up
```

> **Secrets:** `setup/hostapd.conf.example` ships with a placeholder password. Your real `hostapd.conf` (with the actual Wi-Fi key) is git-ignored — keep it off GitHub.

---

# Fresh-card setup guide

Building (or rebuilding) ARIES CAM on a clean SD card. Replace `aerobot` / paths if yours differ.

### 1. Image the card

Use **Raspberry Pi Imager** → **Raspberry Pi OS Lite (32-bit, Bookworm)**. In the gear/Edit-settings dialog *before* writing:

- Hostname `ARIESCAM`, enable SSH (password auth), user `aerobot` + password.
- Configure your **home Wi-Fi** (so you can SSH in during setup, before the hotspot exists).
- Set locale/timezone.

Boot the Pi (give the Zero 2 W ~90–120 s on first boot), then SSH in: `ssh aerobot@ARIESCAM.local` (or its DHCP IP).

### 2. Base update + hardware groups

```bash
sudo apt update && sudo apt full-upgrade -y
sudo usermod -aG dialout,video,gpio,i2c,spi aerobot     # serial + camera + buses
```
(Group changes take effect at the reboot in Part 7.)

### 3. Serial / GPS

Append the UART lines to the boot config:
```bash
CFG=/boot/firmware/config.txt; [ -f "$CFG" ] || CFG=/boot/config.txt
printf '\n%s\n' "$(cat setup/config-additions.txt)" | sudo tee -a "$CFG"
```
Then free the UART from the serial console + Bluetooth and set the permission rule:
```bash
sudo raspi-config nonint do_serial_cons 1        # serial login console OFF
sudo systemctl disable hciuart.service
sudo cp setup/99-gps-serial.rules /etc/udev/rules.d/99-gps-serial.rules
```
> `dtoverlay=disable-bt` moves the PL011 UART to the GPIO pins and implicitly enables it; `enable_uart=1` is included as belt-and-suspenders.
> **Do NOT copy an old `cmdline.txt` onto a new card** — it carries the *previous* card's root `PARTUUID` and will make the card unbootable. `raspi-config` edits the live cmdline safely.

The boot config you just appended (`config-additions.txt`) also sets up the **status LED** overlay. Wire an LED to **GPIO17 (pin 11) → 330 Ω → LED → GND (pin 9)**. It pulses in a heartbeat pattern while the system is running and stops when the Pi halts — a clear "safe to unplug" cue. Verify after the Part 7 reboot:
```bash
ls /sys/class/leds/                          # ariescam_pwr present
cat /sys/class/leds/ariescam_pwr/trigger     # [heartbeat]
```
To test the LED instantly without a reboot: `sudo dtoverlay gpio-led gpio=17 label=ariescam_pwr trigger=heartbeat`.

### 4. Dependencies + the app

```bash
sudo apt install -y python3-venv python3-picamera2 hostapd dnsmasq python3-dev gcc

# put the app in place (clone or copy this repo to ~/drone-capture)
mkdir -p ~/drone-capture && cp -r app.py camera.py capture.py boot_setup.sh \
    start_hotspot.sh wifi_manager.sh static ~/drone-capture/
cd ~/drone-capture
mkdir -p photos thumbnails sessions

# venv WITH the system picamera2 visible, then the pure-Python libs
python3 -m venv --system-site-packages venv
./venv/bin/pip install --upgrade pip
./venv/bin/pip install -r /path/to/requirements.txt   # flask flask-cors piexif pillow psutil pyserial
```
> **Why `python3-dev` + `gcc`?** On Lite, `psutil` may have no prebuilt wheel for this Python/arch and compiles from source, which needs the Python headers. Without them you'll get `fatal error: Python.h: No such file`.
> Verify the libs import: `./venv/bin/python3 -c "import flask, flask_cors, piexif, PIL, psutil, serial; print('ok')"`

### 5. Service (auto-start on boot)

```bash
sudo cp setup/ariescam.service /etc/systemd/system/ariescam.service
sudo systemctl daemon-reload
sudo systemctl enable ariescam
```

### 6. Hotspot — ⚠️ the version-specific part

```bash
# 6a. hostapd ships MASKED on Bookworm — unmask it (the #1 thing people miss)
sudo systemctl unmask hostapd
sudo systemctl enable hostapd dnsmasq

# 6b. config files  (set YOUR password in hostapd.conf first!)
cp setup/hostapd.conf.example /tmp/hostapd.conf      # then edit wpa_passphrase
sudo cp /tmp/hostapd.conf /etc/hostapd/hostapd.conf
echo 'DAEMON_CONF="/etc/hostapd/hostapd.conf"' | sudo tee /etc/default/hostapd
sudo cp setup/dnsmasq.conf /etc/dnsmasq.conf

# 6c. *** THE KEY FIX *** — stop NetworkManager from grabbing wlan0
sudo cp setup/99-unmanaged-wlan0.conf /etc/NetworkManager/conf.d/99-unmanaged-wlan0.conf

# 6d. boot script + cron (boot_setup.sh is a no-op kept so @reboot won't error)
chmod +x ~/drone-capture/start_hotspot.sh ~/drone-capture/boot_setup.sh
crontab setup/crontab.txt
```
> **Why 6c matters:** On Bookworm, NetworkManager manages `wlan0` and will reconnect it to your home Wi-Fi *immediately after* `hostapd` puts it into AP mode — so the hotspot silently never appears (you'll see `hostapd` "active" yet `wlan0` holding a `192.168.x` home-router address). Marking `wlan0` unmanaged is what makes the hotspot actually come up. This file is the single on/off switch — delete it to hand `wlan0` back to home Wi-Fi.

### 7. Reboot and verify

```bash
sudo reboot
```
After reboot the hotspot comes up via the `@reboot` cron — **your home-Wi-Fi SSH will drop, that's expected.** Join Wi-Fi **`ARIESCAM_Drone`** (your password), then `ssh aerobot@192.168.4.1` and check:

```bash
nmcli device status                          # wlan0 -> unmanaged
systemctl is-active hostapd dnsmasq ariescam # all active
ip -4 addr show wlan0 | grep inet            # 192.168.4.1
ls -la /dev/serial0                          # -> ttyAMA0
curl -s localhost:5000/api/status | grep -o camera   # field present => new backend live
```
Open **`http://ariescam.drone`** (or `http://192.168.4.1:5000` if the name doesn't resolve) — status panel live, capture works. Outdoors with sky view, the GPS card flips to a fix and captures carry a geo-tag.

---

## Deploying app updates (card already set up)

Copy changed files into `~/drone-capture/` (via `scp`/WinSCP), then:
```bash
sudo systemctl restart ariescam      # needed for app.py / Python changes
```
Static-only changes (`static/index.html`, images) need **no restart** — just hard-refresh the browser (Ctrl+F5). After editing the app, confirm the new fields are live: `curl -s localhost:5000/api/status`.

## How it works (quick reference)

- **Serial/GPS:** `disable-bt` + `core_freq=250`, serial console off, `hciuart` disabled, udev puts `ttyAMA0` in group `dialout`. App reads `/dev/serial0` @ 9600 and parses GGA (position) + RMC (UTC date/time) itself — no `pynmea2`.
- **Camera:** Picamera2 opens the imx708 "warm" at startup. If a capture reports *resource busy*, reseat the CSI ribbon at both ends.
- **App:** `app.py` under `ariescam.service`, serves on port 5000; the hotspot bring-up is `start_hotspot.sh` via `@reboot` cron.
- **Friendly address:** `dnsmasq` resolves `ariescam.drone` → `192.168.4.1` for hotspot clients, and `start_hotspot.sh` adds an nftables redirect from port 80 → 5000 — so the UI opens at plain `http://ariescam.drone`. Both `http://ariescam.drone` and `http://192.168.4.1:5000` work; the IP form is the fallback if a device won't resolve the name.
- **Time:** `POST /api/time/sync` (browser) sets the clock instantly; GPS RMC overrides it once locked; both persist via `fake-hwclock`.
- **Storage cap:** `STORAGE_CAP_PCT = 95` in `app.py` — capture is refused/stopped past 95% used; UI warns at 90%.

## Power & field safety (hardware)

How this build is powered on the drone, and how it protects the SD card from the power cuts that corrupt it.

### Powering from the drone power module

Power comes from a **5.3 V / 3 A** channel of the drone's power module, soldered to the **5 V/GND pads behind the PWR micro-USB** (same net as the USB pins, but vibration-proof). Cautions, since this bypasses the connector:

- **Verify the pad with a meter** (continuity to the micro-USB 5 V pin and to GND) before soldering — there's essentially no protection on these pads; reversed polarity kills the board.
- **5.3 V is at the top of USB tolerance (4.75–5.25 V).** The Zero 2 W tolerates it, but measure the channel **under load and during motor transients**; add a **TVS clamp (~5.6–6 V)** at the pads for spikes, and consider a small buck to a clean **5.0–5.1 V** if the rail is noisy.
- Add **bulk decoupling** (≈470–1000 µF low-ESR + 0.1 µF) at the pads for the camera/Wi-Fi current bursts.
- **Strain-relieve the joint** (stranded wire + epoxy/hot-glue) and add an inline fuse — a cracked joint mid-flight is exactly the power cut we're guarding against.

### Supercapacitor hold-up (clean shutdown on power loss)

A supercap bridges the gap when the 5.3 V channel drops, long enough for an automatic clean shutdown. A bare cap on the 5 V rail buys almost no time (the Pi browns out ~4.6 V), so the design uses a **boost/backup controller** (e.g., **LTC3643**) that charges the cap with current limit, boosts it back to 5 V on power loss, and provides a **power-fail flag**:

```
drone 5.3V ─[fuse/TVS/bulk cap]─► LTC3643 (charge-limit + boost + power-fail) ─► Pi 5V pads
                                       │  └─ supercap bank (2×10F 2.7V series, balanced)
                                       └─ power-fail ──► Pi GPIO ──► clean shutdown
```

- **Sizing:** ~2.5 W shutdown load, ~15 s target → ~5 F bank. **2 × 2.7 V 10 F in series** (balanced, 100 kΩ each) ≈ 18 s; 2 × 25 F for ~40 s.
- **Non-negotiables:** cell **balancing**, **inrush limiting** on charge, **isolation** so the cap can't back-feed the dead module, and the **power-fail → shutdown software** (the cap only buys time; something must use it).

> **Software companion — not yet in the repo:** a small `powerguard` service (a GPIO watcher that runs `shutdown -h now` on the power-fail signal) is the recommended addition to make this automatic. Add it before relying on the supercap in the field.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Hotspot `ARIESCAM_Drone` never appears; `wlan0` has a home-router IP | NetworkManager owns `wlan0`. Apply `setup/99-unmanaged-wlan0.conf` and reboot (Part 6c). |
| `hostapd` won't start | Forgot `sudo systemctl unmask hostapd`, or missing `DAEMON_CONF` line in `/etc/default/hostapd`. |
| `pip install` fails on `psutil` (`Python.h: No such file`) | `sudo apt install -y python3-dev gcc`, re-run pip. |
| Camera "OFFLINE" / `resource busy` | Reseat the CSI ribbon; confirm the service isn't double-opening the camera. |
| UI shows `undefined` / `NaN` | The running `app.py` is older than `index.html` — redeploy `app.py` and `sudo systemctl restart ariescam`. |
| Card unbootable after restore | An old `cmdline.txt` (wrong `PARTUUID`) was copied over. Re-image; never copy `cmdline.txt` between cards. |
| `http://ariescam.drone` won't load | The device didn't pick up the Pi as DNS (e.g. cellular data on). Use `http://192.168.4.1:5000`, or reconnect to the hotspot. |
| Status LED never lights / no `ariescam_pwr` in `/sys/class/leds` | The `dtoverlay=gpio-led,…` line got truncated or isn't under `[all]`. Re-add the *complete* line at the bottom of `config.txt`; test live with `sudo dtoverlay gpio-led gpio=17 label=ariescam_pwr trigger=heartbeat`. |

## Maintenance — protect the card

1. **Always shut down cleanly** (the UI's ⏻ button or `sudo shutdown -h now`); wait for the heartbeat LED to stop before pulling power. Unclean cuts corrupt the filesystem.
2. Add the **supercap hold-up + power-fail auto-shutdown** described in *Power & field safety* — the real fix for field power cuts.
3. Re-image or back up after major changes so recovery is "flash + restore," not "start over."

---

*Built on Raspberry Pi Zero 2 W · 32-bit Raspberry Pi OS Lite (Bookworm).*
