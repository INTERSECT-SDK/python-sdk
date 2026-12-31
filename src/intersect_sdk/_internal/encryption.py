"""Bookkeeping needed to send encrypted requests to other Services. The encryption itself is implemented in intersect-sdk-common."""

from __future__ import annotations

import time
from dataclasses import dataclass
from threading import Lock
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from intersect_sdk_common import IntersectError
from intersect_sdk_common.encryption import (
    IntersectInvalidKeyError,
    IntersectKeyRing,
    encrypt_payload,
)
from pydantic import BaseModel, ValidationError

from .logger import logger
from .utils import die

if TYPE_CHECKING:
    from pydantic import SecretStr

    from ..shared_callback_definitions import IntersectDirectMessageParams

PUBLIC_KEY_OPERATION = 'intersect_sdk.get_public_key'
_KEY_REQUEST_TIMEOUT = 10.0
"""If we did not get a public key after this many seconds, we may ask for it again."""


class IntersectPublicKey(BaseModel):
    """The public key which must be used to encrypt requests to a Service."""

    public_key: str
    """Base64 encoding of the DER SubjectPublicKeyInfo of an RSA key."""


def check_public_key(public_key: str) -> None:
    """Make sure that we're able to encrypt with a public key.

    Raises:
      IntersectInvalidKeyError - if we can't
    """
    encrypt_payload(b'', public_key, b'')


def make_keyring(private_key: SecretStr | None, password: SecretStr | None) -> IntersectKeyRing:
    """Use the private key from the configuration, or generate one. Terminates the application if the key can't be used."""
    if private_key is None:
        return IntersectKeyRing()
    try:
        return IntersectKeyRing.from_pem(
            private_key.get_secret_value().encode(),
            password.get_secret_value().encode() if password else None,
        )
    except IntersectInvalidKeyError as e:
        die(f'Invalid private key in configuration: {e}')


@dataclass
class EncryptedRequest:
    """An encrypted request which we want to send, or which we are waiting on a response for."""

    request_id: UUID
    params: IntersectDirectMessageParams
    waiting_for_key: bool = True
    public_key: str | None = None
    """The key we most recently used to encrypt this request."""
    rejection: bytes | None = None
    """
    The unencrypted error the Service sent us. Services only do this if they did not execute the request.

    The usual cause is that the Service has a new key, so we try again if that is the case. Otherwise, this is the response to the request.
    """


class PeerKeys:
    """Cache of the public keys of other Services."""

    def __init__(self) -> None:
        """Start without knowing any key."""
        self._lock = Lock()
        self._keys: dict[str, str] = {}
        self._key_requests: dict[str, tuple[UUID, float]] = {}

    def get(self, address: str) -> tuple[str | None, UUID | None]:
        """Get the public key of a Service.

        Returns: tuple of
          - the key, if it's known
          - if the caller has to ask the Service for its key, the ID to use for this request
        """
        with self._lock:
            if address in self._keys:
                return self._keys[address], None
            now = time.monotonic()
            if (
                address in self._key_requests
                and now - self._key_requests[address][1] < _KEY_REQUEST_TIMEOUT
            ):
                return None, None
            request_id = uuid4()
            self._key_requests[address] = (request_id, now)
            return None, request_id

    def is_key_request(self, address: str, request_id: UUID) -> bool:
        """Check if a response from this address is the response to our most recent request for its key."""
        with self._lock:
            return address in self._key_requests and self._key_requests[address][0] == request_id

    def handle_response(self, address: str, *, has_error: bool, payload: bytes) -> bool:
        """Store the public key from the response to our request.

        Returns:
          True if we now have a valid key, False if not
        """
        public_key = None
        if not has_error:
            try:
                public_key = IntersectPublicKey.model_validate_json(payload).public_key
                check_public_key(public_key)
            except (ValidationError, IntersectError):
                public_key = None
        with self._lock:
            self._key_requests.pop(address, None)
            if public_key is not None:
                self._keys[address] = public_key
        if public_key is None:
            logger.error('Could not get a valid public key from %s', address)
        return public_key is not None

    def forget(self, address: str, public_key: str | None) -> None:
        """Stop using a key. Does nothing if we already have a different one."""
        with self._lock:
            if self._keys.get(address) == public_key:
                self._keys.pop(address, None)
