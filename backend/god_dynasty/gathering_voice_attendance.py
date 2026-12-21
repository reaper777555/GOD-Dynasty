"""Persist bounded attendance evidence from confirmed Discord voice snapshots."""

import aiosqlite


VOICE_ATTENDANCE_WINDOW = 15 * 60
VOICE_ATTENDANCE_MINIMUM = 5 * 60
VOICE_OBSERVATION_MAX_GAP = 20

GATHERING_VOICE_ATTENDANCE_SCHEMA = """
    CREATE VIEW family_gathering_voice_routing AS
        SELECT g.*,p.revision AS publication_revision,p.delivered_revision,p.discord_message_id,
               COALESCE(route.version,0) AS routing_revision,route.created_at AS routing_changed_at
        FROM family_gatherings g JOIN family_gathering_publications p ON p.gathering_id=g.id
        LEFT JOIN family_gathering_changes route ON route.gathering_id=g.id AND route.version=(
            SELECT max(c.version) FROM family_gathering_changes c WHERE c.gathering_id=g.id
              AND (c.action='create' OR json_type(c.detail_json,'$.schedule.starts_at') IS NOT NULL
                                    OR json_type(c.detail_json,'$.schedule.voice_channel_id') IS NOT NULL)
        )
        WHERE p.discord_message_id IS NOT NULL AND g.voice_channel_id IS NOT NULL;
    CREATE TABLE family_gathering_published_voice_routes (
        gathering_id TEXT NOT NULL REFERENCES family_gatherings(id) ON DELETE CASCADE,
        starts_at TEXT NOT NULL,
        channel_id TEXT NOT NULL,
        routing_revision INTEGER NOT NULL,
        published_at INTEGER NOT NULL,
        PRIMARY KEY (gathering_id, starts_at, channel_id, routing_revision)
    ) WITHOUT ROWID;
    CREATE TABLE family_gathering_voice_attendance (
        gathering_id TEXT NOT NULL REFERENCES family_gatherings(id) ON DELETE CASCADE,
        starts_at TEXT NOT NULL,
        channel_id TEXT NOT NULL,
        routing_revision INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        observer_id TEXT NOT NULL,
        observed_at INTEGER NOT NULL,
        seconds INTEGER NOT NULL CHECK (seconds BETWEEN 0 AND 300),
        PRIMARY KEY (gathering_id, starts_at, channel_id, routing_revision, user_id)
    ) WITHOUT ROWID;
"""

GATHERING_ANY_VOICE_SCHEMA = f"""
    DROP VIEW family_gathering_voice_routing;
    CREATE VIEW family_gathering_voice_routing AS
        SELECT g.*,p.revision AS publication_revision,p.delivered_revision,p.discord_message_id,
               COALESCE(route.version,0) AS routing_revision,route.created_at AS routing_changed_at
        FROM family_gatherings g JOIN family_gathering_publications p ON p.gathering_id=g.id
        LEFT JOIN family_gathering_changes route ON route.gathering_id=g.id AND route.version=(
            SELECT max(c.version) FROM family_gathering_changes c WHERE c.gathering_id=g.id
              AND (c.action='create' OR json_type(c.detail_json,'$.schedule.starts_at') IS NOT NULL
                                    OR json_type(c.detail_json,'$.schedule.voice_channel_id') IS NOT NULL)
        )
        WHERE p.discord_message_id IS NOT NULL;
    CREATE VIEW family_gathering_operation_voice_windows AS
        WITH routed AS (
            SELECT g.id,g.guild_id,g.status,g.starts_at,g.saved_at,g.routing_revision,g.publication_revision,
                   g.delivered_revision,COALESCE(g.voice_channel_id,'') AS route_channel_id,
                   unixepoch(g.starts_at) AS scheduled_at,g.routing_changed_at,r.published_at,
                   (CAST(g.discord_message_id AS INTEGER)>>22)+1420070400000 AS original_message_ms
            FROM family_gathering_voice_routing g
            LEFT JOIN family_gathering_published_voice_routes r
              ON r.gathering_id=g.id AND r.starts_at=g.starts_at AND r.routing_revision=g.routing_revision
             AND r.channel_id=COALESCE(g.voice_channel_id,'')
            WHERE g.template_key IS NOT 'capture' AND g.template_activity IS NULL
        ), announced AS (
            SELECT *,max(scheduled_at,COALESCE(published_at,
                CASE WHEN original_message_ms>1420070400000 AND (
                    routing_changed_at IS NULL
                    OR round((julianday(routing_changed_at)-2440587.5)*86400000)<=original_message_ms
                ) THEN (original_message_ms+999)/1000 END)) AS voice_started_at
            FROM routed
        ), ordered AS (
            SELECT *,lead(voice_started_at) OVER (
                PARTITION BY guild_id ORDER BY voice_started_at,scheduled_at,id
            ) AS next_start
            FROM announced WHERE voice_started_at<scheduled_at+{VOICE_ATTENDANCE_WINDOW}
        )
        SELECT *,min(scheduled_at+{VOICE_ATTENDANCE_WINDOW},
                     COALESCE(unixepoch(saved_at),scheduled_at+{VOICE_ATTENDANCE_WINDOW}),
                     COALESCE(next_start,scheduled_at+{VOICE_ATTENDANCE_WINDOW})) AS voice_ended_at
        FROM ordered;
    ALTER TABLE family_gathering_voice_attendance ADD COLUMN observed_intervals_json TEXT
        CHECK (observed_intervals_json IS NULL OR json_type(observed_intervals_json)='array');
"""


