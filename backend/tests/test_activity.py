from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from god_dynasty.activity import LIVE_ACCRUAL_SETTING_KEY, ActivityScoringRules, ActivityService, VoiceParticipant
from god_dynasty.bot import CoreServicesAdapter
from god_dynasty.db import MIGRATIONS, Database
from god_dynasty.economy import EconomyService


class MutableClock:
    def __init__(self, current: datetime) -> None:
        self.current = current

    def __call__(self) -> datetime:
        return self.current


class ActivityServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.temp.name) / "activity.sqlite3")
        await self.database.initialize()
        self.clock = MutableClock(datetime(2026, 11, 17, 0, 5, tzinfo=UTC))
        self.service = ActivityService(
            self.database,
            text_cooldown_seconds=60,
            voice_minutes_per_point=15,
            clock=self.clock,
            afk_channel_id=999,
            waiting_channel_ids=frozenset({998}),
            interview_category_ids=frozenset({997}),
        )

    async def asyncTearDown(self) -> None:
        self.temp.cleanup()

    async def test_raw_text_counts_every_eligible_message_but_limits_points(self) -> None:
        start = datetime(2026, 11, 16, 7, 0, tzinfo=UTC)  # 10:00 Moscow
        accepted = []
        for index, seconds in enumerate((0, 60, 120)):
            accepted.append(
                await self.service.record_text_message(
                    event_id=f"u1-{index}",
                    user_id=1,
                    channel_id=10,
                    occurred_at=start + timedelta(seconds=seconds),
                    has_family_role=True,
                )
            )
        cooldown_rejected = await self.service.record_text_message(
            event_id="too-soon",
            user_id=1,
            channel_id=11,
            occurred_at=start + timedelta(seconds=150),
            has_family_role=True,
        )
        other = await self.service.record_text_message(
            event_id="u2",
            user_id=2,
            channel_id=10,
            occurred_at=start + timedelta(seconds=180),
            has_family_role=True,
        )
        ineligible = await self.service.record_text_message(
            event_id="guest",
            user_id=3,
            channel_id=10,
            occurred_at=start + timedelta(seconds=240),
            has_family_role=False,
        )

        self.assertEqual(accepted, [True, True, True])
        self.assertFalse(cooldown_rejected)
        self.assertTrue(other)
        self.assertFalse(ineligible)

        rows = await self.service.settle_day(date(2026, 11, 16))
        by_user = {row.user_id: row for row in rows}
        self.assertEqual(by_user[1].text_score, 1)
        self.assertEqual(by_user[1].text_messages, 4)
        self.assertEqual(by_user[2].text_score, 0)

    async def test_live_points_can_be_spent_and_nightly_settlement_pays_only_the_remainder(self) -> None:
        day = date(2026, 11, 16)
        start = datetime(2026, 11, 16, 18, 58, tzinfo=UTC)
        self.clock.current = start + timedelta(minutes=2)
        for user_id, date_offset in ((1, 0), (3, -2)):
            for minute in range(3):
                await self.service.record_text_message(
                    event_id=f"live-message:{user_id}:{minute}", user_id=user_id, channel_id=10,
                    occurred_at=start + timedelta(days=date_offset, minutes=minute), has_family_role=True,
                )
        self.assertEqual(await self.service.credit_live_activity(), 0)
        await self.database.execute(
            "INSERT INTO service_settings(setting_key,value_json,updated_by,updated_at) VALUES(?,?,?,?)",
            (LIVE_ACCRUAL_SETTING_KEY, '{"enabled":true}', 42, self.clock.current.isoformat()),
        )
        economy = EconomyService(self.database, clock=self.clock)

        with self.assertRaisesRegex(RuntimeError, "rollback fixture"):
            async with self.database.transaction() as connection:
                self.assertEqual(await self.service.credit_live_activity(user_id=1, connection=connection), 2)
                self.assertEqual(await economy.wallet_balance(1, connection=connection), 1)
                raise RuntimeError("rollback fixture")
        self.assertEqual(await economy.wallet_balance(1), 0)
        self.assertEqual(await self.database.fetchval("SELECT COUNT(*) FROM activity_live_credits"), 0)

        credited = await asyncio.gather(*(self.service.credit_live_activity() for _ in range(3)))
        self.assertEqual(sorted(credited), [0, 0, 2])
        self.assertEqual((await economy.points_balance(1), await economy.wallet_balance(1)), (1, 1))
        self.assertEqual((await economy.points_balance(3), await economy.wallet_balance(3)), (0, 0))
        async with self.database.read_transaction() as connection:
            scores = await self.service.open_ranking_scores(day, connection=connection)
        self.assertEqual([row for row in scores if row[0] == day.isoformat()], [(day.isoformat(), 1, 1)])

        await economy.put_shop_item(item_id="live-reward", name="Награда", price=1, stock=1)
        order = await economy.buy(1, "live-reward", eligible=True, idempotency_key="live-order", expected_unit_price=1)
        self.assertEqual((order.total_cost, await economy.wallet_balance(1)), (1, 0))
        self.assertEqual(await self.service.credit_live_activity(user_id=1), 0)
        for minute in range(3, 6):
            await self.service.record_text_message(
                event_id=f"live-message:1:{minute}", user_id=1, channel_id=10,
                occurred_at=start + timedelta(minutes=minute), has_family_role=True,
            )
        self.assertEqual(await self.service.credit_live_activity(user_id=1), 0)

        await self.database.execute(
            "UPDATE service_settings SET value_json=? WHERE setting_key=?", ('{"enabled":false}', LIVE_ACCRUAL_SETTING_KEY),
        )
        self.clock.current += timedelta(minutes=10)
        self.assertEqual(await self.service.credit_live_activity(user_id=1), 0)
        self.clock.current = datetime(2026, 11, 16, 21, 5, tzinfo=UTC)
        settled = await self.service.settle_day(day)
        self.assertEqual([(row.user_id, row.total_score) for row in settled], [(1, 2)])
        self.assertEqual(await self.service.settle_day(day), settled)
        self.assertEqual((await economy.points_balance(1), await economy.wallet_balance(1)), (2, 1))
        self.assertEqual(await economy.wallet_balance(3), 0)
        ranks = await self.service.rankings(period="all", as_of=day)
        self.assertEqual([(row.user_id, row.total_score) for row in ranks], [(1, 2)])

    async def test_live_voice_credit_clips_open_intervals_and_merges_overlap(self) -> None:
        start = datetime(2026, 11, 16, 18, 50, tzinfo=UTC)
        self.clock.current = start + timedelta(minutes=10)
        await self.database.execute(
            "INSERT INTO service_settings(setting_key,value_json,updated_by,updated_at) VALUES(?,?,?,?)",
            (LIVE_ACCRUAL_SETTING_KEY, '{"enabled":true}', 42, self.clock.current.isoformat()),
        )
        participants = (VoiceParticipant(1, True), VoiceParticipant(2, True))
        for event, delay in (("first-voice", 0), ("overlapping-voice", 3)):
            await self.service.record_voice_interval(
                interval_id=event, channel_id=50, category_id=None,
                started_at=start + timedelta(minutes=delay), ended_at=start + timedelta(minutes=30),
                participants=participants,
            )
        self.assertEqual(await self.service.credit_live_activity(), 0)
        self.clock.current += timedelta(minutes=5)
        self.assertEqual(await self.service.credit_live_activity(), 4)
        self.assertEqual(await self.service.credit_live_activity(), 0)
        economy = EconomyService(self.database)
        self.assertEqual((await economy.wallet_balance(1), await economy.wallet_balance(2)), (1, 1))

    async def test_live_awards_and_settlement_do_not_duplicate_across_local_midnight(self) -> None:
        day = date(2026, 11, 16)
        midnight = datetime(2026, 11, 16, 21, 0, tzinfo=UTC)
        self.clock.current = midnight - timedelta(minutes=1)
        await self.database.execute(
            "INSERT INTO service_settings(setting_key,value_json,updated_by,updated_at) VALUES(?,?,?,?)",
            (LIVE_ACCRUAL_SETTING_KEY, '{"enabled":true}', 42, self.clock.current.isoformat()),
        )
        for minute in (-3, -2, -1, 0, 1, 2):
            await self.service.record_text_message(
                event_id=f"rollover:{minute}", user_id=1, channel_id=10,
                occurred_at=midnight + timedelta(minutes=minute), has_family_role=True,
            )
        self.assertEqual(await self.service.credit_live_activity(user_id=1), 2)
        self.clock.current = midnight + timedelta(minutes=2)
        settled, credited, repeat = await asyncio.gather(
            self.service.settle_day(day), self.service.credit_live_activity(user_id=1),
            self.service.credit_live_activity(user_id=1),
        )
        self.assertEqual([(row.user_id, row.total_score) for row in settled], [(1, 1)])
        self.assertEqual(sorted((credited, repeat)), [0, 2])
        economy = EconomyService(self.database)
        self.assertEqual((await economy.points_balance(1), await economy.wallet_balance(1)), (2, 2))
        self.assertEqual(await self.service.settle_day(day), settled)

    async def test_checkout_spends_the_last_voice_interval_and_text_from_open_yesterday(self) -> None:
        yesterday = date(2026, 11, 16)
        midnight = datetime(2026, 11, 16, 21, 0, tzinfo=UTC)
        voice_checkpoint = midnight - timedelta(seconds=70)
        self.clock.current = midnight - timedelta(seconds=30)
        await self.database.execute(
            "INSERT INTO service_settings(setting_key,value_json,updated_by,updated_at) VALUES(?,?,?,?)",
            (LIVE_ACCRUAL_SETTING_KEY, '{"enabled":true}', 42, self.clock.current.isoformat()),
        )
        participants = (VoiceParticipant(1, True), VoiceParticipant(2, True))
        await self.service.record_voice_interval(
            interval_id="voice-before-midnight", channel_id=50, category_id=None,
            started_at=voice_checkpoint - timedelta(minutes=14), ended_at=voice_checkpoint,
            participants=participants,
        )
        for minute in (-3, -2):
            await self.service.record_text_message(
                event_id=f"late-text:{minute}", user_id=1, channel_id=10,
                occurred_at=midnight + timedelta(minutes=minute), has_family_role=True,
            )
        self.assertEqual(await self.service.credit_live_activity(), 0)
        economy = EconomyService(self.database, clock=self.clock)
        await economy.put_shop_item(item_id="midnight-reward", name="Награда", price=2, stock=1)
        services = CoreServicesAdapter(
            activity=self.service, economy=economy, raffle=None, applications=None, outbox=None, database=self.database,
        )

        self.clock.current = midnight + timedelta(seconds=10)
        await self.service.record_voice_interval(
            interval_id="voice-crossing-midnight", channel_id=50, category_id=None,
            started_at=voice_checkpoint, ended_at=self.clock.current, participants=participants,
        )
        await self.service.record_text_message(
            event_id="late-text:-1", user_id=1, channel_id=10,
            occurred_at=midnight - timedelta(minutes=1), has_family_role=True,
        )
        purchase = {
            "eligible": True, "idempotency_key": "midnight-checkout", "expected_unit_price": 2,
        }
        order = await services.place_order(1, "midnight-reward", 1, **purchase)
        repeated = await services.place_order(1, "midnight-reward", 1, **purchase)
        self.assertEqual((order.order_id, order.total_cost), (repeated.order_id, 2))
        self.assertEqual((await economy.points_balance(1), await economy.wallet_balance(1)), (2, 0))
        self.assertEqual(await self.service.credit_live_activity(), 2)
        self.assertEqual((await economy.points_balance(2), await economy.wallet_balance(2)), (1, 1))

        self.clock.current = midnight + timedelta(minutes=5)
        settled = await self.service.settle_day(yesterday, scheduled=True)
        self.assertEqual(
            [(row.user_id, row.text_score, row.voice_score) for row in settled],
            [(1, 1, 1), (2, 0, 1)],
        )
        self.assertEqual(await self.service.settle_day(yesterday, scheduled=True), settled)
        self.assertEqual(await self.service.credit_live_activity(), 0)
        self.assertEqual((await economy.points_balance(1), await economy.wallet_balance(1)), (2, 0))
        self.assertEqual((await economy.points_balance(2), await economy.wallet_balance(2)), (1, 1))

    async def test_midnight_live_credit_preserves_a_reset_after_the_open_day(self) -> None:
        midnight = datetime(2026, 11, 16, 21, 0, tzinfo=UTC)
        self.clock.current = midnight - timedelta(seconds=30)
        await self.database.execute(
            "INSERT INTO service_settings(setting_key,value_json,updated_by,updated_at) VALUES(?,?,?,?)",
            (LIVE_ACCRUAL_SETTING_KEY, '{"enabled":true}', 42, self.clock.current.isoformat()),
        )
        economy = EconomyService(self.database, clock=self.clock)
        for adjust in (economy.adjust_points, economy.adjust_wallet):
            await adjust(1, 1, reason="Fixture", reference_type="staff_adjustment", idempotency_key="opening-credit")
        for minute in (-3, -2):
            await self.service.record_text_message(
                event_id=f"reset-text:{minute}", user_id=1, channel_id=10,
                occurred_at=midnight + timedelta(minutes=minute), has_family_role=True,
            )

        self.clock.current = midnight + timedelta(seconds=1)
        for adjust in (economy.adjust_points, economy.adjust_wallet):
            await adjust(1, -1, reason="Reset", reference_type="staff_reset", idempotency_key="midnight-reset")
        await self.service.record_text_message(
            event_id="reset-text:-1", user_id=1, channel_id=10,
            occurred_at=midnight - timedelta(minutes=1), has_family_role=True,
        )
        self.assertEqual(await self.service.credit_live_activity(user_id=1), 0)
        self.assertEqual((await economy.points_balance(1), await economy.wallet_balance(1)), (0, 0))

    async def test_scheduled_closure_recovers_an_observed_day_and_nets_live_credits(self) -> None:
        day = date(2026, 11, 16)
        start = datetime(2026, 11, 16, 18, 50, tzinfo=UTC)
        self.clock.current = start + timedelta(minutes=2)
        await self.database.execute(
            "INSERT INTO service_settings(setting_key,value_json,updated_by,updated_at) VALUES(?,?,?,?)",
            (LIVE_ACCRUAL_SETTING_KEY, '{"enabled":true}', 42, self.clock.current.isoformat()),
        )
        for minute in range(6):
            await self.service.record_text_message(
                event_id=f"outage-message:{minute}", user_id=1, channel_id=10,
                occurred_at=start + timedelta(minutes=minute), has_family_role=True,
            )
        self.assertEqual(await self.service.credit_live_activity(user_id=1), 2)
        with self.assertRaises(ValueError):
            await self.service.settle_day(day, scheduled=True)

        self.clock.current += timedelta(days=3)
        restarted = ActivityService(self.database, clock=self.clock)
        self.assertEqual(await restarted.pending_closure_date(day), day)
        self.assertIsNone(await restarted.pending_closure_date(day - timedelta(days=1)))
        with self.assertRaises(ValueError):
            await restarted.settle_day(day)
        with self.assertRaises(ValueError):
            await restarted.settle_day(day + timedelta(days=1), scheduled=True)

        async with self.database.read_transaction() as connection:
            as_of = restarted.local_date()
            self.assertEqual(await restarted.open_ranking_scores(as_of, connection=connection), [
                (day.isoformat(), 1, 2),
            ])
            self.assertEqual(await restarted.open_ranking_scores(
                as_of, connection=connection, since=day + timedelta(days=1),
            ), [])

        settled = await restarted.settle_day(day, scheduled=True)
        self.assertEqual([(row.user_id, row.total_score) for row in settled], [(1, 2)])
        self.assertEqual(await restarted.settle_day(day, scheduled=True), settled)
        self.assertEqual(await restarted.pending_closure_date(day), day)
        async with self.database.read_transaction() as connection:
            self.assertEqual(await restarted.open_ranking_scores(as_of, connection=connection), [])
        economy = EconomyService(self.database)
        self.assertEqual((await economy.points_balance(1), await economy.wallet_balance(1)), (2, 2))

    async def test_voice_marks_every_open_local_day_and_late_text_does_not_reopen_it(self) -> None:
        first_day = date(2026, 11, 16)
        start = datetime(2026, 11, 16, 20, 45, tzinfo=UTC)
        end = datetime(2026, 11, 18, 21, 0, tzinfo=UTC)
        participants = (VoiceParticipant(1, True), VoiceParticipant(2, True))
        await self.service.settle_day(first_day)

        self.assertEqual(await self.service.record_voice_interval(
            interval_id="ignored-voice", channel_id=999, category_id=None,
            started_at=start, ended_at=end, participants=participants,
        ), 0)
        self.assertIsNone(await self.service.pending_closure_date(first_day + timedelta(days=3)))
        self.assertEqual(await self.service.record_voice_interval(
            interval_id="eligible-voice", channel_id=50, category_id=None,
            started_at=start, ended_at=end, participants=participants,
        ), 2)
        await self.service.record_text_message(
            event_id="late-text", user_id=1, channel_id=10, occurred_at=start, has_family_role=True,
        )
        rows = await self.database.fetchall("SELECT activity_date FROM activity_pending_closures ORDER BY activity_date")
        self.assertEqual([row["activity_date"] for row in rows], ["2026-11-17", "2026-11-18"])

    async def test_scheduled_closure_tracks_missing_digest_for_already_closed_day(self) -> None:
        day = date(2026, 11, 16)
        self.assertEqual(await self.service.settle_day(day), [])
        self.assertIsNone(await self.service.pending_closure_date(day))
        self.assertEqual(await self.service.settle_day(day, scheduled=True), [])
        self.clock.current += timedelta(days=3)
        self.assertEqual(await self.service.pending_closure_date(day), day)
        self.assertEqual(await self.service.settle_day(day, scheduled=True), [])
        await self.database.execute(
            "DELETE FROM activity_pending_closures WHERE activity_date = ?", (day.isoformat(),),
        )
        self.assertEqual(await self.service.settle_day(day, scheduled=True), [])
        self.assertIsNone(await self.service.pending_closure_date(day))

    async def test_pending_closure_upgrade_seeds_only_unsettled_live_credit_days(self) -> None:
        legacy = Database(Path(self.temp.name) / "legacy.sqlite3")
        with patch("god_dynasty.db.MIGRATIONS", tuple(item for item in MIGRATIONS if item[0] <= 58)):
            await legacy.initialize()
        timestamp = "2026-11-16T18:00:00Z"
        await legacy.execute(
            """INSERT INTO activity_live_credits VALUES
                ('2026-11-15','score',1,0,1,?),
                ('2026-11-16','score',1,0,1,?),
                ('2026-11-16','wallet',1,0,1,?)""",
            (timestamp, timestamp, timestamp),
        )
        await legacy.execute("INSERT INTO activity_settlements VALUES ('2026-11-15',?)", (timestamp,))
        await legacy.execute(
            """INSERT INTO text_activity_events
                (event_id,user_id,channel_id,occurred_at,activity_date,window_start,created_at)
                VALUES ('legacy-text',1,10,1,'2026-11-14',0,?)""",
            (timestamp,),
        )
        await legacy.initialize()
        rows = await legacy.fetchall("SELECT activity_date FROM activity_pending_closures")
        self.assertEqual([row["activity_date"] for row in rows], ["2026-11-16"])

    async def test_partial_day_preview_preserves_cutoff_after_settlement(self) -> None:
        day = date(2026, 11, 17)
        midnight = datetime(2026, 11, 16, 21, 0, tzinfo=UTC)
        cutoff = midnight + timedelta(minutes=25)
        for minute in (-5, 0, 5, 15, 25, 30):
            await self.service.record_text_message(
                event_id=f"preview-text-{minute}", user_id=1, channel_id=10,
                occurred_at=midnight + timedelta(minutes=minute), has_family_role=True,
            )
        await self.service.record_text_message(
            event_id="later-participant", user_id=3, channel_id=10,
            occurred_at=cutoff + timedelta(minutes=1), has_family_role=True,
        )
        for index, (start, end) in enumerate(((-10, 27), (15, 30), (30, 40))):
            await self.service.record_voice_interval(
                interval_id=f"preview-voice-{index}", channel_id=50, category_id=None,
                started_at=midnight + timedelta(minutes=start), ended_at=midnight + timedelta(minutes=end),
                participants=(VoiceParticipant(1, True), VoiceParticipant(2, True)),
            )

        partial = await self.service.preview_day(day, observed_until=cutoff)
        by_user = {row.user_id: row for row in partial}
        self.assertEqual(set(by_user), {1, 2})
        self.assertEqual((by_user[1].text_messages, by_user[1].text_score), (3, 1))
        self.assertEqual((by_user[1].voice_seconds, by_user[1].voice_score), (1500, 1))
        self.assertEqual((by_user[2].voice_seconds, by_user[2].voice_score), (1500, 1))

        self.clock.current += timedelta(days=1)
        settled = await self.service.settle_day(day)
        full = {row.user_id: row for row in settled}
        self.assertEqual((full[1].text_messages, full[1].voice_seconds), (5, 2400))
        self.assertEqual(await self.service.preview_day(day), settled)
        self.assertEqual(await self.service.preview_day(day, observed_until=cutoff), partial)
        self.assertEqual(await self.service.preview_day(day, observed_until=cutoff, user_id=1), [by_user[1]])
        self.assertEqual(await self.service.preview_day(day, observed_until=midnight), [])

    async def test_voice_requires_two_unmuted_family_humans_and_excludes_channels(self) -> None:
        start = datetime(2026, 11, 16, 8, 0, tzinfo=UTC)
        active = (
            VoiceParticipant(1, has_family_role=True),
            VoiceParticipant(2, has_family_role=True),
            VoiceParticipant(3, has_family_role=True, self_muted=True),
            VoiceParticipant(4, has_family_role=False),
        )
        inserted = await self.service.record_voice_interval(
            interval_id="normal",
            channel_id=50,
            category_id=5,
            started_at=start,
            ended_at=start + timedelta(minutes=30),
            participants=active,
        )
        afk = await self.service.record_voice_interval(
            interval_id="afk",
            channel_id=999,
            category_id=5,
            started_at=start,
            ended_at=start + timedelta(hours=2),
            participants=active,
        )
        solo = await self.service.record_voice_interval(
            interval_id="solo",
            channel_id=51,
            category_id=5,
            started_at=start,
            ended_at=start + timedelta(hours=2),
            participants=(VoiceParticipant(1, has_family_role=True),),
        )
        interview = await self.service.record_voice_interval(
            interval_id="interview",
            channel_id=52,
            category_id=997,
            started_at=start,
            ended_at=start + timedelta(hours=2),
            participants=active,
        )
        self.assertEqual(inserted, 2)
        self.assertEqual((afk, solo, interview), (0, 0, 0))

        rows = await self.service.settle_day(date(2026, 11, 16))
        by_user = {row.user_id: row for row in rows}
        self.assertEqual(by_user[1].voice_seconds, 1800)
        self.assertEqual(by_user[1].voice_score, 2)
        self.assertEqual(by_user[2].voice_score, 2)
        self.assertNotIn(3, by_user)
        self.assertNotIn(4, by_user)

    async def test_caps_and_settlement_are_idempotent(self) -> None:
        start = datetime(2026, 11, 16, 0, 0, tzinfo=UTC)
        humans = (
            VoiceParticipant(1, has_family_role=True),
            VoiceParticipant(2, has_family_role=True),
        )
        await self.service.record_voice_interval(
            interval_id="long",
            channel_id=50,
            category_id=None,
            started_at=start,
            ended_at=start + timedelta(hours=12),
            participants=humans,
        )
        first = await self.service.settle_day(date(2026, 11, 16))
        self.assertEqual({row.voice_score for row in first}, {10})
        ledger_before = await self.database.fetchval("SELECT COUNT(*) FROM points_ledger")
        wallet_before = await self.database.fetchval("SELECT COUNT(*) FROM wallet_ledger")

        await self.service.record_voice_interval(
            interval_id="late",
            channel_id=50,
            category_id=None,
            started_at=start + timedelta(hours=12),
            ended_at=start + timedelta(hours=13),
            participants=humans,
        )
        second = await self.service.settle_day(date(2026, 11, 16))
        ledger_after = await self.database.fetchval("SELECT COUNT(*) FROM points_ledger")
        wallet_after = await self.database.fetchval("SELECT COUNT(*) FROM wallet_ledger")
        self.assertEqual(first, second)
        self.assertEqual(ledger_before, ledger_after)
        self.assertEqual(wallet_before, wallet_after)
        self.assertEqual(ledger_before, wallet_before)

        with self.assertRaises(ValueError):
            await self.service.settle_day(date(2026, 11, 15))

    async def test_text_and_voice_caps_add_in_preview_and_both_ledgers(self) -> None:
        day = date(2026, 11, 16)
        start = datetime(2026, 11, 16, 7, 0, tzinfo=UTC)
        for user_id, message_count in ((1, 30), (2, 10)):
            for index in range(message_count):
                self.assertTrue(await self.service.record_text_message(
                    event_id=f"{user_id}-message-{index}",
                    user_id=user_id,
                    channel_id=10,
                    occurred_at=start + timedelta(minutes=index),
                    has_family_role=True,
                ))
        await self.service.record_voice_interval(
            interval_id="full-voice-credit",
            channel_id=50,
            category_id=None,
            started_at=start,
            ended_at=start + timedelta(minutes=150),
            participants=(VoiceParticipant(1, True), VoiceParticipant(2, True)),
        )

        capped, ten_messages = await self.service.preview_day(day)
        self.assertEqual((capped.text_score, capped.voice_score, capped.total_score), (10, 10, 20))
        self.assertEqual(
            (ten_messages.text_messages, ten_messages.text_score, ten_messages.voice_score, ten_messages.total_score),
            (10, 3, 10, 13),
        )
        self.assertEqual(await self.database.fetchval("SELECT COUNT(*) FROM points_ledger"), 0)
        self.assertEqual(await self.database.fetchval("SELECT COUNT(*) FROM wallet_ledger"), 0)

        first = await self.service.settle_day(day)
        self.assertEqual(await self.service.settle_day(day), first)
        self.assertEqual([row.total_score for row in first], [20, 13])
        for table in ("points_ledger", "wallet_ledger"):
            ledger = await self.database.fetchall(
                f"SELECT user_id, amount FROM {table} WHERE reason='daily_activity' AND reference_id=? ORDER BY user_id",
                (day.isoformat(),),
            )
            self.assertEqual([tuple(row) for row in ledger], [(1, 20), (2, 13)])

    async def test_overlapping_voice_intervals_are_counted_only_once(self) -> None:
        start = datetime(2026, 11, 16, 7, 0, tzinfo=UTC)
        humans = (
            VoiceParticipant(1, has_family_role=True),
            VoiceParticipant(2, has_family_role=True),
        )
        await self.service.record_voice_interval(
            interval_id="before-restart",
            channel_id=50,
            category_id=None,
            started_at=start,
            ended_at=start + timedelta(minutes=15),
            participants=humans,
        )
        await self.service.record_voice_interval(
            interval_id="after-reconcile",
            channel_id=50,
            category_id=None,
            started_at=start + timedelta(minutes=10),
            ended_at=start + timedelta(minutes=25),
            participants=humans,
        )
        rows = await self.service.settle_day(date(2026, 11, 16))
        self.assertEqual({row.voice_seconds for row in rows}, {25 * 60})
        self.assertEqual({row.voice_score for row in rows}, {1})

    async def test_message_batches_cross_old_windows_and_score_caps_do_not_hide_counts(self) -> None:
        boundary = datetime(2026, 11, 16, 7, 14, tzinfo=UTC)
        for index, seconds in enumerate((0, 60, 120)):
            await self.service.record_text_message(
                event_id=f"boundary-u1-{index}",
                user_id=1,
                channel_id=10,
                occurred_at=boundary + timedelta(seconds=seconds),
                has_family_role=True,
            )
        await self.service.record_text_message(
            event_id="boundary-u2",
            user_id=2,
            channel_id=10,
            occurred_at=boundary + timedelta(seconds=180),
            has_family_role=True,
        )
        base = datetime(2026, 11, 16, 8, 0, tzinfo=UTC)
        for window in range(11):
            window_start = base + timedelta(minutes=15 * window)
            for index, seconds in enumerate((0, 60, 120)):
                await self.service.record_text_message(
                    event_id=f"cap-u1-{window}-{index}",
                    user_id=1,
                    channel_id=20,
                    occurred_at=window_start + timedelta(seconds=seconds),
                    has_family_role=True,
                )
            await self.service.record_text_message(
                event_id=f"cap-u2-{window}",
                user_id=2,
                channel_id=20,
                occurred_at=window_start + timedelta(seconds=180),
                has_family_role=True,
            )
        rows = await self.service.settle_day(date(2026, 11, 16))
        by_user = {row.user_id: row for row in rows}
        self.assertEqual(by_user[1].text_score, 10)
        self.assertEqual(by_user[2].text_score, 4)
        self.assertEqual(by_user[1].text_messages, 36)

    async def test_scheduled_rules_drive_read_only_preview_and_settlement(self) -> None:
        self.clock.current = datetime(2026, 11, 15, 12, tzinfo=UTC)
        old_day = date(2026, 11, 15)
        next_day = date(2026, 11, 16)
        rules = ActivityScoringRules(
            text_messages_per_award=2,
            text_points_per_award=3,
            text_daily_cap=5,
            voice_minutes_per_award=20,
            voice_points_per_award=4,
            voice_daily_cap=7,
        )
        async with self.database.transaction() as connection:
            self.assertEqual(
                await self.service.schedule_scoring_rules(
                    rules, actor_user_id=1, connection=connection
                ),
                next_day,
            )
            self.assertEqual(
                await self.service.scoring_rules_for(old_day, connection=connection),
                (ActivityScoringRules(), None),
            )
        start = datetime(2026, 11, 16, 7, tzinfo=UTC)
        self.clock.current = start + timedelta(hours=2)
        for offset in (0, 30, 60, 120, 180):
            payload = dict(
                event_id=f"config-event-{offset}",
                user_id=1,
                channel_id=50,
                occurred_at=start + timedelta(seconds=offset),
                has_family_role=True,
            )
            await self.service.record_text_message(**payload)
            self.assertFalse(await self.service.record_text_message(**payload))
        await self.service.record_voice_interval(
            interval_id="configured",
            channel_id=50,
            category_id=None,
            started_at=start,
            ended_at=start + timedelta(hours=1),
            participants=[VoiceParticipant(1, True), VoiceParticipant(2, True)],
        )
        preview, = await self.service.preview_day(next_day, user_id=1)
        self.assertEqual((preview.text_messages, preview.voice_seconds), (5, 3600))
        self.assertEqual((preview.text_score, preview.voice_score, preview.total_score), (5, 7, 12))
        self.assertEqual(await self.database.fetchval("SELECT COUNT(*) FROM points_ledger"), 0)
        self.assertEqual(await self.database.fetchval("SELECT COUNT(*) FROM wallet_ledger"), 0)
        self.clock.current = datetime(2026, 11, 17, 0, 5, tzinfo=UTC)
        settled = await self.service.settle_day(next_day)
        self.assertEqual(settled[0].total_score, preview.total_score)
        self.assertEqual(await self.service.preview_day(next_day, user_id=1), settled[:1])

    async def test_voice_interval_is_split_at_moscow_midnight(self) -> None:
        humans = (
            VoiceParticipant(1, has_family_role=True),
            VoiceParticipant(2, has_family_role=True),
        )
        await self.service.record_voice_interval(
            interval_id="midnight",
            channel_id=50,
            category_id=None,
            started_at=datetime(2026, 11, 16, 20, 50, tzinfo=UTC),
            ended_at=datetime(2026, 11, 16, 21, 10, tzinfo=UTC),
            participants=humans,
        )
        first = await self.service.settle_day(date(2026, 11, 16))
        self.assertEqual({row.voice_seconds for row in first}, {10 * 60})
        self.clock.current = datetime(2026, 11, 18, 0, 5, tzinfo=UTC)
        second = await self.service.settle_day(date(2026, 11, 17))
        self.assertEqual({row.voice_seconds for row in second}, {10 * 60})


if __name__ == "__main__":
    unittest.main()
