---
title: Authentication and SSO
nav_order: 8
description: "Local auth, TOTP, passkeys, OIDC SSO, and trusted-header authentication"
---

# Authentication and SSO

Borg UI supports these auth options:

| Option | Use when |
| --- | --- |
| Local auth | You want Borg UI to manage usernames and passwords |
| TOTP | Local users should add authenticator-app codes and recovery codes |
| Passkeys | Local users should sign in with WebAuthn passkeys instead of typing a password |
| Built-in OIDC SSO | Borg UI should authenticate users through an OIDC provider |
| Trusted-header auth | A reverse proxy authenticates users and passes trusted headers |
| No auth | Local development only |

Do not expose trusted-header auth or no-auth mode directly to users.

## Local Auth

Local username/password auth is the default. Local password-backed accounts can also use TOTP and passkeys.

The first admin user is created with:

```text
admin / admin123
```

The first login with `admin123` has to replace it: until then the account can do nothing else, in the web UI and over the API. Whoever signs in first chooses the new password, so set your own first password before Borg UI can be reached from a network:

```yaml
environment:
  - INITIAL_ADMIN_PASSWORD=change-this-password
```

## Sessions

Each sign-in (password, TOTP, passkey or OIDC) starts a login session on the server, and its access tokens belong to it. A session ends:

- on logout (that session only)
- `SESSION_MAX_LIFETIME_MINUTES` after the sign-in (default 7 days), however often its token is refreshed
- when the password is changed or reset, TOTP is turned on or off, a passkey is removed, or an OIDC identity is unlinked: the user's other sessions end, the one that made the change stays (an administrator's password reset ends all of them)
- when the account is disabled or deleted

Personal access tokens are not sessions; revoke them under API tokens. In trusted-header and no-auth mode there are no sessions.

After upgrading from a version without server-side login sessions, existing access tokens keep their original expiry but cannot refresh. Sign in again to start a new session. Logout with an old token, or an account security change that revokes sessions, also invalidates that user's other old tokens.

## Two-Factor Authentication (TOTP)

Borg UI supports authenticator-app TOTP for local accounts.

Users can enable or disable TOTP from:

```text
Settings > Account
```

Setup requires the user's current local password. Borg UI shows a QR code, the raw secret, and recovery codes. Save the recovery codes before finishing setup.

After TOTP is enabled, password login requires a TOTP code or a recovery code. Disabling TOTP also requires the current password and a valid TOTP or recovery code.

TOTP protects local Borg UI login. For SSO-only deployments, enforce MFA in the identity provider.

## Passkeys

Borg UI supports WebAuthn passkeys for local sign-in.

Users can add and remove passkeys from:

```text
Settings > Account
```

Adding a passkey requires the user's current local password. After registration, the login page shows **Sign in with passkey** and also supports browser passkey autofill when available.

Passkeys are local Borg UI credentials. In an SSO deployment they can coexist with OIDC only while local login is enabled.

Requirements:

- the account must have a local password
- the browser and device must support WebAuthn
- passkey registration and login must happen from HTTPS for non-localhost deployments
- the public Borg UI URL must be stable; passkeys are bound to the browser origin, including scheme, host, and port

For production, put Borg UI behind a reverse proxy or orchestrator that serves a
stable HTTPS URL such as `https://backups.example.com`. `http://localhost` is
acceptable for local development, but non-localhost HTTP origins are not
passkey-ready. See [Reverse Proxy](reverse-proxy) for the supported deployment
path.

## Built-in OIDC SSO

Use built-in OIDC when Borg UI should talk directly to your identity provider.

OIDC users can still use local password, TOTP, and passkey login only if their Borg UI account has local credentials and local login remains enabled.

Configure it in:

```text
Settings > System > OIDC
```

Create an OIDC client in your identity provider and register this callback URL:

```text
https://backups.example.com/api/auth/oidc/callback
```

For a sub-path deployment:

```text
https://example.com/borg-ui/api/auth/oidc/callback
```

The browser-facing Borg UI URL and API URL should be the same public origin. Split-origin setups need extra CORS/cookie work and are not the normal deployment path.

## OIDC Settings

Minimum settings:

| Setting | Meaning |
| --- | --- |
| Enabled | Shows SSO on the login page |
| Provider name | Button label on the login page |
| Discovery URL | Provider `.well-known/openid-configuration` URL |
| Client ID | OIDC client ID |
| Client secret | OIDC client secret |
| Scopes | Usually `openid profile email` |
| Token auth method | `client_secret_post` or `client_secret_basic` |

The discovery URL must use HTTPS, except for localhost development.

If Borg UI builds the wrong callback URL behind a proxy, fix the forwarded headers or set:

