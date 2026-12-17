# Changelog

## Unreleased — proposed 2.4.14

### Security

Thanks to Benjamin Stein (@ioanalytica) for reporting these issues and contributing the fixes.

- **GHSA-2mcq-c44x-83c2:** Apply configured proxy and origin settings, centralize forwarded-header trust, and bind access tokens to revocable server-side login sessions with an absolute lifetime. Personal access tokens and MCP calls cannot mint renewable browser sessions.
- **GHSA-8gwc-cvv6-gghw:** Bind OIDC transactions to the browser that started them, require explicit account confirmation before linking an identity, and reject cloud OAuth callbacks without matching, unused state. Protect HTTPS OIDC exchange cookies against sibling-subdomain injection.
- **GHSA-2hqc-jv89-6jvh:** Encrypt persisted agent-job credentials and legacy script password parameters, redact secrets from browser responses, migrate retained data, and remove credentials from finished job history. Existing base-branch fixes also restrict remote hook environments and keep remote backup credentials out of process arguments.

### Upgrade notes

- Back up the application database and preserve its existing encryption key before upgrading. Database migrations must complete before serving requests with the new application.
- New login sessions expire after seven days by default (`SESSION_MAX_LIFETIME_MINUTES`). Tokens issued before this upgrade cannot refresh; users may need to sign in again. Logout and relevant account security changes revoke sessions as described in the authentication documentation.
- In-progress OIDC flows should be restarted after upgrading. Account linking now asks the signed-in user to confirm the returned identity.
- Configure `TRUSTED_PROXIES` explicitly with only the proxies that connect to Borg UI. Proxy-header deployments still require backend isolation and sanitization of all accepted identity and role headers. Compatibility behavior remains when `TRUSTED_PROXIES` is unset; the release does not make an exposed backend safe automatically.
- A `TRUSTED_PROXIES` value that is already set had no effect before and takes effect with this release. With trusted-header authentication, a value that does not contain the address of your proxy as Borg UI sees it refuses every request with 401; `127.0.0.1` is wrong for a proxy in another container. Check the value before upgrading. If sign-in fails afterwards, the log line "Proxy identity headers refused from an untrusted peer" names the address that connected. A blank value counts as not set.
- `FORWARDED_ALLOW_IPS` is no longer read. If you relied on it, set `TRUSTED_PROXIES` to your proxy, or at least `PUBLIC_BASE_URL`; otherwise Borg UI builds `http://` addresses behind an HTTPS proxy. Only `TRUSTED_PROXIES` also restores the real client address.
- Migration protects the current database; older exports and backups can retain plaintext credentials. Assess exposure and rotate affected credentials where appropriate.
