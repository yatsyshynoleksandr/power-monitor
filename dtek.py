"""
DTEK planned outage schedule for one queue (group), posted to Telegram.

Source: a JSON mirror of dtek-krem.com.ua (https://github.com/uapowerguardkit/outage-data-ua,
data/kyiv-region.json), polled with ETag. For every date one message is published; when the
schedule for that date changes, the message is edited silently: the "current" block is replaced
and a line with the time and the diff is appended to its history. Messages are never deleted.
Optionally the messages of today and later are pinned (silently) and unpinned once their day is
over, so in the evening both today's and tomorrow's schedules are on top of the chat.
If the source fails (HTTP error, bad data) or the mirror stops working for `alert_hours`, one
warning is sent, and one more when it recovers.

Freshness: the mirror commits a region only when its schedule changes, so `lastUpdated` is "last
change", not "last check". Whether the mirror is alive is taken from its GitHub Actions pipeline,
checked every `health_interval` seconds: the last run that processed OUR region. The conclusion of
the whole run is useless for that: one broken region marks it as failed, while the rest of the
regions are still published.

Schedule model: 48 half-hour slots per day, each "0" (power), "1" (no power) or "2" (maybe).
"""

import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Awaitable, Callable, Optional

import httpx

UTC = timezone.utc
ON, OFF, MAYBE = "0", "1", "2"
WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "нд"]
# Hourly value -> (first half-hour, second half-hour)
HALVES = {
    "yes": (ON, ON), "no": (OFF, OFF), "first": (OFF, ON), "second": (ON, OFF),
    "maybe": (MAYBE, MAYBE), "mfirst": (MAYBE, ON), "msecond": (ON, MAYBE),
}
MAX_TEXT = 4000      # Telegram limit is 4096
RAW_URL = re.compile(r"^https://raw\.githubusercontent\.com/([^/]+)/([^/]+)/")


def default_health_url(source_url: str) -> str:
    """GitHub API URL of the mirror's latest finished pipeline runs, derived from a
    raw.githubusercontent.com source URL ("" if the source is not on GitHub)."""
    m = RAW_URL.match(source_url or "")
    if not m:
        return ""
    return (f"https://api.github.com/repos/{m.group(1)}/{m.group(2)}/actions/workflows/scheduled.yml/runs"
            f"?status=completed&per_page={HEALTH_RUNS}")


def region_published(jobs: list, region: str) -> bool:
    """Did this pipeline run process `region` and get through the steps shared by all regions?

    Job names: "<region> / Fetch and parse", "Render <region>", anything else is shared (tests,
    planning, commit). Failures of other regions are ignored."""
    fetched = False
    for job in jobs:
        name, result = job.get("name") or "", job.get("conclusion")
        if " / " in name:
            if name.split(" / ")[0] == region:
                if result != "success":
                    return False
                fetched = True
        elif name.startswith("Render ") and name != f"Render {region}":
            continue
        elif result not in ("success", "skipped"):
            return False
    return fetched


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


HEALTH_RUNS = 5      # mirror runs looked at per check (GitHub allows 60 anonymous requests/hour)
STATE_FORMAT = 4     # bump when the document has to be re-read after an upgrade (drops the saved ETag)
EMERGENCY = "🚨 *Екстрені відключення:* плановий графік може не діяти"
UNCERTAIN = "⚠️ Можливі екстрені відключення, графік може не діяти"
KEEP_DAYS = 14       # how long per-date state is kept (plan vs fact in reports)


def normalize_group(group: str) -> str:
    """"2.1" / "GPV2.1" -> "GPV2.1"."""
    g = group.strip()
    return g if g.upper().startswith("GPV") else f"GPV{g}"


def group_label(group: str) -> str:
    return f"черга {group[3:]}"


def emergency_note(meta: dict) -> Optional[str]:
    """Warning for today's schedule. The mirror sets these flags when it uses its backup source:
    `emergency` is true, false or null (partial, or its sources contradict each other)."""
    if meta.get("emergency") is True:
        return EMERGENCY
    if meta.get("fallback") and meta.get("emergency") is None:
        return UNCERTAIN
    return None


def slots_from_hours(hours: dict) -> str:
    out = []
    for h in range(1, 25):
        value = hours.get(str(h), "yes")
        if value not in HALVES:
            logging.warning(f"DTEK: unknown slot value {value!r}, treated as 'yes'")
        out.extend(HALVES.get(value, (ON, ON)))
    return "".join(out)


def intervals(slots: str, kind: str) -> list:
    """Half-hour index intervals [start, end) where slots == kind."""
    res, start = [], None
    for i, s in enumerate(slots + ON):
        if s == kind and start is None:
            start = i
        elif s != kind and start is not None:
            res.append((start, i))
            start = None
    return res