```yaml
environment:
  - PUBLIC_BASE_URL=https://backups.example.com
```

You can also set a redirect URI override in the OIDC settings when the provider needs an exact custom value.

## Claims

Default claim names:

| Setting | Default |
| --- | --- |
| Username claim | `preferred_username` |
| Email claim | `email` |
| Full name claim | `name` |

Nested claims can be written with dots, for example:

```text
resource_access.borg-ui.role
```

If the username claim is missing, Borg UI falls back to `sub`, then to the email prefix when possible.

## New Users

OIDC new-user modes:

| Mode | Behavior |
| --- | --- |
| `deny` | Unknown SSO users cannot log in |
| `viewer` | Unknown SSO users are created immediately with the configured default roles |
| `pending` | Unknown SSO users are created inactive and need admin approval |
| `template` | Unknown SSO users copy roles and repository permissions from a template user |

Pending users appear in:

```text
Settings > Users
```

## Roles

Global roles:

- `viewer`
- `operator`
- `admin`

All-repositories roles:

- `viewer`
- `operator`

Borg UI can read roles from OIDC claims when configured. Role claim values must match Borg UI role names.

Admin role claims are only honored when the user also belongs to one of the configured admin groups. This prevents a loose role claim from granting admin access by itself.

If no valid role claim is present, Borg UI uses the configured default role.

See [Access Control](access-control) for what each role can do.

## Account Linking

Existing local users can link SSO from:

```text
Settings > Account
```

After the identity provider sends you back, Borg UI shows the identity it received and asks you to confirm. The link is made only when you confirm it, signed in to the same account and in the same browser that started it, within five minutes.

Sign-in and linking must finish in the browser that started them. Opening the provider link in another browser or on another device ends with an error; start again from the browser you use for Borg UI.

If an OIDC login matches an existing local username but that account is not linked, Borg UI asks for account linking instead of silently taking over the local account.

Users can unlink SSO only when local auth is still enabled and the account has a local password.

## Disable Local Auth

After OIDC works, you can disable local password, TOTP, and passkey login from the OIDC settings.

Do this only after at least one active admin has successfully linked or logged in through OIDC. Otherwise you can lock yourself out.

## Trusted-Header Auth

Use trusted-header auth when another system, such as Authelia, Authentik proxy mode, OAuth2 Proxy, or Cloudflare Access, authenticates users before requests reach Borg UI.

Environment:

```yaml
environment:
  - DISABLE_AUTHENTICATION=true
  - PROXY_AUTH_HEADER=X-Forwarded-User
  - PROXY_AUTH_ROLE_HEADER=X-Borg-Role
  - PROXY_AUTH_ALL_REPOSITORIES_ROLE_HEADER=X-Borg-All-Repositories-Role
  - PROXY_AUTH_EMAIL_HEADER=X-Borg-Email
  - PROXY_AUTH_FULL_NAME_HEADER=X-Borg-Full-Name
```

Rules:

- only the trusted proxy can reach Borg UI
- the proxy must strip incoming user-controlled auth headers
- the proxy must set the configured headers itself
- bind Borg UI to localhost or isolate it on a private Docker network
- set `TRUSTED_PROXIES` to the proxy's address so identity headers from any other peer are refused

If users can reach Borg UI directly, they can spoof the headers. With the default `PROXY_AUTH_HEADER`, Borg UI also reads `X-Remote-User`, `Remote-User` and `X-authentik-username`; a request that names different users in these headers is refused.

## No-Auth Mode

No-auth mode is for local development only:

```yaml
environment:
  - ALLOW_INSECURE_NO_AUTH=true
```

Do not use it on a networked deployment.

## Troubleshooting

### Redirect URI mismatch

The callback URL registered with the provider must match Borg UI's callback URL exactly. Check `PUBLIC_BASE_URL`, proxy forwarded headers, `BASE_PATH`, and any redirect URI override.

### SSO button is missing

OIDC must be enabled.

### Passkey login is missing

Passkey login is hidden when local login is disabled for OIDC. It also needs browser WebAuthn support and a registered passkey for this Borg UI origin.

### TOTP code is rejected

Check the device clock, try a recovery code, and confirm the user is entering the code for this Borg UI account.

### Passkey registration fails

Confirm that the account has a local password, the current password is correct, and Borg UI is being accessed through the same public origin users will use later.

### Login fails after provider callback

Check that the client secret is saved, then check the discovery URL, client ID, token auth method, scopes, and provider logs.

### User is pending

Approve the user in Settings > Users, or change the new-user mode.

### Role mapping does not grant admin

Configure a group claim and admin groups. Admin role claims without a matching admin group are ignored.

### Local auth was disabled too early

Use container/database access to restore local auth or fix the OIDC settings. Treat this as administrative recovery access.
