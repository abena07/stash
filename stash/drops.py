"""scheduled drops (#6): on each server's drop days, post a few saved links back.

the scheduler ticks once a minute. a drop is claimed by inserting its
(guild, user, slot) row first, so restarts and overlapping deploys never
send the same drop twice. a failed drop is retried a few times, then the
server owner and the host are alerted (#16).
"""

import logging
import math
import random
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Awaitable, Callable, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import asyncpg
import discord

from . import buttons
from .metadata import display_title
from .modes import GROUP, SHARED
from .urls import clean

log = logging.getLogger(__name__)

PICKS_PER_DROP = 2
# a drop missed while the bot was down still goes out if it restarts within this window
CATCH_UP = timedelta(hours=6)
# a failed drop is retried this many times, this far apart, then the owner is alerted (#16)
RETRIES = 3
RETRY_DELAY = timedelta(minutes=5)
# how long one attempt holds a drop, so a slow attempt isn't started twice
LEASE = timedelta(minutes=2)
# unread links sent this many times are archived at the next scheduled drop (#12)
ARCHIVE_AFTER_SENDS = 3
ARCHIVE_NOTE_LIMIT = 5  # titles listed in the archive note before "and N more"
# each tag a link shares with your loved links adds this much to its weight (up to 2 tags: ×3)
LOVED_TAG_BOOST = 1.0
MAX_BOOSTED_TAGS = 2
# a sent link's weight starts near zero and climbs back: half way after this many days, then
# three quarters after twice that. how long ago matters more than how often (duolingo, kdd 2020)
RESEND_HALF_LIFE_DAYS = 7
DAY_NAMES = {1: "monday", 2: "tuesday", 3: "wednesday", 4: "thursday",
             5: "friday", 6: "saturday", 7: "sunday"}


class Channel(Protocol):
    async def send(self, content: str, **kwargs) -> discord.Message: ...


@dataclass(frozen=True)
class Candidate:
    id: int
    url: str
    title: str | None
    reading_minutes: int | None
    times_sent: int
    created_at: datetime
    tags: tuple[str, ...] = ()
    saver: int | None = None  # who saved it; shown on picks in shared servers
    last_sent_at: datetime | None = None  # when it last went out in a drop
    source_message_id: int | None = None  # the post it was saved from, where a thread keeps notes
    source_channel_id: int | None = None


def latest_slot(now: datetime, days: list[int], hour: int, tz_name: str) -> datetime | None:
    """the most recent scheduled drop time at or before `now`, in utc."""
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        log.warning("unknown timezone %r, using utc", tz_name)
        tz = ZoneInfo("UTC")
    local = now.astimezone(tz)
    for back in range(8):
        day = (local - timedelta(days=back)).date()
        if day.isoweekday() not in days:
            continue
        slot = datetime(day.year, day.month, day.day, hour, tzinfo=tz)
        if slot <= local:
            return slot.astimezone(ZoneInfo("UTC"))
    return None


def due_slot(now: datetime, days: list[int], hour: int, tz_name: str) -> datetime | None:
    slot = latest_slot(now, days, hour, tz_name)
    if slot is not None and now - slot <= CATCH_UP:
        return slot
    return None


def weight(link: Candidate, now: datetime, loved_tags: frozenset[str] = frozenset()) -> float:
    """rule-based pick weight: older and shorter links first, recently sent ones much less often,
    and links sharing tags with ones you've loved more often."""
    age_days = max((now - link.created_at).total_seconds() / 86400, 0)
    age = math.sqrt(1 + age_days)
    length = 1 if link.reading_minutes is None else 1 / (1 + link.reading_minutes / 10)
    shared = len(loved_tags.intersection(link.tags))
    affinity = 1 + LOVED_TAG_BOOST * min(shared, MAX_BOOSTED_TAGS)
    return age * length * affinity * recovery(link, now)


def recovery(link: Candidate, now: datetime) -> float:
    """0 right after a link is sent, back towards 1 the longer it's been away."""
    if link.last_sent_at is None:
        return 1.0
    days = max((now - link.last_sent_at).total_seconds() / 86400, 0)
    return 1 - 0.5 ** (days / RESEND_HALF_LIFE_DAYS)


def pick(links: list[Candidate], now: datetime, k: int = PICKS_PER_DROP,
         rng: random.Random | None = None, loved_tags: frozenset[str] = frozenset()) -> list[Candidate]:
    """k links, weighted at random without repeats. links never sent before go first; already
    sent ones only fill the slots left over."""
    rng = rng or random.Random()
    unsent = [link for link in links if link.times_sent == 0]
    resent = [link for link in links if link.times_sent > 0]
    chosen = _draw(unsent, k, now, rng, loved_tags)
    return chosen + _draw(resent, k - len(chosen), now, rng, loved_tags)


