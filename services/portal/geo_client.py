"""Client for the Geo Analytics API.

On Cloud Run the portal calls the API with an identity token for its own service account
(the API only accepts callers holding roles/run.invoker). For local development set
GEO_API_AUTH=none and point GEO_API_URL at a local server.
"""
import asyncio
import os
import time

import httpx

GEO_API_URL = os.environ.get("GEO_API_URL", "http://127.0.0.1:8081").rstrip("/")
GEO_API_AUTH = os.environ.get("GEO_API_AUTH", "id_token")

_token = {"value": None, "expires": 0.0}
_client = None


def _identity_token():
    if GEO_API_AUTH == "none":
        return None
    now = time.time()
    if _token["value"] and now < _token["expires"] - 300:
        return _token["value"]
    import google.auth.transport.requests
    import google.oauth2.id_token
    _token["value"] = google.oauth2.id_token.fetch_id_token(google.auth.transport.requests.Request(), GEO_API_URL)
    _token["expires"] = now + 3300   # identity tokens are valid for one hour
    return _token["value"]


async def request(method, path, json=None, params=None):
    """Send one request; returns the httpx response (callers check the status)."""
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=90)
    headers = {}
    token = await asyncio.to_thread(_identity_token)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return await _client.request(method, f"{GEO_API_URL}/{path.lstrip('/')}", json=json, params=params, headers=headers)


async def call(method, path, json=None, params=None):
    """Send one request and return (ok, body). Errors come back as a short message, not an exception."""
    try:
        r = await request(method, path, json=json, params=params)
    except httpx.HTTPError as e:
        return False, {"error": f"Geo Analytics API unreachable: {type(e).__name__}"}
    try:
        body = r.json()
    except ValueError:
        body = {"error": r.text[:300]}
    if r.status_code >= 400:
        detail = body.get("detail") if isinstance(body, dict) else body
        return False, {"error": f"Geo Analytics API returned {r.status_code}: {detail}"}
    return True, body
