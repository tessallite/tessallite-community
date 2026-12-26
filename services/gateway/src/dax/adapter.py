class XmlaAdapter:
    """Normalize outbound XML for MSOLAP."""

    @staticmethod
    def normalize_outbound(xml_response: str) -> str:
        """
        Final verification of outbound XML compliance.
        """
        # Ensure we don't have malformed xmlns:urn attributes
        xml_response = xml_response.replace('xmlns:urn:schemas-microsoft-com:xml-analysis:rowset"', 'xmlns="urn:schemas-microsoft-com:xml-analysis:rowset"')
        
        return xml_response
