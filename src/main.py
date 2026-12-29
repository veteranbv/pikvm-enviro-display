"""
PiKVM Enviro+ Display
Raspberry Pi Pico W + Pimoroni Enviro+ Pack (240x240 ST7789 LCD)

Features:
- Verified TLS (SSLContext + DER CA) with NTP clock sync
- WiFi auto-reconnect and RP2040 hardware watchdog
- Auto-detected PiKVM switch port count
- Change-only rendering (no redundant redraws every poll)
- Optional remote config JSON pull, SHA-256 verified OTA with boot rollback,
  and Uptime Kuma push heartbeats

Requires Pimoroni MicroPython >= v1.25.0.
Repository: https://github.com/veteranbv/pikvm-enviro-display
"""

import machine
import time
from picographics import PicoGraphics, DISPLAY_ENVIRO_PLUS
from pikvm_client import PiKVMClient

try:
    import config
except ImportError:
    print("ERROR: config.py not found. Copy config.example.py to src/config.py")
    raise

VERSION = "2.0.2"

display = PicoGraphics(display=DISPLAY_ENVIRO_PLUS)
WIDTH, HEIGHT = display.get_bounds()

BLACK = display.create_pen(0, 0, 0)
WHITE = display.create_pen(255, 255, 255)
GRAY = display.create_pen(100, 100, 100)
LIGHT_GRAY = display.create_pen(140, 140, 140)
CYAN = display.create_pen(0, 255, 255)
DIM_CYAN = display.create_pen(0, 180, 180)
GREEN = display.create_pen(0, 255, 0)
RED = display.create_pen(255, 0, 0)


def clear():
    display.set_pen(BLACK)
    display.clear()


