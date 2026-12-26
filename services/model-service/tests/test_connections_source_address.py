"""What the connection save route checks about an address.

A source database address is saved and tried as given, loopback included. The
one refusal is a BigQuery key file whose sign-in addresses are not Google's.
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from src.api import connections as conn_api

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "169.254.10.10", "10.0.0.5"])
def test_a_source_database_address_is_not_judged_on_save(host):
    conn_api._reject_unsafe_service_account_key("postgresql", {"host": host})
    conn_api._reject_unsafe_service_account_key("sqlserver", {"host": host})


def test_a_key_file_that_names_another_sign_in_address_is_refused():
    key = {"type": "service_account", "token_uri": "http://169.254.169.254/token"}
    with pytest.raises(HTTPException) as refused:
        conn_api._reject_unsafe_service_account_key("bigquery", {"service_account_json": key})
    assert refused.value.status_code == 422
    conn_api._reject_unsafe_service_account_key(
        "bigquery", {"service_account_json": {**key, "token_uri": "https://oauth2.googleapis.com/token"}},
    )
    # Another connector's credentials are not read as a key file.
    conn_api._reject_unsafe_service_account_key("postgresql", {"host": "127.0.0.1", "token_uri": "http://x"})
