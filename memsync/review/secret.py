"""The Lark app secret, read from the login keychain (service silex-memory.lark, account = the app id).

The read fails closed: no secret, no client. The secret is returned to the caller and never printed or logged
(plan: Running code, Privacy and safety).
"""

from __future__ import annotations

import subprocess

from .. import EXIT_INVALID, MemsyncError

SERVICE = "silex-memory.lark"
SECURITY = "/usr/bin/security"
NOT_FOUND = 44


class SecretUnreadable(MemsyncError):
    def __init__(self, app_id: str, why: str) -> None:
        super().__init__(EXIT_INVALID, f"secret unreadable: {why}; store it with: {store_command(app_id)}")


def store_command(app_id: str) -> str:
    return f"security add-generic-password -s {SERVICE} -a {app_id} -w"


def app_secret(app_id: str) -> str:
    if not app_id:
        raise SecretUnreadable("<app id>", "no app id in config.json")
    try:
        proc = subprocess.run([SECURITY, "find-generic-password", "-s", SERVICE, "-a", app_id, "-w"],
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as error:
        raise SecretUnreadable(app_id, type(error).__name__) from None
    if proc.returncode == NOT_FOUND:
        raise SecretUnreadable(app_id, f"no keychain item {SERVICE}/{app_id}")
    if proc.returncode != 0:
        raise SecretUnreadable(app_id, f"security exit {proc.returncode}")
    value = proc.stdout.rstrip("\n")
    if not value:
        raise SecretUnreadable(app_id, "the keychain item is empty")
    return value