def _draw(links: list[Candidate], k: int, now: datetime, rng: random.Random,
          loved_tags: frozenset[str]) -> list[Candidate]:
    pool = list(links)
    chosen = []
    while pool and len(chosen) < k:
        weights = [weight(link, now, loved_tags) for link in pool]
        if sum(weights) <= 0:  # everything left was sent this very moment
            break
        i = rng.choices(range(len(pool)), weights=weights)[0]
        chosen.append(pool.pop(i))
    return chosen


def format_pick(n: int, link: Candidate, credit: bool = False,
                guild_id: int | None = None, channel_id: int | None = None) -> str:
    """bold title, then a small grey line (discord's -# subtext) with reading time, tags,
    who saved it and a link back to the original post for notes, then the link."""
    title = display_title(link.title, link.url)
    details = []
    if link.reading_minutes:
        details.append(f"⏱️ {link.reading_minutes} min read")
    if link.tags:
        details.append(" ".join(hashtag(t) for t in link.tags))
    if credit and link.saver:
        details.append(f"saved by <@{link.saver}>")
    original = original_post_url(link, guild_id, channel_id)
    if original:
        details.append(f"[📝 notes]({original})")
    lines = [f"**{n}. {title}**"]
    if details:
        lines.append("-# " + " · ".join(details))
    lines.append(clean(link.url))  # links saved before urls were cleaned on save
    return "\n".join(lines)


def original_post_url(link: Candidate, guild_id: int | None, channel_id: int | None) -> str | None:
    """discord jump link to the post the link was saved from: a thread there keeps notes.
    older links didn't record their channel, so they use the drop's (the read-later channel).
    links saved without a post (the api, the obsidian plugin) have nothing to jump to."""
    channel = link.source_channel_id or channel_id
    if not (link.source_message_id and guild_id and channel):
        return None
    return f"https://discord.com/channels/{guild_id}/{channel}/{link.source_message_id}"


def hashtag(tag: str) -> str:
    """"soft skills" -> "#soft-skills" """
    return "#" + "-".join(tag.split())


def drop_header(day: str, user_id: int, group: bool) -> str:
    who = "@everyone" if group else f"<@{user_id}>"
    whose = "this" if group else "your"
    return f"📬 {who}, a few links for {whose} {day}"


Alert = Callable[[int, int, datetime, str], Awaitable[None]]


