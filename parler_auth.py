#!/usr/bin/env python3
"""Parler authentication for the 2026 IDP (OTP) flow.

Stdlib only (urllib) so it runs on a small server, which is
Python 3.9 with no pip and no `requests` library.

Auth flow, reverse-engineered from app.parler.com JS (2026-11-27):
  1. POST https://id.parler.com/api/v1/auth/login
     {client_id, identifier, identifier_type:"email"} -> challenge_id.
     Parler emails a 6-digit code to the identifier address.
  2. POST https://id.parler.com/api/v1/auth/otp/verify
     {client_id, challenge_id, code} -> IDP access_token (15 min)
     + refresh_token (64-char hex, 30 days, ROTATES on every refresh).
  3. POST https://api.parler.com/v3/parler/login/idp
     {token, refresh_token, expires_in, refresh_expires_in}
     -> Parler access_token + refresh_token.
  4. Refresh, either layer:
     POST https://id.parler.com/api/v1/auth/refresh {refresh_token}
     POST https://api.parler.com/auth/refreshtoken {refresh_token}

There is NO password and NO cookie auth any more. The June 2025 code
in an older codebase (parler_session / XSRF-TOKEN cookies) is dead.

Refresh tokens are single-use and rotating: after EVERY refresh the
old refresh token is dead and the new one must be saved immediately.
The browser and this script must never both refresh -- one owner only.

Token values are NEVER printed by this module. Only expiry times
and token lengths are ever logged.

Usage:
  python3 parler_auth.py request-code [--identifier you@example.com]
  python3 parler_auth.py verify-code --challenge-id <id> [--code 123456]
      (code is prompted for with getpass if not given, or read from
       the PARLER_OTP_CODE env var; never put it on the command line
       in shared history if you can avoid it)
  python3 parler_auth.py refresh        # refresh both layers, save rotated tokens
  python3 parler_auth.py status         # show expiry times only
  python3 parler_auth.py import-bundle --idp-bundle FILE --parler-bundle FILE
      # bootstrap from browser localStorage on app.parler.com:
      #   play_idp_idp_token_bundle and play_token_bundle
      #   (JSON: {accessToken, refreshToken, expiresAt})
"""

import argparse
import getpass
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid

IDP_BASE = "https://id.parler.com"
API_BASE = "https://api.parler.com"
CLIENT_ID = os.environ.get("PARLER_CLIENT_ID", "")  # set from the Parler web client
DEFAULT_IDENTIFIER = os.environ.get("PARLER_IDENTIFIER", "you@example.com")
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:148.0) Gecko/20100101 Firefox/148.0"

# Access tokens live 900 s; refresh 60 s early so a call never races expiry.
REFRESH_MARGIN_S = 600
DEFAULT_TOKEN_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "tokens.json")


class ParlerAuthError(Exception):
    """Auth failed. Message never contains a token value."""


def _post_json(url, payload, timeout=30):
    """POST a JSON body, return the decoded JSON dict.

    Raises ParlerAuthError on any non-2xx status or bad JSON.
    """
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json",
                 "Origin": "https://app.parler.com",
                 "Referer": "https://app.parler.com/",
                 "User-Agent": USER_AGENT,
                 "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:300]
        raise ParlerAuthError(
            "POST %s failed: HTTP %s: %s" % (url, exc.code, body))
    except urllib.error.URLError as exc:
        raise ParlerAuthError("POST %s failed: %s" % (url, exc.reason))


def _now():
    return int(time.time())


def load_tokens(path=DEFAULT_TOKEN_PATH):
    """Load the token store, or return an empty store if it is absent."""
    if not os.path.exists(path):
        return {"device_uuid": str(uuid.uuid4()),
                "identifier": DEFAULT_IDENTIFIER,
                "idp": {}, "parler": {}}
    with open(path, "r", encoding="utf-8") as fh:
        store = json.load(fh)
    store.setdefault("device_uuid", str(uuid.uuid4()))
    store.setdefault("identifier", DEFAULT_IDENTIFIER)
    store.setdefault("idp", {})
    store.setdefault("parler", {})
    return store


