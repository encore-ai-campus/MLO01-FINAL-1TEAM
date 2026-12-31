-- Unnumbered. After direct-hire.sql, in the same transaction.
CREATE TABLE upmutok_accounts.hire_delivery (
    event uuid PRIMARY KEY REFERENCES upmutok_accounts.hire_event,
    delivered_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
REVOKE ALL ON upmutok_accounts.hire_delivery FROM PUBLIC;
