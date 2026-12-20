"""Discovery tests never use LAN devices or the user's keys."""
from ipaddress import IPv4Interface
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch, Mock

from helpers import relay_client as client
import relay_discovery as d


class Discovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name) / "address"
        self.lan = IPv4Interface("192.168.4.22/22")
        for name, value in (("current_lan", self.lan), ("mdns", []), ("search", [])):
            p = patch.object(d, name, return_value=value)
            setattr(self, name, p.start())
            self.addCleanup(p.stop)

    def test_cache_first_and_wifi_change(self):
        d.remember(self.cache, "192.168.6.7")
        dial = Mock(return_value=True)
        d.connect("192.168.4.9", self.cache, dial, 10)
        self.assertEqual(dial.call_args.args[:2], ("192.168.6.7", "192.168.4.22"))
        self.mdns.assert_not_called()
        self.current_lan.return_value = IPv4Interface("10.1.1.10/24")
        self.mdns.return_value = ["10.1.1.10", "8.8.8.8", "10.1.1.0", "10.1.1.255", "10.1.1.25"]
        d.connect("192.168.4.9", self.cache, dial, 10)
        self.assertEqual(dial.call_count, 2)
        self.assertEqual(dial.call_args.args[:2], ("10.1.1.25", "10.1.1.10"))
        self.search.assert_not_called()

    def test_dhcp_and_untrusted_answers(self):
        self.cache.write_text("not an address")
        self.mdns.return_value = ["192.168.4.30"]
        self.search.return_value = ["192.168.7.99"]
        dial = Mock(side_effect=[ConnectionRefusedError(), ssl.SSLCertVerificationError(),
                                 ConnectionRefusedError(), True])
        self.assertTrue(d.connect("192.168.4.9", self.cache, dial, 10))
        self.assertEqual([c.args[0] for c in dial.call_args_list],
                         ["192.168.4.9", "192.168.4.30", "192.168.4.9", "192.168.7.99"])

    def test_reconnect_before_send(self):
        dial = Mock(side_effect=[ConnectionResetError(), True])
        self.assertTrue(d.connect("192.168.4.9", self.cache, dial, 10))
        self.search.assert_not_called()

    def test_offline_cooldown(self):
        for _ in range(2):
            with self.assertRaises(OSError):
                d.connect("192.168.4.22", self.cache, Mock(), 10)
        self.search.assert_called_once()
        self.mdns.assert_called_with(self.lan)


class NetworkBoundary(unittest.TestCase):
    def test_private_range_bound(self):
        lan = IPv4Interface("10.0.5.11/16")
        calls = set()
        def probe(ip, source):
            calls.add((ip, source))
            return None
        with patch.object(d, "listening", side_effect=probe):
            list(d.search(lan, {"10.0.5.10"}, time.monotonic()+5))
        self.assertEqual(len(calls), 1020)
        self.assertNotIn(("10.0.5.10", "10.0.5.11"), calls)
        for ip, source in calls:
            self.assertEqual(source, "10.0.5.11")
            self.assertTrue(d.usable(ip, IPv4Interface("10.0.5.11/22")))

    def test_tcp_probe_sends_nothing(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(2)
            with patch.object(d, "PORT", listener.getsockname()[1]):
                found = list(d.search(IPv4Interface("127.0.0.2/30"), set(), time.monotonic()+3))
            self.assertEqual(found, ["127.0.0.1"])
            with listener.accept()[0] as peer:
                peer.settimeout(2)
                self.assertEqual(peer.recv(1024), b"")


OPENSSL = shutil.which("openssl") or "C:/Program Files/Git/usr/bin/openssl.exe"


@unittest.skipUnless(Path(OPENSSL).is_file(), "requires openssl")
class MutualTLS(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.home = Path(tmp.name)
        for name in ("server", "rogue", "client", "wrong"):
            host = "other.local" if name == "wrong" else "relay.local"
            subprocess.run([OPENSSL, "req", "-x509", "-newkey", "ec", "-pkeyopt",
                            "ec_paramgen_curve:prime256v1", "-nodes", "-days", "1",
                            "-subj", "/CN=" + host, "-addext", "subjectAltName=DNS:" + host,
                            "-addext", "basicConstraints=critical,CA:FALSE",
                            "-keyout", name+".key", "-out", name+".pem"],
                           cwd=cls.home, capture_output=True, check=True)

    def exercise(self, server, pin="server", response=200):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(self.home/(server+".pem"), self.home/(server+".key"))
        ctx.load_verify_locations(str(self.home/"client.pem"))
        ctx.verify_mode = ssl.CERT_REQUIRED
        self.received = []
        self.attempts = []
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(3)

        def serve():
            with listener:
                try:
                    with listener.accept()[0] as raw:
                        raw.settimeout(3)
                        with ctx.wrap_socket(raw, server_side=True) as peer:
                            self.received.append(peer.getpeercert(binary_form=True))
                            data = b""
                            while not data.endswith(b"ping"):
                                part = peer.recv(4096)
                                if not part:
                                    break
                                data += part
                            self.received.append(data)
                            if response:
                                peer.sendall(b"HTTP/1.0 %d Result\r\n\r\n" % response +
                                             b'{"stdout":"ok","stderr":"","status":0}')
                except (ssl.SSLError, ConnectionResetError):
                    pass

        def local(seed, cache, dial, timeout):
            self.attempts.append(cache)
            return dial("127.0.0.1", "127.0.0.1", 3)

        for f in self.home.glob("address-*"):
            f.unlink()
        with patch.object(client, "BASE", self.home), patch.object(d, "connect", local), \
                patch.object(client, "PORT", listener.getsockname()[1]):
            t = threading.Thread(target=serve)
            t.start()
            try:
                return client.run("127.0.0.1", "ping", token="t"*32,
                                  server_cert=self.home/(pin+".pem"))
            finally:
                t.join(5)
                self.assertFalse(t.is_alive())
                self.assertEqual(len(self.attempts), 1)

    def test_mutual_auth_and_cache(self):
        self.assertEqual(self.exercise("server")["stdout"], "ok")
        self.assertTrue(self.received[0])
        self.assertIn(b"X-Token: " + b"t"*32, self.received[1])
        self.assertEqual(self.attempts[0].read_text(), "127.0.0.1")

    def test_unpaired_or_wrong_hostname(self):
        for server, pin in (("rogue", "server"), ("wrong", "wrong")):
            with self.assertRaises(client.RelayUnavailable):
                self.exercise(server, pin)
            self.assertFalse(self.received)
            self.assertFalse(self.attempts[0].exists())

    def test_no_replay_or_cache(self):
        for response, error in ((401, client.RelayRejected), (0, client.RelayOutcomeUnknown)):
            with self.assertRaises(error):
                self.exercise("server", response=response)
            self.assertFalse(self.attempts[0].exists())
