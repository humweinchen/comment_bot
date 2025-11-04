"""
    insta-likecom-bot v.3.0.5
    Automates likes and comments on an instagram account or tag
"""
from __future__ import annotations

import time, sys, os, json, random
from instagrapi import Client

from modules.ratelimiter import RateLimiter, LimitConfig
from modules.insta import Insta
from modules.stats import Stats
from modules.applogger import AppLogger
from modules.argparsing import parser
from modules.profile import Profile
from modules.instaworkflows import Followers, Story, Post, Reel
from modules.exceptions import *
from modules.helpers import display_intro, create_dirs
from modules.constants import LOGS_DIR, STATS_DIR, LOCATORS_DIR

create_dirs([LOGS_DIR, STATS_DIR, LOCATORS_DIR])

# ---------- helpers (must be defined before use) ----------
def _load_comments(path, one):
    if one:
        return [one]
    if not path or not os.path.exists(path):
        print("[!] No comments provided or file not found. Use -oc 'text' or -c comments.txt")
        sys.exit(1)
    with open(path, "r", encoding="utf-8") as f:
        return [ln.strip() for ln in f if ln.strip()]



def _comment_specific_post(username, password, post_url,
                           one_comment, comments_path, limits_path, logger,
                           limiter=None):
    cl = Client()
    logger.info(f"Logging in (instagrapi) as {username}")
    cl.login(username, password)

    logger.info(f"Resolving media PK from URL: {post_url}")
    pk = cl.media_pk_from_url(post_url)
    if not pk:
        logger.error("[!] Could not resolve media from URL.")
        sys.exit(1)

    comments = _load_comments(comments_path, one_comment)

    target_key = f"url:{post_url}"

    for i, text in enumerate(comments, 1):
        if limiter:
            limiter.before_comment(target_key)   # handles per-target cooldown, hourly/daily/session caps, jitter

        logger.info(f"({i}/{len(comments)}) Comment: {text!r}")
        try:
            cl.media_comment(pk, text)
            if limiter:
                limiter.after_comment(target_key, success=True)
        except Exception as ex:
            msg = str(ex).lower()
            if limiter and ("limit" in msg or "action blocked" in msg or "temporarily blocked" in msg):
                logger.warning(f"[Limiter] Action blocked detected: {ex}")
                limiter.on_rate_limited()
                # probe again after the backoff window
                time.sleep(limiter.cfg.backoff_probe_seconds)
                continue  # or break, depending on your preference
            raise

# ---------------------------------------------------------

# Parse args FIRST
# after all parser.add_argument(...) are defined (in argparsing.py)
from modules.argparsing import parser
args = parser.parse_args()

# Create logger first
logger = AppLogger('ilcbot').getlogger()

# Build limiter (from -lm/--limits) and inject into holder for workflows
limits_path = getattr(args, "limits", None) or getattr(args, "lm", None)
limiter = RateLimiter.from_json(
    limits_path, logger,
    defaults=LimitConfig(
        hourly_comments=1200,
        daily_comments=20000,
        session_comment_cap=500,
        session_cooldown_seconds=600,  # 10 min
        backoff_seconds=800,          # 20 min
        backoff_probe_seconds=800,    # 20 min
        min_delay_seconds=2,
        max_delay_seconds=20,
    )
)

import modules._limiter_holder as limiter_holder
limiter_holder.limiter = limiter
logger.info("[Limiter] Shared limiter injected for workflows")

# Early single-post route
_u = getattr(args, "username", None) or getattr(args, "u", None)
_p = getattr(args, "password", None) or getattr(args, "p", None)
_one = getattr(args, "onecomment", None)
_comm = getattr(args, "comments", None)

if getattr(args, "posturl", None):
    try:
        start = time.time()
        display_intro()
        logger.info("Script started (single-post mode)")
        if not _u or not _p:
            logger.error("[!] Username and password are required when using --posturl")
            sys.exit(1)

        _comment_specific_post(
            _u, _p, args.posturl,
            _one, _comm, limits_path,  # limits_path not strictly needed here
            logger,
            limiter=limiter,           # IMPORTANT: pass limiter so RL is active
        )

        logger.info(f"Total time taken: {round(time.time()-start, 4)} seconds")
        sys.exit(0)
    except Exception as ex:
        logger.error('Script ended with error')
        logger.error(f'{ex.__class__.__name__}: {str(ex)}', exc_info=1)
        sys.exit(1)
