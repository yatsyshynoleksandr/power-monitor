"""Tests for the DTEK schedule watcher. Run: python -m unittest discover -s tests"""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import dtek  # noqa: E402

TZ = ZoneInfo("Europe/Kyiv")
UTC = timezone.utc


def hours(**overrides):
    """24 hourly values, 'yes' unless overridden: hours(h4='first', h11='no')."""
    return {str(h): overrides.get(f"h{h}", "yes") for h in range(1, 25)}


def doc(days: dict, update="09.11.2026 18:42", last_updated="2026-11-09T16:45:00.000Z", group="GPV2.1"):
    data = {}
    for d, hrs in days.items():
        ts = int(datetime(d.year, d.month, d.day, tzinfo=TZ).timestamp())
        data[str(ts)] = {group: hrs, "GPV1.1": hours()}
    return {"lastUpdated": last_updated, "fact": {"data": data, "update": update}}


class FakeTelegram:
    def __init__(self):
        self.messages = {}
        self.next_id = 100
        self.sent = []
        self.edits = []
        self.edit_result = None
        self.pinned = set()
        self.pin_calls = 0
        self.pin_result = None

    async def pin(self, mid):
        self.pin_calls += 1
        if self.pin_result:
            return self.pin_result
        if mid not in self.messages:
            return "gone"
        self.pinned.add(mid)
        return "ok"

    async def unpin(self, mid):
        if mid not in self.pinned:
            return "gone"
        self.pinned.discard(mid)
        return "ok"

    async def send(self, text):
        self.next_id += 1
        self.messages[self.next_id] = text
        self.sent.append(self.next_id)
        return self.next_id

    async def edit(self, mid, text):
        if self.edit_result:
            return self.edit_result
        if mid not in self.messages:
            return "gone"
        if self.messages[mid] == text:
            return "not_modified"
        self.messages[mid] = text
        self.edits.append(mid)
        return "ok"


class Parsing(unittest.TestCase):
    def test_slots_and_intervals(self):
        s = dtek.slots_from_hours(hours(h1="no", h2="no", h3="no", h4="first", h10="second",
                                        h11="no", h18="first", h21="mfirst", h24="no"))
        self.assertEqual([dtek.fmt_interval(i) for i in dtek.intervals(s, dtek.OFF)],
                         ["00:00–03:30", "09:30–11:00", "17:00–17:30", "23:00–24:00"])
        self.assertEqual([dtek.fmt_interval(i) for i in dtek.intervals(s, dtek.MAYBE)], ["20:00–20:30"])
        self.assertEqual(s.count(dtek.OFF) * 30, 6 * 60 + 30)

    def test_group_names(self):
        self.assertEqual(dtek.normalize_group("2.1"), "GPV2.1")
        self.assertEqual(dtek.normalize_group(" GPV3.2 "), "GPV3.2")
        self.assertEqual(dtek.group_label("GPV2.1"), "черга 2.1")

    def test_diff(self):
        old = dtek.slots_from_hours(hours(h4="no", h5="first", h18="second", h19="no", h20="no"))
        new = dtek.slots_from_hours(hours(h11="no", h19="no", h20="no"))
        # old: 03:00–04:30, 17:30–20:00 ; new: 10:00–11:00, 18:00–20:00
        self.assertEqual(dtek.diff_text(old, new),
                         "➖ 03:00–04:30 · ➕ 10:00–11:00 · 17:30–20:00 → 18:00–20:00")
        self.assertEqual(dtek.diff_text(old, old), "без змін")
        maybe = dtek.slots_from_hours(hours(h4="no", h5="first", h18="second", h19="no", h20="no", h23="maybe"))
        self.assertEqual(dtek.diff_text(old, maybe), "➕ 🟡 22:00–23:00")

    def test_fmt_minutes(self):
        self.assertEqual(dtek.fmt_minutes(450), "7г 30хв")
        self.assertEqual(dtek.fmt_minutes(60), "1г")
        self.assertEqual(dtek.fmt_minutes(0), "0хв")


