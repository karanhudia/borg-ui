---
title: What Borg UI Does With Your Data
nav_order: 8
description: "What Borg UI stores, what it encrypts, and what leaves your machine"
---

# What Borg UI Does With Your Data

Borg UI holds the keys to your backups. Before you install it, you should know
what it keeps, what it protects, and what it sends anywhere else.

Everything on this page is checkable. Borg UI is AGPL-3.0 and the whole source
tree is public, so every claim below names the file that implements it. If a
claim and the code disagree, the code is right and this page is a bug.

For hardening a deployment (TLS, the Docker socket, reverse proxies, `/metrics`),
see [Security](security). This page is about the software itself.

## Secrets Are Encrypted At Rest

Your Borg repository passphrase is encrypted in the database, not stored in
plain text. So are the other secrets the app holds:

| Secret | Where |
| --- | --- |
| Borg repository passphrase | `repositories.passphrase` |
| SSH private keys | SSH key storage |
| Two-factor (TOTP) secrets | `users.totp_secret_encrypted` |
| OIDC client secret and cached ID tokens | OIDC settings, session rows |
| Cloud provider OAuth client secrets | Google Drive, OneDrive settings |
| Password-type script parameters | Script parameter values |

Encryption is Fernet (AES-128-CBC with an HMAC), keyed from the instance's
`SECRET_KEY`. See `EncryptedString` in `app/database/models.py` and
`encrypt_secret` in `app/core/security.py`.

**What this protects against:** someone who reads a copy of the database, such
as a stolen backup of `/data`, a leaked volume snapshot, or an SQL injection
that dumps a table.

**What it does not protect against:** someone who has your whole `/data`
directory. The key is derived from `SECRET_KEY`, which is generated into `/data`
on first boot, so an attacker holding all of `/data` holds the key as well.
Treat `/data` as being exactly as sensitive as the backups it can restore, and
set `SECRET_KEY` yourself if you want the key to live somewhere else.

## SSH Hosts Are Verified

Every SSH connection Borg UI makes verifies the remote host's key. Connecting
to a machine whose key does not match the one on record fails; it is never
accepted silently.

The model is OpenSSH's own trust on first use:

- **New connections.** When you add a remote machine, Borg UI shows you the
  host's fingerprint and asks you to confirm it before storing it. The
  fingerprint shown matches `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`
  on the host exactly, so you can compare the two.
- **Connections that predate this feature.** Those were already running with no
  verification at all. Rather than break every existing install on upgrade, the
  key in use is recorded on first contact after the upgrade.
- **Either way, a key that changes later is refused** and you have to
  re-verify before the connection works again.

The recorded key is stored on the connection row and is visible in the UI, so
you can see what your instance trusts. See `app/utils/ssh_host_keys.py`.

Before this shipped, every SSH invocation passed `StrictHostKeyChecking=no`
with `UserKnownHostsFile=/dev/null`, meaning anything that answered on the
address was trusted. If you are running an older version, upgrade.

## What Leaves Your Machine

Three things: the license service, usage analytics, and two public files the web
UI downloads.

### The license service

Your instance talks to a license service to activate the 30-day full access
period, to check a license key you entered, and to refresh entitlement state
afterward. The endpoint defaults to `https://license.borgui.com` and is
overridable with `ACTIVATION_SERVICE_URL`, so if you want to see the traffic or
block it, point that at your own host or firewall the one you configured.

Five requests exist, and this is every field each one sends
(`app/services/licensing_service.py`):

| Request | Fields |
| --- | --- |
| Full access activation (`/v1/trials/activate`) | `instance_id`, `app`, `app_version`, `hostname`, `fingerprint`, `requested_plan` |
| Entitlement refresh (`/v1/entitlements/refresh`) | `instance_id`, `current_entitlement_id`, `app_version` |
| License activation (`/v1/licenses/activate`) | `instance_id`, `license_key`, `app_version` |
| License deactivation (`/v1/licenses/deactivate`) | `instance_id`, `license_id` |
| One-time offer claim (`/v1/offers/claim`) | `instance_id`, `trigger`, `intent_days` |

`instance_id` is a random id generated on your instance. `hostname` is the
container's `HOSTNAME` environment variable, and it is sent only by the first
request. No authentication headers are attached to any of them.

The offer claim is sent only when someone clicks "Claim 5% off" in an upgrade
card. `trigger` says why the card offered it (full access just ended, or
upgrade cards opened on three different days) and `intent_days` is that count
of days. The count is kept in your browser, not on the server.

Nothing else is in these requests: no repository names, no paths, no archive
contents, no file names, no user accounts, and no email addresses.

Community does not need a license key and no feature is gated behind reaching
this service. If it is unreachable, Borg UI keeps working.

To stop the contact entirely, set:

```bash
ENABLE_STARTUP_LICENSE_SYNC=false
```

That covers both the call at startup and the hourly refresh, so the instance
stops contacting the service on its own. Plan upgrades and full-access
activation then cannot refresh automatically.