class DropFailed(Exception):
    """a drop couldn't be posted. `reason` is plain enough to show a server owner."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def failure_reason(error: Exception) -> str:
    if isinstance(error, DropFailed):
        return error.reason
    if isinstance(error, discord.Forbidden):
        return "i don't have permission to post in the read-later channel"
    if isinstance(error, discord.NotFound):
        return "the read-later channel seems to have been deleted"
    if isinstance(error, discord.HTTPException):
        return f"discord rejected the message (error {error.status})"
    return "something went wrong on my side"


async def run_due_drops(
    pool: asyncpg.Pool,
    now: datetime,
    get_channel: Callable[[int], Awaitable[Channel | None]],
    alert: Alert | None = None,
    rng: random.Random | None = None,
) -> int:
    """claim newly due drops, then attempt every drop that is due, retries included.
    returns how many were sent."""
    await _claim_new_slots(pool, now)
    # take each due drop for LEASE so another tick or bot instance can't attempt it at the same time
    due = await pool.fetch(
        """UPDATE drops SET next_attempt_at = $1::timestamptz + $2::interval
           WHERE sent_at IS NULL AND failed_at IS NULL AND next_attempt_at <= $1
           RETURNING id, guild_id, user_id, scheduled_for, attempts""",
        now, LEASE,
    )
    sent = 0
    for d in due:
        if await _attempt(pool, d, now, get_channel, alert, rng):
            sent += 1
    return sent


async def _claim_new_slots(pool, now: datetime) -> None:
    guilds = await pool.fetch("SELECT guild_id, drop_days, drop_hour, timezone, mode FROM guilds")
    for g in guilds:
        slot = due_slot(now, list(g["drop_days"]), g["drop_hour"], g["timezone"])
        if slot is None:
            continue
        # one row per (guild, user, slot): the unique key means a slot is only ever claimed once.
        # a shared server gets a single group drop, stored under the GROUP user id.
        who = "$4::bigint" if g["mode"] == SHARED else "user_id"
        await pool.execute(
            f"""INSERT INTO drops (guild_id, user_id, scheduled_for, next_attempt_at)
               SELECT DISTINCT guild_id, {who}, $2::timestamptz, $3::timestamptz
                 FROM links WHERE guild_id = $1 AND status = 'unread' AND created_at <= $2
               ON CONFLICT (guild_id, user_id, scheduled_for) DO NOTHING""",
            g["guild_id"], slot, now, *([GROUP] if g["mode"] == SHARED else []),
        )


async def _attempt(pool, d, now: datetime, get_channel, alert: Alert | None, rng) -> bool:
    guild_id, user_id, slot = d["guild_id"], d["user_id"], d["scheduled_for"]
    try:
        channel = await get_channel(guild_id)
        if channel is None:
            raise DropFailed("i couldn't find the read-later channel. set one with /setup channel")
        await _send_drop(pool, channel, d["id"], guild_id, user_id, slot, now, rng)
        return True
    except Exception as e:
        attempts = d["attempts"] + 1
        reason = failure_reason(e)
        log.warning("guild %s: drop %s attempt %d failed: %r", guild_id, d["id"], attempts, e)
        if attempts <= RETRIES:
            await pool.execute(
                """UPDATE drops SET attempts = $2, last_error = $3, next_attempt_at = $4
                   WHERE id = $1""",
                d["id"], attempts, repr(e), now + RETRY_DELAY,
            )
            return False
        await pool.execute(
            "UPDATE drops SET attempts = $2, last_error = $3, failed_at = $4 WHERE id = $1",
            d["id"], attempts, repr(e), now,
        )
        log.error("guild %s: drop %s gave up after %d attempts: %s", guild_id, d["id"], attempts, reason)
        if alert is not None:
            try:
                await alert(guild_id, user_id, slot, reason)
            except Exception:
                log.exception("guild %s: couldn't send the failure alert", guild_id)
        return False


async def _send_drop(pool, channel: Channel, drop_id: int, guild_id: int, user_id: int,
                     slot: datetime, now: datetime, rng) -> None:
    group = user_id == GROUP
    # only links saved before the drop's time: catching up after a restart shouldn't send back
    # a link you saved a few minutes ago
    unread = [link for link in await unread_links(pool, guild_id, None if group else user_id)
              if link.created_at <= slot]
    # sent ARCHIVE_AFTER_SENDS times and still not read: archive instead of sending again (#12)
    stale = [link for link in unread if link.times_sent >= ARCHIVE_AFTER_SENDS]
    # and never the same link two drops in a row: a small pile gets a shorter drop, not a repeat
    just_sent = await last_drop_links(pool, guild_id, user_id)
    fresh = [link for link in unread
             if link.times_sent < ARCHIVE_AFTER_SENDS and link.id not in just_sent]
    # loved tags steer personal picks only; shared piles rely on age, length and archiving
    loved = frozenset() if group else await loved_tags(pool, guild_id, user_id)
    picks = pick(fresh, now, rng=rng, loved_tags=loved)
    if not picks and not stale:
        # everything was marked read since the slot was claimed: nothing to send, nothing failed
        await pool.execute("UPDATE drops SET sent_at = now() WHERE id = $1", drop_id)
        return
    header = drop_header(DAY_NAMES[slot.isoweekday()], user_id, group)
    await post_picks(pool, channel, drop_id, guild_id, picks, header, archive=stale, credit=group)


async def send_on_demand(pool, channel: Channel, guild_id: int, user_id: int, picks: list[Candidate],
                         header: str, credit: bool = False) -> int:
    """post picks asked for with a command. recorded as a drop so reactions map back to the links."""
    drop_id = await pool.fetchval(
        "INSERT INTO drops (guild_id, user_id, scheduled_for) VALUES ($1, $2, clock_timestamp()) RETURNING id",
        guild_id, user_id,
    )
    return await post_picks(pool, channel, drop_id, guild_id, picks, header, credit=credit)


async def last_drop_links(pool, guild_id: int, user_id: int) -> set[int]:
    """links in the last drop this person (or a shared server's group) got."""
    rows = await pool.fetch(
        """SELECT link_id FROM drop_items WHERE link_id IS NOT NULL AND drop_id = (
               SELECT id FROM drops WHERE guild_id = $1 AND user_id = $2 AND sent_at IS NOT NULL
               ORDER BY sent_at DESC, id DESC LIMIT 1)""",
        guild_id, user_id,
    )
    return {r["link_id"] for r in rows}


async def loved_tags(pool, guild_id: int, user_id: int) -> frozenset[str]:
    """tags on links this person has marked 👍🏿, read or not."""
    rows = await pool.fetch(
        "SELECT DISTINCT unnest(tags) AS tag FROM links WHERE guild_id = $1 AND user_id = $2 AND loved",
        guild_id, user_id,
    )
    return frozenset(r["tag"] for r in rows)


async def unread_links(pool, guild_id: int, user_id: int | None) -> list[Candidate]:
    """one person's unread links, or (user_id None) the whole server's pile."""
    rows = await pool.fetch(
        """SELECT id, url, title, reading_minutes, times_sent, created_at, tags, user_id AS saver,
                  source_message_id, source_channel_id,
                  (SELECT max(d.sent_at) FROM drop_items i JOIN drops d ON d.id = i.drop_id
                    WHERE i.link_id = links.id) AS last_sent_at
             FROM links
           WHERE guild_id = $1 AND ($2::bigint IS NULL OR user_id = $2) AND status = 'unread'""",
        guild_id, user_id,
    )
    return [Candidate(**{**dict(r), "tags": tuple(r["tags"])}) for r in rows]


async def post_picks(pool, channel: Channel, drop_id: int, guild_id: int, picks: list[Candidate],
                     header: str, archive: list[Candidate] = (), credit: bool = False) -> int:
    """post the whole drop as one message: header, numbered picks with ✅/👍🏿 buttons, and the
    archive note if links were archived. then record what was sent. returns picks posted.
    if the message can't be posted this raises, and nothing is recorded or archived."""
    # @everyone notifies a shared server's group drop. otherwise <@person> mentions notify:
    # the personal drop's owner, or "saved by" in shared picks (one notification each)
    pings_everyone = header.startswith("📬 @everyone")
    mention = discord.AllowedMentions(users=not pings_everyone, everyone=pings_everyone, roles=False)
    if not picks:
        header = header.replace("a few links for", "a quick update for")  # only the archive note this time

    channel_id = getattr(channel, "id", None)
    parts = [header] + [format_pick(n, link, credit, guild_id, channel_id) for n, link in enumerate(picks, 1)]
    if archive:
        parts.append(archive_note(archive))
    view = buttons.build_view(
        [buttons.PickState(link.id, display_title(link.title, link.url)) for link in picks]
    ) if picks else None
    kwargs = {"allowed_mentions": mention, "suppress_embeds": True}
    if view is not None:
        kwargs["view"] = view
    msg = await channel.send("\n\n".join(parts), **kwargs)
    posted = [(link.id, msg.id) for link in picks]

    async with pool.acquire() as conn, conn.transaction():
        await conn.executemany(
            "INSERT INTO drop_items (drop_id, link_id, discord_message_id) VALUES ($1, $2, $3)",
            [(drop_id, link_id, msg_id) for link_id, msg_id in posted],
        )
        await conn.execute(
            "UPDATE links SET times_sent = times_sent + 1 WHERE id = ANY($1::bigint[])",
            [link_id for link_id, _ in posted],
        )
        await conn.execute(
            "UPDATE links SET status = 'archived' WHERE id = ANY($1::bigint[]) AND status = 'unread'",
            [link.id for link in archive],
        )
        await conn.execute("UPDATE drops SET sent_at = now() WHERE id = $1", drop_id)
    log.info("guild %s: sent drop %s with %d link(s), archived %d", guild_id, drop_id, len(posted), len(archive))
    return len(posted)


RESTORE_NOTE = "Still want to read it? Drop the link in this channel again and it'll be back in your queue."


def archive_note(links: list[Candidate]) -> str:
    one = len(links) == 1
    names = [f"*{display_title(link.title, link.url)}*" for link in links[:ARCHIVE_NOTE_LIMIT]]
    if len(links) > ARCHIVE_NOTE_LIMIT:
        names.append(f"{len(links) - ARCHIVE_NOTE_LIMIT} more")
    listed = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    heading = f"🗄️ **{len(links)} link{'' if one else 's'} moved to your archive**"
    explanation = (
        f"{listed} {'was' if one else 'were'} sent {ARCHIVE_AFTER_SENDS} times without being read, "
        f"so i've moved {'it' if one else 'them'} to your archive."
    )
    return f"{heading}\n\n{explanation}\n\n{RESTORE_NOTE}"


DAY_ALIASES = {name: n for n, name in DAY_NAMES.items()} | {name[:3]: n for n, name in DAY_NAMES.items()} | {
    "tues": 2, "thur": 4, "thurs": 4,
}


def parse_days(text: str) -> list[int]:
    """'wed, sun' or 'monday friday' → iso weekdays. raises ValueError on anything else."""
    words = [w for w in re.split(r"[\s,/&+]+", text.lower()) if w and w != "and"]
    if words in (["weekdays"], ["weekends"], ["everyday"], ["every", "day"], ["daily"]):
        return {"weekdays": [1, 2, 3, 4, 5], "weekends": [6, 7]}.get(words[0], list(range(1, 8)))
    days = set()
    for w in words:
        if w not in DAY_ALIASES:
            raise ValueError(f"i don't know the day {w!r}")
        days.add(DAY_ALIASES[w])
    if not days:
        raise ValueError("give at least one day")
    return sorted(days)


def describe_schedule(days: list[int], hour: int, tz_name: str) -> str:
    names = [DAY_NAMES[d] for d in sorted(days)]
    when = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    return f"{when} at {hour:02d}:00 ({tz_name})"