class Pinning(unittest.TestCase):
    """Variant B: today's and tomorrow's schedules are pinned; a day is unpinned after midnight."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = os.path.join(self.tmp.name, "dtek_state.json")
        self.tg = FakeTelegram()
        self.now = datetime(2026, 11, 9, 8, 0, tzinfo=UTC)  # 10:00 Kyiv

    def tearDown(self):
        self.tmp.cleanup()

    def watcher(self, pin=True):
        return dtek.DtekWatcher("http://x", "2.1", self.state, TZ, self.tg.send, self.tg.edit,
                                pin=self.tg.pin if pin else None, unpin=self.tg.unpin,
                                now=lambda: self.now)

    def test_today_and_tomorrow_pinned_then_yesterday_unpinned(self):
        w = self.watcher()
        today, tomorrow = date(2026, 11, 9), date(2026, 11, 10)
        asyncio.run(w.apply(doc({today: hours(h4="no")}, update="09.11.2026 07:56")))
        m_today = self.tg.sent[0]
        self.assertEqual(self.tg.pinned, {m_today})

        self.now = datetime(2026, 11, 9, 18, 30, tzinfo=UTC)  # 20:30, tomorrow published
        asyncio.run(w.apply(doc({today: hours(h4="no"), tomorrow: hours(h10="no")}, update="09.11.2026 20:04")))
        m_tomorrow = self.tg.sent[1]
        self.assertEqual(self.tg.pinned, {m_today, m_tomorrow})  # both in the evening

        self.now = datetime(2026, 11, 9, 22, 5, tzinfo=UTC)  # 00:05 on 10.11
        w2 = self.watcher()  # also across a restart
        asyncio.run(w2.sync_messages())
        self.assertEqual(self.tg.pinned, {m_tomorrow})
        self.assertFalse(w2.days["2026-11-09"].pinned)
        self.assertTrue(w2.days["2026-11-10"].pinned)

    def test_state_from_v130_gets_pinned(self):
        w = self.watcher(pin=False)
        asyncio.run(w.apply(doc({date(2026, 11, 9): hours(h4="no")})))
        self.assertEqual(self.tg.pinned, set())
        w2 = self.watcher()
        asyncio.run(w2.sync_messages())
        self.assertEqual(self.tg.pinned, {self.tg.sent[0]})

    def test_pin_failure_is_retried_hourly_not_every_poll(self):
        self.tg.pin_result = "error"
        w = self.watcher()
        asyncio.run(w.apply(doc({date(2026, 11, 9): hours(h4="no")})))
        asyncio.run(w.sync_messages())
        self.assertEqual(self.tg.pin_calls, 1)
        self.tg.pin_result = None
        self.now += timedelta(minutes=61)
        asyncio.run(w.sync_messages())
        self.assertEqual(self.tg.pinned, {self.tg.sent[0]})

    def test_replaced_message_is_pinned(self):
        w = self.watcher()
        d = date(2026, 11, 9)
        asyncio.run(w.apply(doc({d: hours(h4="no")})))
        old = self.tg.sent[0]
        del self.tg.messages[old]
        self.tg.pinned.discard(old)
        asyncio.run(w.apply(doc({d: hours(h4="no", h5="no")}, update="09.11.2026 11:00")))
        self.assertEqual(self.tg.pinned, {self.tg.sent[1]})

    def test_pinning_disabled_still_unpins_old(self):
        w = self.watcher()
        asyncio.run(w.apply(doc({date(2026, 11, 9): hours(h4="no")})))
        self.now = datetime(2026, 11, 9, 22, 5, tzinfo=UTC)
        asyncio.run(self.watcher(pin=False).sync_messages())
        self.assertEqual(self.tg.pinned, set())


class SourceHealth(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = os.path.join(self.tmp.name, "dtek_state.json")
        self.tg = FakeTelegram()
        self.now = datetime(2026, 12, 4, 15, 0, tzinfo=UTC)  # 17:00 Kyiv

    def tearDown(self):
        self.tmp.cleanup()

    def watcher(self):
        return dtek.DtekWatcher("https://example/kyiv-region.json", "2.1", self.state, TZ,
                                self.tg.send, self.tg.edit, alert_hours=3,
                                health_url="https://api.github.com/x", now=lambda: self.now)

    @staticmethod
    def http_error(code):
        req = dtek.httpx.Request("GET", "https://example/kyiv-region.json")
        return dtek.httpx.HTTPStatusError("x", request=req, response=dtek.httpx.Response(code, request=req))

    def texts(self):
        return [self.tg.messages[m] for m in self.tg.sent]

    def test_alert_once_after_threshold_and_recovery(self):
        w = self.watcher()
        for _ in range(30):  # 2.5h of 404s every 5 min: no alert yet
            asyncio.run(w.check_health(self.http_error(404)))
            self.now += timedelta(minutes=5)
        self.assertEqual(self.tg.sent, [])
        for _ in range(12):  # passes 3h -> exactly one alert
            asyncio.run(w.check_health(self.http_error(404)))
            self.now += timedelta(minutes=5)
        self.assertEqual(len(self.tg.sent), 1)
        self.assertIn("⚠️ *Джерело графіків ДТЕК недоступне* з 04.12 17:00 (HTTP 404)", self.texts()[0])
        self.assertIn("`https://example/kyiv-region.json`", self.texts()[0])
        w.save()
        w2 = self.watcher()  # restart keeps the streak: no second alert
        asyncio.run(w2.check_health(self.http_error(404)))
        self.assertEqual(len(self.tg.sent), 1)
        asyncio.run(w2.apply(doc({date(2026, 12, 5): hours()}, last_updated=self.now.isoformat())))
        asyncio.run(w2.check_health(None))
        self.assertEqual(len(self.tg.sent), 2)
        self.assertEqual(self.texts()[1], "✅ *Графіки ДТЕК знову оновлюються* (збій з 04.12 17:00)")
        asyncio.run(w2.check_health(None))
        self.assertEqual(len(self.tg.sent), 2)

    def test_short_failure_is_silent(self):
        w = self.watcher()
        asyncio.run(w.check_health(self.http_error(500)))
        self.now += timedelta(hours=1)
        asyncio.run(w.check_health(None))
        self.now += timedelta(hours=5)
        asyncio.run(w.check_health(None))
        self.assertEqual(self.tg.sent, [])
        self.assertIsNone(w.fail_since)

    def test_unchanged_schedule_is_not_stale(self):
        """The mirror commits only on changes: an old lastUpdated with a live mirror is fine."""
        w = self.watcher()
        asyncio.run(w.apply(doc({date(2026, 12, 5): hours(h10="no")}, last_updated="2026-12-04T08:31:00Z")))
        w.mirror_ok_at = self.now - timedelta(minutes=5)
        self.now += timedelta(hours=8)
        w.mirror_ok_at = self.now - timedelta(minutes=3)
        w.mirror_checked_at = self.now
        asyncio.run(w.check_health(None))
        asyncio.run(w.sync_messages())
        self.assertEqual([t for t in self.texts() if "⚠️" in t], [])

    def test_mirror_down(self):
        w = self.watcher()
        asyncio.run(w.apply(doc({date(2026, 12, 5): hours(h10="no")})))
        w.mirror_ok_at = datetime(2026, 12, 4, 14, 0, tzinfo=UTC)  # 16:00 Kyiv
        self.now = datetime(2026, 12, 4, 16, 30, tzinfo=UTC)       # 2.5h: note, no alert yet
        w.mirror_checked_at = self.now
        asyncio.run(w.check_health(None))
        asyncio.run(w.sync_messages())
        self.assertIn("⚠️ Дані могли застаріти (дзеркало графіків не працює з 04.12 16:00)",
                      self.tg.messages[self.tg.sent[0]])
        self.assertEqual(len(self.tg.sent), 1)
        self.now = datetime(2026, 12, 4, 17, 1, tzinfo=UTC)        # >3h since the last good run
        w.mirror_checked_at = self.now
        asyncio.run(w.check_health(None))
        self.assertEqual(len(self.tg.sent), 2)
        self.assertIn("з 04.12 16:00 (дзеркало графіків не працює з 04.12 16:00)", self.texts()[1])
        w.mirror_ok_at = self.now                                   # recovered
        asyncio.run(w.check_health(None))
        asyncio.run(w.sync_messages())
        self.assertEqual(self.texts()[2], "✅ *Графіки ДТЕК знову оновлюються* (збій з 04.12 16:00)")
        self.assertNotIn("⚠️", self.tg.messages[self.tg.sent[0]])

    @staticmethod
    def jobs(failed=()):
        """Jobs of a mirror run; everything succeeded except the names in `failed`."""
        names = ["Select registered regions", "kyiv / Fetch and parse", "kyiv-region / Fetch and parse",
                 "rivne / Fetch and parse", "Test parsers and renderers", "Verify schedules and plan updates",
                 "Render rivne", "Assemble verified regions"]
        return [{"name": n, "conclusion": "failure" if n in failed else "success"} for n in names]

    def refresh(self, w, runs, calls=None):
        """One health check against a fake GitHub; runs = [(updated_at, jobs)], newest first."""
        def handler(request):
            if calls is not None:
                calls.append(request)
            if "/jobs" in request.url.path:
                return dtek.httpx.Response(200, json={"jobs": runs[int(request.url.path.split("/")[2])][1]})
            etag = runs[0][0]
            if request.headers.get("If-None-Match") == etag:
                return dtek.httpx.Response(304)
            return dtek.httpx.Response(200, headers={"ETag": etag}, json={"workflow_runs": [
                {"updated_at": at, "conclusion": "failure", "jobs_url": f"https://api.github.com/runs/{i}/jobs"}
                for i, (at, _) in enumerate(runs)]})

        async def go():
            async with dtek.httpx.AsyncClient(transport=dtek.httpx.MockTransport(handler)) as c:
                await w.refresh_mirror_health(c)
        asyncio.run(go())

    def health_watcher(self):
        w = self.watcher()
        w.health_url, w.region = "https://api.github.com/runs", "kyiv-region"
        return w

    def test_refresh_mirror_health(self):
        w, calls = self.health_watcher(), []
        runs = [("2026-12-04T14:55:00Z", self.jobs())]
        self.refresh(w, runs, calls)
        self.refresh(w, runs, calls)          # throttled: no request
        self.assertEqual(len(calls), 2)       # run list + jobs of the newest run
        self.now += timedelta(minutes=31)
        self.refresh(w, runs, calls)          # 304 keeps the value, but counts as an answer
        self.assertEqual(len(calls), 3)
        self.assertEqual(w.mirror_ok_at, datetime(2026, 12, 4, 14, 55, tzinfo=UTC))
        self.assertEqual(w.mirror_checked_at, self.now)

    def test_other_region_failure_is_not_a_mirror_failure(self):
        """22.12.2026: every run was "failure" for hours, while kyiv-region was updated."""
        w = self.health_watcher()
        w.mirror_ok_at = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)
        self.refresh(w, [("2026-12-04T14:55:00Z", self.jobs(failed=["rivne / Fetch and parse", "Render rivne"]))])
        self.assertEqual(w.mirror_ok_at, datetime(2026, 12, 4, 14, 55, tzinfo=UTC))
        self.assertFalse(w.is_stale())

    def test_our_region_failure_is_detected(self):
        w = self.health_watcher()
        w.mirror_ok_at = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)
        self.refresh(w, [("2026-12-04T14:55:00Z", self.jobs(failed=["kyiv-region / Fetch and parse"])),
                         ("2026-12-04T14:50:00Z", self.jobs(failed=["Test parsers and renderers"])),
                         ("2026-12-04T10:00:00Z", self.jobs())])
        self.assertEqual(w.mirror_ok_at, datetime(2026, 12, 4, 10, 0, tzinfo=UTC))
        self.assertTrue(w.is_stale())
        asyncio.run(w.check_health(None))
        self.assertIn("недоступне", self.texts()[0])

    def test_region_published(self):
        self.assertTrue(dtek.region_published(self.jobs(), "kyiv-region"))
        self.assertTrue(dtek.region_published(self.jobs(failed=["kyiv / Fetch and parse"]), "kyiv-region"))
        self.assertFalse(dtek.region_published(self.jobs(failed=["Assemble verified regions"]), "kyiv-region"))
        self.assertFalse(dtek.region_published(self.jobs(), "odesa"))
        self.assertFalse(dtek.region_published([], "kyiv-region"))

    def test_new_schedule_proves_the_mirror_is_alive(self):
        w = self.health_watcher()
        w.mirror_ok_at = self.now - timedelta(hours=5)
        w.mirror_checked_at = self.now
        self.assertTrue(w.is_stale())
        asyncio.run(w.apply(doc({date(2026, 12, 5): hours(h10="no")}, last_updated=self.now.isoformat())))
        self.assertFalse(w.is_stale())
        self.assertNotIn("⚠️", self.texts()[0])

    def test_health_check_failure_is_not_a_mirror_failure(self):
        def handler(request):
            return dtek.httpx.Response(403, json={"message": "rate limit"})
        w = self.health_watcher()
        w.mirror_ok_at = w.mirror_checked_at = self.now
        self.now += timedelta(hours=10)       # GitHub API unavailable for hours: no false alert

        async def go():
            async with dtek.httpx.AsyncClient(transport=dtek.httpx.MockTransport(handler)) as c:
                await w.refresh_mirror_health(c)
                await w.check_health(None)
        asyncio.run(go())
        self.assertFalse(w.is_stale())
        self.assertEqual(self.tg.sent, [])

    def test_default_health_url(self):
        self.assertEqual(
            dtek.default_health_url("https://raw.githubusercontent.com/uapowerguardkit/outage-data-ua/main/data/kyiv-region.json"),
            "https://api.github.com/repos/uapowerguardkit/outage-data-ua/actions/workflows/scheduled.yml/runs"
            "?status=completed&per_page=5")
        self.assertEqual(dtek.default_health_url("https://example.com/x.json"), "")

    def test_error_descriptions(self):
        self.assertEqual(dtek.DtekWatcher.describe_error(self.http_error(404)), "HTTP 404")
        self.assertEqual(dtek.DtekWatcher.describe_error(ValueError("bad json")), "некоректні дані")
        self.assertEqual(dtek.DtekWatcher.describe_error(dtek.httpx.ConnectError("x")), "немає зʼєднання")

    def test_disabled(self):
        w = dtek.DtekWatcher("u", "2.1", self.state, TZ, self.tg.send, self.tg.edit, alert_hours=0,
                             now=lambda: self.now)
        asyncio.run(w.check_health(self.http_error(404)))
        self.now += timedelta(days=2)
        asyncio.run(w.check_health(self.http_error(404)))
        self.assertEqual(self.tg.sent, [])


class Watcher(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = os.path.join(self.tmp.name, "dtek_state.json")
        self.tg = FakeTelegram()
        self.now = datetime(2026, 11, 9, 16, 50, tzinfo=UTC)  # 18:50 Kyiv

    def tearDown(self):
        self.tmp.cleanup()

    def watcher(self):
        return dtek.DtekWatcher("http://x", "2.1", self.state, TZ, self.tg.send, self.tg.edit,
                                now=lambda: self.now)

    def run_apply(self, w, document):
        asyncio.run(w.apply(document))

    def test_publish_then_append_changes_to_same_message(self):
        w = self.watcher()
        tomorrow = date(2026, 11, 10)
        self.run_apply(w, doc({tomorrow: hours(h4="no", h5="first", h18="second", h19="no", h20="no")}))
        self.assertEqual(len(self.tg.sent), 1)
        mid = self.tg.sent[0]
        text = self.tg.messages[mid]
        self.assertIn("📅 *Графік на 10.11 (вт)* · черга 2.1", text)
        self.assertIn("🔴 03:00–04:30\n🔴 17:30–20:00\n⏱ Без світла: 4г", text)
        self.assertIn("• 09.11 18:42 — опубліковано: 03:00–04:30, 17:30–20:00", text)

        self.run_apply(w, doc({tomorrow: hours(h4="no", h5="first", h11="no", h18="second", h19="no", h20="no")},
                              update="09.11.2026 21:15"))
        self.run_apply(w, doc({tomorrow: hours(h11="no", h19="no", h20="no")}, update="09.11.2026 23:05"))
        self.assertEqual(len(self.tg.sent), 1)  # still one message
        self.assertEqual(self.tg.edits, [mid, mid])
        text = self.tg.messages[mid]
        self.assertIn("🔴 10:00–11:00\n🔴 18:00–20:00\n⏱ Без світла: 3г", text)
        self.assertIn("• 09.11 21:15 — ➕ 10:00–11:00", text)
        self.assertIn("• 09.11 23:05 — ➖ 03:00–04:30 · 17:30–20:00 → 18:00–20:00", text)
        # history order is preserved
        self.assertLess(text.index("опубліковано"), text.index("21:15"))

    def test_same_message_survives_restart_and_midnight(self):
        w = self.watcher()
        d = date(2026, 11, 10)
        self.run_apply(w, doc({d: hours(h4="no")}))
        mid = self.tg.sent[0]
        self.now = datetime(2026, 11, 10, 8, 0, tzinfo=UTC)  # next day, 10:00 Kyiv
        w2 = self.watcher()  # restart: state from file
        self.run_apply(w2, doc({d: hours(h4="no", h5="no")}, update="10.11.2026 09:58",
                               last_updated="2026-11-10T07:59:00.000Z"))
        self.assertEqual(self.tg.sent, [mid])
        self.assertIn("• 10.11 09:58 — 03:00–04:00 → 03:00–05:00", self.tg.messages[mid])

    def test_past_days_are_kept_untouched(self):
        w = self.watcher()
        d = date(2026, 11, 10)
        self.run_apply(w, doc({d: hours(h4="no")}))
        self.now = datetime(2026, 11, 11, 8, 0, tzinfo=UTC)
        self.run_apply(w, doc({d: hours(h4="no", h5="no"), date(2026, 11, 11): hours()},
                              last_updated="2026-11-11T07:59:00.000Z"))
        self.assertEqual(self.tg.edits, [])  # yesterday's message is history now
        self.assertEqual(w.planned(d), (60, 0))  # still available for the report

    def test_day_without_outages_is_not_published_until_it_gets_some(self):
        w = self.watcher()
        d = date(2026, 11, 10)
        self.run_apply(w, doc({d: hours()}))
        self.assertEqual(self.tg.sent, [])
        self.run_apply(w, doc({d: hours(h10="no")}, update="09.11.2026 20:00"))
        self.assertEqual(len(self.tg.sent), 1)
        self.assertIn("• 09.11 20:00 — опубліковано: 09:00–10:00", self.tg.messages[self.tg.sent[0]])
        self.run_apply(w, doc({d: hours()}, update="09.11.2026 21:00"))
        text = self.tg.messages[self.tg.sent[0]]
        self.assertIn("✅ Відключень не заплановано", text)
        self.assertIn("• 09.11 21:00 — ➖ 09:00–10:00", text)

    def test_deleted_message_is_replaced(self):
        w = self.watcher()
        d = date(2026, 11, 10)
        self.run_apply(w, doc({d: hours(h4="no")}))
        old = self.tg.sent[0]
        del self.tg.messages[old]
        self.run_apply(w, doc({d: hours(h4="no", h5="no")}, update="09.11.2026 19:00"))
        self.assertEqual(len(self.tg.sent), 2)
        new_text = self.tg.messages[self.tg.sent[1]]
        self.assertIn("опубліковано", new_text)
        self.assertIn("• 09.11 19:00 —", new_text)

    def test_transient_edit_error_is_retried(self):
        w = self.watcher()
        d = date(2026, 11, 10)
        self.run_apply(w, doc({d: hours(h4="no")}))
        self.tg.edit_result = "error"
        self.run_apply(w, doc({d: hours(h4="no", h5="no")}, update="09.11.2026 19:00"))
        self.assertEqual(len(self.tg.sent), 1)
        self.tg.edit_result = None
        asyncio.run(w.sync_messages())
        self.assertIn("03:00–05:00", self.tg.messages[self.tg.sent[0]])

    def test_stale_note_only_when_mirror_is_down(self):
        w = self.watcher()
        w.health_url = "https://api.github.com/x"
        d = date(2026, 11, 10)
        self.run_apply(w, doc({d: hours(h4="no")}))
        self.assertNotIn("⚠️", self.tg.messages[self.tg.sent[0]])
        w.mirror_ok_at = self.now
        self.now += timedelta(hours=3)
        w.mirror_checked_at = self.now
        asyncio.run(w.sync_messages())
        self.assertIn("⚠️ Дані могли застаріти (дзеркало графіків не працює з 09.11 18:50)",
                      self.tg.messages[self.tg.sent[0]])

    def test_long_history_is_folded(self):
        w = self.watcher()
        d = date(2026, 11, 10)
        day = dtek.DayState(dtek.slots_from_hours(hours(h4="no")),
                            history=["09.11 18:00 — опубліковано: 03:00–04:00"] +
                                    [f"09.11 18:{i % 60:02d} — " + "x" * 80 for i in range(80)])
        text = w.render(d, day)
        self.assertLessEqual(len(text), dtek.MAX_TEXT)
        self.assertIn("опубліковано", text)
        self.assertIn("… ще ", text)

    def test_missing_group_is_ignored(self):
        w = self.watcher()
        self.run_apply(w, doc({date(2026, 11, 10): hours(h4="no")}, group="GPV9.9"))
        self.assertEqual(self.tg.sent, [])


class BackupSource(unittest.TestCase):
    """The mirror's backup source: no DTEK update time, emergency flags in `meta`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = os.path.join(self.tmp.name, "dtek_state.json")
        self.tg = FakeTelegram()
        self.now = datetime(2026, 11, 9, 16, 50, tzinfo=UTC)  # 18:50 Kyiv
        self.today, self.tomorrow = date(2026, 11, 9), date(2026, 11, 10)

    def tearDown(self):
        self.tmp.cleanup()

    def watcher(self):
        return dtek.DtekWatcher("http://x", "2.1", self.state, TZ, self.tg.send, self.tg.edit,
                                now=lambda: self.now)

    def backup_doc(self, emergency, *days):
        d = doc({day: hours(h20="no") for day in days or (self.today,)}, update=None)
        d["meta"] = {"fallback": True, "emergency": emergency}
        return d

    def poll(self, w, handler):
        async def go():
            async with dtek.httpx.AsyncClient(transport=dtek.httpx.MockTransport(handler)) as c:
                await w.poll(c)
        asyncio.run(go())

    def test_missing_update_time_falls_back_to_last_updated(self):
        w = self.watcher()
        asyncio.run(w.apply(self.backup_doc(False)))
        self.assertEqual(len(self.tg.sent), 1)
        # lastUpdated is 16:45 UTC; the current time is 18:50 Kyiv
        self.assertIn("• 09.11 18:45 — опубліковано: 19:00–20:00", self.tg.messages[self.tg.sent[0]])

    def test_emergency_flags(self):
        w = self.watcher()
        for emergency, note in ((True, dtek.EMERGENCY), (None, dtek.UNCERTAIN), (False, None)):
            with self.subTest(emergency=emergency):
                asyncio.run(w.apply(self.backup_doc(emergency)))
                text = self.tg.messages[self.tg.sent[0]]
                for known in (dtek.EMERGENCY, dtek.UNCERTAIN):
                    self.assertEqual(known in text, known == note)
        self.assertEqual(len(self.tg.sent), 1)  # the same message is edited

    def test_no_note_from_the_main_source(self):
        self.assertIsNone(dtek.emergency_note({}))
        self.assertIsNone(dtek.emergency_note({"fallback": False, "emergency": None}))

    def test_note_is_only_for_today_and_survives_restart(self):
        asyncio.run(self.watcher().apply(self.backup_doc(True, self.today, self.tomorrow)))
        m_today, m_tomorrow = self.tg.sent
        self.assertIn(dtek.EMERGENCY, self.tg.messages[m_today])
        self.assertNotIn(dtek.EMERGENCY, self.tg.messages[m_tomorrow])

        w = self.watcher()  # restart: the note comes from the state file
        self.assertEqual(w.note, dtek.EMERGENCY)
        asyncio.run(w.sync_messages())
        self.assertIn(dtek.EMERGENCY, self.tg.messages[m_today])
        self.assertEqual(self.tg.edits, [])

    def step(self, w, emergency, hour, *days, hrs=None):
        """Apply a document published at hour:00 UTC; returns today's message or None."""
        d = self.backup_doc(emergency, *days)
        d["lastUpdated"] = f"{self.now:%Y-%m-%d}T{hour:02d}:00:00Z"
        if hrs is not None:
            for groups in d["fact"]["data"].values():
                groups["GPV2.1"] = hrs
        asyncio.run(w.apply(d))
        return self.tg.messages[self.tg.sent[-1]] if self.tg.sent else None

    def test_emergency_start_and_end_are_in_history(self):
        w = self.watcher()
        self.step(w, False, 12)
        self.step(w, True, 13)
        self.step(w, True, 14)   # no duplicate
        self.step(w, None, 15)   # uncertain: not an end
        w = self.watcher()       # restart keeps the open emergency
        self.step(w, True, 16)
        text = self.step(w, False, 17)
        self.assertEqual(text.split("📝 *Історія:*\n")[1].split("\n"), [
            "• 09.11 14:00 — опубліковано: 19:00–20:00",
            "• 09.11 15:00 — 🚨 екстрені відключення",
            "• 09.11 19:00 — ✅ екстрені відключення скасовано"])
        self.assertIn("• 09.11 20:00 — 🚨 екстрені відключення", self.step(w, True, 18))  # started again
        self.assertEqual(len(self.tg.sent), 1)

    def test_uncertain_is_not_in_history(self):
        w = self.watcher()
        self.step(w, None, 13)
        self.assertNotIn("екстрені", self.step(w, False, 14))

    def test_emergency_on_a_day_without_planned_outages_is_published(self):
        w = self.watcher()
        self.assertIsNone(self.step(w, False, 12, hrs=hours()))
        self.assertIsNone(self.step(w, None, 13, hrs=hours()))
        text = self.step(w, True, 14, hrs=hours())
        self.assertIn(dtek.EMERGENCY, text)
        self.assertIn("✅ Відключень не заплановано", text)
        self.assertIn("• 09.11 16:00 — 🚨 екстрені відключення", text)
        text = self.step(w, False, 15, hrs=hours(h20="no"))
        self.assertIn("• 09.11 17:00 — ➕ 19:00–20:00\n• 09.11 17:00 — ✅ екстрені відключення скасовано", text)
        self.assertEqual(len(self.tg.sent), 1)

    def test_emergency_is_logged_only_for_today(self):
        w = self.watcher()
        self.step(w, True, 14, self.today, self.tomorrow)
        m_today, m_tomorrow = self.tg.sent
        self.assertNotIn("🚨", self.tg.messages[m_tomorrow])
        yesterday = self.tg.messages[m_today]
        self.now = datetime(2026, 11, 10, 6, 0, tzinfo=UTC)  # it goes on after midnight
        self.step(w, True, 5, self.tomorrow)
        self.assertIn("• 10.11 07:00 — 🚨 екстрені відключення", self.tg.messages[m_tomorrow])
        self.assertEqual(self.tg.messages[m_today], yesterday)

    def test_emergency_without_a_schedule_for_today_is_not_an_error(self):
        w = self.watcher()
        self.step(w, True, 14, self.tomorrow)
        self.assertNotIn("🚨", self.tg.messages[self.tg.sent[0]])

    def test_etag_is_saved_only_after_successful_apply(self):
        seen = []

        def handler(body):
            def respond(request):
                seen.append(request.headers.get("If-None-Match"))
                return dtek.httpx.Response(200, headers={"ETag": '"v1"'}, json=body)
            return respond

        w = self.watcher()
        with self.assertRaises(ValueError):
            self.poll(w, handler({"fact": {"data": {"not-a-timestamp": {}}}}))
        self.assertIsNone(w.etag)
        self.poll(w, handler(self.backup_doc(False)))  # fetched again without If-None-Match
        self.assertEqual(seen, [None, None])
        self.assertEqual(w.etag, '"v1"')
        self.assertEqual(self.watcher().etag, '"v1"')  # saved to the state file

    def test_etag_from_an_older_state_format_is_dropped(self):
        w = self.watcher()
        asyncio.run(w.apply(self.backup_doc(False)))
        w.etag = '"old"'
        w.save()
        self.assertEqual(self.watcher().etag, '"old"')
        path = Path(self.state)
        state = json.loads(path.read_text())
        del state["format"]  # as written by v1.4.3
        path.write_text(json.dumps(state))
        w2 = self.watcher()
        self.assertIsNone(w2.etag)
        self.assertEqual(w2.days[self.today.isoformat()].message_id, self.tg.sent[0])  # the rest is kept


if __name__ == "__main__":
    unittest.main()
