"""Personal Access Token credential scheme shared by sign-in and its gateway."""

PAT_SCHEME_PREFIX = "tesspat_"


def is_pat_scheme(secret: str) -> bool:
    """Return True if *secret* merely CARRIES the PAT scheme prefix.

    This is the ROUTING predicate: anything that starts with ``tesspat_`` is a
    PAT-scheme credential and must be handled terminally by the PAT path — even
    if it is malformed or oversized — so a bearer secret (or a value shaped like
    one) is NEVER forwarded to LDAP/local. Format validity is a SEPARATE concern
    (``is_pat_form``); routing must not depend on it, or a malformed PAT would
    leak to the next backend (external review R2 finding 1).
    """
    return bool(secret) and secret.startswith(PAT_SCHEME_PREFIX)