What remains is only contact you start yourself: entering a license key,
refreshing it, or removing it from Settings (admin-only), or claiming the
one-time offer in an upgrade card. None of them does anything until you take
it. If you want an instance that cannot reach the
service at all, block it at your firewall.

### Usage analytics

The web UI counts page views and feature usage, and reports errors. It sends both to
Borg UI's own analytics service at `t.borgui.com`, which stores them in Google BigQuery in the
EU. After first login a dialog asks whether to allow it, with
"Allow analytics" and "No thanks" as equal choices and nothing pre-selected.
The app works the same either way. No page view or usage event is sent unless
you choose Allow, and anything done before that is not recorded. Error reports
are different: they are sent from the start, before you answer, and stop if you
choose No thanks. The answer itself and a later opt-out are each counted as a
single event.
You can change the answer whenever you like in Settings > Preferences.

Each usage event carries the page route (the path with ids and any base path you
serve Borg UI under replaced, so `/archives/:id/:id`; never the hostname, full
URL, or query string), the event name and its details, your app version, your plan name
(community, pro, or enterprise), and two hashes: a SHA-256 of this install's
random instance id and a SHA-256 of that id plus your user id. The raw instance
id and your username are never sent. Names of repositories, schedules, and other
things you create are hashed before sending in usage events, and so is any detail that looks like
a path, URL, or user@host, such as a repository you filter by. Requests go without cookies or a
referrer. Your browser still adds an `Origin` header naming the address you
reach Borg UI at; the service only compares it for website events and does not
store it. The service derives a country from your IP address and discards the
address, and the hosting platform's request logs, which would record it, are
switched off. When analytics is on, buy links in the app carry the install hash
so a purchase can be matched to the features that led to it. No licence key,
customer, or other billing detail is sent. See `frontend/src/utils/analytics.ts`
and [Analytics](analytics).

If you use AI assistants over MCP, the Borg UI server also counts that use:
creating, revoking or changing a connection's access level; which kind of
client connected (Claude Code, Claude Desktop, Cursor, VS Code, Windsurf or
other), once a day; each tool call with the tool's name, the access level, the
outcome, a coarse failure class and a duration range; each preview and
confirmation of a destructive action; and which guided prompt was used. These
events carry the install hash and your plan name, never the arguments the AI
sent, never the names of repositories or anything else you created, and never
a path, host or username. They follow the same analytics setting: if any user
on the install turns analytics off, the server sends none. Unlike usage events
in the web UI, they do not wait for the dialog to be answered.

When an action fails or the UI crashes, an error report is sent so it can be
fixed before anyone files an issue. It carries the error message, the stack trace
or backend traceback, the route or job, your app version, your plan name and your
browser. These
can contain paths, hostnames and repository names. Failed API requests also carry
the HTTP method and status, an allowlisted endpoint template (with identifiers
replaced), a machine-readable backend error key when supplied, a failure class,
an allowlisted Axios code, elapsed/configured timeout milliseconds when known,
and an opaque request ID when the server supplies one.
Raw request URLs, query values, request/response bodies and headers are not added
to these diagnostics. Intentional cancellations are ignored; expected API refusals
are counted without bug alerts, and network/timeout reports alert only on spikes.
A frontend server-failure report describes the failed request; a separate backend
report, if present, contains the server traceback. Passphrases, passwords, tokens
and private keys are removed before sending. Error reports are part of analytics,
so turning analytics off stops them too. They do not wait for the dialog to be
answered. Reports from the web UI follow the current user's own setting; the
backend's reports stop once any user on the install turns analytics off. Errors that happen before you sign in,
such as on the login page, are sent without the install hash, since no answer is
known yet.

### Announcements and plan list

While you use the web UI, your browser downloads two public files from
`updates.borgui.com`: `announcements.json` (release notes, notices and sale
messages) and `plan-content.json` (what each plan includes). These are plain
`GET` requests. Borg UI adds no instance id, version, plan or user to them, and
the app picks which notices to show on your side. Like any web request, they
show the host (Cloudflare) your IP address, your browser's user agent and an
`Origin` header naming the address you reach Borg UI at.

There is no setting to turn these downloads off. Block `updates.borgui.com` and
Borg UI uses the copies that shipped with your version.

### What never leaves

Your backup data. Borg UI runs `borg` against your repositories on your
infrastructure. Archive contents and passwords are never transmitted anywhere. File names
and repository paths leave only where an error message or stack trace names
them (see Usage analytics). There is no cloud component in the backup path.

## Your Keys Keep Working

- Borg UI is AGPL-3.0. You can read it, fork it, patch it, and run your fork.
- Repositories are ordinary Borg repositories. If Borg UI disappears tomorrow,
  `borg list`, `borg extract`, and `borg mount` still work against them from
  the command line. There is no proprietary format and no lock-in.
- A license key is a signed document validated on your instance. It is not a
  runtime permission slip fetched from us on every action.

## Reporting a Vulnerability

Report security issues privately through
[GitHub security advisories](https://github.com/karanhudia/borg-ui/security/advisories/new)
rather than a public issue.
