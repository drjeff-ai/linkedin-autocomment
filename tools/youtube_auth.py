"""Mint and store the YouTube OAuth token for one profile (V1, DEC-058).

    .venv\\Scripts\\python.exe tools\\youtube_auth.py --profile topfive \\
        --client-secrets <path to the Google OAuth client secrets .json>

Runs Google's installed-app consent in your browser with the
``youtube.upload``, ``youtube`` and ``youtube.force-ssl`` scopes (force-ssl is
the one Google's comment endpoints take; the consent screen lists it as
managing your YouTube comments). Sign in as the account that owns the
channel. The token must answer for the channel id in the profile's
``scheduled_posting.platforms.youtube.channel_id``; any other channel is
refused and nothing is stored.

The token (client id, client secret and refresh token) is written to
``data/<profile>/youtube/oauth_token.json``, which is gitignored with the rest
of ``data/``, with the scopes Google granted. Later runs build and refresh
the token with those stored scopes. Nothing secret is ever printed. Uploading is a separate command
(``run_scheduled_posts.py youtube-schedule``); this one uploads nothing.

With ``--from-video-publisher`` instead of ``--client-secrets`` (R17,
DEC-103), the client id, client secret and refresh token come from the one
``platform: youtube`` account in ``<vp_root>/config/accounts.yaml`` whose
``brand`` is the profile's ``vp_brand`` and whose ``channel_id`` is the
profile's. The refresh token is tried first, with the scopes video-publisher
refreshes it with; if Google refuses it, the browser consent runs with that
client, built in memory. No client secrets file is written.

    .venv\\Scripts\\python.exe tools\\youtube_auth.py --profile benchwarmer \\
        --from-video-publisher

A refresh can never add a scope, so a video-publisher token stays without
youtube.force-ssl. ``--consent`` (D-062 Y3-A, only with
``--from-video-publisher``) skips the refresh and goes straight to the
browser consent with the brand's client, built in memory, asking for the full
scope list. Everything after the consent is the same: the channel check, the
refusal of any other channel, the store and the force-ssl NOTE.

    .venv\\Scripts\\python.exe tools\\youtube_auth.py --profile benchwarmer \\
        --from-video-publisher --consent

Exit codes: 0 stored, 2 refused (config, wrong channel, no refresh token),
1 a Google call failed.
"""

import argparse
import os
import sys
from datetime import datetime, timezone

_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _root not in sys.path:
    sys.path.insert(0, _root)

from linkedin_automation import youtube_api  # noqa: E402
from linkedin_automation import youtube_channel as yt  # noqa: E402


def run(profile, client_secrets, api=youtube_api, out=print, now=None):
    """Consent, verify the channel, store the token. Returns an exit code."""
    now = now or datetime.now(timezone.utc)
    try:
        cfg = yt.youtube_config(profile)
    except yt.YouTubeRefused as exc:
        out("REFUSED: %s" % exc)
        return yt.EXIT_REFUSED
    if not os.path.isfile(client_secrets):
        out("REFUSED: no client secrets file at %s" % client_secrets)
        return yt.EXIT_REFUSED
    out("Opening the Google consent page. Sign in as the owner of channel %s."
        % cfg.channel_id)
    try:
        yt.log_paid_call("oauth2 installed-app consent (%s)" % profile, now=now)
        creds = api.run_consent(client_secrets)
    except youtube_api.YouTubeApiError as exc:
        out("FAILED: %s; nothing was stored" % exc)
        return yt.EXIT_ERROR
    return _verify_and_store(profile, cfg, creds, api, out, now)


