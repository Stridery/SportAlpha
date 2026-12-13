"""Kalshi request signing for REST calls (Ed25519 or RSA-PSS, by key type).

Signature message = timestamp_ms + METHOD + PATH, signed with the account's RSA
private key. Headers are regenerated per request because the timestamp is part of
the signed payload.
"""
from __future__ import annotations

import base64
import time

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding

def _parse_private_key(text: str):
    """Parse an RSA private key from text.

    Accepts PEM (PKCS#1 "BEGIN RSA PRIVATE KEY" or PKCS#8 "BEGIN PRIVATE KEY")
    and, as a fallback, a bare base64-encoded DER body with no PEM header.
    Tolerates surrounding quotes and literal "\\n" escapes (from pasting into .env).
    """
    text = text.strip().replace("\\n", "\n")
    if len(text) >= 2 and text[0] in "\"'" and text[-1] == text[0]:
        text = text[1:-1].strip()
    if "-----BEGIN" in text:
        return serialization.load_pem_private_key(text.encode(), password=None)
    der = base64.b64decode("".join(text.split()))
    return serialization.load_der_private_key(der, password=None)


def load_private_key(path: str):
    """Load an RSA private key from a file (extension-agnostic: .pem, .txt, ...)."""
    with open(path, "rb") as f:
        return _parse_private_key(f.read().decode("utf-8", "ignore"))


def resolve_private_key(inline_pem, path):
    """Prefer an inline PEM string (KALSHI_PRIVATE_KEY); else read from a file path."""
    if inline_pem:
        return _parse_private_key(inline_pem)
    if path:
        return load_private_key(path)
    raise ValueError("no Kalshi private key provided (set KALSHI_PRIVATE_KEY or KALSHI_PRIVATE_KEY_PATH)")


def _sign(private_key, message: str) -> str:
    """Ed25519 keys (Kalshi's default) sign the message directly; RSA keys use
    RSA-PSS with SHA-256."""
    data = message.encode("utf-8")
    if isinstance(private_key, ed25519.Ed25519PrivateKey):
        signature = private_key.sign(data)
    else:
        signature = private_key.sign(
            data,
            padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()),
                salt_length=padding.PSS.DIGEST_LENGTH,
            ),
            hashes.SHA256(),
        )
    return base64.b64encode(signature).decode("utf-8")


def _access_headers(access_key: str, private_key, method: str, path: str) -> dict:
    """Kalshi request headers: sign (timestamp_ms + METHOD + PATH). PATH is the URL
    path only — no host, no query string."""
    ts = str(int(time.time() * 1000))
    return {
        "KALSHI-ACCESS-KEY": access_key,
        "KALSHI-ACCESS-SIGNATURE": _sign(private_key, ts + method + path),
        "KALSHI-ACCESS-TIMESTAMP": ts,
    }


def rest_headers(access_key: str, private_key, method: str, path: str) -> dict:
    """Signed headers for a Kalshi REST request (higher per-account rate limit)."""
    return _access_headers(access_key, private_key, method, path)