def fmt_slot(i: int) -> str:
    h, m = divmod(i * 30, 60)
    return f"{h:02d}:{m:02d}"


def fmt_interval(iv: tuple) -> str:
    return f"{fmt_slot(iv[0])}–{fmt_slot(iv[1])}"


def fmt_minutes(minutes: int) -> str:
    h, m = divmod(minutes, 60)
    parts = ([f"{h}г"] if h else []) + ([f"{m}хв"] if m else [])
    return " ".join(parts) or "0хв"


def has_outages(slots: str) -> bool:
    return OFF in slots or MAYBE in slots


def summary(slots: str) -> str:
    parts = [fmt_interval(iv) for iv in intervals(slots, OFF)]
    parts += [f"{fmt_interval(iv)} (можливо)" for iv in intervals(slots, MAYBE)]
    return ", ".join(parts) or "без відключень"


def diff_text(old: str, new: str) -> str:
    """Human-readable diff of two schedules, e.g. '➕ 10:00–11:00 · 17:30–20:30 → 18:00–20:30'."""
    parts = []
    for kind, mark in ((OFF, ""), (MAYBE, "🟡 ")):
        items = sorted([(a, b, "o") for a, b in intervals(old, kind)] +
                       [(a, b, "n") for a, b in intervals(new, kind)])
        groups, end = [], -1
        for a, b, src in items:  # connected components of overlapping intervals
            if groups and a < end:
                groups[-1].append((a, b, src))
                end = max(end, b)
            else:
                groups.append([(a, b, src)])
                end = b
        for g in groups:
            olds = [fmt_interval((a, b)) for a, b, s in g if s == "o"]
            news = [fmt_interval((a, b)) for a, b, s in g if s == "n"]
            if olds == news:
                continue
            if not olds:
                parts.append(f"➕ {mark}{', '.join(news)}")
            elif not news:
                parts.append(f"➖ {mark}{', '.join(olds)}")
            else:
                parts.append(f"{mark}{', '.join(olds)} → {', '.join(news)}")
    return " · ".join(parts) or "без змін"


class DayState:
    def __init__(self, slots: str, message_id: Optional[int] = None,
                 history: Optional[list] = None, last_text: Optional[str] = None,
                 pinned: bool = False, emergency: bool = False):
        self.slots = slots
        self.message_id = message_id
        self.history = history or []
        self.last_text = last_text
        self.pinned = pinned  # message_id is pinned by the bot
        self.emergency = emergency  # the history has a start of emergency outages without an end

    def to_dict(self) -> dict:
        return {"slots": self.slots, "message_id": self.message_id,
                "history": self.history, "last_text": self.last_text, "pinned": self.pinned,
                "emergency": self.emergency}

    @classmethod
    def from_dict(cls, d: dict) -> "DayState":
        return cls(d["slots"], d.get("message_id"), d.get("history", []), d.get("last_text"),
                   d.get("pinned", False), d.get("emergency", False))