def run_from_video_publisher(profile, api=youtube_api, out=print, now=None,
                             consent=False):
    """Take the brand's stored client and refresh token from video-publisher,
    verify the channel, store the token (DEC-103(2)). Returns an exit code.

    A refused refresh falls back to the browser consent with the same client,
    built in memory. With ``consent`` the refresh is skipped and the consent
    runs first, which is the only way to add youtube.force-ssl (D-062 Y3-A).
    Nothing secret is printed or written anywhere but the token file."""
    now = now or datetime.now(timezone.utc)
    try:
        cfg = yt.youtube_config(profile)
        account_id, vp = yt.vp_youtube_account(cfg)
    except yt.YouTubeRefused as exc:
        out("REFUSED: %s" % exc)
        return yt.EXIT_REFUSED
    out("Using video-publisher account %s (channel %s)." % (account_id, cfg.channel_id))
    if consent:
        out("Opening the Google consent page (--consent). Sign in as the owner "
            "of channel %s and allow every permission, comments included."
            % cfg.channel_id)
        creds = _consent_with_vp_client(profile, vp, api, out, now)
        if creds is None:
            return yt.EXIT_ERROR
        return _verify_and_store(profile, cfg, creds, api, out, now)
    try:
        # Built with the scopes video-publisher refreshes this token with
        # (upload + youtube). Asking for a scope it was never granted would
        # make Google refuse the refresh with invalid_scope.
        creds = api.credentials_from_token(dict(vp, scopes=list(youtube_api.LEGACY_SCOPES)))
        yt.log_paid_call("oauth2 token refresh (%s, video-publisher %s)"
                         % (profile, account_id), now=now)
        api.refresh(creds)
        out("The stored refresh token works.")
    except youtube_api.YouTubeApiError as exc:
        out("The stored refresh token was refused (%s). Opening the Google "
            "consent page. Sign in as the owner of channel %s."
            % (exc, cfg.channel_id))
        creds = _consent_with_vp_client(profile, vp, api, out, now)
        if creds is None:
            return yt.EXIT_ERROR
    return _verify_and_store(profile, cfg, creds, api, out, now)


def _consent_with_vp_client(profile, vp, api, out, now):
    """The browser consent with video-publisher's client held in memory,
    asking for ``youtube_api.SCOPES``. The credentials, or None after saying
    why it failed."""
    try:
        yt.log_paid_call("oauth2 installed-app consent (%s, video-publisher client)"
                         % profile, now=now)
        return api.run_consent_with_client(vp["client_id"], vp["client_secret"])
    except youtube_api.YouTubeApiError as exc:
        out("FAILED: %s; nothing was stored" % exc)
        return None


def _verify_and_store(profile, cfg, creds, api, out, now):
    """The channel check and the store, shared by both routes."""
    if not getattr(creds, "refresh_token", None):
        out("REFUSED: Google returned no refresh token; nothing was stored. "
            "Remove the app's access at myaccount.google.com/permissions "
            "and run this again.")
        return yt.EXIT_REFUSED
    try:
        yt.log_paid_call("channels.list mine (auth channel check, 1 unit)", now=now)
        found = api.my_channel_id(api.build_service(creds))
    except youtube_api.YouTubeApiError as exc:
        out("FAILED: %s; nothing was stored" % exc)
        return yt.EXIT_ERROR
    if found != cfg.channel_id:
        out("REFUSED: this Google account's channel is %s, not %s. Nothing was "
            "stored. Run again and pick the account that owns %s."
            % (found, cfg.channel_id, cfg.channel_id))
        return yt.EXIT_REFUSED
    scopes = youtube_api.granted_scopes(creds)
    yt.save_token(profile, {
        "client_id": creds.client_id,
        "client_secret": creds.client_secret,
        "refresh_token": creds.refresh_token,
        "token_uri": getattr(creds, "token_uri", None) or youtube_api.TOKEN_URI,
        "scopes": scopes,
        "channel_id": found,
        "created_at": yt.utc_z(now),
    })
    out("Stored the token for channel %s at %s" % (found, yt.token_path(profile)))
    if youtube_api.SCOPE_COMMENTS not in scopes:
        out("NOTE: Google did not grant youtube.force-ssl, so YouTube comments "
            "stay refused. Run this again and allow the comments permission.")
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
    source = ap.add_mutually_exclusive_group(required=True)
    source.add_argument("--client-secrets",
                        help="the Google OAuth client secrets .json")
    source.add_argument("--from-video-publisher", action="store_true",
                        help="use the brand's client and refresh token from "
                             "video-publisher's config/accounts.yaml")
    ap.add_argument("--consent", action="store_true",
                    help="with --from-video-publisher only: skip the refresh "
                         "and run the browser consent, to add the comments "
                         "permission (youtube.force-ssl)")
    args = ap.parse_args(argv)
    if args.consent and not args.from_video_publisher:
        ap.error("--consent goes with --from-video-publisher only "
                 "(--client-secrets always runs the consent)")
    if args.from_video_publisher:
        return run_from_video_publisher(args.profile, consent=args.consent)
    return run(args.profile, args.client_secrets)


if __name__ == "__main__":
    raise SystemExit(main())
