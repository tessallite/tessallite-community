"""Password input limits shared by local authentication and demo provisioning."""

BCRYPT_MAX_PASSWORD_BYTES = 72


def exceeds_bcrypt_limit(password: str) -> bool:
    return len(password.encode("utf-8")) > BCRYPT_MAX_PASSWORD_BYTES


def require_distinct_viewer_password(viewer_password: str, system_admin_password: str) -> None:
    if viewer_password and viewer_password == system_admin_password:
        raise ValueError("The demo viewer password must differ from the system administrator password.")
