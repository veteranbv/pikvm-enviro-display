"""
PiKVM Enviro+ Display
Shows the currently active PiKVM Switch port on a Pico W with Enviro+ Pack.
"""

import time
import network
import ssl
import socket
import json
from picographics import PicoGraphics, DISPLAY_ENVIRO_PLUS

# Import user config
try:
    import config
except ImportError:
    print("ERROR: config.py not found. Copy config.example.py to src/config.py")
    raise

# Display setup
display = PicoGraphics(display=DISPLAY_ENVIRO_PLUS)
WIDTH, HEIGHT = display.get_bounds()

# Colors
BLACK = display.create_pen(0, 0, 0)
WHITE = display.create_pen(255, 255, 255)
GRAY = display.create_pen(100, 100, 100)
LIGHT_GRAY = display.create_pen(140, 140, 140)
CYAN = display.create_pen(0, 255, 255)
GREEN = display.create_pen(0, 255, 0)
RED = display.create_pen(255, 0, 0)

# State
last_port = None
last_name = None
connected = False


def clear():
    """Clear display to black."""
    display.set_pen(BLACK)
    display.clear()


def center_text(text, y, scale=1, pen=WHITE):
    """Draw centered text at y position."""
    display.set_pen(pen)
    display.set_font("bitmap8")
    width = display.measure_text(text, scale)
    x = (WIDTH - width) // 2
    display.text(text, x, y, WIDTH, scale)


def draw_status_dot(ok=True):
    """Draw status indicator dot at bottom."""
    display.set_pen(GREEN if ok else RED)
    # Draw a filled circle using rectangle approximation
    cx, cy, r = WIDTH // 2, HEIGHT - 25, 6
    for dy in range(-r, r + 1):
        dx = int((r * r - dy * dy) ** 0.5)
        display.rectangle(cx - dx, cy + dy, dx * 2, 1)


def draw_accent_bar(bright=False):
    """Draw horizontal accent bar."""
    display.set_pen(CYAN if bright else display.create_pen(0, 180, 180))
    bar_width = 80
    bar_height = 3
    x = (WIDTH - bar_width) // 2
    y = HEIGHT // 2 + 10
    display.rectangle(x, y, bar_width, bar_height)


