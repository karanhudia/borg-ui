# Authentication and secret-storage upgrade integration

The upgrade sequence is personal notifications (`e3a9c4f1b7d2`), OIDC browser binding (`e8c3a5d7b9f1`), stored job and script secrets (`f2d4b6a8c0e1`), then login sessions (`a7c9e1f3b5d2`). Keep one Alembic head when integrating with later database changes.

Validation covers a seeded v2.4.13 database upgraded on SQLite and PostgreSQL, notification ownership and enablement, pending OIDC grants, retained pending-job credentials and removal of completed-job secrets. Each new revision has a registered upgrade test.

Session and proxy validation covers bounded renewal, revocation, rejection of personal-token/MCP refresh, browser-bound OAuth callbacks, explicit account-link confirmation, blank proxy configuration compatibility and denial of untrusted peers with an explicit proxy configuration. Expired account-link grants must not invalidate an otherwise valid login.

The confirmation dialog has Storybook coverage for normal, submitting and long-identity states. Validate frontend account/session integration, type checking, locales, production build and live HTTP OIDC/session behavior alongside backend checks.

Upgrade guidance must explain legacy-token expiry, preservation of the encryption key, existing external copies of plaintext secrets, the newly effective TRUSTED_PROXIES setting and the replacement of FORWARDED_ALLOW_IPS handling. Version files are updated by the release script rather than by this integration change.
