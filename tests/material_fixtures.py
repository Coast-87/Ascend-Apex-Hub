"""Synthetic local enrollment; no accounts or external services."""

import json
import os
from pathlib import Path
from uuid import uuid4


def enroll(space, *subjects):
    path = Path(os.environ["APEX_MATERIAL_POLICY_FILE"])
    data = json.loads(path.read_text()) if path.exists() else {}
    rule = data.setdefault(str(space), dict(revision=str(uuid4()), subjects={}))
    for actor in subjects:
        rule["subjects"][str(actor)] = dict(
            approval_id=str(uuid4()), role="internal", expires_at="2099-01-01T00:00:00Z"
        )
    path.write_text(json.dumps(data))
