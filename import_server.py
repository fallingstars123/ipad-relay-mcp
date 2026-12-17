"""Import the iPad public certificate after checking relay status out of band."""
import hashlib
import hmac
from pathlib import Path
import ssl
import sys
from relay_client import BASE

if len(sys.argv) != 2:
    raise SystemExit("Usage: python import_server.py path-to-public-cert.pem")
pem = Path(sys.argv[1]).read_text(encoding="ascii").strip()
if pem.count("-----BEGIN ") != 1 or pem.count("-----END ") != 1:
    raise SystemExit("Expected exactly one public certificate")
der = ssl.PEM_cert_to_DER_cert(pem)
clean = ssl.DER_cert_to_PEM_cert(der)
ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=clean)
expected = input("Paste server certificate SHA-256 from iPad relay status: ")
expected = "".join(expected.split()).replace(":", "").lower()
if not hmac.compare_digest(hashlib.sha256(der).hexdigest(), expected):
    raise SystemExit("Fingerprint mismatch. No certificate installed.")
target = BASE / ".relay-cert.pem"
if target.exists() and target.read_text() != clean:
    raise SystemExit("Existing certificate differs. Check iPad identity before moving the old file.")
target.write_text(clean, encoding="ascii")
print("Verified and installed", target)