def render(port, name, ip=None, ok=True):
    """Render the main display."""
    clear()
    display.set_font("bitmap8")

    # Calculate vertical positions based on what content we have
    has_name = name is not None
    has_ip = ip is not None

    if has_name and has_ip:
        port_y, name_y, ip_y = 25, 60, 90
    elif has_name:
        port_y, name_y = 40, 80
    elif has_ip:
        port_y, ip_y = 40, 80
    else:
        port_y = 60

    # Port number - always shown, large
    port_text = f"PORT {port + 1}"
    center_text(port_text, port_y, scale=3, pen=WHITE)

    # Server name from PiKVM (if available)
    if has_name:
        center_text(name.upper(), name_y, scale=2, pen=CYAN)

    # Server IP from config (if available)
    if has_ip:
        center_text(ip, ip_y, scale=2, pen=LIGHT_GRAY)

    # Accent bar
    draw_accent_bar()

    # Port indicator
    indicator_text = f"{port + 1} / {config.TOTAL_PORTS}"
    center_text(indicator_text, HEIGHT // 2 + 45, scale=2, pen=GRAY)

    # Status dot
    draw_status_dot(ok)

    display.update()


def render_connecting():
    """Show connecting screen."""
    clear()
    center_text("CONNECTING", HEIGHT // 2 - 20, scale=2, pen=CYAN)
    center_text("...", HEIGHT // 2 + 10, scale=2, pen=GRAY)
    display.update()


def render_error(msg):
    """Show error screen."""
    clear()
    center_text(msg.upper(), HEIGHT // 2 - 10, scale=2, pen=RED)
    draw_status_dot(ok=False)
    display.update()


def connect_wifi():
    """Connect to WiFi with retry."""
    # Set hostname before activating interface
    if hasattr(config, 'HOSTNAME') and config.HOSTNAME:
        try:
            network.hostname(config.HOSTNAME)
        except ValueError:
            pass  # Invalid hostname, use default

    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)

    # Configure static IP if specified
    if hasattr(config, 'STATIC_IP') and config.STATIC_IP:
        wlan.ifconfig((
            config.STATIC_IP,
            getattr(config, 'SUBNET', '255.255.255.0'),
            getattr(config, 'GATEWAY', '10.222.222.1'),
            getattr(config, 'DNS', '10.222.222.1')
        ))

    if wlan.isconnected():
        return True

    render_connecting()
    wlan.connect(config.WIFI_SSID, config.WIFI_PASSWORD)

    max_attempts = 20
    for _ in range(max_attempts):
        if wlan.isconnected():
            return True
        time.sleep(0.5)

    return False


def http_get(host, path, user, password):
    """
    Make HTTPS GET request with basic auth.
    Returns parsed JSON or None on error.
    """
    import ubinascii

    # Basic auth header
    auth_str = user + ":" + password
    credentials = ubinascii.b2a_base64(auth_str.encode()).decode().strip()

    try:
        # Resolve and connect
        addr = socket.getaddrinfo(host, 443)[0][-1]
        sock = socket.socket()
        sock.setblocking(True)
        sock.connect(addr)

        # Wrap with SSL (MicroPython style - no cert verification)
        sock = ssl.wrap_socket(sock, server_hostname=host)
        sock.setblocking(True)

        # Send request
        request = "GET " + path + " HTTP/1.0\r\n"
        request += "Host: " + host + "\r\n"
        request += "Authorization: Basic " + credentials + "\r\n"
        request += "Connection: close\r\n\r\n"
        sock.write(request.encode())

        # Read response
        response = b""
        while True:
            chunk = sock.read(1024)
            if not chunk:
                break
            response += chunk

        sock.close()

        # Parse response - find JSON body after headers
        response = response.decode()
        body_start = response.find("\r\n\r\n")
        if body_start == -1:
            return None

        body = response[body_start + 4:]
        return json.loads(body)

    except Exception as e:
        print(f"HTTP error: {e}")
        return None


def poll_pikvm():
    """
    Poll PiKVM switch state.
    Returns (port, name) tuple or (None, None) on error.
    """
    data = http_get(
        config.PIKVM_HOST,
        "/api/switch",
        config.PIKVM_USER,
        config.PIKVM_PASS
    )

    if not data or not data.get("ok"):
        return None, None

    result = data.get("result", {})
    summary = result.get("summary", {})
    port = summary.get("active_port")
    active_id = summary.get("active_id")

    if port is None:
        return None, None

    # Get port name from model.ports list by matching active_id
    name = None
    if active_id:
        ports = result.get("model", {}).get("ports", [])
        for p in ports:
            if p.get("id") == active_id:
                name = p.get("name") or None
                break

    return port, name


def animate_change():
    """Brief flash animation on port change."""
    # Flash the accent bar bright
    for _ in range(2):
        clear()
        draw_accent_bar(bright=True)
        display.update()
        time.sleep_ms(100)
        clear()
        display.update()
        time.sleep_ms(50)


def main():
    """Main entry point."""
    global last_port, last_name, connected

    # Initial display
    render_connecting()

    # Connect to WiFi
    if not connect_wifi():
        render_error("NO WIFI")
        time.sleep(5)
        # Retry forever
        while not connect_wifi():
            render_error("NO WIFI")
            time.sleep(5)

    connected = True

    # Main loop
    while True:
        try:
            port, name = poll_pikvm()

            if port is None:
                render_error("OFFLINE")
                connected = False
            else:
                # Check for port change
                if port != last_port:
                    if last_port is not None:
                        animate_change()
                    last_port = port
                    last_name = name

                # Get IP from config (optional)
                ip = None
                if hasattr(config, 'SERVER_IPS'):
                    ip = config.SERVER_IPS.get(port)

                render(port, name, ip, ok=True)
                connected = True

        except Exception as e:
            print(f"Error: {e}")
            render_error("ERROR")
            connected = False

        time.sleep_ms(config.POLL_INTERVAL_MS)


# Run on boot
if __name__ == "__main__":
    main()