def center_text(text, y, scale=1, pen=WHITE):
    display.set_pen(pen)
    display.set_font("bitmap8")
    width = display.measure_text(text, scale)
    x = max(0, (WIDTH - width) // 2)
    display.text(text, x, y, WIDTH, scale)


def draw_status_dot(ok=True):
    display.set_pen(GREEN if ok else RED)
    cx, cy, r = WIDTH // 2, HEIGHT - 25, 6
    for dy in range(-r, r + 1):
        dx = int((r * r - dy * dy) ** 0.5)
        display.rectangle(cx - dx, cy + dy, dx * 2, 1)


def draw_accent_bar(bright=False):
    display.set_pen(CYAN if bright else DIM_CYAN)
    bar_width = 80
    bar_height = 3
    x = (WIDTH - bar_width) // 2
    y = HEIGHT // 2 + 10
    display.rectangle(x, y, bar_width, bar_height)


def render(port, total_ports, name, ip=None, ok=True):
    clear()
    display.set_font("bitmap8")

    has_name = name is not None
    has_ip = ip is not None

    if has_name and has_ip:
        port_y, name_y, ip_y = 25, 65, 98
    elif has_name:
        port_y, name_y = 40, 80
    elif has_ip:
        port_y, ip_y = 40, 80
    else:
        port_y = 60

    # PiKVM reports port -1 while no port is active.
    active = port >= 0
    center_text("PORT %d" % (port + 1) if active else "NO PORT", port_y, scale=3, pen=WHITE)

    if has_name:
        center_text(name.upper(), name_y, scale=2, pen=CYAN)

    if has_ip:
        center_text(ip, ip_y, scale=2, pen=LIGHT_GRAY)

    draw_accent_bar()
    port_text = "%s / %d" % (port + 1 if active else "-", total_ports)
    center_text(port_text, HEIGHT // 2 + 45, scale=2, pen=GRAY)
    draw_status_dot(ok)
    display.update()


def render_status(title, subtitle="", ok=True):
    clear()
    center_text(title.upper(), HEIGHT // 2 - 20, scale=2, pen=CYAN if ok else RED)
    if subtitle:
        center_text(subtitle, HEIGHT // 2 + 15, scale=2, pen=GRAY)
    draw_status_dot(ok=ok)
    display.update()


def animate_change():
    for _ in range(2):
        clear()
        draw_accent_bar(bright=True)
        display.update()
        time.sleep_ms(100)
        clear()
        display.update()
        time.sleep_ms(50)


def _wifi_connected(client):
    wlan = getattr(client, "wlan", None)
    if wlan is None:
        return False
    try:
        return bool(wlan.isconnected())
    except OSError:
        return False


def startup(wdt_factory, client_factory, sleep):
    render_status("CONNECTING", "v" + VERSION, ok=True)
    wdt = wdt_factory(timeout=8000) if getattr(config, "ENABLE_WATCHDOG", True) else None

    def feed_wdt():
        if wdt is not None:
            wdt.feed()

    client = client_factory(config, VERSION, feed_wdt)
    while True:
        feed_wdt()
        try:
            if client.ensure_wifi():
                break
        except OSError as e:
            print("[WIFI] Startup error:", e)
        render_status("NO WIFI", "RETRYING", ok=False)
        for _ in range(5):
            feed_wdt()
            sleep(1)
    render_status("SYNC TIME", "NTP", ok=True)
    client.sync_ntp(force=True)
    try:
        client.fetch_remote_config()
        client.check_ota(status_cb=lambda msg: render_status("UPDATING", msg, ok=True))
    except Exception as e:
        print("[MAIN] Startup check failed:", e)
    return client, feed_wdt


def main():
    client, feed_wdt = startup(machine.WDT, PiKVMClient, time.sleep)

    remote_cfg_interval = getattr(config, "REMOTE_CONFIG_INTERVAL_MS", 300000)
    ota_interval = getattr(config, "OTA_CHECK_INTERVAL_MS", 21600000)
    hb_interval = getattr(config, "HEARTBEAT_INTERVAL_MS", 60000)

    now = time.ticks_ms()
    last_poll = time.ticks_add(now, -client.poll_interval_ms)
    last_cfg = now
    last_ota = now
    last_hb = time.ticks_add(now, -hb_interval)

    last_port = None
    online = False
    last_state = None
    last_ping = None
    healthy_confirmed = False

    while True:
        feed_wdt()
        try:
            now = time.ticks_ms()

            if time.ticks_diff(now, last_poll) >= client.poll_interval_ms:
                last_poll = now
                client.sync_ntp(force=False)
                port, name, total_ports, ping_ms = client.poll_pikvm()
                online = port is not None

                if not online:
                    state = ("OFFLINE", "PIKVM") if _wifi_connected(client) else ("NO WIFI", "RETRYING")
                    if state != last_state:
                        render_status(*state, ok=False)
                        last_state = state
                else:
                    last_ping = ping_ms
                    if not healthy_confirmed:
                        client.mark_healthy()
                        healthy_confirmed = True

                    if last_port is not None and port != last_port:
                        animate_change()
                    last_port = port

                    ip = client.server_ips.get(port)
                    state = (port, total_ports, name, ip)
                    if state != last_state:
                        render(port, total_ports, name, ip, ok=True)
                        last_state = state

            if online and time.ticks_diff(now, last_hb) >= hb_interval:
                last_hb = now
                client.send_heartbeat(last_port, last_ping)

            if time.ticks_diff(now, last_cfg) >= remote_cfg_interval:
                last_cfg = now
                if client.fetch_remote_config() and last_port is not None:
                    last_state = None

            if time.ticks_diff(now, last_ota) >= ota_interval:
                last_ota = now
                client.check_ota(status_cb=lambda msg: render_status("UPDATING", msg, ok=True))
                last_state = None  # An update that failed leaves its message on the screen.

        except Exception as e:
            print("[MAIN] Error:", e)
            render_status("ERROR", str(e)[:14], ok=False)
            last_state = ("ERROR",)

        time.sleep_ms(100)


if __name__ == "__main__":
    main()
