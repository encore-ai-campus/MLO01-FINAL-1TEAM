"""Internal AD outbox. No HTTP activation, directory writes or alternate login here."""
from uuid import UUID

from .hires import manager, notify
from .reviewed_enrollment import _audit, require


WAITING = frozenset({"retry_wait", "waiting_hire_date", "waiting_unlock", "busy"})


async def dispatch_ad(c, ctl, site, key, revision, adapter):
    """Poll committed AD registrations. An ambiguous receipt retries the same key.

    The trusted adapter implements accept(notice, snapshot) and inspect(job).
    Only the notice travels to the worker; snapshot is for its DB reader.
    A successful mapping still needs the AD session/activation policy.
    """
    require(site.provider == "ad" and type(revision) is int and revision > 0
            and isinstance(key, UUID) and not c.is_in_transaction())
    async with c.transaction():
        require(await ctl.authorized(c) is True)
        row = await c.fetchrow("""
            SELECT h.company,r.request_id AS request,r.revision,r.recipient AS "user",
                   r.registered_by AS proposer,h.employee,h.login,r.first_name,r.last_name,
                   h.name AS display_name,h.department,h.position,r.job_title AS title,h.role,h.manager,
                   r.organization_version AS org_version,h.hire_date,r.personnel_version,r.ad_result
            FROM upmutok_accounts.hire r JOIN upmutok_accounts.current_personnel h USING(recipient)
            JOIN public.user_account u ON u.user_id=h.recipient
            WHERE h.company=$1 AND r.request_id=$2 AND r.revision=$3 AND h.active
              AND h.manager=r.registered_by AND h.version=r.personnel_version
              AND r.provider='ad' AND u.auth_provider='ad' AND u.status='pending'
              AND h.role IN ('employee','new_hire') AND h.role=u.role AND h.department=u.dept_code
              AND u.login_id=h.login AND u.employee_no=h.employee AND u.name=h.name
              AND NOT EXISTS (SELECT FROM upmutok_accounts.account_lock WHERE user_id=u.user_id)
            FOR UPDATE OF r,h,u
        """, ctl.company, key, revision)
        require(row)
        if row["ad_result"] == "created":
            return "created"
        head = await manager(c, ctl, site, dict(user_id=row["manager"], role="dept_manager",
                                                dept_code=row["department"]))
        require(row["org_version"] == head["organization_version"])
        job = f"{ctl.company}/{key}/{revision}/join"
        notice = {"request_id": str(key), "revision": revision}
        try:
            reply = await adapter.accept(notice, dict(row))
            if reply.status == 503:
                raise TimeoutError
            require((reply.status, reply.code) in ((202, "accepted"), (200, "already_accepted"))
                    and reply.job == job)
            out = await adapter.inspect(job)
            result = "accepted"
            if out is not None:
                require(out.job == job and out.user_id == row["user"])
                if out.status == "succeeded":
                    require(isinstance(out.object_guid, UUID) and out.object_guid.int
                            and out.personnel_version == row["personnel_version"])
                    result = "created"
                elif out.status not in WAITING:
                    result = "failed"
        except (TimeoutError, OSError):
            # Transport failure cannot tell whether the worker committed the job.
            # Leave the same idempotency key pollable. Never announce a failure
            # or claim a confirmed acceptance based on a lost response.
            result = "accepted" if row["ad_result"] == "accepted" else "queued"
            await _audit(c, row["user"], None, "hire_ad_receipt_unknown", row["proposer"])
            return result
        await c.execute("UPDATE upmutok_accounts.hire SET ad_result=$2 WHERE request_id=$1", key, result)
        if result != "accepted":
            await notify(c, key, result)
        await _audit(c, row["user"], None, f"hire_ad_{result}", row["proposer"])
        return result
