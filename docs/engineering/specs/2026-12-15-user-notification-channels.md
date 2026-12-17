# Personal notification channels and reports per user

**Date:** 2026-12-15
**Issue:** #1395
**Status:** Complete, all three phases done

## Need

Notification services are instance-wide today: every enabled service gets every
event it subscribes to, and the backup report covers every repository. Only
admins can see or edit them. On a shared install a user who looks after a few
repositories wants alerts for those, sent to their own channel, without seeing
the channels of others. The admin wants the instance channels (an operations
mailbox) kept apart from what users set up.

## Model

- `notification_settings.owner_user_id`: `NULL` is an instance service (today's
  behaviour, admin managed). A user id is that user's personal service.
  `ON DELETE CASCADE`: deleting a user deletes their services.
- `system_settings.personal_notifications_enabled`, default off. Admin switch.
  Off means no personal service is created, changed, tested or delivered to.

Why a switch: a notification service is an Apprise URL, and sending one makes the
server open a connection to wherever that URL points (`json://`, `ntfy://`, SMTP
hosts...). That is the reason the API is admin only today. Letting any user add
URLs lets any user make the server reach hosts on its network. An install that
trusts its users turns it on; nothing changes for one that does not.

## Access rules (RBAC)

- Instance services: admins only, as today. The instance API (`/api/notifications`)
  only ever reads or writes rows with no owner, so an admin never sees, edits or
  receives a user's personal URL through it.
- Personal services (`/api/personal-notifications`): any authenticated user, only
  rows they own. Another user's row is a 404, never a 403, so ids do not leak.
  Admins get no extra reach here either.
- Repository filter on a personal service may name only repositories the owner
  can view; anything else is refused with 400.
- Delivery to a personal service is decided at send time, not at save time, so a
  revoked permission, a deactivated owner or the switch going off stops delivery
  at once without touching saved rows:
  - the switch is on, the owner exists and is active,
  - the owner can view the event's repository (`viewer` or higher on it, through
    a grant, `all_repositories_role`, or the admin role),
  - and the service's own repository filter matches, as for instance services.
  An event whose repository cannot be resolved is never sent to a personal
  service.
- Listing and deleting own services work even with the switch off, so a user can
  always clean up. Creating, updating and testing need it on.

## Events

Per repository events (backup start, success, warning, failure; restore; check;
restore check; schedule failure) all pass through
`_notification_applies_to_repository` in `notification_service.py`. The owner
check goes there, the one place every such sender already calls.

Multi-repository messages (stale backup alert, backup report) are built once for
the whole instance. In phase 1 they skip personal services entirely, and the
personal API stores `notify_on_stale_backup` and `notify_on_backup_report` as off
so a later phase does not start sending to rows created before it existed.

## Phases

| Phase | Scope | Status |
|---|---|---|
| 1 | Schema, admin switch (API field only), personal CRUD and test API, instance API scoped to instance rows, delivery rule for per repository events, multi-repository messages skip personal services | Done (#1736) |
| 2 | UI: Settings, Personal, Notifications lists the user's own services for every role when the switch is on; instance services move to the System section; switch in System settings; user docs for the navigation change | Done (#1743) |
| 3 | Per recipient reports: stale alert and backup report built per personal service from the repositories its owner can view (and its filter); unlock the two event toggles on personal services | Done |

## Decisions (made autonomously, 2026-12-15)

- Separate path `/api/personal-notifications` rather than `/api/notifications/mine`,
  so it can never be shadowed by `/api/notifications/{setting_id}` and the admin
  router's role dependency does not apply to it.
- Switch defaults off; see Model for the reason.
- Admins do not get a view of users' personal services in phase 1. The issue
  asks that users not see each other's channels; an admin audit view can come
  later if asked for. Deleting the user removes them.
- Phase 1 is backend only; the switch has no UI until phase 2, so the feature is
  dormant on upgrade.

## Review decisions (2026-12-16, PR #1736)

- Senders pass a repository name or path, and a name can equal another
  repository's path. For a personal service the event must name exactly one
  repository; an ambiguous one is not sent. Passing repository ids through
  all nine senders is left for a later cleanup.
- The owner check runs again right before each delivery, against the event's
  repository id (not its name, which a rename could move), so a message queued
  behind a slow one stops if access is revoked meanwhile.
- The schema downgrade deletes personal services first, so they never turn
  into instance services.
- Private destinations stay allowed once the switch is on. That is the
  policy the switch exists for; no per-host filter.

## Phase 2 decisions (2026-12-16)

- Routes: Personal > Notifications keeps `/settings/notifications` (now the
  user's own services, shown to every role); instance services move to
  System > Notifications at `/settings/system-notifications`. An admin's old
  bookmark now opens their personal list, one click from the instance one.
- The switch sits at the top of System > Notifications rather than inside the
  System tab's big save form: it is about notification services, it saves on
  toggle, and the admin sees the effect on the same page.
- With the switch off, Personal > Notifications still shows (with a note that
  an admin has not turned it on) so users can find and remove services they
  added earlier, which the API allows. Adding is hidden.
- The stale alert and backup report toggles show disabled on personal services
  until phase 3.

## Phase 3 decisions (2026-12-16)

- Instance services keep the one message for every repository. Each
  personal service gets its own stale alert and report, built from the
  repositories its owner can view, narrowed by its filter. Nothing is sent
  when that leaves no repository (no stale one, for the alert).
- Same schedule, cooldown and report sections as the instance report: the
  admin's Monitoring & Reports settings drive every recipient.
- Recent activity and restore-check verdicts in a personal report are
  filtered by repository id, so a job without a repository never shows there.
- The recheck before each queued delivery, for a message with no single
  event repository, asks only that the switch is on and the owner active;
  the repositories were chosen for that owner when the message was built.

