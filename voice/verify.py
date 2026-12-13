"""Check that a request really comes from Amazon's Alexa service for our skill.

Amazon's rules for skills hosted as a web service: the signing certificate URL must be on
s3.amazonaws.com under /echo.api/, the certificate must be valid for echo-api.amazon.com and
chain to a trusted root, the Signature-256 header must match the raw body, and the timestamp
must be within 150 seconds. Without this anyone who finds the URL could talk to the skill.
"""

import base64
import posixpath
import time
import urllib.request
from datetime import UTC, datetime
from urllib.parse import urlparse

import certifi
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.x509.verification import PolicyBuilder, Store
from django.conf import settings

MAX_AGE_SECONDS = 150
_cert_cache = {}
_roots = None


class AlexaRequestInvalid(Exception):
    pass


def _check_cert_url(url):
    parsed = urlparse(url)
    path = posixpath.normpath(parsed.path or "")
    if (
        parsed.scheme.lower() != "https"
        or (parsed.hostname or "").lower() != "s3.amazonaws.com"
        or not path.startswith("/echo.api/")
        or parsed.port not in (None, 443)
    ):
        raise AlexaRequestInvalid("bad certificate URL")


def _chain(url):
    cached = _cert_cache.get(url)
    if cached and cached[0] > time.time():
        return cached[1]
    with urllib.request.urlopen(url, timeout=5) as resp:  # noqa: S310 (URL checked above)
        certs = x509.load_pem_x509_certificates(resp.read())
    _cert_cache[url] = (time.time() + 3600, certs)
    return certs


def _verify_chain(certs):
    global _roots
    if _roots is None:
        with open(certifi.where(), "rb") as fh:
            _roots = Store(x509.load_pem_x509_certificates(fh.read()))
    leaf, intermediates = certs[0], certs[1:]
    verifier = PolicyBuilder().store(_roots).time(datetime.now(UTC)).build_server_verifier(x509.DNSName("echo-api.amazon.com"))
    try:
        verifier.verify(leaf, intermediates)
    except Exception as exc:  # cryptography raises VerificationError
        raise AlexaRequestInvalid("certificate chain not trusted") from exc
    return leaf


def verify_alexa_request(headers, body, payload):
    """Raise AlexaRequestInvalid unless the request is a fresh, signed request for our skill."""
    skill_id = (
        payload.get("context", {}).get("System", {}).get("application", {}).get("applicationId")
        or payload.get("session", {}).get("application", {}).get("applicationId")
    )
    if not settings.ALEXA_SKILL_ID or skill_id != settings.ALEXA_SKILL_ID:
        raise AlexaRequestInvalid("wrong skill id")

    timestamp = payload.get("request", {}).get("timestamp", "")
    try:
        sent = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError as exc:
        raise AlexaRequestInvalid("bad timestamp") from exc
    if abs((datetime.now(UTC) - sent).total_seconds()) > MAX_AGE_SECONDS:
        raise AlexaRequestInvalid("request too old")

    if not settings.ALEXA_VERIFY_SIGNATURE:
        return
    url = headers.get("signaturecertchainurl", "")
    signature = headers.get("signature-256", "")
    if not url or not signature:
        raise AlexaRequestInvalid("missing signature headers")
    _check_cert_url(url)
    leaf = _verify_chain(_chain(url))
    try:
        leaf.public_key().verify(base64.b64decode(signature), body, padding.PKCS1v15(), hashes.SHA256())
    except Exception as exc:
        raise AlexaRequestInvalid("signature does not match") from exc
