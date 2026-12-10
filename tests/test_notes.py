from stash import notes

THREAD = 700


async def seed(pool, links=1):
    await pool.execute("INSERT INTO guilds (guild_id) VALUES (1)")
    ids = []
    for i in range(links):
        ids.append(await pool.fetchval(
            """INSERT INTO links (guild_id, user_id, url, url_normalized, thread_id)
               VALUES (1, 10, $1, $1, $2) RETURNING id""",
            f"https://example.com/{i}", THREAD,
        ))
    return ids


async def all_notes(pool):
    return [tuple(r) for r in await pool.fetch(
        "SELECT link_id, author_id, discord_message_id, content FROM notes ORDER BY id"
    )]


def test_thread_messages_become_notes(database):
    loop, pool = database

    async def go():
        (link_id,) = await seed(pool)
        assert await notes.save(pool, THREAD, 1, 10, "good intro, skip part 3")
        assert await notes.save(pool, THREAD, 2, 20, "a friend's note")
        return link_id, await all_notes(pool)

    link_id, saved = loop.run_until_complete(go())
    assert saved == [(link_id, 10, 1, "good intro, skip part 3"), (link_id, 20, 2, "a friend's note")]


def test_other_threads_and_empty_messages_are_ignored(database):
    loop, pool = database

    async def go():
        await seed(pool)
        unknown = await notes.save(pool, 999, 1, 10, "not a notes thread")
        empty = await notes.save(pool, THREAD, 2, 10, "   ")  # e.g. an image with no text
        return unknown, empty, await all_notes(pool)

    assert loop.run_until_complete(go()) == (False, False, [])


def test_notes_on_a_multi_link_post_go_to_the_first_link(database):
    loop, pool = database

    async def go():
        first, _second = await seed(pool, links=2)
        await notes.save(pool, THREAD, 1, 10, "note")
        return first, await all_notes(pool)

    first, saved = loop.run_until_complete(go())
    assert [n[0] for n in saved] == [first]


def test_edits_and_deletes_follow_the_message(database):
    loop, pool = database

    async def go():
        await seed(pool)
        await notes.save(pool, THREAD, 1, 10, "first draft")
        await notes.save(pool, THREAD, 2, 10, "will be emptied")
        await notes.save(pool, THREAD, 3, 10, "will be deleted")
        await notes.edit(pool, 1, "second draft")
        await notes.edit(pool, 2, "")  # editing to nothing removes the note
        await notes.delete(pool, 3)
        unrelated = await notes.edit(pool, 999, "not a note")
        return unrelated, [n[3] for n in await all_notes(pool)]

    assert loop.run_until_complete(go()) == (False, ["second draft"])


def test_deleting_the_thread_keeps_the_link(database):
    loop, pool = database

    async def go():
        (link_id,) = await seed(pool)
        await notes.save(pool, THREAD, 1, 10, "note")
        await notes.delete_thread(pool, THREAD)
        link = await pool.fetchrow("SELECT thread_id FROM links WHERE id = $1", link_id)
        return link["thread_id"], await all_notes(pool)

    assert loop.run_until_complete(go()) == (None, [])


def test_a_thread_someone_starts_on_a_saved_post_takes_notes(database):
    # a thread started on the post itself shares the post's message id
    loop, pool = database

    async def go():
        await pool.execute("INSERT INTO guilds (guild_id) VALUES (1)")
        link_id = await pool.fetchval(
            """INSERT INTO links (guild_id, user_id, url, url_normalized, source_message_id)
               VALUES (1, 10, 'https://example.com/a', 'https://example.com/a', 800) RETURNING id"""
        )
        assert await notes.save(pool, 800, 1, 10, "worth it")
        saved = await all_notes(pool)
        await notes.delete_thread(pool, 800)
        return link_id, saved, await all_notes(pool)

    link_id, saved, after_delete = loop.run_until_complete(go())
    assert saved == [(link_id, 10, 1, "worth it")]
    assert after_delete == []


DROP_MESSAGE = 900


