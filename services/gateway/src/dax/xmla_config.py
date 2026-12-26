"""Deployment-loaded XMLA rowset configuration shared by cube and row builders."""

import json
from pathlib import Path


MDSCHEMA_CONFIG: dict = json.loads(
    (Path(__file__).parent / "mdschema_config.json").read_text()
)
