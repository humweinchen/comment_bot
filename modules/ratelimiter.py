# modules/ratelimiter.py
import json, os, time, random, threading
from dataclasses import dataclass, field
from typing import Dict, Optional


def _now() -> float:
    return time.time()


@dataclass
class LimitConfig:
    # dynamic caps (loaded from your JSON)
    hourly_comments: int = 2000
    daily_comments: int = 20000
    hourly_likes: int = 12000
    daily_likes: int = 100000
    session_timeout: int = 1800  # seconds

    # jitter/delay between actions
    min_delay_seconds: float = 0.3
    max_delay_seconds: float = 10.0

    # session cap → cooldown
    session_comment_cap: int = 200       # after this many comments…
    session_cooldown_seconds: int = 600  # …sleep 10 minutes

    # rate-limit backoff
    backoff_seconds: int = 1200          # 20 minutes
    backoff_probe_seconds: int = 1200    # wait 20 min then try again


@dataclass
class WindowCounters:
    hour_start_ts: float = field(default_factory=_now)
    day_start_ts: float = field(default_factory=_now)
    comments_hour: int = 0
    comments_day: int = 0
    likes_hour: int = 0
    likes_day: int = 0
    session_comments: int = 0


class RateLimiter:
    """
    Central limiter for comments/likes with:
    - rolling hourly/daily windows
    - session cap → cooldown
    - per-target cooldowns
    - rate-limit backoff handling
    """

    def __init__(self, cfg: LimitConfig, logger):
        self.cfg = cfg
        self.logger = logger
        self.win = WindowCounters()
        self.per_target_next_ok: Dict[str, float] = {}
        self.global_backoff_until: float = 0.0
        self._lock = threading.Lock()

    # ---------- loading helpers ----------
    @staticmethod
    def from_json(path: Optional[str], logger, defaults: Optional[LimitConfig] = None):
        cfg = defaults or LimitConfig()
        if not path:
            logger.info("[Limiter] No limits path provided; using defaults.")
            return RateLimiter(cfg, logger)
        if not os.path.exists(path):
            logger.warning(f"[Limiter] Limits file not found: {path}; using defaults.")
            return RateLimiter(cfg, logger)

        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)

        # Map your JSON to the config (with safe fallbacks)
        cfg.daily_comments  = int(data.get("daily", {}).get("comments", cfg.daily_comments))
        cfg.daily_likes     = int(data.get("daily", {}).get("likes", cfg.daily_likes))
        cfg.hourly_comments = int(data.get("hourly", {}).get("comments", cfg.hourly_comments))
        cfg.hourly_likes    = int(data.get("hourly", {}).get("likes", cfg.hourly_likes))
        cfg.session_timeout = int(data.get("session_timeout", cfg.session_timeout))

        # Optional min/max delay if you also keep them in your limits.json
        for k in ("min_delay_seconds", "max_delay_seconds"):
            if k in data:
                setattr(cfg, k, float(data[k]))

        logger.info(f"[Limiter] Loaded: hourly_comments={cfg.hourly_comments}, daily_comments={cfg.daily_comments}, session_cap={cfg.session_comment_cap}")
        return RateLimiter(cfg, logger)

    # ---------- window mgmt ----------
    def _roll_windows_if_needed(self):
        now = _now()
        # roll 1h window
        if now - self.win.hour_start_ts >= 3600:
            self.logger.info("[Limiter] Rolling hourly window counters")
            self.win.hour_start_ts = now
            self.win.comments_hour = 0
            self.win.likes_hour = 0
        # roll 24h window
        if now - self.win.day_start_ts >= 86400:
            self.logger.info("[Limiter] Rolling daily window counters")
            self.win.day_start_ts = now
            self.win.comments_day = 0
            self.win.likes_day = 0

    # ---------- public API ----------
    def before_comment(self, target: str):
        with self._lock:
            self._roll_windows_if_needed()

            now = _now()
            # global backoff?
            if now < self.global_backoff_until:
                wait = self.global_backoff_until - now
                self.logger.warning(f"[Limiter] In global backoff. Sleeping {wait:.0f}s before retry")
                time.sleep(wait)
                self._roll_windows_if_needed()

            # session cap?
            if self.win.session_comments >= self.cfg.session_comment_cap:
                self.logger.warning(f"[Limiter] Session comment cap reached ({self.win.session_comments}). Cooling down {self.cfg.session_cooldown_seconds}s")
                time.sleep(self.cfg.session_cooldown_seconds)
                self.win.session_comments = 0
                self._roll_windows_if_needed()

            # per-target cooldown?
            nt = self.per_target_next_ok.get(target, 0.0)
            if now < nt:
                wait = nt - now
                self.logger.info(f"[Limiter] Target '{target}' cooling down for {wait:.0f}s")
                time.sleep(wait)

            # hourly/daily caps?
            if self.win.comments_hour >= self.cfg.hourly_comments:
                # sleep until hour window rolls
                wait = max(1.0, 3600 - (now - self.win.hour_start_ts))
                self.logger.warning(f"[Limiter] Hourly comments cap hit ({self.win.comments_hour}/{self.cfg.hourly_comments}). Sleeping {wait:.0f}s")
                time.sleep(wait)
                self._roll_windows_if_needed()

            if self.win.comments_day >= self.cfg.daily_comments:
                # sleep until day window rolls
                wait = max(60.0, 86400 - (now - self.win.day_start_ts))
                self.logger.error(f"[Limiter] Daily comments cap hit ({self.win.comments_day}/{self.cfg.daily_comments}). Sleeping {wait/3600:.1f}h")
                time.sleep(wait)
                self._roll_windows_if_needed()

            # random polite delay between actions
            d = random.uniform(self.cfg.min_delay_seconds, self.cfg.max_delay_seconds)
            self.logger.info(f"[Limiter] Delay before comment: {d:.1f}s")
            time.sleep(d)

    def after_comment(self, target: str, success: bool = True):
        with self._lock:
            if success:
                self.win.comments_hour += 1
                self.win.comments_day += 1
                self.win.session_comments += 1
                # set a short per-target cooldown to avoid hammering same account
                self.per_target_next_ok[target] = _now() + 1  # 1 minute per target between comments (adjust if you like)

    def set_per_target_cooldown(self, target: str, seconds: int):
        with self._lock:
            self.per_target_next_ok[target] = max(self.per_target_next_ok.get(target, 0.0), _now() + seconds)

    def on_rate_limited(self):
        with self._lock:
            self.global_backoff_until = _now() + self.cfg.backoff_seconds
            self.logger.warning(f"[Limiter] Rate limit detected. Backing off for {self.cfg.backoff_seconds}s")

    def clear_backoff(self):
        with self._lock:
            self.global_backoff_until = 0.0
