from datetime import timedelta
from typing import Optional

import google.auth
import google.auth.transport.requests

_SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]


def _refresh_default_creds():
    credentials, _ = google.auth.default(scopes=_SCOPES)
    request = google.auth.transport.requests.Request()
    credentials.refresh(request)
    return credentials


def generate_v4_signed_url(
    blob,
    *,
    method: str = "GET",
    content_type: Optional[str] = None,
    expiration: timedelta,
    **extra,
):
    credentials = _refresh_default_creds()

    kwargs = {
        "version": "v4",
        "expiration": expiration,
        "method": method,
    }
    if content_type:
        kwargs["content_type"] = content_type
    kwargs.update(extra)

    sa_email = getattr(credentials, "service_account_email", None)
    if sa_email and sa_email != "default":
        kwargs["service_account_email"] = sa_email
        kwargs["access_token"] = credentials.token

    return blob.generate_signed_url(**kwargs)
