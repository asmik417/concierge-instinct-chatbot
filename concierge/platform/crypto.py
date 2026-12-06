"""Encryption for secrets we must keep (each person's Microsoft sign-in tokens).

TokenVault encrypts with Fernet (AES-128-CBC + HMAC-SHA256, from the `cryptography`
library). The key comes from TOKEN_ENCRYPTION_KEY in .env and is never stored in the
database, so a copy of the database alone cannot open anyone's mailbox.

Every blob is bound to its owner: the owner's id is sealed inside it and checked when
it is opened, so a blob copied from one account's record into another's is rejected.

Key rotation: TOKEN_ENCRYPTION_KEY may hold several keys separated by commas. The
first one encrypts; all of them can decrypt. To rotate: put the new key first, restart,
and remove the old key once every account has signed in or refreshed again.

    generate a key:  .venv/bin/python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
"""

import json

from cryptography.fernet import Fernet, InvalidToken, MultiFernet


class VaultError(Exception):
    """The vault is not configured, or a blob could not be opened (wrong key, tampered, wrong owner)."""


class TokenVault:
    def __init__(self, keys: str) -> None:
        parts = [k.strip() for k in (keys or "").split(",") if k.strip()]
        try:
            self._fernet = MultiFernet([Fernet(k.encode()) for k in parts]) if parts else None
        except ValueError as exc:
            raise VaultError("TOKEN_ENCRYPTION_KEY is not a valid Fernet key") from exc

    @property
    def ready(self) -> bool:
        return self._fernet is not None

    def seal(self, owner_id, secret: str) -> str:
        if self._fernet is None:
            raise VaultError("TOKEN_ENCRYPTION_KEY is not set")
        payload = json.dumps({"owner": str(owner_id), "secret": secret})
        return self._fernet.encrypt(payload.encode()).decode()

    def open(self, owner_id, blob: str) -> str:
        if self._fernet is None:
            raise VaultError("TOKEN_ENCRYPTION_KEY is not set")
        try:
            payload = json.loads(self._fernet.decrypt((blob or "").encode()))
        except (InvalidToken, ValueError) as exc:
            raise VaultError("stored secret could not be decrypted") from exc
        if payload.get("owner") != str(owner_id):
            raise VaultError("stored secret belongs to a different account")
        return payload["secret"]
