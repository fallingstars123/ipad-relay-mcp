"""Find one paired Relay on the current private IPv4 LAN. Addresses are hints only."""
from concurrent.futures import ThreadPoolExecutor
from ipaddress import IPv4Address, IPv4Interface, IPv4Network
from itertools import islice
from pathlib import Path
import socket
import tempfile
import threading
import time

PORT = 8765
NAME = "relay.local"
PRIVATE = tuple(map(IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
_lock = threading.Lock()
_cooldown = {}


def current_lan():
    import ifaddr

    # A UDP connect selects a source address without transmitting a datagram.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
        route.connect(("192.0.2.1", 9))
        source = route.getsockname()[0]
    for adapter in ifaddr.get_adapters():
        for addr in adapter.ips:
            if addr.ip != source:
                continue
            lan = IPv4Interface((source, addr.network_prefix))
            if any(lan.network.subnet_of(net) for net in PRIVATE):
                return lan
    raise OSError("No private IPv4 LAN on the default route")


def usable(value, lan):
    try:
        ip = IPv4Address(value)
    except ValueError:
        return False
    net = lan.network
    return ip in net and ip not in (lan.ip, net.network_address, net.broadcast_address)


def mdns(lan):
    from zeroconf import AddressResolverIPv4, IPVersion, Zeroconf

    zc = Zeroconf(interfaces=[str(lan.ip)], ip_version=IPVersion.V4Only)
    try:
        query = AddressResolverIPv4(NAME + ".")
        query.request(zc, 850)
        return query.parsed_addresses(IPVersion.V4Only)
    finally:
        zc.close()


def remember(path, ip):
    """Replace atomically across MCP processes. Never store credentials here."""
    tmp = None
    try:
        if cached(path) == ip:
            return
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
            tmp = Path(f.name)
            f.write(ip.encode("ascii"))
        tmp.replace(path)
    except OSError:
        pass  # A cache failure must not change the outcome of a delivered job.
    finally:
        if tmp:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def cached(path):
    try:
        with path.open("rb") as f:
            return str(IPv4Address(f.read(16).decode("ascii")))
    except (OSError, ValueError):
        return None


def listening(ip, source):
    # TCP handshake only. No application data, client identity or token.
    try:
        with socket.create_connection((ip, PORT), 0.27, (source, 0)):
            return ip
    except OSError:
        return None


def search(lan, seen, deadline):
    # Bound work on unusually large networks to the local /22.
    net = lan.network if lan.network.prefixlen >= 22 else IPv4Interface((lan.ip, 22)).network
    targets = (str(ip) for ip in net.hosts() if ip != lan.ip and str(ip) not in seen)
    with ThreadPoolExecutor(max_workers=48) as pool:
        while time.monotonic() < deadline:
            batch = list(islice(targets, 48))
            if not batch:
                break
            for ip in pool.map(lambda host: listening(host, str(lan.ip)), batch):
                if ip:
                    yield ip


def connect(seed, cache, dial, timeout):
    """Return an authenticated open connection. Never dispatch an HTTP request here."""
    with _lock:
        lan = current_lan()
        deadline = time.monotonic() + min(12.0, timeout)
        seen = set()
        last = None

        def attempt(ip):
            nonlocal last
            if not usable(ip, lan) or ip in seen:
                return None
            seen.add(ip)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                return dial(ip, str(lan.ip), min(1.5, remaining))
            except OSError as exc:
                last = exc
                return None

        hints = (cached(cache), seed)
        for ip in hints:
            conn = attempt(ip)
            if conn:
                return conn
        try:
            answers = mdns(lan)
        except (OSError, RuntimeError, TimeoutError):
            answers = ()
        for ip in answers[:8]:
            conn = attempt(ip)
            if conn:
                return conn
        # The paired endpoint may just have been restarting during the first dial.
        # Retry only pre-request failures and never reuse an HTTP request.
        for ip in set(hints) & seen:
            seen.remove(ip)
            conn = attempt(ip)
            if conn:
                return conn
        key = (lan, cache)
        if time.monotonic() >= _cooldown.get(key, 0):
            for ip in search(lan, seen, deadline):
                conn = attempt(ip)
                if conn:
                    return conn
            if time.monotonic() < deadline:
                _cooldown[key] = time.monotonic() + 10
        if last:
            raise last
        raise OSError("Paired Relay not found on the current LAN")
