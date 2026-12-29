# PiKVM Enviro+ Display Configuration (v2.0)
# Copy to src/config.py and fill in your values. Never commit src/config.py.

# WiFi
WIFI_SSID = "your-ssid"
WIFI_PASSWORD = "your-password"

# PiKVM API
# Use a DNS hostname matching your PiKVM TLS certificate when PIKVM_TLS_VERIFY = True
PIKVM_HOST = "pikvm.example.local"
PIKVM_USER = "admin"
PIKVM_PASS = "your-password"
TOTAL_PORTS = 8                  # Auto-detected from PiKVM /api/switch once connected
POLL_INTERVAL_MS = 2000

# TLS Verification (required for PiKVM Basic Auth)
# Convert your PEM root CA to DER: openssl x509 -in root-ca.pem -outform DER -out ca_pikvm.der
PIKVM_TLS_VERIFY = True
PIKVM_CA_FILE = "ca_pikvm.der"

# Public / LAN HTTPS CA for OTA, Remote Config, and Heartbeat (e.g., ISRG Root X1 DER)
PUBLIC_TLS_VERIFY = True
PUBLIC_CA_FILE = "ca_public.der"

# NTP servers (used before verified TLS to set the RP2040 clock)
NTP_SERVERS = ("time.cloudflare.com", "time.google.com", "pool.ntp.org")

# Optional: Device hostname (max 32 chars, alphanumeric and hyphens only)
HOSTNAME = "pikvm-enviro"

# Optional: Static IP configuration (set STATIC_IP = None for DHCP)
STATIC_IP = None                 # e.g., "192.168.1.51"
SUBNET = "255.255.255.0"
GATEWAY = "192.168.1.1"
DNS = "192.168.1.1"

# Optional: Server IPs by 0-indexed switch port
SERVER_IPS = {
    0: "192.168.1.10",
    1: "192.168.1.11",
}

# Optional: Remote config JSON URL (overrides SERVER_IPS / POLL_INTERVAL_MS without reflashing)
# Expected JSON: {"server_ips": {"0": "192.168.1.10"}, "poll_interval_ms": 2000}
REMOTE_CONFIG_URL = None
REMOTE_CONFIG_INTERVAL_MS = 300000

# Optional: SHA-256 verified pull-based OTA manifest URL
OTA_MANIFEST_URL = None
OTA_CHECK_INTERVAL_MS = 21600000

# Optional: Uptime Kuma push monitor URL (without query params)
HEARTBEAT_URL = None
HEARTBEAT_INTERVAL_MS = 60000

# Hardware watchdog (reboots automatically if a socket or loop stalls > 8s)
ENABLE_WATCHDOG = True