def save_tokens(store, path=DEFAULT_TOKEN_PATH):
    """Save the token store with 0600 permissions (owner read/write only)."""
    directory = os.path.dirname(os.path.abspath(path))
    if directory:
        os.makedirs(directory, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(store, fh, indent=2)
    finally:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def _store_layer(store, layer, access_token, refresh_token,
                 expires_in, refresh_expires_in):
    """Store one layer's tokens, stamping absolute expiry times."""
    now = _now()
    store[layer] = {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": now + int(expires_in),
        "refresh_expires_at": now + int(refresh_expires_in),
    }


def _layer_valid(layer, margin=REFRESH_MARGIN_S):
    return bool(layer.get("access_token")) and \
        layer.get("expires_at", 0) > _now() + margin


def request_code(identifier=DEFAULT_IDENTIFIER, path=DEFAULT_TOKEN_PATH):
    """Step 1: ask the IDP to email a 6-digit code. Returns challenge_id."""
    body = _post_json(
        IDP_BASE + "/api/v1/auth/login",
        {"client_id": CLIENT_ID, "identifier": identifier,
         "identifier_type": "email"})
    challenge_id = body.get("challenge_id")
    if not challenge_id:
        raise ParlerAuthError("login response had no challenge_id")
    store = load_tokens(path)
    store["identifier"] = identifier
    store["pending_challenge_id"] = challenge_id
    save_tokens(store, path)
    return challenge_id


def verify_code(challenge_id, code, path=DEFAULT_TOKEN_PATH):
    """Step 2+3: verify the emailed code, then exchange IDP -> Parler."""
    body = _post_json(
        IDP_BASE + "/api/v1/auth/otp/verify",
        {"client_id": CLIENT_ID, "challenge_id": challenge_id,
         "code": code.strip()})
    if not body.get("access_token") or not body.get("refresh_token"):
        raise ParlerAuthError("otp/verify response had no tokens")
    store = load_tokens(path)
    _store_layer(store, "idp", body["access_token"], body["refresh_token"],
                 body.get("expires_in", 900),
                 body.get("refresh_expires_in", 2592000))
    store.pop("pending_challenge_id", None)
    save_tokens(store, path)
    exchange_idp(store, path)
    return store


def exchange_idp(store=None, path=DEFAULT_TOKEN_PATH):
    """Step 3: exchange IDP tokens for Parler tokens via /v3/parler/login/idp."""
    store = store if store is not None else load_tokens(path)
    idp = store.get("idp", {})
    if not idp.get("access_token") or not idp.get("refresh_token"):
        raise ParlerAuthError("no IDP tokens to exchange; run verify-code first")
    body = _post_json(
        API_BASE + "/v3/parler/login/idp",
        {"token": idp["access_token"],
         "refresh_token": idp["refresh_token"],
         "expires_in": 900,
         "refresh_expires_in": 2592000})
    if not body.get("access_token"):
        raise ParlerAuthError("parler/login/idp response had no access_token")
    _store_layer(store, "parler", body["access_token"],
                 body.get("refresh_token", ""),
                 900, 2592000)
    save_tokens(store, path)
    return store


def refresh_idp(store=None, path=DEFAULT_TOKEN_PATH):
    """Refresh IDP tokens. Saves the ROTATED refresh token immediately.

    The old refresh token is dead the moment this call succeeds, so
    the new one is written to disk before anything else happens.
    """
    store = store if store is not None else load_tokens(path)
    old_refresh = store.get("idp", {}).get("refresh_token", "")
    if not old_refresh:
        raise ParlerAuthError("no IDP refresh token; run verify-code first")
    body = _post_json(IDP_BASE + "/api/v1/auth/refresh",
                      {"refresh_token": old_refresh})
    if not body.get("access_token") or not body.get("refresh_token"):
        raise ParlerAuthError("idp refresh response had no tokens")
    _store_layer(store, "idp", body["access_token"], body["refresh_token"],
                 body.get("expires_in", 900),
                 body.get("refresh_expires_in", 2592000))
    save_tokens(store, path)
    return store


def refresh_parler(store=None, path=DEFAULT_TOKEN_PATH):
    """Refresh Parler tokens. Saves the ROTATED refresh token immediately."""
    store = store if store is not None else load_tokens(path)
    old_refresh = store.get("parler", {}).get("refresh_token", "")
    if not old_refresh:
        raise ParlerAuthError("no Parler refresh token; run verify-code first")
    body = _post_json(API_BASE + "/auth/refreshtoken",
                      {"refresh_token": old_refresh})
    if not body.get("access_token") or not body.get("refresh_token"):
        raise ParlerAuthError("parler refresh response had no tokens")
    _store_layer(store, "parler", body["access_token"],
                 body["refresh_token"],
                 body.get("expires_in", 900),
                 body.get("refresh_expires_in", 2592000))
    save_tokens(store, path)
    return store


def refresh_all(path=DEFAULT_TOKEN_PATH):
    """Refresh both layers: IDP first, then re-exchange to Parler.

    Re-exchange is preferred over a bare Parler refresh when the IDP
    tokens were just rotated, because the Parler tokens are derived
    from the IDP session. Falls back to a direct Parler refresh if
    the exchange fails but the Parler refresh token is still valid.
    Returns (store, method_used).
    """
    store = load_tokens(path)
    refresh_idp(store, path)
    try:
        exchange_idp(store, path)
        return store, "idp-refresh+exchange"
    except ParlerAuthError:
        refresh_parler(store, path)
        return store, "idp-refresh+parler-refresh"


def get_valid_parler_token(path=DEFAULT_TOKEN_PATH):
    """Return a usable Parler access token, refreshing if needed.

    Raises ParlerAuthError if no refresh path works -- the caller must
    then re-bootstrap with request-code / verify-code. Never returns
    an expired token and never fabricates one.
    """
    store = load_tokens(path)
    if _layer_valid(store.get("parler", {})):
        return store["parler"]["access_token"], store
    # Try the cheap path first: direct Parler refresh.
    try:
        refresh_parler(store, path)
        return store["parler"]["access_token"], store
    except ParlerAuthError:
        pass
    # Then the full path: IDP refresh + exchange.
    store, _method = refresh_all(path)
    if _layer_valid(store.get("parler", {}), margin=0):
        return store["parler"]["access_token"], store
    raise ParlerAuthError(
        "could not obtain a valid Parler token; re-bootstrap with "
        "request-code / verify-code (or import-bundle)")


def import_bundle(idp_bundle_path=None, parler_bundle_path=None,
                  path=DEFAULT_TOKEN_PATH):
    """Bootstrap from browser localStorage bundles on app.parler.com.

    Each bundle file is the JSON value of a localStorage key:
      play_idp_idp_token_bundle -> {"accessToken","refreshToken","expiresAt"}
      play_token_bundle         -> {"accessToken","refreshToken","expiresAt"}
    expiresAt is milliseconds since epoch. Either file may be omitted.
    """
    store = load_tokens(path)
    for bundle_path, layer in ((idp_bundle_path, "idp"),
                               (parler_bundle_path, "parler")):
        if not bundle_path:
            continue
        with open(bundle_path, "r", encoding="utf-8") as fh:
            bundle = json.load(fh)
        access = bundle.get("accessToken") or bundle.get("access_token")
        refresh = bundle.get("refreshToken") or bundle.get("refresh_token")
        expires_at_ms = bundle.get("expiresAt") or bundle.get("expires_at")
        if not access or not refresh:
            raise ParlerAuthError(
                "bundle %s has no accessToken/refreshToken" % bundle_path)
        expires_at = int(expires_at_ms // 1000) if expires_at_ms else \
            _now() + 900
        store[layer] = {
            "access_token": access,
            "refresh_token": refresh,
            "expires_at": expires_at,
            # Unknown from the bundle; the refresh token's own lifetime
            # is 30 days from issue, so this is a conservative floor.
            "refresh_expires_at": expires_at + 2592000,
        }
    save_tokens(store, path)
    return store


def _fmt_expiry(layer):
    if not layer.get("access_token"):
        return "no token"
    remaining = layer.get("expires_at", 0) - _now()
    refresh_remaining = layer.get("refresh_expires_at", 0) - _now()
    return ("access expires in %ds, refresh expires in %ds"
            % (remaining, refresh_remaining))


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Parler IDP/OTP authentication (stdlib only).")
    parser.add_argument("--tokens", default=DEFAULT_TOKEN_PATH,
                        help="token store path (default: %(default)s)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_req = sub.add_parser("request-code",
                           help="email a 6-digit code, print challenge_id")
    p_req.add_argument("--identifier", default=DEFAULT_IDENTIFIER)

    p_ver = sub.add_parser("verify-code",
                           help="verify the emailed code, exchange to Parler")
    p_ver.add_argument("--challenge-id", default=None,
                       help="from request-code (or stored pending id)")
    p_ver.add_argument("--code", default=None,
                       help="6-digit code (prompted if omitted)")

    sub.add_parser("refresh", help="refresh both token layers")
    sub.add_parser("status", help="show token expiry times (never values)")

    p_imp = sub.add_parser("import-bundle",
                           help="bootstrap from browser localStorage JSON")
    p_imp.add_argument("--idp-bundle", default=None)
    p_imp.add_argument("--parler-bundle", default=None)

    args = parser.parse_args(argv)
    try:
        if args.command == "request-code":
            challenge = request_code(args.identifier, args.tokens)
            print("Code emailed to %s." % args.identifier)
            print("challenge_id: %s" % challenge)
        elif args.command == "verify-code":
            challenge = args.challenge_id
            if not challenge:
                challenge = load_tokens(args.tokens).get(
                    "pending_challenge_id")
            if not challenge:
                print("No challenge_id: run request-code first or pass "
                      "--challenge-id.", file=sys.stderr)
                return 2
            code = args.code or os.environ.get("PARLER_OTP_CODE") or \
                getpass.getpass("6-digit code: ")
            verify_code(challenge, code, args.tokens)
            print("Verified. IDP + Parler tokens saved to %s (0600)."
                  % args.tokens)
        elif args.command == "refresh":
            _store, method = refresh_all(args.tokens)
            print("Refreshed via %s." % method)
            store = load_tokens(args.tokens)
            print("idp: %s" % _fmt_expiry(store.get("idp", {})))
            print("parler: %s" % _fmt_expiry(store.get("parler", {})))
        elif args.command == "status":
            store = load_tokens(args.tokens)
            print("device_uuid: %s" % store.get("device_uuid"))
            print("identifier: %s" % store.get("identifier"))
            print("idp: %s" % _fmt_expiry(store.get("idp", {})))
            print("parler: %s" % _fmt_expiry(store.get("parler", {})))
        elif args.command == "import-bundle":
            if not args.idp_bundle and not args.parler_bundle:
                print("Pass --idp-bundle and/or --parler-bundle.",
                      file=sys.stderr)
                return 2
            import_bundle(args.idp_bundle, args.parler_bundle, args.tokens)
            print("Imported bundle(s) into %s (0600)." % args.tokens)
            store = load_tokens(args.tokens)
            print("idp: %s" % _fmt_expiry(store.get("idp", {})))
            print("parler: %s" % _fmt_expiry(store.get("parler", {})))
    except ParlerAuthError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