async def seed_drop(pool, links=2, surprise=False):
    """a sent drop: one message holding numbered picks of saved links (and maybe a surprise pick)."""
    await pool.execute("INSERT INTO guilds (guild_id) VALUES (1)")
    drop_id = await pool.fetchval(
        "INSERT INTO drops (guild_id, user_id, scheduled_for) VALUES (1, 10, '2026-11-04 09:00Z') RETURNING id"
    )
    ids = []
    for i in range(links):
        link_id = await pool.fetchval(
            """INSERT INTO links (guild_id, user_id, url, url_normalized)
               VALUES (1, 10, $1, $1) RETURNING id""",
            f"https://example.com/{i}",
        )
        await pool.execute(
            "INSERT INTO drop_items (drop_id, link_id, discord_message_id) VALUES ($1, $2, $3)",
            drop_id, link_id, DROP_MESSAGE,
        )
        ids.append(link_id)
    if surprise:
        await pool.execute(
            """INSERT INTO drop_items (drop_id, external_url, is_surprise, discord_message_id)
               VALUES ($1, 'https://example.com/surprise', true, $2)""",
            drop_id, DROP_MESSAGE,
        )
    return ids


def test_a_thread_on_a_drop_takes_notes_by_pick_number(database):
    loop, pool = database

    async def go():
        first, second = await seed_drop(pool)
        assert await notes.save(pool, DROP_MESSAGE, 1, 10, "1: the one-thing rule is so real")
        assert await notes.save(pool, DROP_MESSAGE, 2, 10, "2 - kino's take on the brain")
        assert await notes.save(pool, DROP_MESSAGE, 3, 10, "#2. worth a reread")
        assert await notes.save(pool, DROP_MESSAGE, 4, 10, "also want to try this")
        return first, second, await all_notes(pool)

    first, second, saved = loop.run_until_complete(go())
    assert saved == [
        (first, 10, 1, "the one-thing rule is so real"),
        (second, 10, 2, "kino's take on the brain"),
        (second, 10, 3, "worth a reread"),
        (first, 10, 4, "also want to try this"),  # no number: the first pick
    ]


def test_numbers_that_are_not_picks_stay_in_the_note(database):
    loop, pool = database

    async def go():
        first, _second = await seed_drop(pool)
        await notes.save(pool, DROP_MESSAGE, 1, 10, "3 things i learned")  # no separator
        await notes.save(pool, DROP_MESSAGE, 2, 10, "7: out of range")  # only 2 picks
        await notes.save(pool, DROP_MESSAGE, 3, 10, "2:")  # a number and nothing else
        return first, await all_notes(pool)

    first, saved = loop.run_until_complete(go())
    assert saved == [(first, 10, 1, "3 things i learned"), (first, 10, 2, "7: out of range")]


def test_a_note_on_a_surprise_pick_is_ignored(database):
    loop, pool = database

    async def go():
        await seed_drop(pool, links=1, surprise=True)
        return await notes.save(pool, DROP_MESSAGE, 1, 10, "2: from outside my links"), await all_notes(pool)

    assert loop.run_until_complete(go()) == (False, [])


def test_editing_a_drop_note_keeps_its_pick(database):
    loop, pool = database

    async def go():
        _first, second = await seed_drop(pool)
        await notes.save(pool, DROP_MESSAGE, 1, 10, "2: first draft")
        await notes.edit(pool, 1, "1: second draft")  # the text changes, the pick doesn't
        return second, await all_notes(pool)

    second, saved = loop.run_until_complete(go())
    assert saved == [(second, 10, 1, "second draft")]


def test_deleting_a_drop_thread_keeps_notes_from_other_threads(database):
    loop, pool = database

    async def go():
        first, _second = await seed_drop(pool)
        await pool.execute("UPDATE links SET source_message_id = 800 WHERE id = $1", first)
        await notes.save(pool, 800, 1, 10, "from the saved post's thread")
        await notes.save(pool, DROP_MESSAGE, 2, 10, "1: from the drop's thread")
        await notes.delete_thread(pool, DROP_MESSAGE)
        return first, await all_notes(pool)

    first, saved = loop.run_until_complete(go())
    assert saved == [(first, 10, 1, "from the saved post's thread")]