class DtekWatcher:
    """Polls the schedule and keeps one Telegram message per date in sync with it."""

    def __init__(self, url: str, group: str, state_file: str, tz,
                 send: Callable[[str], Awaitable[Optional[int]]],
                 edit: Callable[[int, str], Awaitable[str]],
                 pin: Optional[Callable[[int], Awaitable[str]]] = None,
                 unpin: Optional[Callable[[int], Awaitable[str]]] = None,
                 poll_interval: int = 300, stale_hours: float = 2.0, alert_hours: float = 3.0,
                 health_url: Optional[str] = None, health_interval: int = 1800,
                 now: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self.url = url
        self.group = normalize_group(group)
        self.path = Path(state_file)
        self.tz = tz
        self.send = send            # async (text) -> message_id | None
        self.edit = edit            # async (message_id, text) -> "ok" | "not_modified" | "gone" | "error"
        self.pin = pin              # async (message_id) -> "ok" | "gone" | "error"; None = no pinning
        self.unpin = unpin          # async (message_id) -> "ok" | "gone" | "error"
        self._pin_retry_at: dict = {}  # message_id -> earliest next attempt after a failure
        self.poll_interval = poll_interval
        self.stale_hours = stale_hours
        self.alert_hours = alert_hours  # 0 = no source-health messages
        self.fail_since: Optional[datetime] = None  # first failed/stale poll of the current streak
        self.fail_reason: Optional[str] = None
        self.alerted = False
        self.now = now
        self.etag: Optional[str] = None
        self.source_updated: Optional[datetime] = None  # last schedule change in the mirror
        self.health_url = default_health_url(url) if health_url is None else health_url
        self.health_interval = health_interval
        self.region = Path(url).stem  # ".../data/kyiv-region.json" -> "kyiv-region"
        self.mirror_ok_at: Optional[datetime] = None  # last mirror run that processed our region
        self.mirror_checked_at: Optional[datetime] = None  # last health check that got an answer
        self._health_checked_at: Optional[datetime] = None
        self._health_etag: Optional[str] = None
        self.note: Optional[str] = None  # emergency warning shown in today's message
        self.days: dict = {}  # "YYYY-MM-DD" -> DayState
        self._missing_group_logged = False
        self._load()

    # ---------- persistence ----------
    def _load(self):
        try:
            if self.path.exists():
                d = json.loads(self.path.read_text())
                if d.get("format") == STATE_FORMAT:
                    self.etag = d.get("etag")
                self.note = d.get("note")
                if d.get("source_updated"):
                    self.source_updated = datetime.fromisoformat(d["source_updated"])
                if d.get("mirror_ok_at"):
                    self.mirror_ok_at = datetime.fromisoformat(d["mirror_ok_at"])
                if d.get("mirror_checked_at"):
                    self.mirror_checked_at = datetime.fromisoformat(d["mirror_checked_at"])
                self.days = {k: DayState.from_dict(v) for k, v in d.get("days", {}).items()}
                if d.get("fail_since"):
                    self.fail_since = datetime.fromisoformat(d["fail_since"])
                self.fail_reason = d.get("fail_reason")
                self.alerted = bool(d.get("alerted", False))
        except Exception as e:
            logging.warning(f"DTEK state load failed: {e}")

    def save(self):
        try:
            data = {
                "format": STATE_FORMAT,
                "etag": self.etag,
                "note": self.note,
                "source_updated": self.source_updated.isoformat() if self.source_updated else None,
                "mirror_ok_at": self.mirror_ok_at.isoformat() if self.mirror_ok_at else None,
                "mirror_checked_at": self.mirror_checked_at.isoformat() if self.mirror_checked_at else None,
                "days": {k: v.to_dict() for k, v in sorted(self.days.items())},
                "fail_since": self.fail_since.isoformat() if self.fail_since else None,
                "fail_reason": self.fail_reason,
                "alerted": self.alerted,
            }
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False))
            tmp.replace(self.path)
        except Exception as e:
            logging.error(f"DTEK state save failed: {e}")

    # ---------- helpers ----------
    def today(self) -> date:
        return self.now().astimezone(self.tz).date()

    def mirror_alive_at(self) -> Optional[datetime]:
        """Last proof that the mirror works: a good pipeline run or a newly published schedule."""
        return max((t for t in (self.mirror_ok_at, self.source_updated) if t), default=None)

    def mirror_down_for(self) -> Optional[timedelta]:
        """How long the mirror had been down at the last health check that got an answer (None =
        unknown). Not counted up to now: if GitHub doesn't answer, we know nothing new."""
        alive_at = self.mirror_alive_at()
        if not self.health_url or self.mirror_checked_at is None or alive_at is None:
            return None
        return self.mirror_checked_at - alive_at

    def is_stale(self) -> bool:
        down = self.mirror_down_for()
        return down is not None and down > timedelta(hours=self.stale_hours)

    def planned(self, d: date) -> Optional[tuple]:
        """(off_minutes, maybe_minutes) of the last known schedule for date d, or None."""
        day = self.days.get(d.isoformat())
        if day is None:
            return None
        return day.slots.count(OFF) * 30, day.slots.count(MAYBE) * 30

    def render(self, d: date, day: DayState) -> str:
        lines = [f"📅 *Графік на {d:%d.%m} ({WEEKDAYS[d.weekday()]})* · {group_label(self.group)}", ""]
        if self.note and d == self.today():
            lines += [self.note, ""]
        off, maybe = intervals(day.slots, OFF), intervals(day.slots, MAYBE)
        if not off and not maybe:
            lines.append("✅ Відключень не заплановано")
        else:
            lines += [f"🔴 {fmt_interval(iv)}" for iv in off]
            lines += [f"🟡 {fmt_interval(iv)} (можливо)" for iv in maybe]
            total = f"⏱ Без світла: {fmt_minutes(day.slots.count(OFF) * 30)}"
            if maybe:
                total += f" (+ можливо {fmt_minutes(day.slots.count(MAYBE) * 30)})"
            lines.append(total)
        if self.is_stale() and d >= self.today():
            lines.append(f"⚠️ Дані могли застаріти (дзеркало графіків не працює з "
                         f"{self._fmt_local(self.mirror_alive_at())})")
        history = list(day.history)
        while True:
            text = "\n".join(lines + ["", "📝 *Історія:*"] + [f"• {h}" for h in history])
            if len(text) <= MAX_TEXT or len(history) <= 2:
                return text
            # keep the first ("published") and the newest lines
            skipped = history[1].startswith("… ще ")
            n = int(history[1].split()[2]) + 1 if skipped else 1
            history = [history[0], f"… ще {n} змін"] + history[3 if skipped else 2:]

    # ---------- core ----------
    def _parse(self, data: dict) -> tuple:
        fact = data.get("fact") or {}
        when = None
        try:
            # null when the mirror uses its backup source
            when = datetime.strptime(fact.get("update") or "", "%d.%m.%Y %H:%M").replace(tzinfo=self.tz)
        except ValueError:
            pass
        try:
            src = datetime.fromisoformat(data["lastUpdated"].replace("Z", "+00:00"))
            self.source_updated = src.astimezone(UTC)
            when = when or self.source_updated
        except Exception:
            pass
        schedules = {}
        for key, groups in (fact.get("data") or {}).items():
            d = datetime.fromtimestamp(int(key), self.tz).date()
            hours = groups.get(self.group)
            if hours is None:
                if not self._missing_group_logged:
                    logging.warning(f"DTEK: group {self.group} not found in the source")
                    self._missing_group_logged = True
                continue
            schedules[d] = slots_from_hours(hours)
        return schedules, when

    async def apply(self, data: dict):
        """Process a fresh copy of the source document."""
        schedules, when = self._parse(data)
        self.note = emergency_note(data.get("meta") or {})
        now_local = self.now().astimezone(self.tz)
        stamp = (when or now_local).astimezone(self.tz).strftime("%d.%m %H:%M")
        today = self.today()
        for d, slots in sorted(schedules.items()):
            if d < today:
                continue
            key = d.isoformat()
            day = self.days.get(key)
            if day is None:
                day = DayState(slots)
                self.days[key] = day
                if has_outages(slots):
                    day.history.append(f"{stamp} — опубліковано: {summary(slots)}")
            elif slots != day.slots:
                if day.message_id is None and not day.history:
                    if has_outages(slots):  # first schedule with outages for this date
                        day.history.append(f"{stamp} — опубліковано: {summary(slots)}")
                else:
                    day.history.append(f"{stamp} — {diff_text(day.slots, slots)}")
                day.slots = slots
        self._log_emergency(self.days.get(today.isoformat()), stamp)
        await self.sync_messages()
        self._prune(today)
        self.save()

    def _log_emergency(self, day: Optional[DayState], stamp: str):
        """Add the start and the end of emergency outages to today's history. The start also makes
        a day without planned outages published. UNCERTAIN neither starts nor ends them."""
        if day is None:
            return
        if self.note == EMERGENCY and not day.emergency:
            day.history.append(f"{stamp} — 🚨 екстрені відключення")
            day.emergency = True
        elif self.note is None and day.emergency:
            day.history.append(f"{stamp} — ✅ екстрені відключення скасовано")
            day.emergency = False

    async def sync_messages(self):
        """Make every current/future published message match its rendered text (also retries
        failed edits and refreshes the "stale data" note), pin current/future messages and unpin
        the ones whose day is over."""
        today = self.today()
        for key, day in sorted(self.days.items()):
            d = date.fromisoformat(key)
            if d < today:
                await self._unpin(day)
                continue
            if not day.history:
                continue
            await self._update_text(key, d, day)
            await self._pin(day)

    async def _update_text(self, key: str, d: date, day: DayState):
        text = self.render(d, day)
        if text == day.last_text and day.message_id is not None:
            return
        if day.message_id is not None:
            result = await self.edit(day.message_id, text)
            if result in ("ok", "not_modified"):
                day.last_text = text
                return
            if result == "error":
                return  # transient, retry on the next poll
            logging.warning(f"DTEK: message {day.message_id} for {key} is gone, sending a new one")
        mid = await self.send(text)
        if mid is not None:
            day.message_id, day.last_text, day.pinned = mid, text, False

    async def _pin(self, day: DayState):
        if not self.pin or day.message_id is None or day.pinned:
            return
        retry_at = self._pin_retry_at.get(day.message_id)
        if retry_at and self.now() < retry_at:
            return
        result = await self.pin(day.message_id)
        if result == "ok":
            day.pinned = True
            self._pin_retry_at.pop(day.message_id, None)
        else:  # e.g. the bot lacks the right to pin: don't retry on every poll
            self._pin_retry_at[day.message_id] = self.now() + timedelta(hours=1)

    async def _unpin(self, day: DayState):
        if not day.pinned or day.message_id is None or not self.unpin:
            return
        if await self.unpin(day.message_id) in ("ok", "gone"):
            day.pinned = False

    def _prune(self, today: date):
        cutoff = today - timedelta(days=KEEP_DAYS)
        for key in [k for k in self.days if date.fromisoformat(k) < cutoff]:
            del self.days[key]

    async def poll(self, client: httpx.AsyncClient):
        headers = {"If-None-Match": self.etag} if self.etag else {}
        resp = await client.get(self.url, headers=headers)
        if resp.status_code == 304:
            await self.sync_messages()
            self.save()
            return
        resp.raise_for_status()
        await self.apply(resp.json())
        # Only after success: otherwise the next poll gets 304 and the failure is hidden.
        self.etag = resp.headers.get("ETag")
        self.save()

    # ---------- source health ----------
    @staticmethod
    def describe_error(e: Exception) -> str:
        if isinstance(e, httpx.HTTPStatusError):
            return f"HTTP {e.response.status_code}"
        if isinstance(e, (ValueError, KeyError, TypeError)):
            return "некоректні дані"
        return "немає зʼєднання" if isinstance(e, httpx.TransportError) else type(e).__name__

    def _fmt_local(self, t: datetime) -> str:
        return t.astimezone(self.tz).strftime("%d.%m %H:%M")

    async def refresh_mirror_health(self, client: httpx.AsyncClient):
        """Every health_interval: time of the mirror's last run that processed our region. Failures
        of this check itself are only logged (they say nothing about the mirror)."""
        if not self.health_url:
            return
        now = self.now()
        if self._health_checked_at and now - self._health_checked_at < timedelta(seconds=self.health_interval):
            return
        self._health_checked_at = now
        try:
            headers = {"Accept": "application/vnd.github+json"}
            if self._health_etag:
                headers["If-None-Match"] = self._health_etag
            resp = await client.get(self.health_url, headers=headers)
            if resp.status_code != 304:
                resp.raise_for_status()
                for run in resp.json().get("workflow_runs") or []:  # newest first
                    finished = parse_time(run["updated_at"])
                    if self.mirror_ok_at and finished <= self.mirror_ok_at:
                        break
                    jobs = await client.get(run["jobs_url"], params={"per_page": 100},
                                            headers={"Accept": "application/vnd.github+json"})
                    jobs.raise_for_status()
                    if region_published(jobs.json().get("jobs") or [], self.region):
                        self.mirror_ok_at = finished
                        break
                self._health_etag = resp.headers.get("ETag")
            self.mirror_checked_at = now
        except Exception as e:
            logging.warning(f"DTEK mirror health check failed: {e}")

    async def check_health(self, error: Optional[Exception] = None):
        """Track failures; warn once after alert_hours of fetch failures or of a mirror that
        doesn't process our region, and once more on recovery."""
        now = self.now()
        reason, started = None, now
        down = self.mirror_down_for()
        if error is not None:
            reason = self.describe_error(error)
        elif self.alert_hours and down is not None and down > timedelta(hours=self.alert_hours):
            reason = f"дзеркало графіків не працює з {self._fmt_local(self.mirror_alive_at())}"
            started = self.mirror_alive_at()
        if reason is None:
            if self.alerted:
                since = self._fmt_local(self.fail_since) if self.fail_since else "?"
                await self.send(f"✅ *Графіки ДТЕК знову оновлюються* (збій з {since})")
            self.fail_since, self.fail_reason, self.alerted = None, None, False
            return
        if self.fail_since is None:
            self.fail_since = started
        self.fail_reason = reason
        if self.alert_hours and not self.alerted and now - self.fail_since >= timedelta(hours=self.alert_hours):
            msg = (f"⚠️ *Джерело графіків ДТЕК недоступне* з {self._fmt_local(self.fail_since)} ({reason}).\n"
                   f"Графіки й зміни не надходитимуть, моніторинг світла працює.\n`{self.url}`")
            if await self.send(msg) is not None:
                self.alerted = True

    async def run(self, stop_event):
        import asyncio
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
            while not stop_event.is_set():
                error = None
                try:
                    await self.poll(client)
                except Exception as e:
                    error = e
                    logging.warning(f"DTEK poll failed: {e}")
                await self.refresh_mirror_health(client)
                try:
                    await self.check_health(error)
                    self.save()
                except Exception as e:
                    logging.warning(f"DTEK health check failed: {e}")
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=self.poll_interval)
                except asyncio.TimeoutError:
                    pass
