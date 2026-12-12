#!/usr/bin/env python3
"""
One-time helper to authorize your X account (@OutakoNews) with OAuth 2.0 PKCE
and obtain your initial X_REFRESH_TOKEN for GitHub Actions.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlencode, urlparse

import requests

REDIRECT_URI = "https://x.com/OutakoNews"
SCOPES = "tweet.read tweet.write users.read media.write offline.access"


def main() -> None:
    client_id = input("Enter X_CLIENT_ID: ").strip()
    client_secret = input("Enter X_CLIENT_SECRET: ").strip()

    code_verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    state = secrets.token_urlsafe(16)

    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "scope": SCOPES,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    auth_url = f"https://x.com/i/oauth2/authorize?{urlencode(params)}"

    print("\n1) Open this URL in your browser and click 'Authorize app':\n")
    print(auth_url)
    print(
        "\n2) After authorizing, you will be redirected to x.com/OutakoNews?state=...&code=...\n"
        "   Copy the FULL URL from your browser address bar and paste it below.\n"
    )

    redirected_url = input("Paste full redirected URL: ").strip()
    parsed = urlparse(redirected_url)
    code_list = parse_qs(parsed.query).get("code")
    if not code_list:
        raise SystemExit("Error: could not find 'code=' in the pasted URL.")
    code = code_list[0]

    basic_auth = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
    resp = requests.post(
        "https://api.x.com/2/oauth2/token",
        headers={
            "Authorization": f"Basic {basic_auth}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data={
            "code": code,
            "grant_type": "authorization_code",
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "code_verifier": code_verifier,
        },
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()

    print("\nSuccess! Save this value in GitHub Secrets as X_REFRESH_TOKEN:\n")
    print(data.get("refresh_token", ""))


if __name__ == "__main__":
    main()
