"""a-Shell Relay client. Python 3.10+, verified LAN discovery."""
import argparse
import getpass
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import ssl
import sys
from urllib.parse import quote

import relay_discovery as discovery
from relay_discovery import NAME, PORT

BASE = Path(os.environ["LOCALAPPDATA"]) / "aShellRelay"


class RelayUnavailable(ConnectionError):
    """The command was not delivered: connecting or the TLS handshake failed. Safe to retry."""


class RelayOutcomeUnknown(TimeoutError):
    """The command was sent but no complete response arrived. It may have run.
    Subclasses TimeoutError so existing `except TimeoutError` handlers still apply."""


class RelayRejected(RuntimeError):
    """Relay answered with an HTTP error, so the command did not run."""

    def __init__(self, status):
        hint = {401: " (token rejected: run ipad_access.py again)",
                403: " (client certificate or token not accepted)"}.get(status, "")
        super().__init__(f"Relay HTTP {status}{hint}")
        self.status = status


class RelayConnection(http.client.HTTPSConnection):
    def __init__(self, ip, context, timeout, source, pin):
        super().__init__(NAME, PORT, timeout=timeout, context=context)
        self.ip = str(ipaddress.IPv4Address(ip))
        self.source_address = (source, 0)
        self.pin = pin

    def connect(self):
        with socket.create_connection((self.ip, PORT), self.timeout, self.source_address) as raw:
            self.sock = self._context.wrap_socket(raw, server_hostname=NAME)
            if not hmac.compare_digest(self.sock.getpeercert(binary_form=True), self.pin):
                self.close()
                raise ssl.SSLCertVerificationError("Relay leaf certificate mismatch")


def run(ip: str, command: str, *, cwd=None, timeout=30, token=None,
        server_cert=BASE / ".relay-cert.pem") -> dict:
    """Return stdout, stderr and status. Never retry a command automatically."""
    body = command.encode("utf-8")
    if not body or len(body) > 1024**2 or b"\0" in body:
        raise ValueError("Invalid command or command exceeds 1 MiB")
    if token is None:
        token = os.environ.get("RELAY_TOKEN", "")
    if not re.fullmatch(r"[!-~]{32,256}", token):
        raise ValueError("Missing or invalid RELAY_TOKEN")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    pem = Path(server_cert).read_text(encoding="ascii").strip()
    if pem.count("-----BEGIN ") != 1:
        raise ValueError("Expected a single paired Relay leaf certificate")
    pin = ssl.PEM_cert_to_DER_cert(pem)
    # Only this non-CA leaf can authenticate a server during the TLS handshake.
    # No system roots. OpenSSL verifies the peer before sending the client cert.
    ctx.load_verify_locations(cadata=pin)
    if ctx.cert_store_stats()["x509_ca"]:
        raise ValueError("Expected a Relay leaf certificate, not a CA")
    cache = BASE / ("address-" + hashlib.sha256(pin).hexdigest() + ".txt")
    ctx.load_cert_chain(BASE / "client.pem", BASE / "client.key")
    headers = {"X-Token": token, "Content-Type": "text/plain; charset=utf-8"}
    if cwd:
        headers["X-Cwd"] = quote(cwd, safe="/~")

    def dial(address, source, budget):
        candidate = RelayConnection(address, ctx, budget, source, pin)
        try:
            candidate.connect()
            candidate.sock.settimeout(timeout)
            return candidate
        except Exception:
            candidate.close()
            raise

    conn = None
    try:
        try:
            conn = discovery.connect(ip, cache, dial, timeout)
        except ssl.SSLCertVerificationError as exc:
            raise RelayUnavailable(f"TLS verification failed for {NAME}: {exc}. "
                                   "Check the imported iPad certificate.") from exc
        except OSError as exc:
            raise RelayUnavailable(f"Cannot reach paired Relay on LAN port {PORT} ({exc}). Is a-Shell in the "
                                   "foreground with Relay on?") from exc
        try:
            conn.request("POST", "/run", body=body, headers=headers)
            response = conn.getresponse()
            payload = response.read()
        except (OSError, http.client.HTTPException) as exc:
            raise RelayOutcomeUnknown(f"No complete response from Relay ({type(exc).__name__}). "
                                      "The command may have run.") from exc
        if response.status != 200:
            raise RelayRejected(response.status)
        result = json.loads(payload)
        if (not isinstance(result, dict) or type(result.get("status")) is not int
                or not all(isinstance(result.get(k), str) for k in ("stdout", "stderr"))):
            raise ValueError("Unexpected Relay response")
        discovery.remember(cache, conn.ip)
        return {k: result[k] for k in ("stdout", "stderr", "status")}
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ip")
    parser.add_argument("command", nargs="?", default="echo hello")
    parser.add_argument("--cwd")
    parser.add_argument("--timeout", type=float, default=30)
    args = parser.parse_args()
    try:
        if not (BASE / ".relay-cert.pem").is_file():
            raise FileNotFoundError(f"Install iPad public certificate in {BASE} as .relay-cert.pem")
        token = os.environ.get("RELAY_TOKEN")
        if not token:
            if not sys.stdin.isatty():
                raise ValueError("Set RELAY_TOKEN or run in a terminal")
            token = getpass.getpass("Relay token: ")
        result = run(args.ip, args.command, cwd=args.cwd, timeout=args.timeout, token=token)
        print(json.dumps(result, ensure_ascii=True))
        sys.exit(0 if result["status"] == 0 else 1)
    except (OSError, ValueError, RuntimeError, http.client.HTTPException) as exc:
        sys.exit(f"Relay error: {exc}")
