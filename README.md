# PiKVM Enviro+ Display

A status display for PiKVM Switch that shows the currently active server at a glance.

## Why I Built This

I have a PiKVM V4 Plus with daisy-chained Switch units controlling 8 servers in my homelab rack. When I'm at the rack working on the KVM console, I needed a quick way to know which server was currently displayed without pulling out my phone or checking the PiKVM web UI.

I also built a [physical button controller (Keybow Mini)](https://github.com/veteranbv/pikvm-keybow-controller) for switching ports, but it didn't show which server was active—just let me cycle through them. I wanted a dedicated status display that I could glance at from across the room.

The Pimoroni Enviro+ Pack has a bright 240x240 color LCD that's perfect for this. A Raspberry Pi Pico W polls the PiKVM API every 2 seconds and displays the active server name, IP address, and port number in large, readable text. Dark background, bright text, visible from anywhere in the room.

It's a pure display-only device—no buttons, no input, just a constant visual reference for "which server am I looking at right now?" For combined control and display in a smaller package, see the [unified Display Controller project](https://github.com/veteranbv/pikvm-display-controller).

## Display

```text
┌──────────────────────────────┐
│                              │
│       my-server-name         │  ← Server name (from PiKVM)
│        192.168.1.10          │  ← Server IP (from config)
│                              │
│           ━━━━━━             │  ← Cyan accent bar
│                              │
│            3 / 8             │  ← Current port / total
│                              │
│              ●               │  ← Green = connected
│                              │
└──────────────────────────────┘
```

- **Server name**: Pulled from PiKVM port configuration, falls back to "PORT N"
- **Server IP**: Configured locally in `config.py`
- **Port change**: Brief cyan flash animation
- **Errors**: Red status dot, "OFFLINE" or "NO WIFI" message

## Hardware

- Raspberry Pi Pico W
- Pimoroni Enviro+ Pack (1.54" 240x240 LCD)
- Micro USB power

## Project Structure

```text
pikvm-enviro-display/
├── README.md
├── .gitignore
├── config.example.py
├── ota/
│   └── manifest.json
└── src/
    ├── boot.py
    ├── pikvm_client.py
    ├── main.py
    └── config.py
```

## Installation

### 1. Flash Pimoroni MicroPython

Download the latest Pimoroni MicroPython build for Pico W from:
<https://github.com/pimoroni/pimoroni-pico/releases>

Look for `pimoroni-picow-*-micropython.uf2`

Flash it:

1. Hold BOOTSEL button on Pico W
2. Connect USB while holding button
3. Drag the `.uf2` file to the RPI-RP2 drive
4. Pico will reboot

### 2. Configure Port Names in PiKVM (Optional)

For the display to show meaningful server names, configure them in PiKVM:

```bash
# SSH into your PiKVM
curl -k -X POST "https://localhost/api/switch/set_port_params?port=0&name=proxmox-01" \
  -H "X-KVMD-User: admin" \
  -H "X-KVMD-Passwd: yourpassword"
```

Repeat for each port. If not configured, the display shows "PORT N".

### 3. Copy Files to Pico

Using Thonny or `mpremote`:

```bash
# Install mpremote if needed
pip install mpremote

# Copy config template
cp config.example.py src/config.py

# Edit src/config.py with your values
nano src/config.py

# Copy to Pico. config.py stays off the OTA list.
mpremote cp src/boot.py src/pikvm_client.py src/main.py src/config.py : + reset
```

`mpremote` stops the program first. On a board that already runs v2.0 the watchdog cannot be stopped and restarts the board after 8 seconds. If that cuts the copy short, run the command again.

### 4. Configure

Edit `src/config.py` before copying:

```python
# WiFi
WIFI_SSID = "your-ssid"
WIFI_PASSWORD = "your-password"

# PiKVM
PIKVM_HOST = "pikvm.example.local"  # Name on the PiKVM certificate, no https://
PIKVM_USER = "admin"
PIKVM_PASS = "password"
TOTAL_PORTS = 8

# Server IPs (displayed under name)
SERVER_IPS = {
    0: "192.168.1.10",
    1: "192.168.1.11",
    # ...
}

POLL_INTERVAL_MS = 2000
```

### 5. Test

Connect via Thonny or serial and run:

```python
import main
main.main()
```

Once working, the Pico runs `boot.py` and then `main.py` on boot.

## Troubleshooting

### No WiFi Connection

- Verify SSID and password in config
- Ensure Pico W is in range of your access point
- Check if your WiFi uses 2.4GHz (Pico W doesn't support 5GHz)

### OFFLINE Error

WiFi is up, but the PiKVM does not answer or refuses the request.

- Verify PiKVM is reachable from the Pico's network
- Check `PIKVM_HOST`, `PIKVM_USER`, `PIKVM_PASS` in config
- If on different VLANs, ensure firewall allows traffic on port 443

### Display Shows "PORT N" Instead of Name

Port names aren't configured in PiKVM. Set them via the API:

```bash
curl -k -X POST "https://YOUR_PIKVM/api/switch/set_port_params?port=0&name=my-server" \
  -H "X-KVMD-User: admin" \
  -H "X-KVMD-Passwd: password"
```

## Related Projects

This is part of a three-project suite for PiKVM control and monitoring:

- **[PiKVM Keybow Controller](https://github.com/veteranbv/pikvm-keybow-controller)** - Physical 3-button controller (Pi Zero W + Keybow Mini)
- **[PiKVM Enviro Display](https://github.com/veteranbv/pikvm-enviro-display)** - Status display with environmental sensors (Pico W + Enviro+ Pack) - *This project*
- **[PiKVM Display Controller](https://github.com/veteranbv/pikvm-display-controller)** - Unified 5-button controller with display (Pico W + GFX Pack)

Each project addresses different aspects of physical interaction with PiKVM:

- **Keybow**: Best for simple port switching with tactile mechanical keys
- **Enviro Display**: Best for status monitoring with large color display and sensors
- **Display Controller**: Best for compact all-in-one control and status in a single device

## Resources

- [Pimoroni Pico Enviro+](https://shop.pimoroni.com/products/pico-enviro-pack)
- [PiKVM API Docs](https://docs.pikvm.org/api/)

## License

MIT

---

## v2.0 Features (Verified TLS, Remote Config, Pull OTA & Heartbeats)

v2.0 requires **Pimoroni MicroPython v1.25.0 or later** and splits the firmware into:

- `src/boot.py` - OTA rollback supervisor (restores the `.bak` files if a new release restarts before it completes a healthy PiKVM poll).
- `src/pikvm_client.py` - Shared WiFi auto-reconnect, NTP sync, verified TLS (`ssl.SSLContext` + DER CA), PiKVM API, remote config pull, SHA-256 OTA, and heartbeat client.
- `src/main.py` - Change-only Enviro+ display loop with RP2040 hardware watchdog (`machine.WDT`).
- `ota/manifest.json` - SHA-256 manifest for pull-based OTA updates.

### Verified TLS Setup

1. Convert your PiKVM root CA certificate to DER and copy it to the Pico as `:ca_pikvm.der`:
   ```bash
   openssl x509 -in root-ca.pem -outform DER -out ca_pikvm.der
   mpremote cp ca_pikvm.der :ca_pikvm.der
   ```
2. For HTTPS OTA / Remote Config / Uptime Kuma push (e.g., Let's Encrypt / GitHub), copy `ISRG Root X1` DER as `:ca_public.der`.
3. Set `PIKVM_HOST` in `src/config.py` to the DNS hostname on your PiKVM certificate, with `PIKVM_TLS_VERIFY = True`. Authenticated PiKVM requests fail closed if TLS verification is disabled, the CA file is missing or empty, or the RTC has not synced via NTP.

### Remote Config & Pull-Based OTA

- **Remote Config (`REMOTE_CONFIG_URL`):** Polls a JSON file (`{"server_ips": {"0": "192.168.1.10"}, "poll_interval_ms": 2000}`) at boot and every 5 minutes, caching to `:remote_config.json`. Without `REMOTE_CONFIG_URL` the values in `config.py` apply.
- **Pull OTA (`OTA_MANIFEST_URL`):** Checks `ota/manifest.json` at boot and every 6 hours. Downloads only allowlisted Python files, verifies SHA-256 before swapping and preserves `config.py` and `*.der`. If a new release does not reach a healthy PiKVM poll, the next start restores the old version. A newer release that arrives before that poll does not replace the backup: the board restores the old version first and then installs the newer one. After three failed starts that release is skipped until the manifest offers another version. With `ENABLE_WATCHDOG = False` a release that hangs or fails while loading needs a power cycle before the rollback.
- **Releasing:** Displays install what `ota/manifest.json` names, so a change on `main` alone does not reach them.
  1. Raise `VERSION` in `src/main.py` and merge it.
  2. Start that version on a Pico W over USB, before anything goes out over the air. The Pico compiles these files in its own memory, and a `pikvm_client.py` much larger than the 19,643 bytes of 2.0.2 has not been tried on a real board. Set `OTA_MANIFEST_URL = None` in its `config.py` for this test. Otherwise the board goes back to the published version at its first check.
  3. Tag the merge commit (`git tag v2.0.3 <commit>`) and push the tag.
  4. Run `python3 tools/check_manifest.py v2.0.3` and merge the new manifest. Displays install it at their next check.
- **Heartbeat (`HEARTBEAT_URL`):** Optional Uptime Kuma push monitor URL called every 60 seconds with firmware version, active port, and poll latency. It stops while the display shows `OFFLINE`, so the monitor reports a PiKVM that is down.
