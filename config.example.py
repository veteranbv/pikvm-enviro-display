WIFI_SSID = "your-ssid"
WIFI_PASSWORD = "your-password"

# Use a DNS hostname matching your PiKVM TLS certificate when PIKVM_TLS_VERIFY = True
PIKVM_HOST = "pikvm.example.local"
PIKVM_USER = "admin"
PIKVM_PASS = "your-password"
TOTAL_PORTS = 8
POLL_INTERVAL_MS = 2000

# Convert your PEM root CA to DER: openssl x509 -in root-ca.pem -outform DER -out ca_pikvm.der
PIKVM_TLS_VERIFY = True
PIKVM_CA_FILE = "ca_pikvm.der"

PUBLIC_TLS_VERIFY = True
PUBLIC_CA_FILE = "ca_public.der"

NTP_SERVERS = ("time.cloudflare.com", "time.google.com", "pool.ntp.org")

# Optional: Device hostname (max 32 chars, alphanumeric and hyphens only)
HOSTNAME = "pikvm-enviro"

STATIC_IP = None
SUBNET = "255.255.255.0"
GATEWAY = "192.168.1.1"
DNS = "192.168.1.1"

# Optional: Server IPs by 0-indexed switch port
SERVER_IPS = {
    0: "192.168.1.10",
    1: "192.168.1.11",
}

REMOTE_CONFIG_URL = None
REMOTE_CONFIG_INTERVAL_MS = 300000

OTA_MANIFEST_URL = None
OTA_CHECK_INTERVAL_MS = 21600000

HEARTBEAT_URL = None
HEARTBEAT_INTERVAL_MS = 60000

ENABLE_WATCHDOG = True
