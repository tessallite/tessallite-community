"""The Excel-visible half of a fault (owner's KPI review, 2026-09-04).

MSOLAP shows ``detail/Error/@Description`` from the XMLA fault namespace; a
bare SOAP faultstring leaves Excel with its generic "The query did not run".
Every gateway fault must therefore carry both, with the same escaped text.
"""

from defusedxml import ElementTree as ET
import pytest

from src.dax import xmla_server

_SOAP = "{http://schemas.xmlsoap.org/soap/envelope/}"



def test_soap_fault_carries_the_xmla_error_detail_excel_displays() -> None:
    message = 'KPI status member \'[Measures].[Settlement Value Status]\' was requested with a dimension breakdown & refused <by design>'
    response = xmla_server._soap_fault(message, "Client")
    root = ET.fromstring(response.body)
    fault = root.find(f"{_SOAP}Body/{_SOAP}Fault")
    assert fault is not None
    # SSAS shape: faultcode XMLAnalysisError.<hex>, children in the SOAP
    # default namespace, Error carrying the same Description.
    assert fault.findtext(f"{_SOAP}faultcode") == "XMLAnalysisError.0xc10e0002"
    assert fault.findtext(f"{_SOAP}faultstring") == message
    error = fault.find(f"{_SOAP}detail/{_SOAP}Error")
    assert error is not None, "Excel reads the message from detail/Error"
    assert error.get("Description") == message
    assert error.get("ErrorCode") == "3238985730"
    assert error.get("Source") == "Tessallite XMLA Gateway"
    server = ET.fromstring(xmla_server._soap_fault("boom", "Server").body)
    assert server.find(f".//{_SOAP}faultcode").text == "XMLAnalysisError.0xc1010000"


def test_execute_response_above_byte_ceiling_is_a_complete_xmla_fault(monkeypatch) -> None:
    """Bug-13096: refuse before sending bytes; a smaller answer is unchanged."""
    inner = "<tns:ExecuteResponse><return><root/></return></tns:ExecuteResponse>"
    monkeypatch.setattr(xmla_server, "_query_byte_ceiling", lambda: 0)
    complete = xmla_server._soap_response(inner)
    ceiling = len(complete.body)

    monkeypatch.setattr(xmla_server, "_query_byte_ceiling", lambda: ceiling)
    under = xmla_server._soap_response(inner)
    assert under.body == complete.body
    assert under.headers["content-length"] == str(ceiling)

    monkeypatch.setattr(xmla_server, "_query_byte_ceiling", lambda: ceiling - 1)
    refused = xmla_server._soap_response(inner)
    root = ET.fromstring(refused.body)
    fault = root.find(f"{_SOAP}Body/{_SOAP}Fault")
    assert fault is not None
    assert "Narrow the pivot" in fault.findtext(f"{_SOAP}faultstring")
    assert fault.find(f"{_SOAP}detail/{_SOAP}Error").get("Description") == fault.findtext(
        f"{_SOAP}faultstring"
    )


def test_gzip_cannot_hide_response_above_query_byte_ceiling(monkeypatch) -> None:
    """The query ceiling measures SOAP before encoding (Bug-13096)."""
    inner = "<tns:ExecuteResponse><return>" + "x" * 20_000 + "</return></tns:ExecuteResponse>"
    monkeypatch.setattr(xmla_server, "_xmla_transport_response_byte_limit", lambda: 10_000)
    monkeypatch.setattr(xmla_server, "_query_byte_ceiling", lambda: 0)
    token = xmla_server._accept_encoding.set("gzip")
    try:
        compressed = xmla_server._soap_response(inner)
        assert compressed.headers["content-encoding"] == "gzip"
        assert len(compressed.body) < 10_000

        monkeypatch.setattr(xmla_server, "_query_byte_ceiling", lambda: 4_000)
        refused = xmla_server._soap_response(inner)
        root = ET.fromstring(refused.body)
        fault = root.find(f"{_SOAP}Body/{_SOAP}Fault")
        assert fault is not None
        assert "Narrow the pivot" in fault.findtext(f"{_SOAP}faultstring")
    finally:
        xmla_server._accept_encoding.reset(token)


@pytest.mark.parametrize("encoding", ["identity", "gzip", "deflate"])
def test_xmla_response_obeys_transport_limit_on_sent_body(monkeypatch, encoding) -> None:
    """Bug-13096: the limit applies to the encoded HTTP body actually sent."""
    inner = "<tns:ExecuteResponse><return><root>" + "".join(
        f"<v>{index:04x}{index * index:08x}</v>" for index in range(100)
    ) + "</root></return></tns:ExecuteResponse>"
    monkeypatch.setattr(xmla_server, "_xmla_transport_response_byte_limit", lambda: 10_000)
    monkeypatch.setattr(xmla_server, "_query_byte_ceiling", lambda: 10_000)
    token = xmla_server._accept_encoding.set(encoding)
    try:
        complete = xmla_server._soap_response(inner)
        body_size = len(complete.body)
        assert body_size < 10_000
        assert complete.headers["content-length"] == str(body_size)
        if encoding != "identity":
            assert complete.headers["content-encoding"] == encoding

        monkeypatch.setattr(xmla_server, "_xmla_transport_response_byte_limit", lambda: body_size - 1)
        refused = xmla_server._soap_response(inner)
        root = ET.fromstring(refused.body)
        assert root.find(f"{_SOAP}Body/{_SOAP}Fault") is not None

        with xmla_server._internal_soap_response():
            intermediate = xmla_server._soap_response(inner)
            assert "content-encoding" not in intermediate.headers
            assert len(intermediate.body) > body_size - 1
            values = ET.fromstring(intermediate.body).findall(".//{*}root/{*}v")
            assert [value.text for value in values] == [
                f"{index:04x}{index * index:08x}" for index in range(100)
            ]
            with monkeypatch.context() as limits:
                limits.setattr(xmla_server, "_query_byte_ceiling", lambda: len(intermediate.body) - 1)
                refused_intermediate = ET.fromstring(xmla_server._soap_response(inner).body)
                assert refused_intermediate.find(f"{_SOAP}Body/{_SOAP}Fault") is not None

        monkeypatch.setattr(xmla_server, "_xmla_transport_response_byte_limit", lambda: body_size)
        under = xmla_server._soap_response(inner)
        assert under.body == complete.body
        assert under.headers["content-length"] == str(body_size)
    finally:
        xmla_server._accept_encoding.reset(token)
