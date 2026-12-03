"""The desktop's single saved login, stored as a macOS Keychain item."""

import json
from dataclasses import dataclass, field
from typing import Protocol


class CredentialStoreError(Exception):
    """The saved login could not be read or changed."""


@dataclass(frozen=True)
class SavedLogin:
    identifier: str
    secret: str = field(repr=False)


class CredentialStore(Protocol):
    def load(self) -> SavedLogin | None: ...

    def save(self, login: SavedLogin) -> None: ...

    def forget(self) -> None: ...


class MacKeychain:
    def __init__(self) -> None:
        import Security
        from Foundation import NSData

        self._security = Security
        self._data = NSData
        self._item = {
            Security.kSecClass: Security.kSecClassGenericPassword,
            Security.kSecAttrService: "com.nsl.iqoption.desktop",
            Security.kSecAttrAccount: "saved-login",
        }

    def load(self) -> SavedLogin | None:
        security = self._security
        query = {**self._item, security.kSecReturnData: True}
        status, data = security.SecItemCopyMatching(query, None)
        if status == security.errSecItemNotFound:
            return None
        if status != security.errSecSuccess:
            raise CredentialStoreError("Could not read the saved login from macOS Keychain.")
        try:
            fields = json.loads(bytes(data))
            identifier, secret = fields["identifier"], fields["secret"]
            if not isinstance(identifier, str) or not isinstance(secret, str):
                raise TypeError
            if not identifier.strip() or not secret:
                raise ValueError
            return SavedLogin(identifier, secret)
        except (KeyError, TypeError, ValueError):
            raise CredentialStoreError(
                "The saved Keychain login is invalid. Sign in again."
            ) from None

    def save(self, login: SavedLogin) -> None:
        security = self._security
        secret = json.dumps({"identifier": login.identifier, "secret": login.secret}).encode()
        data = self._data.dataWithBytes_length_(secret, len(secret))
        values = {security.kSecValueData: data}
        status, _ = security.SecItemAdd({**self._item, **values}, None)
        if status == security.errSecDuplicateItem:
            status = security.SecItemUpdate(self._item, values)
        if status != security.errSecSuccess:
            raise CredentialStoreError("Could not save the login to macOS Keychain.")

    def forget(self) -> None:
        security = self._security
        status = security.SecItemDelete(self._item)
        if status not in (security.errSecSuccess, security.errSecItemNotFound):
            raise CredentialStoreError("Could not remove the saved login from macOS Keychain.")
