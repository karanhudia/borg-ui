# Stable instance id and offline activation (Kubernetes, air-gapped)

Issue: #1098. Related: #1095 (seat management inside Borg UI).

## Problem

The instance id is a uuid4 minted the first time the licensing row is read
and stored in `licensing_state`. A fresh database means a new id: a
Kubernetes install without persistent storage, a pod rebuilt on an emptied
volume, a bootstrap test against an empty database. Each new id takes a
licence seat, and an offline entitlement issued for the old id stops
importing with "Entitlement instance_id does not match this Borg UI
instance".

Pod rescheduling is not the cause on its own: nothing ties the id to an IP
or hostname. Only losing the stored row does.

Air-gapped installs already have a working import path (signature check,
instance id check, no refresh when no activation URL is set). What they lack
is a durable id and a supported way to get the entitlement document.

## Decisions

1. **`BORG_UI_INSTANCE_ID` pins the id.** When set, it wins over the stored
   value and the stored value is rewritten to match. A Helm chart sets it once
   per release from a Secret, so identity survives rebuilds, reschedules and
   empty databases.
2. **The pinned value must be a UUID.** It is normalised to the canonical
   lowercase form. A minted id is a uuid4, so a pinned id looks to the licence
   server exactly like one it has already seen: no server change is needed.
   A malformed value stops startup instead of being ignored, because ignoring
   it would mint a random id and take a fresh seat, the exact failure this
   fixes. Helm can generate one (`uuidv4`) or derive one (uuidv5 of a stable
   name).
3. **Changing the id drops an entitlement bound to the old id.** The stored
   entitlement is signed for one instance id. Keeping it under a different id
   would break the invariant every import and refresh checks
   (`payload.instance_id == state.instance_id`), and a refresh would send the
   new id with the old entitlement id. So the entitlement fields are cleared
   (status `none`, the same reset as a deactivation) and the reason is stored
   in `last_refresh_error` and logged. The install then activates or imports
   for the new id. To keep a running licence when pinning for the first time,
   set `BORG_UI_INSTANCE_ID` to the id already shown in Settings > License.
4. **Spent trials stay spent.** `trial_consumed` and `trial_features_used` are
   left alone on a rebind: pinning a new id never hands out more local trial
   offers than a fresh database would, and the server stays the judge of
   whether a trial is granted.
5. **No hostname-derived label.** On Kubernetes the hostname is the pod name:
   the same across clusters for a StatefulSet, churning for a ReplicaSet, and
   possibly confidential. A label comes only from `BORG_UI_INSTANCE_LABEL`
   (phase 2); unset means "Not reported".
6. **Licence verification is untouched.** Signature and instance id checks run
   on every import, activation and refresh as before. A pinned id changes
   which id is checked, never whether it is checked.

## Phases

| Phase | Scope | Status |
| --- | --- | --- |
| 1 | `BORG_UI_INSTANCE_ID`: config parsing and validation, pin in `get_or_create_licensing_state`, entitlement dropped on rebind, docs row in `docs/configuration.md` | In review |
| 2 | `BORG_UI_INSTANCE_LABEL`: send on trial, paid activation and refresh; stop sending `HOSTNAME` on trial activation | Blocked on open item A |
| 3 | Offline activation page on borgui.com/license: paste instance id, download signed entitlement JSON | Licence platform repo, open item B |
| 4 | Engineering doc: identity, pinning on Kubernetes, offline activation and import, expiry, turning off the hourly check | After phase 3, so the steps are real |

### Phase 1 detail

- `app/config.py`: `settings.instance_id` from `BORG_UI_INSTANCE_ID`,
  stripped; empty means unset; anything that is not a UUID raises at startup.
- `app/services/licensing_service.py`: the fast path returns the stored row
  only when no id is pinned or the stored id already matches. Otherwise the
  existing lock is taken and the row is created with the pinned id or rebound
  to it. `commit=False` callers still get a flush, not a commit.
- The entitlement reset used by deactivation is split out so the rebind can
  reuse it without committing.

## Open items (licence server side, not built here)

A. **Instance label field.** The trial endpoint takes `hostname`; paid
   activation and refresh take no label. Phase 2 needs the server to accept a
   `label` (or reuse `hostname`) on all three and show it in the seat list.
   Decide the field name before building phase 2.

B. **Offline activation UI.** borgui.com/license needs an "Offline activation"
   section that calls the existing activate endpoint with a pasted instance id
   and returns the signed entitlement as a JSON file in the shape
   `import_offline_entitlement` reads (`payload`, `signature`, `key_id`). It
   consumes a seat like an online activation.

C. **Non-UUID pinned ids.** Phase 1 accepts UUIDs only. If the server is
   confirmed to accept arbitrary strings, the check could relax; nothing
   needs it today.

D. **Renewal for air-gapped installs.** An imported entitlement runs to its
   `expires_at` and then drops to Community. Renewal means downloading and
   importing a new document. Whether paid offline entitlements should be
   issued with the licence's full term (rather than the online refresh
   window) is a server-side issuance decision.
