ALTER TABLE access_control.sessions
    DROP CONSTRAINT sessions_revocation_reason_valid;

ALTER TABLE access_control.sessions
    ADD CONSTRAINT sessions_revocation_reason_valid CHECK (
        revocation_reason IS NULL OR revocation_reason IN (
            'LOGOUT', 'PASSWORD_CHANGED', 'PASSWORD_RECOVERED', 'ACCOUNT_DISABLED',
            'SESSION_LIMIT', 'EXPIRED', 'ADMIN_REVOKED',
            'PLATFORM_CAPABILITY_CHANGED', 'OWNER_REVOKED'
        )
    );
