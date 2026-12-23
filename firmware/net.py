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

MQTT_TIMEOUT_S = 10          # longest wait for one answer from the broker
CLOCK_SYNC_S = 24 * 3600     # the board's clock drifts, so set it once a day

_last_sync = None            # time.time() when NTP last set the clock


def wifi(cfg, timeout_s=15):
    """Connect if not already connected. Returns True when connected."""
    import network
    w = network.WLAN(network.STA_IF)
    w.active(True)
    if w.isconnected():
        return True
    w.connect(cfg["wifi"]["ssid"], cfg["wifi"]["password"])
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


def clock_due():
    """True when the clock has not been set since start, or not for a day."""
    return _last_sync is None or time.time() - _last_sync >= CLOCK_SYNC_S


def sync_clock():
    global _last_sync
    try:
        import ntptime
        ntptime.settime()
        _last_sync = time.time()
        print("  [klocka]   stalld via NTP")
        return True
    except Exception as exc:
        print("  [klocka]   NTP misslyckades:", exc)
        return False


def send(lines, cfg):
    """Publish each line with QoS 1. Returns how many the broker confirmed.

    umqtt.simple waits for the broker's PUBACK on a QoS 1 publish, so a line
    that returns without an exception has been confirmed. The first failure
    stops the batch: what was confirmed stays confirmed, the rest waits for
    the next cycle.

    The lines must be bytes. umqtt counts characters in a str but sends
    bytes, so a Swedish letter in the buoy's name made every packet too
    short and the broker could not read it.

    A broker that stops answering gets MQTT_TIMEOUT_S. umqtt turns the
    timeout off again after each answer, so it is set before every line.
    """
    from umqtt.simple import MQTTClient
    m = cfg["mqtt"]
    client = MQTTClient("limna-" + cfg["buoy_id"], m["host"],
                        port=m.get("port", 1883))
    confirmed = 0
    try:
        client.connect(timeout=MQTT_TIMEOUT_S)
        for line in lines:
            client.sock.settimeout(MQTT_TIMEOUT_S)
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