async def record_published_gathering_voice_route(
    connection: aiosqlite.Connection, *, gathering_id: str, publication_revision: int, published_at: int,
) -> None:
    """Only store a routing receipt for the exact revision Discord confirmed."""
    await connection.execute(
        """INSERT OR IGNORE INTO family_gathering_published_voice_routes
           SELECT id,starts_at,COALESCE(voice_channel_id,''),routing_revision,:published
           FROM family_gathering_voice_routing WHERE id=:event AND starts_at IS NOT NULL
             AND publication_revision=:revision AND delivered_revision=:revision""",
        {"event": gathering_id, "revision": publication_revision, "published": published_at},
    )


async def record_gathering_voice_observation(
    connection: aiosqlite.Connection, *, guild_id: int, users_json: str,
    observed_at: int, previous_at: int | None, observer_id: str,
) -> None:
    """Accumulate consecutive observations across the verified family voice snapshot."""
    await connection.execute(
        """
        WITH active AS (
            SELECT g.id,g.starts_at,g.route_channel_id,g.routing_revision
            FROM family_gathering_operation_voice_windows g
            WHERE g.guild_id=:guild AND g.status='active' AND g.publication_revision=g.delivered_revision
              AND g.voice_started_at<=:now AND :now<=g.voice_ended_at AND g.voice_started_at<g.voice_ended_at
              AND EXISTS (
                  SELECT 1 FROM family_operations o WHERE o.state='published'
                    AND g.scheduled_at>=o.starts_at AND :now<=o.ends_at
              )
            ORDER BY g.voice_started_at DESC,g.scheduled_at DESC,g.id DESC LIMIT 1
        )
        INSERT INTO family_gathering_voice_attendance
            (gathering_id,starts_at,channel_id,routing_revision,user_id,observer_id,observed_at,seconds,observed_intervals_json)
        SELECT event.id,event.starts_at,event.route_channel_id,event.routing_revision,member.value,:observer,:now,0,'[]'
        FROM active event JOIN json_each(:users) member
        WHERE member.type='integer'
        ON CONFLICT(gathering_id,starts_at,channel_id,routing_revision,user_id) DO UPDATE SET
            seconds=min(:minimum,family_gathering_voice_attendance.seconds+
                CASE WHEN family_gathering_voice_attendance.observer_id=excluded.observer_id
                       AND family_gathering_voice_attendance.observed_at=:previous
                       AND excluded.observed_at-:previous<=:gap
                     THEN excluded.observed_at-:previous ELSE 0 END),
            observed_intervals_json=CASE WHEN family_gathering_voice_attendance.observer_id=excluded.observer_id
                       AND family_gathering_voice_attendance.observed_at=:previous
                       AND excluded.observed_at-:previous<=:gap
                     THEN json_insert(COALESCE(family_gathering_voice_attendance.observed_intervals_json,'[]'),
                                      '$[#]',json_array(:previous,excluded.observed_at))
                     ELSE family_gathering_voice_attendance.observed_intervals_json END,
            observer_id=excluded.observer_id,
            observed_at=excluded.observed_at
        WHERE family_gathering_voice_attendance.seconds<:minimum
          AND family_gathering_voice_attendance.observed_at<excluded.observed_at
        """,
        {
            "guild": guild_id, "users": users_json, "observer": observer_id,
            "now": observed_at, "previous": previous_at,
            "gap": VOICE_OBSERVATION_MAX_GAP, "minimum": VOICE_ATTENDANCE_MINIMUM,
        },
    )
