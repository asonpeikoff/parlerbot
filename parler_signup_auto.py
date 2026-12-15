#!/usr/bin/env python3
"""Parler signup, server-side, end to end -- no human pastes a code.

Runs the whole OTP flow on the VPS:
  1. parler_auth.py request-code --identifier <email>  (challenge id)
  2. poll fetch_code.py (Outlook Graph / Gmail IMAP) for up to
     --timeout seconds
  3. parler_auth.py verify-code with the fetched code
     (code passed via the PARLER_OTP_CODE env var, never on the
     command line and never printed)
  4. parler_auth.py status (expiry times only, never token values)

The 6-digit code lives only in this process's memory and in the
fetch_code subprocess's stdout pipe. This wrapper never prints it.

Usage:
  python3 parler_signup_auto.py --identifier user@example.com \
      --tokens tokens-example.json

Requires .code-fetcher.env next to fetch_code.py (Gmail IMAP app
password; Outlook via Microsoft Graph OAuth2 -- see
the code-fetcher notes; an Outlook app password does NOT work,
Microsoft retired basic auth for Outlook.com IMAP in Sep 2024).

Exit codes: 0 = verified, tokens minted; 1 = any step failed (message
on stderr, no code, no token, no traceback).

Python 3.9 stdlib only.
"""

import argparse
import os
import re
import subprocess
import sys
import time

CHALLENGE_RE = re.compile(r"challenge_id:\s*(\S+)")


def run(cmd, env=None):
    """Run a command, return (returncode, stdout, stderr)."""
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env)
    return proc.returncode, proc.stdout, proc.stderr


def fail(message):
    print("error: %s" % message, file=sys.stderr)
    return 1


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Parler signup end to end on the VPS "
                    "(OTP via Outlook Graph / Gmail IMAP).")
    parser.add_argument("--identifier", required=True,
                        help="signup email address")
    parser.add_argument("--tokens", required=True,
                        help="token file, e.g. tokens-example.json")
    parser.add_argument("--sender", default="parler.com",
                        help="sender domain the code email comes from "
                             "(default: %(default)s)")
    parser.add_argument("--timeout", type=int, default=120,
                        help="seconds to poll for the code email "
                             "(default: %(default)s)")
    parser.add_argument("--poll-interval", type=int, default=10,
                        help="seconds between code polls "
                             "(default: %(default)s)")
    args = parser.parse_args(argv)
    script_dir = os.path.dirname(os.path.abspath(__file__))
    auth = os.path.join(script_dir, "parler_auth.py")
    fetcher = os.path.join(script_dir, "fetch_code.py")
    if not os.path.exists(auth) or not os.path.exists(fetcher):
        return fail("parler_auth.py / fetch_code.py not found next to "
                    "this script")

    # 1. Request the code.
    print("Requesting a verification code for %s ..." % args.identifier,
          flush=True)
    rc, out, err = run([sys.executable, auth, "--tokens", args.tokens,
                        "request-code", "--identifier", args.identifier])
    if rc != 0:
        sys.stderr.write(err or out)
        return fail("request-code failed")
    match = CHALLENGE_RE.search(out)
    if not match:
        return fail("request-code returned no challenge_id")
    challenge_id = match.group(1)
    print("Code requested. Waiting for the email ...", flush=True)

    # 2. Poll the mailbox for the code (up to --timeout seconds).
    deadline = time.time() + args.timeout
    code = None
    while time.time() < deadline:
        rc, out, err = run([sys.executable, fetcher,
                            "--to", args.identifier,
                            "--sender", args.sender,
                            "--print-code"])
        if rc == 0 and re.fullmatch(r"\d{6}", out.strip()):
            code = out.strip()
            break
        if rc not in (0, 1):
            # 2 = config problem, 3 = IMAP failure: retrying will not
            # help. Surface the fetcher's own one-line error.
            sys.stderr.write(err or out)
            return fail("code fetch failed (see above)")
        time.sleep(args.poll_interval)
    if code is None:
        return fail("no verification code arrived within %d seconds" %
                    args.timeout)
    print("Code received. Verifying ...", flush=True)

    # 3. Verify. The code travels via env var, never the command line.
    env = dict(os.environ)
    env["PARLER_OTP_CODE"] = code
    rc, out, err = run([sys.executable, auth, "--tokens", args.tokens,
                        "verify-code", "--challenge-id", challenge_id],
                       env=env)
    del env["PARLER_OTP_CODE"]
    code = None
    if rc != 0:
        sys.stderr.write(err or out)
        return fail("verify-code failed")
    print(out.strip(), flush=True)

    # 4. Status: expiry times only, never token values.
    rc, out, err = run([sys.executable, auth, "--tokens", args.tokens,
                        "status"])
    if rc != 0:
        sys.stderr.write(err or out)
        return fail("status check failed after verification")
    print(out.strip())
    return 0


if __name__ == "__main__":
    sys.exit(main())
