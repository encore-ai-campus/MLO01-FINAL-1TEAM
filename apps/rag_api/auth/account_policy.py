"""Fixed ceilings for the opt-in LOCAL account workflow, independent of document ACLs.

DB role names are lowercase. No company or browser input may turn an employee into
a department owner, a department owner into an approver, or a new hire into staff
with management privileges. Being in scope never replaces HR/department checks.
"""
from typing import Literal

from pydantic import BaseModel, ConfigDict


class AccountPolicy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", validate_default=True)

    administration: tuple[Literal["admin"], ...] = ("admin",)
    submission: tuple[Literal["dept_manager"], ...] = ("dept_manager",)
    staff_targets: tuple[Literal["employee", "new_hire"], ...] = ("employee", "new_hire")

    @property
    def managers(self):
        return self.administration + self.submission

    @property
    def supported(self):
        return self.managers + self.staff_targets


ACCOUNT_POLICY = AccountPolicy()
