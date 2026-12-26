---
title: Users and security
description: Manage Cinebarn accounts and 2FA, understand the fail-closed bootstrap, and put the portal behind HTTPS.
---

# Users and security

## Accounts

**Admin → Users** creates accounts, shows last-login times, forces a password reset, and deletes accounts. Roles are admin and user. Admin actions need the admin role.

Sign-in supports passwords with 2FA, and optionally Plex, Jellyfin, Emby or an OpenID Connect provider. After an admin changes a password, that user must set a new one. Changing a password signs out every other session.

**Authenticator app.** Anyone can turn on an authenticator app (Google Authenticator, 1Password, Aegis and similar) under Account > Security: scan the QR code, confirm with one code, and save the 10 single-use recovery codes. From then on sign-in asks for the app code instead of an emailed code. Turning it off needs the password and a code. If someone loses their phone and recovery codes, open their entry in Users and choose **Reset authenticator app** (it is logged). Under Account > Security an admin can also switch on **Require an authenticator app for admin accounts**; it is off by default, so set up your own first. When it is on, an admin without an authenticator app is blocked from admin pages by the server (403 `totp_enrol_required`) until they enrol. Enabling an authenticator app signs out the user's other sessions. Keep `JWT_SECRET` constant: if it is rotated or lost, every authenticator user is locked out until you run `python3 main.py totp-reset <username> --yes` on the host (dry run without `--yes`).

**Sign in with Jellyfin or Emby.** Set up the Jellyfin or Emby integration first (Admin > Setup), then turn on **Let people sign in with Jellyfin** (or Emby) under Account > Security > Admin policy. A "Sign in with Jellyfin" button appears on the sign-in card; people type their Jellyfin username and password into the sign-in form and press it. The portal asks your configured server to check them and never keeps the password. The account is matched by the server's user id, not the name. The same choices as Plex apply for an account nobody has linked (refuse by default, or create a requester), people link under Account > Security with their Jellyfin login, and an admin can remove a link (`DELETE /api/v1/admin/users/{id}/media-link`). Linking asks for the person's portal password as well as their Jellyfin login. A link is tied to the server it was made on (its server id): if you point the integration at a different server, existing links stop working and people link again. The second step (authenticator app or emailed code) is always asked for. Use an `https://` server URL where you can: the password travels to that server.

**Sign in with OIDC.** Works with any OpenID Connect provider that supports the authorization code flow (Authentik, Keycloak, Authelia, Google and similar). Under Account > Security > Admin policy, enter the provider's **issuer URL** (https only), the **client ID** and the **client secret**, and choose the button name. Enter the **redirect URI**: the full callback URL of this portal, for example `https://portal.example.com/api/v1/auth/oidc/callback` (https required; plain http only for localhost), and register that exact value at the provider. The portal sends only this value, never one taken from the request, and the sign-in button stays hidden until it is saved. Save, then turn on **Let people sign in with OIDC**. A "Sign in with <name>" button appears on the sign-in card only while it is on. The client secret is stored encrypted and is never shown again; leave it blank to keep it. People link their account under Account > Security (it asks for their portal password, then sends them to the provider). An account nobody has linked is refused by default, or you can let it create a requester account. Accounts match on the provider's subject id, never on an email or username, and a link stops working if you change the issuer (people link again). Authenticator-app and emailed-code users are always asked for their code after the provider sign-in. The provider must be reachable over https and must not redirect its discovery, token or key endpoints.

**Sign in with Plex.** Set up the Plex integration first (Admin > Setup). Then turn on **Let people sign in with Plex** under Account > Security > Admin policy. A "Sign in with Plex" button appears on the sign-in card. Choose what happens for a Plex account nobody has linked: refuse it (default; people sign in with their password once and press **Link my Plex account** under Account > Security), or create a requester account with the default permissions from the request policy. The Plex account must have access to your configured Plex server. Plex sign-in always asks for the same second step as a password sign-in: people with an authenticator app are asked for the app code, and people with emailed codes turned on get the emailed code. Tick **Ask for the authenticator app after a Plex sign-in too** to also refuse Plex sign-in for people who have neither. Users link and unlink under Account > Security with their portal password (accounts with no password cannot link); an admin can remove a link from the user's row (`DELETE /api/v1/admin/users/{id}/plex-link`). Accounts created by Plex have no password, so they cannot unlink.

