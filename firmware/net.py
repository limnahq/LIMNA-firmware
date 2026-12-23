"""
LIMNA firmware - WiFi, clock and MQTT. The only file that knows about the link.

firmware/README.md asks for the transport to be swappable without touching
the measurement cycle: when WiFi is replaced by LoRa or LTE-M, this file is
replaced and main.py is not. That is why sending is one function,

    send(lines, cfg) -> how many the broker confirmed

and why nothing in here measures anything.

Credentials live in config.json on the board, which is never committed.
"""

import time

SEND_TIMEOUT_S = 20


def wifi(cfg, timeout_s=15):
    """Connect if not already connected. Returns True when connected."""
    import network
    w = network.WLAN(network.STA_IF)
    if not w.isconnected() and cfg.get("hostname"):
        try:
            network.hostname(cfg["hostname"])   # gives <hostname>.local
        except Exception:
            pass
    w.active(True)
    if w.isconnected():
        return True
    # A failed attempt goes on in the background, and connect() on top of it
    # raises "Wifi Internal State Error". So stop the old attempt first, and
    # treat an error from the chip as what it is: no connection this time.
    # It must not reach main.py, where it would cost the whole cycle.
    try:
        w.disconnect()
    except OSError:
        pass
    try:
        w.connect(cfg["wifi"]["ssid"], cfg["wifi"]["password"])
    except OSError as exc:
        print("  [wifi]     fel:", exc)
        w.active(False)                     # restarts the radio next time
        return False
    start = time.time()
    while time.time() - start < timeout_s:
        if w.isconnected():
            print("  [wifi]     ansluten, ip", w.ifconfig()[0])
            return True
        time.sleep(0.5)
    print("  [wifi]     ingen anslutning -- matningen sparas och skickas senare")
    return False


def clock_valid():
    """False until NTP has set the clock. Before that time.gmtime() says 2000."""
    return time.gmtime()[0] >= 2025


def sync_clock():
    try:
        import ntptime
        ntptime.settime()
        print("  [klocka]   stalld via NTP")
        return True
    except Exception as exc:
        print("  [klocka]   NTP misslyckades:", exc)
        return False


class NamedTLS:
    """TLS that checks the server against a fixed name in its certificate.

    The certificate is issued by our own CA to a name, not to an address. The
    server can then move, from a laptop on a hotspot to a machine on the
    internet, and the board still knows that it is the right one.
    """

    def __init__(self, ca_file, name):
        import ssl
        self.name = name
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.ctx.verify_mode = ssl.CERT_REQUIRED
        with open(ca_file, "rb") as fh:
            self.ctx.load_verify_locations(cadata=fh.read())

    def wrap_socket(self, sock, server_hostname=None):
        self.plain = sock
        return self.ctx.wrap_socket(sock, server_hostname=self.name)


def _plain_socket(client):
    """The socket under the encryption: a TLS socket has no settimeout()."""
    return client.ssl.plain if client.ssl else client.sock


def send(lines, cfg):
    """Publish each line with QoS 1. Returns how many the broker confirmed.

    umqtt.simple waits for the broker's PUBACK on a QoS 1 publish, so a line
    that returns without an exception has been confirmed. The first failure
    stops the batch: what was confirmed stays confirmed, the rest waits for
    the next cycle.

    The lines must be bytes. umqtt counts characters in a str but sends
    bytes, so a Swedish letter in the buoy's name made every packet too
    short and the broker could not read it.

    With "tls" in the mqtt settings the connection is encrypted (K-02):
        "tls": {"ca": "ca.der", "name": "limna-mqtt"}
    """
    from umqtt.simple import MQTTClient
    m = cfg["mqtt"]
    confirmed = 0
    client = None
    try:
        tls = m.get("tls")
        client = MQTTClient("limna-" + cfg["buoy_id"], m["host"],
                            port=m.get("port", 8883 if tls else 1883),
                            user=m.get("user"), password=m.get("password"),
                            ssl=NamedTLS(tls["ca"], tls["name"]) if tls else None)
        # Without a time limit, a server that disappears in the middle of a
        # send would stop the board for good.
        client.connect(timeout=SEND_TIMEOUT_S)
        for line in lines:
            # umqtt switches the time limit off after every answer.
            _plain_socket(client).settimeout(SEND_TIMEOUT_S)
            client.publish(m["topic"], line, qos=1)
            confirmed += 1
    except Exception as exc:
        print("  [sandning] avbruten efter %d: %s" % (confirmed, exc))
    finally:
        try:
            client.disconnect()
        except Exception:
            pass
    return confirmed
