"""AD login reservation for the isolated HR roster. No directory mutations."""
from dataclasses import replace
import re

from .lab_policy import Event, installation
from .lab_roster import Roster


class NeedsReview(ValueError):
    """Stop before approval. Never guess a transliteration, shorten or wrap a suffix."""


def candidates(last_name: str, first_name: str):
    """Only registered ASCII spellings. A single given-name token has one initial."""
    if (type(last_name) is not str or not re.fullmatch('[A-Za-z]{1,64}', last_name)
            or type(first_name) is not str or len(first_name) > 64
            or not re.fullmatch('[A-Za-z]+(?:[- ][A-Za-z]+)*', first_name)):
        raise NeedsReview("verified English spelling required")
    initials = ''.join(word[0] for word in re.split('[- ]', first_name))
    stem = (last_name + initials).lower()
    if len(stem) > 18:
        raise NeedsReview("account name exceeds directory limit")
    return (f'{stem}{n:02d}' for n in range(1, 100))


def approve_named(roster: Roster, event: Event, *, excluded: frozenset[str]) -> tuple[str, Event]:
    """Server-only entry for a trusted HR snapshot, with no caller-supplied login.

    Exclusions come from the installation (LOCAL fixtures, service and existing
    directory names). All HR identities, including retired ones, stay reserved.
    The roster transaction serializes allocation and commits approval plus audit.
    """
    if (type(roster) is not Roster or roster.company != installation(roster.company.key)
            or type(event) is not Event or event.company != roster.company.key
            or event.action not in ('join', 'rehire') or event.approved is not True
            or event.login != '' or type(excluded) is not frozenset
            or any(type(x) is not str or not x or x != x.strip() for x in excluded)):
        raise NeedsReview("invalid AD approval or reserved-name inventory")
    blocked = {value.casefold() for value in excluded}
    with roster.tx() as db:
        if roster.hold(db, event.user):
            raise NeedsReview("unresolved access hold")
        person = roster.person(db, event.user)
        if person:
            # The original approval digest decides replay. Rehire additionally
            # requires a successful retirement, the original person and GUID.
            name = person['login']
            if name.casefold() in blocked:
                raise NeedsReview("reservation now conflicts with another identity")
        else:
            if event.action != 'join':
                raise NeedsReview("no verified prior identity")
            for name in candidates(event.last_name, event.first_name):
                if name not in blocked and not db.execute(
                        "SELECT 1 FROM lab_hr WHERE login=?", (name,)).fetchone():
                    break
            else:
                raise NeedsReview("two-digit range exhausted")
        final = replace(event, login=name)
        final.validate(roster.company)
        status = roster._approve(db, final)
        return status, final
