"""One-use bridge from an independently authenticated channel to LOCAL enrollment.

Only the trusted verifier can call attest. It must bind a fresh, single-use
identity decision to the recipient, personnel revision and prior issuance.
Neither identifiers nor an operator's browser are proof of possession.
"""
import re
import secrets
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from .hires import pending
from .login import digest
from .reviewed_enrollment import _audit, require


@dataclass(frozen=True)
class Identity:
    company: UUID
    recipient: UUID
    revision: UUID
    prior_issue: datetime | None


async def _subject(c, ctl, recipient):
    person = await c.fetchrow("""
        SELECT login, employee, version FROM upmutok_accounts.current_personnel
        WHERE company=$1 AND recipient=$2
    """, ctl.company, recipient)
    require(person)
    row = await pending(c, ctl, login=person["login"], employee=person["employee"])
    require(row["user_id"] == recipient)
    version = await c.fetchval("""
        SELECT personnel_version FROM upmutok_accounts.hire WHERE request_id=$1
    """, row["request_id"])
    require(person["version"] == version)
    return row["request_id"], version


async def attest(c, ctl, verifier, assertion):
    """Private server integration only. Verification and receipt commit together."""
    require(not c.is_in_transaction())
    async with c.transaction():
        identity = await verifier.consume(c, assertion)
        require(type(identity) is Identity and identity.company == ctl.company)
        key, version = await _subject(c, ctl, identity.recipient)
        require(identity.revision == version)
        previous = await c.fetchrow("""
            SELECT issued_at, used_at FROM upmutok_accounts.hire_setup
            WHERE request_id=$1 FOR UPDATE
        """, key)
        require((not previous and identity.prior_issue is None) or
                (previous and previous["used_at"] is None and previous["issued_at"] == identity.prior_issue))
        await c.execute("""
            UPDATE upmutok_accounts.identity_receipt SET closed_at=clock_timestamp()
            WHERE request_id=$1 AND closed_at IS NULL
        """, key)
        proof = secrets.token_urlsafe(32)
        await c.execute("""
            WITH t AS (SELECT clock_timestamp() AS ts)
            INSERT INTO upmutok_accounts.identity_receipt
                (proof,request_id,personnel_version,prior_issue,verified_at,expires_at)
            SELECT $1,$2,$3,$4,ts,ts+interval '5 minutes' FROM t
        """, digest(proof), key, version, identity.prior_issue)
        await _audit(c, identity.recipient, None, "hire_identity_verified")
    return proof


async def exchange(c, ctl, proof):
    require(not c.is_in_transaction() and re.fullmatch("[A-Za-z0-9_-]{43}", proof))
    async with c.transaction():
        recipient = await c.fetchval("""
            SELECT h.recipient FROM upmutok_accounts.identity_receipt i
            JOIN upmutok_accounts.hire h USING(request_id)
            WHERE i.proof=$1 AND i.closed_at IS NULL AND i.expires_at>clock_timestamp()
        """, digest(proof))
        require(recipient)
        key, version = await _subject(c, ctl, recipient)
        receipt = await c.fetchrow("""
            UPDATE upmutok_accounts.identity_receipt SET closed_at=clock_timestamp()
            WHERE proof=$1 AND request_id=$2 AND personnel_version=$3 AND closed_at IS NULL
              AND clock_timestamp() >= verified_at AND clock_timestamp() < expires_at
            RETURNING prior_issue
        """, digest(proof), key, version)
        require(receipt and await ctl.authorized(c) is True)
        token = secrets.token_urlsafe(32)
        if receipt["prior_issue"] is None:
            issued = await c.fetchval("""
                WITH t AS (SELECT clock_timestamp() AS ts)
                INSERT INTO upmutok_accounts.hire_setup(request_id,proof,issued_at,expires_at)
                SELECT $1,$2,ts,ts+interval '86400 seconds' FROM t
                ON CONFLICT DO NOTHING RETURNING true
            """, key, digest(token))
        else:
            issued = await c.fetchval("""
                WITH t AS (SELECT clock_timestamp() AS ts)
                UPDATE upmutok_accounts.hire_setup SET proof=$2,issued_at=t.ts,
                    expires_at=t.ts+interval '86400 seconds' FROM t
                WHERE request_id=$1 AND used_at IS NULL AND issued_at=$3 AND t.ts>issued_at
                RETURNING true
            """, key, digest(token), receipt["prior_issue"])
        require(issued)
        await _audit(c, recipient, None, "hire_setup_replaced" if receipt["prior_issue"] else "hire_setup_issued")
    return {"status": "issued", "token": token}
