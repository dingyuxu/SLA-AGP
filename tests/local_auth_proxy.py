#!/usr/bin/env python3
"""Local authenticated proxy to a private Cloud Run service.

Does what `gcloud run services proxy` does, for machines where that gcloud component cannot be
installed. Listens on 127.0.0.1 only and adds your gcloud identity token to each forwarded
request, so a browser on this machine can use a service that requires roles/run.invoker. The
token is sent to the Cloud Run service only, never to other hosts the page loads (map tiles).

Works for services protected by Cloud Run IAM. It does not work once Identity-Aware Proxy is
enabled on the service: IAP expects a browser sign-in.

Usage:
  .venv/bin/python tests/local_auth_proxy.py https://SERVICE-URL [--port 8082] [--account me@example.com]
"""
import argparse
import subprocess
import time

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.responses import StreamingResponse
from starlette.routing import Route

DROP_REQUEST = {"host", "connection", "keep-alive", "te", "trailers", "transfer-encoding", "upgrade", "content-length",
                "accept-encoding", "authorization", "proxy-authorization", "cookie"}
DROP_RESPONSE = {"connection", "keep-alive", "te", "trailers", "transfer-encoding", "upgrade", "content-length",
                 "content-encoding", "set-cookie"}
TOKEN_LIFETIME_S = 2700   # identity tokens last an hour; fetch a new one after 45 minutes


def make_app(target, account):
    client = httpx.AsyncClient(base_url=target, timeout=httpx.Timeout(600, connect=30))
    token = {"value": None, "at": 0.0}

    def bearer():
        if not token["value"] or time.time() - token["at"] > TOKEN_LIFETIME_S:
            cmd = ["gcloud", "auth", "print-identity-token"] + ([f"--account={account}"] if account else [])
            token["value"] = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()
            token["at"] = time.time()
        return token["value"]

    async def forward(request):
        headers = {k: v for k, v in request.headers.items() if k.lower() not in DROP_REQUEST}
        headers["authorization"] = f"Bearer {bearer()}"
        upstream = client.build_request(request.method, request.url.path, params=request.query_params,
                                        headers=headers, content=await request.body())
        r = await client.send(upstream, stream=True)
        out = {k: v for k, v in r.headers.items() if k.lower() not in DROP_RESPONSE}
        return StreamingResponse(r.aiter_bytes(), status_code=r.status_code, headers=out, background=BackgroundTask(r.aclose))

    return Starlette(routes=[Route("/{path:path}", forward, methods=["GET", "POST", "HEAD"])])


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("target", help="https URL of the Cloud Run service")
    ap.add_argument("--port", type=int, default=8082)
    ap.add_argument("--account", help="gcloud account to mint the identity token for (default: the active one)")
    args = ap.parse_args()
    if not args.target.startswith("https://"):
        ap.error("target must be an https:// URL")
    print(f"http://127.0.0.1:{args.port}  ->  {args.target}")
    uvicorn.run(make_app(args.target.rstrip("/"), args.account), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
