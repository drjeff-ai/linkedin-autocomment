"""TikTok as a Buffer channel (S1, D-056, DEC-112).

The declaration is ``channels.TIKTOK``; queueing, scheduling (video by
uploaded Buffer asset id, S1a), the lock, the calendar and reconcile are the
shared Buffer paths. This module holds TikTok's preflight, which a schedule
pass runs before anything is sent (:func:`preflight_refusal`):

* **The overlay**, ``scheduled_posting.platforms.tiktok``, needs a valid
  ``cadence`` (topup's format) and ``drain: false``, the same rules as
  Instagram's (``instagram_channel.overlay_refusal``)::

      {"buffer_channel_id": "...", "identity_slug": "...",
       "buffer_api_key_env": "BUFFER_API_KEY_...", "drain": false,
       "cadence": {"per_day": 1, "windows": {"1": ["afternoon"]}}}

* **One publisher per account.** video-publisher has no TikTok path at all
  (read 2026-12-27: no TikTok code in ``src/`` or ``tools/``, and no queued
  manifest names ``platform: tiktok``), so nothing else can be publishing to a
  TikTok account and that check is a no-op here. If video-publisher ever gains
  a TikTok path, this is where its queue gets read, as Instagram's is.

TikTok metadata: none is sent. Every field of Buffer's
``TikTokPostMetadataInput`` (isAiGenerated, isBrandedContent, isBrandOrganic,
title "for photo posts") is optional, and Buffer's docs name none that a video
post needs (DEC-114).
"""

from . import instagram_channel as ig
from . import platforms
from . import profile_manager as pm

PLATFORM = platforms.TIKTOK


def publisher_refusal(profile_cfg):
    """Always None: video-publisher has no TikTok path (module docstring)."""
    return None


def preflight_refusal(profile_name, profile_cfg=None):
    """``channels.TIKTOK.preflight``: the overlay check, then the
    one-publisher check. None means the pass may go on to the identity gate."""
    if not profile_name:
        return "no profile was named, so its TikTok settings cannot be checked"
    cfg = profile_cfg if profile_cfg is not None else pm.get_profile_config(profile_name)
    return ig.overlay_refusal(cfg, platform=PLATFORM) or publisher_refusal(cfg)
