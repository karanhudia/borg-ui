# Changelog

## 2.4.16 (2027-01-02)

### Security

Update soon, above all if people other than admins use your Borg UI, or if it runs with the default password.

- **GHSA-rmg8-fc7j-cf38:** A login with the default password `admin123` can only replace that password. Before, only the web UI insisted on it and the API did not. Reported by @gzhk9190.
- **GHSA-8ff4-2fxh-7j4f:** An SSH repository address that `ssh` could read as an option is refused, on the server and on agents. Reported by @amir-benamor.
- **GHSA-76cj-qm7w-c5gx:** The destination of an operator's restore is checked again when the restore starts, so swapping the folder for a link no longer leads it out of the mount points. Reported by @pegielm.
- **GHSA-r2pv-8wvw-6v8q:** Only admins can read archives that hold Borg UI's own data, because its secret key is in them.
- **GHSA-7r5m-955m-gpm4:** Borg UI's data directory stays off limits to non-admins when a second mount also leads to it.
- **GHSA-5xgq-v522-rg37:** Downloads and live updates use a 60-second token in their address instead of the login token, and each user has a limited number of live streams.
- **GHSA-39j5-h5j8-46mr:** Error details of restoring Borg UI itself are shown to admins only.

Thanks to Benjamin Stein (@ioanalytica) for reporting and fixing the last four.

### Upgrade notes

- New installations: the first login with `admin123` has no Skip any more. A script that signs in with it must set `INITIAL_ADMIN_PASSWORD` first. Installations whose password step is already done are not asked again: if yours still uses `admin123`, change it in Settings.
- Update your agents too: the check of repository addresses also runs there.
- An SSH repository address with a placeholder such as `{hostname}` in the user or host part is refused. Write the real name instead.
- Operators and viewers can no longer browse or restore from a repository that holds a This machine backup. Use a separate repository for it if they need the other archives.
- A login token in an address (`?token=`) still works and logs a warning. Use `POST /api/auth/url-token` instead.

### Fixed

- **rclone:** a sync no longer replaces a cloud copy with another repository, or with a folder that holds none. Thanks to @arminazimi. (#1806)
- **rclone:** a server can restore from an rclone repository. (#1801)
- **Cancel:** stopping a Borg 1 job over SSH no longer leaves its `ssh` and the repository lock behind. (#1809)
- **Mounts:** a mount that times out no longer leaves a repository lock behind. (#1802)
- **History:** Borg UI keeps answering while it tidies its history after a prune. (#1792)
- **Restore checks:** a plan's check on an agent repository waits for a running archive listing instead of failing. Thanks to @zuromu. (#1788)
- **SSH repositories:** ones made through the older API are stored with the right type, and can be restored to an SSH destination. (#1800)
- **This machine:** re-point asks before it resets your folders, its card says what to do when the repository is gone, and a rebuilt repository can take its place. Thanks to @tuandinh0801 and @jzps333. (#1768, #1798, #1803, #1804, #1805)
- **MQTT:** Borg UI connects when the broker starts after it. Thanks to @imanhaikal. (#1797)
- **Notifications:** backup reports and stale backup alerts no longer show the user name or password in a repository address. (#1781)
- **Accessibility:** dialogs on phones have a name for screen readers. (#1808)

Thanks to Benjamin Stein (@ioanalytica) for the cancel, mount, history and notification work.

## 2.4.15 (2026-12-26)

### Analytics now ask first

- After login, a dialog asks whether to allow analytics, with "Allow analytics" and "No thanks" as equal choices and nothing pre-selected. No page view or usage event is sent unless you choose Allow, and anything done before that is not recorded. People who turned analytics off in Settings are not asked. (#1730)
- Error reports are different: they are sent from the start and stop when you choose No thanks. MCP server events do not wait for the answer either. [docs/trust.md](docs/trust.md) lists what is sent and how to stop it.
- The trust page now also names the update feed (`updates.borgui.com`) that the app reads for notices and plan details. (#1786)

### Fixed

- **Login:** pressing Enter after typing a two-factor code now verifies it. Before, it asked for a new code in a loop. (#1784)
- **Restore:** a restore that prints very many lines no longer fills the server's memory or stops it from answering. (#1762)
- **Restore:** Borg 2 restores count their files, so a restore that ended with a warning after writing every file is no longer reported as failed. (#1772)
- **Backup:** a repository's pre-backup script can mount the drive or share that holds the repository, because the path is now checked after the script runs. Thanks to @SomSamantray. (#1763)
- **Backup:** a very long line in Borg's output no longer makes a backup hang. (#1758)
- **Archive delete:** on Borg 2, cancelling a delete no longer starts the compact that follows it, and the one-hour limit is gone. (#1757)
- **Borgmatic:** a disabled prune stays disabled on export and import, and two repositories with the same directory name are both imported. Thanks to @Bungic. (#1775, #1776)
- **Notifications:** names, paths and messages with characters such as `<` and `&` show correctly in HTML mails. (#1778)
- **Icons:** every icon file now has the complete logo, so it is readable on dark pages in TrueNAS, CasaOS and Homarr. (#1774)

### Improved

- **Restore checks on agents:** a check of chosen paths now compares the size and SHA-256 of every restored file with the archive. Links and other items are checked for presence only. Update the agent to get this. (#1773)

Thanks to Benjamin Stein (@ioanalytica) for the restore, backup, archive delete, notification and restore check work.

## 2.4.14 (2026-12-19)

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
