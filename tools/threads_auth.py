"""Mint and store the Threads token for one profile (D-065 P3, DEC-132).

    .venv\\Scripts\\python.exe tools\\threads_auth.py --profile benchwarmer

Needs, before it runs:

* ``THREADS_APP_ID`` and ``THREADS_APP_SECRET`` in ``.env`` (the Meta app with
  the Threads use case; never committed, never printed);
* the profile's ``scheduled_posting.platforms.threads`` overlay with
  ``publisher: threads_api`` and ``identity_slug`` (the Threads username);
* the redirect URI this prints, pasted into the Meta app's Threads settings
  (Redirect Callback URLs) once.

It prints a link. Open it, sign in as the Threads account, and allow
``threads_basic`` and ``threads_content_publish``. The browser then goes to
the redirect URI, which shows an error page; that is expected. Copy the whole
address from the address bar and paste it at the prompt.

The code is exchanged for a short-lived token, then a long-lived one
(``th_exchange_token``, 60 days). The token must answer for the overlay's
``identity_slug``; any other account is refused and nothing is stored. It is
written to ``data/<profile>/threads/oauth_token.json`` (gitignored with
``data/``). Posting refreshes it after 30 days; past its expiry, run this
again. This posts nothing.

Exit codes: 0 stored, 2 refused (config, state mismatch, wrong account),
1 a Threads call failed.
"""

import argparse
import os
import secrets
import sys
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _root not in sys.path:
    sys.path.insert(0, _root)

from linkedin_automation import direct_publish as dp  # noqa: E402
from linkedin_automation import platforms  # noqa: E402
from linkedin_automation import profile_manager as pm  # noqa: E402
from linkedin_automation import threads_client as tc  # noqa: E402

#: Meta requires an https redirect. Nothing listens here: the code is read
#: from the address Jeff pastes back.
DEFAULT_REDIRECT_URI = "https://localhost/threads-callback"


def parse_redirect(pasted, expect_state):
    """The auth code from the pasted address, or raise ValueError."""
    text = (pasted or "").strip()
    query = parse_qs(urlparse(text).query)
    if "error" in query:
        raise ValueError("Threads refused the consent: %s"
                         % (query.get("error_description") or query["error"])[0])
    code = (query.get("code") or [""])[0].split("#")[0].strip()
    state = (query.get("state") or [""])[0]
    if not code:
        raise ValueError("no code in the pasted address")
    if state != expect_state:
        raise ValueError("the state in the pasted address does not match this "
                         "run's; start again")
    return code


def run(profile, redirect_uri=DEFAULT_REDIRECT_URI, env=None, ask=input,
        out=print, now=None, session=None, mint=tc.mint_token):
    """Consent, exchange, check the account, store. Returns an exit code."""
    env = os.environ if env is None else env
    now = now or datetime.now(timezone.utc)
    app_id = (env.get(tc.APP_ID_ENV) or "").strip()
    app_secret = (env.get(tc.APP_SECRET_ENV) or "").strip()
    missing = [n for n, v in ((tc.APP_ID_ENV, app_id),
                              (tc.APP_SECRET_ENV, app_secret)) if not v]
    if missing:
        out("REFUSED: %s not set in .env; nothing was stored" % " and ".join(missing))
        return 2
    try:
        _channel, overlay = dp.direct_overlay(profile, platforms.THREADS)
    except dp.DirectConfigError as exc:
        out("REFUSED: %s" % exc)
        return 2
    identity = pm.scheduled_config_str(overlay.get("identity_slug"))
    if not identity:
        out("REFUSED: scheduled_posting.platforms.threads has no identity_slug "
            "(the Threads username); nothing was stored")
        return 2

    state = secrets.token_urlsafe(16)
    out("Redirect URI (add it once in the Meta app, Threads settings, "
        "Redirect Callback URLs):\n  %s" % redirect_uri)
    out("Open this link, sign in as @%s and allow access:\n  %s"
        % (tc.normalize_username(identity), tc.authorize_url(app_id, redirect_uri, state)))
    try:
        code = parse_redirect(ask("Paste the full address you landed on: "), state)
    except ValueError as exc:
        out("REFUSED: %s; nothing was stored" % exc)
        return 2
    try:
        token = mint(app_id, app_secret, redirect_uri, code, now, session=session)
    except tc.ThreadsError as exc:
        out("FAILED: %s; nothing was stored" % exc)
        return 1
    if tc.normalize_username(token["username"]) != tc.normalize_username(identity):
        out("REFUSED: this token is for @%s, not @%s. Nothing was stored. Run "
            "again and sign in as @%s." % (tc.normalize_username(token["username"]),
                                           tc.normalize_username(identity),
                                           tc.normalize_username(identity)))
        return 2
    tc.write_token(profile, token)
    out("Stored the token for @%s (user %s, expires %s) at %s"
        % (tc.normalize_username(token["username"]), token["user_id"],
           token["expires_at"], tc.token_path(profile)))
    return 0


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", required=True)
    ap.add_argument("--redirect-uri", default=DEFAULT_REDIRECT_URI,
                    help="the redirect URI registered in the Meta app "
                         "(default %s)" % DEFAULT_REDIRECT_URI)
    args = ap.parse_args(argv)
    # .env is loaded by buffer_client, which direct_publish imports.
    return run(args.profile, redirect_uri=args.redirect_uri)


if __name__ == "__main__":
    raise SystemExit(main())
