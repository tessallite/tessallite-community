"""A directory's confirmation that a linked account is disabled or deleted."""
from __future__ import annotations


class DirectoryBindingRequired(Exception):
    """A configured directory needs a verified link from interactive sign-in."""


class DirectoryAccountDisabled(Exception):
    """The linked directory confirmed that the account is disabled or deleted.

    This is distinct from a directory read that fails or cannot be matched to
    the account: that only withholds directory group access. A confirmed
    disabled account has no valid personal access token or token session, so
    the token check refuses it. The refusal reads the directory each time and
    revokes nothing, so it ends when the directory enables the account again.
    """
