"""Host key loading and authenticated encryption shared by credential stores."""

from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import os
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

logger = logging.getLogger(__name__)

KEY_BYTES = 32
_NONCE_BYTES = 12
_AAD_PREFIX = b"nous-mcp-client-secret\x00v1\x00"
AadFields = tuple[str, str, str, str]


class SecretUnavailable(Exception):
    """A secret that cannot be opened. It carries no detail."""


def key_id_of(key: bytes) -> str:
    """The first 16 hex characters of the key's SHA-256: names the key a row was sealed with."""
    return hashlib.sha256(key).hexdigest()[:16]


def aad_fields(agent_id: str, server: str, url: str, kind: str) -> AadFields:
    """The associated data's fields for a row of ``server`` bound to ``url`` (the URL exactly as stored)."""
    return (agent_id, server, url, kind)


def _aad(fields: AadFields) -> bytes:
    return _AAD_PREFIX + "\x00".join(fields).encode("utf-8")


class SecretBox:
    """AES-256-GCM with one key. ``open`` raises ``SecretUnavailable``, with no detail, for anything that does not
    open: another key, other associated data, a changed or cut ciphertext."""

    def __init__(self, key: bytes) -> None:
        if len(key) != KEY_BYTES:
            raise ValueError("a key is 32 bytes")
        self._aead = AESGCM(key)
        self.key_id = key_id_of(key)

    def seal(self, fields: AadFields, plaintext: bytes) -> tuple[str, bytes, bytes]:
        """``(key_id, nonce, ciphertext)``, with a new random nonce; the ciphertext includes the GCM tag."""
        nonce = os.urandom(_NONCE_BYTES)
        return self.key_id, nonce, self._aead.encrypt(nonce, plaintext, _aad(fields))

    def open(self, fields: AadFields, key_id: str, nonce: bytes, ciphertext: bytes) -> bytes:
        if key_id != self.key_id:
            raise SecretUnavailable()
        try:
            return self._aead.decrypt(nonce, ciphertext, _aad(fields))
        except Exception:  # InvalidTag, a nonce of the wrong length...: the reason stays out
            raise SecretUnavailable() from None


class KeyFile:
    """``NOUS_MCP_CLIENT_KEY_FILE``: read at first use, and again at every use while no key is loaded (a key file
    put in place later is picked up without a restart). Anything but 32 bytes of base64 means no key: one WARNING
    naming the setting and the reason, never the content, each time the reason changes. An empty setting is silent:
    stored credentials are simply not configured."""

    def __init__(self, path: str) -> None:
        self._path = path.strip()
        self._box: SecretBox | None = None
        self._reported: str | None = None

    def box(self) -> SecretBox | None:
        """The loaded key's box, or None when there is no usable key."""
        if self._box is None and self._path:
            self._box = self._load()
        return self._box

    def _load(self) -> SecretBox | None:
        problem: str
        try:
            raw = Path(self._path).read_bytes()
        except FileNotFoundError:
            problem = "the file does not exist"
        except OSError:
            problem = "the file cannot be read"
        else:
            try:
                key = base64.b64decode(raw.strip(), validate=True)
            except (binascii.Error, ValueError):
                problem = "the file does not hold base64"
            else:
                if len(key) == KEY_BYTES:
                    return SecretBox(key)
                problem = f"the key is not {KEY_BYTES} bytes"
        if problem != self._reported:
            self._reported = problem
            logger.warning("MCP client: NOUS_MCP_CLIENT_KEY_FILE: %s, so stored credentials cannot be used", problem)
        return None
