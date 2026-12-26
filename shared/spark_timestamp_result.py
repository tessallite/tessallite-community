"""Keep the instant of a timestamp across Spark's HiveServer2 transport."""
from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlglot import exp


class SparkInstant(datetime):
    """A Spark timestamp whose offset is known, with its session-local caption."""

    def __str__(self) -> str:
        return self.replace(tzinfo=None).isoformat(sep=" ")


def is_spark_session(connection: Any) -> bool:
    """Distinguish Spark from standalone Hive on the same Thrift connector."""
    from pyhive.hive import _check_status
    from TCLIService.ttypes import TGetInfoReq, TGetInfoType

    result = connection.client.GetInfo(TGetInfoReq(
        sessionHandle=connection.sessionHandle, infoType=TGetInfoType.CLI_DBMS_NAME,
    ))
    _check_status(result)
    return result.infoValue.stringValue == "Spark SQL"


_RESULT_ALIAS = "_tessallite_result"


def timestamp_schema_query(query: exp.Query) -> str:
    """Ask Thrift for the governed result schema without reading data rows."""
    return exp.select("*").from_(query.subquery(_RESULT_ALIAS)).limit(0).sql(dialect="spark")


def timestamp_result_query(query: exp.Query, types: Sequence[str]) -> str:
    """Replace only temporal projections with lossless strings, by position."""
    aliases = [exp.to_identifier(f"_column_{i}") for i in range(len(types))]
    result = query.subquery(_RESULT_ALIAS)
    result.args["alias"].set("columns", aliases)
    options = exp.Anonymous(this="MAP", expressions=[
        exp.Literal.string(value) for value in (
            "timestampFormat", "yyyy-MM-dd HH:mm:ss.SSSSSSXXXXX",
            "timestampNTZFormat", "yyyy-MM-dd HH:mm:ss.SSSSSS",
        )
    ])
    projections = []
    for alias, data_type in zip(aliases, types, strict=True):
        column = exp.Column(this=alias.copy(), table=exp.to_identifier(_RESULT_ALIAS))
        if data_type == "TIMESTAMP_TYPE":
            column = exp.Anonymous(this="TO_JSON", expressions=[
                exp.Array(expressions=[column]), options.copy(),
            ])
        projections.append(column)
    statement = exp.select(*projections).from_(result)
    return statement.sql(dialect="spark")


def decode_timestamp_record(record: Sequence[Any], indexes: Sequence[int]) -> tuple:
    decoded = list(record)
    for index in indexes:
        value, = json.loads(record[index])
        if value is None:
            decoded[index] = None
        else:
            parsed = datetime.fromisoformat(value)
            decoded[index] = SparkInstant.fromisoformat(value) if parsed.utcoffset() is not None else parsed
    return tuple(decoded)
