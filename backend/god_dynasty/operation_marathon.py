"""Attach observed Discord marathon posts to private operation submissions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

from .db import Database
from .security import PersonalDataCipher


@dataclass(frozen=True, slots=True)
class OperationMarathonScan:
    operation_id: str
    starts_at: int
    ends_at: int
    cursor_snowflake: int
    covered_until: int


class OperationMarathon:
    def __init__(self, database: Database, guild_id: int, channel_id: int, cipher: PersonalDataCipher) -> None:
        self.database = database
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.cipher = cipher

    async def record(self, operation_id: str, *, user_id: int, message_id: int, posted_at: datetime) -> bool:
        """Record an authenticated post at its original time, including on catch-up."""
        if posted_at.utcoffset() is None:
            raise ValueError("A marathon post requires a timezone-aware timestamp")
        if any(type(value) is not int or not 0 < value < 2**63 for value in (user_id, message_id)):
            raise ValueError("Invalid Discord marathon post or author ID")
        posted_at = posted_at.astimezone(UTC)
        timestamp_seconds = int(posted_at.timestamp())
        timestamp = posted_at.isoformat()

        async with self.database.transaction() as connection:
            async with connection.execute("""
                SELECT title FROM family_operations
                WHERE id=? AND marathon_evidence_enabled=1 AND state='published' AND starts_at<=? AND ends_at>?
                """, (operation_id, timestamp_seconds, timestamp_seconds)) as cursor:
                operation = await cursor.fetchone()
            if operation is None:
                return False
            async with connection.execute("""
                SELECT user_id,guild_id,channel_id,posted_at FROM family_operation_marathon_posts
                WHERE operation_id=? AND message_id=?
                """, (operation_id, message_id)) as cursor:
                previous = await cursor.fetchone()
            if previous is not None:
                if tuple(previous) != (user_id, self.guild_id, self.channel_id, timestamp_seconds):
                    raise ValueError("Marathon post does not match its stored origin")
                return False

            async with connection.execute("""
                SELECT t.ticket_id,t.guild_id,t.author_user_id,t.application_id,f.ticket_id AS feedback_ticket_id
                FROM family_operation_submissions s
                JOIN support_tickets t ON t.ticket_id=s.ticket_id
                LEFT JOIN support_feedback f ON f.ticket_id=t.ticket_id
                WHERE s.operation_id=? AND s.user_id=?
                """, (operation_id, user_id)) as cursor:
                submission = await cursor.fetchone()
            if submission is None:
                ticket_id = str(uuid4())
                details = self.cipher.encrypt_mapping({
                    "title": operation["title"], "expected_static_id": None, "proposed_static_id": None,
                })
                await connection.execute("""
                    INSERT INTO support_tickets (ticket_id,guild_id,author_user_id,category,status,encrypted_details,
                                                 created_at,updated_at,version)
                    VALUES(?,?,?,'other','new',?,?,?,1)
                    """, (ticket_id, self.guild_id, user_id, details, timestamp, timestamp))
                await connection.execute("INSERT INTO support_feedback(ticket_id) VALUES(?)", (ticket_id,))
                await connection.execute("""
                    INSERT INTO family_operation_submissions (operation_id,user_id,ticket_id,submitted_at)
                    VALUES(?,?,?,?)
                    """, (operation_id, user_id, ticket_id, timestamp_seconds))
            else:
                if (submission["guild_id"] != self.guild_id or submission["author_user_id"] != user_id
                        or submission["application_id"] is not None or submission["feedback_ticket_id"] is None):
                    raise ValueError("Marathon post submission does not belong to its author")
                ticket_id = submission["ticket_id"]

            url = f"https://discord.com/channels/{self.guild_id}/{self.channel_id}/{message_id}"
            content = self.cipher.encrypt_mapping({"body": f"Публикация участника в канале «Марафон».\n{url}"})
            async with connection.execute("""
                INSERT INTO support_messages (ticket_id,author_user_id,side,kind,encrypted_body,created_at)
                VALUES(?,?,'system','operation_marathon',?,?)
                """, (ticket_id, user_id, content, timestamp)) as cursor:
                support_message_id = cursor.lastrowid
            await connection.execute("""
                INSERT INTO family_operation_marathon_posts
                    (operation_id,guild_id,channel_id,user_id,message_id,posted_at,support_message_id)
                VALUES(?,?,?,?,?,?,?)
                """, (operation_id, self.guild_id, self.channel_id, user_id, message_id, timestamp_seconds, support_message_id))
        return True

    async def pending_scans(self) -> list[OperationMarathonScan]:
        async with self.database.read_transaction() as connection:
            rows = await connection.execute_fetchall("""
                SELECT o.id AS operation_id,o.starts_at,o.ends_at,coalesce(s.cursor_snowflake,0) AS cursor_snowflake,
                       coalesce(s.covered_until,0) AS covered_until
                FROM family_operations o
                LEFT JOIN family_operation_marathon_scans s
                    ON s.operation_id=o.id AND s.guild_id=? AND s.channel_id=?
                WHERE o.state='published' AND o.marathon_evidence_enabled=1 AND coalesce(s.covered_until,0)<o.ends_at
                ORDER BY o.starts_at,o.id
                """, (self.guild_id, self.channel_id))
        return [OperationMarathonScan(**dict(row)) for row in rows]

    async def advance_scan(
        self, operation_id: str, *, previous_cursor: int, cursor_snowflake: int, covered_until: int | None,
    ) -> bool:
        """Advance only the current scan generation, never skipping a failed page."""
        if not 0 <= previous_cursor <= cursor_snowflake < 2**63:
            raise ValueError("Invalid marathon scan cursor")
        async with self.database.transaction() as connection:
            async with connection.execute("""
                SELECT o.starts_at,o.ends_at,coalesce(s.cursor_snowflake,0) AS cursor_snowflake,
                       coalesce(s.covered_until,0) AS covered_until
                FROM family_operations o
                LEFT JOIN family_operation_marathon_scans s
                    ON s.operation_id=o.id AND s.guild_id=? AND s.channel_id=?
                WHERE o.id=? AND o.state='published' AND o.marathon_evidence_enabled=1
                """, (self.guild_id, self.channel_id, operation_id)) as cursor:
                scan = await cursor.fetchone()
            if scan is None or scan["cursor_snowflake"] != previous_cursor or scan["covered_until"] >= scan["ends_at"]:
                return False
            previous_coverage = scan["covered_until"]
            if covered_until is None:
                covered_until = previous_coverage
            elif not max(scan["starts_at"], previous_coverage) <= covered_until <= scan["ends_at"]:
                return False
            if cursor_snowflake == previous_cursor and covered_until == previous_coverage:
                return False
            await connection.execute("""
                INSERT INTO family_operation_marathon_scans
                    (operation_id,guild_id,channel_id,cursor_snowflake,covered_until)
                VALUES(?,?,?,?,?)
                ON CONFLICT(operation_id,guild_id,channel_id) DO UPDATE SET
                    cursor_snowflake=excluded.cursor_snowflake,covered_until=excluded.covered_until
                """, (operation_id, self.guild_id, self.channel_id, cursor_snowflake, covered_until))
        return True
