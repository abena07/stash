"""notes (#5): messages in a thread started on a saved post or a drop are kept as notes on a link.

stash doesn't open threads itself, so they don't fill people's sidebars. someone who wants
notes starts a thread on a message; the thread shares the message's id, which maps it to links.
threads stash opened before this still work through links.thread_id.

- saved post: a post with several links gets one thread (discord allows one per message),
  so its notes attach to the first of those links.
- drop: a drop is one message holding numbered picks. a note that starts with a pick's
  number ("2: loved the ending", "2 - ...", "2. ...") goes to that pick, and the number is
  dropped from the note. a note with no number goes to the first pick.
"""

import re

import asyncpg

# "2: note", "2 - note", "2. note", "2) note", "#2: note". a separator is required, so a note
# like "3 things i learned" isn't read as pick 3.
PICK_PREFIX = re.compile(r"^\s*#?(\d{1,2})\s*[:.)\-–—]\s*")


def split_pick(content: str, picks: int) -> tuple[int, str]:
    """(pick index, note text) for a note in a drop thread. no or out-of-range number: pick 0, text as is."""
    match = PICK_PREFIX.match(content)
    if match and 1 <= int(match.group(1)) <= picks:
        return int(match.group(1)) - 1, content[match.end():]
    return 0, content


async def drop_picks(conn, message_id: int) -> list[int | None]:
    """link ids of a drop message's picks, in the order they were numbered. empty if not a drop."""
    rows = await conn.fetch(
        "SELECT link_id FROM drop_items WHERE discord_message_id = $1 ORDER BY id", message_id
    )
    return [r["link_id"] for r in rows]


async def save(pool: asyncpg.Pool, thread_id: int, message_id: int, author_id: int,
               content: str) -> bool:
    """store a thread message as a note. returns False if the thread isn't a notes thread."""
    link_id = await pool.fetchval(
        "SELECT min(id) FROM links WHERE thread_id = $1 OR source_message_id = $1", thread_id
    )
    if link_id is None:
        picks = await drop_picks(pool, thread_id)
        if not picks:
            return False
        index, content = split_pick(content, len(picks))
        link_id = picks[index]
        if link_id is None:  # a surprise pick from outside the saved links: nothing to attach to
            return False
    if not content.strip():
        return False
    await pool.execute(
        """INSERT INTO notes (link_id, author_id, discord_message_id, content, thread_id)
           VALUES ($1, $2, $3, $4, $5)
           ON CONFLICT (discord_message_id) DO NOTHING""",
        link_id, author_id, message_id, content, thread_id,
    )
    return True


async def edit(pool: asyncpg.Pool, message_id: int, content: str) -> bool:
    """an edit changes the text only. in a drop thread the number is dropped again, but a
    changed number doesn't move the note to another pick."""
    thread_id = await pool.fetchval("SELECT thread_id FROM notes WHERE discord_message_id = $1", message_id)
    if thread_id is not None:
        picks = await drop_picks(pool, thread_id)
        if picks:
            content = split_pick(content, len(picks))[1]
    if not content.strip():
        return await delete(pool, message_id)
    result = await pool.execute(
        "UPDATE notes SET content = $2 WHERE discord_message_id = $1", message_id, content
    )
    return result != "UPDATE 0"


async def delete(pool: asyncpg.Pool, message_id: int) -> bool:
    result = await pool.execute("DELETE FROM notes WHERE discord_message_id = $1", message_id)
    return result != "DELETE 0"


async def delete_thread(pool: asyncpg.Pool, thread_id: int) -> None:
    """the thread itself was deleted: forget its notes, keep the links."""
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("DELETE FROM notes WHERE thread_id = $1", thread_id)
        # notes saved before notes kept their thread: fall back to the links the thread maps to
        await conn.execute(
            """DELETE FROM notes WHERE thread_id IS NULL AND link_id IN
               (SELECT id FROM links WHERE thread_id = $1 OR source_message_id = $1)""",
            thread_id,
        )
        await conn.execute("UPDATE links SET thread_id = NULL WHERE thread_id = $1", thread_id)