## Permissions, approval and quotas

Each user has a set of permissions: add titles, auto-approve, manage requests, manage library, transcode, manage users and admin. Admins hold all of them. After an upgrade every existing user keeps adding directly (add plus auto-approve), so nothing changes until you lower it.

- A user without auto-approve creates a pending request. Nothing is sent to Radarr or Sonarr until someone with manage-requests approves it (`POST /api/v1/requests/{id}/approve`) or declines it (`.../decline`, with an optional reason). The requester gets an email either way if email is set up and they have not opted out.
- Set permissions per user with `PUT /api/v1/admin/users/{id}/permissions`. You cannot edit your own permissions, you can only grant or revoke permissions you hold, and only an admin can grant or revoke admin or manage-users.
- `PUT /api/v1/admin/users/request-policy` (admin) sets the default permissions for new users and the request quotas (`quota_movie_limit`, `quota_tv_limit`, `quota_days`; 0 means unlimited). Per-user quota overrides go through the permissions endpoint. Admins and request managers are exempt from quotas; at the limit a user gets a 429 with a clear message.

### Approving requests and editing permissions in the UI

- **Approvals** (nav link, or More on a phone) is visible to admins and anyone with manage-requests. It lists pending requests first with the requester, title, type, folder, quality profile, seasons and date; filter by status. Approve adds the title to Radarr or Sonarr; Decline asks for an optional reason in a dialog and the requester sees it under My Requests. The nav badge shows the pending count. If someone else decided first you get a "no longer pending" message; if Radarr or Sonarr refuses, the request stays pending.
- **Users** > Edit has a **Role** preset: Requester (add only; requests wait for approval), Trusted (adds directly), Moderator (also manages requests), Admin, or Custom, which shows a checkbox per permission. It also has movie/TV quota overrides (blank uses the global limit, 0 is unlimited). Controls you cannot change are disabled: your own account, admin accounts (unless you are an admin), permissions you do not hold, and admin or manage-users (admins only). The server enforces the same rules.
- **Users** > "New-user defaults and quotas" sets the permissions new accounts get and the global quotas. Only an admin can save it.

## Recovery codes

Forgot Password and 2FA use one-time codes sent by email. A phone second factor has no SMS sender, so its codes are emailed to the account's email address too. Codes expire after 10 minutes and lock after 5 wrong guesses. Pending codes are stored in the database as hashes, so they survive a restart.

## Defaults that fail closed

- There is no default admin password. Without `INITIAL_ADMIN_PASSWORD` no admin exists.
- There is no default `JWT_SECRET`. If unset, a random one is generated and saved with mode 0600 next to the database.
- Integration API keys, tokens and the SMTP password are stored encrypted under a key derived from `JWT_SECRET`. Keep `JWT_SECRET` persistent (without that they are stored unencrypted, with a warning in the log) and do not store it with database backups. Changing it means entering them again. The OIDC client secret and authenticator-app secrets are encrypted too.

## Put it behind HTTPS

The portal is not defended against being exposed to the internet without TLS. Terminate TLS at a reverse proxy or the Helm ingress. With `COOKIE_SECURE=auto`, the session cookie is marked `Secure` when the request arrives over HTTPS or with `X-Forwarded-Proto: https`.

By default anyone signed in can add titles to Radarr or Sonarr without approval. Remove auto-approve from a user (or lower the default for new users) to put their requests in the approval queue.

The full list of controls and what is out of scope is in the [threat model](../THREAT_MODEL.md). Report vulnerabilities through the repository's [security policy](https://github.com/ohallord/cinebarn/security/policy), not a public issue.
