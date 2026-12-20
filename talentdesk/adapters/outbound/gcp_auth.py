import os
from typing import Optional, Tuple

import google.auth
import google.auth.credentials
import google.auth.impersonated_credentials

_SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]
IMPERSONATE_SA = os.getenv("IMPERSONATE_SERVICE_ACCOUNT")


def get_credentials() -> Tuple[google.auth.credentials.Credentials, Optional[str]]:
    source_credentials, project = google.auth.default(scopes=_SCOPES)
    if IMPERSONATE_SA:
        credentials = google.auth.impersonated_credentials.Credentials(
            source_credentials=source_credentials,
            target_principal=IMPERSONATE_SA,
            target_scopes=_SCOPES,
            lifetime=3600,
        )
    else:
        credentials = source_credentials
    return credentials, project
