"""Lock shared by the installed dictionary's writers (pack install, admin edits) and readers (worker publish, restore)."""

# Scope is this database. Take this before any document/chunk row locks.
DICTIONARY_LOCK = "pack-index-dictionary"


async def lock_dictionary(conn, *, shared=True):
    if shared:
        await conn.execute("SELECT pg_advisory_xact_lock_shared(1, hashtext($1))", DICTIONARY_LOCK)
    else:
        await conn.execute("SELECT pg_advisory_xact_lock(1, hashtext($1))", DICTIONARY_LOCK)
