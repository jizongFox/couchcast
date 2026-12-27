"""Find AirPlay receivers on the local network."""

import ipaddress
import time
from dataclasses import dataclass

from zeroconf import IPVersion, ServiceBrowser, Zeroconf

from couchcast import CouchcastError

SERVICE = "_airplay._tcp.local."


@dataclass(frozen=True)
class Receiver:
    name: str
    host: str
    model: str = ""


class _Listener:
    def __init__(self):
        self.names: set[str] = set()

    def add_service(self, zeroconf, service_type, name):
        self.names.add(name)

    def update_service(self, zeroconf, service_type, name):
        self.names.add(name)

    def remove_service(self, zeroconf, service_type, name):
        self.names.discard(name)


def discover(seconds: float = 3.0) -> list[Receiver]:
    listener = _Listener()
    receivers = []
    with Zeroconf() as zeroconf:
        ServiceBrowser(zeroconf, SERVICE, listener=listener)
        time.sleep(seconds)
        for name in sorted(listener.names):
            info = zeroconf.get_service_info(SERVICE, name, timeout=3000)
            addresses = info.parsed_addresses(IPVersion.V4Only) if info else []
            if addresses:
                model = info.decoded_properties.get("model") or ""
                receivers.append(Receiver(name.removesuffix("." + SERVICE), addresses[0], model))
    return receivers


def resolve(device: str | None) -> Receiver:
    """Return the receiver matching an IP address or (part of) a name."""
    if device:
        try:
            ipaddress.ip_address(device)
            return Receiver(device, device)
        except ValueError:
            pass
    matches = [r for r in discover() if not device or device.lower() in r.name.lower()]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise CouchcastError(
            "no AirPlay receiver found. Check that the TV is on, AirPlay is enabled and both "
            "are on the same network, or pass its address with -d."
        )
    listing = "\n".join(f"  {r.name}  {r.host}" for r in matches)
    raise CouchcastError(f"several receivers found, choose one with -d:\n{listing}")
