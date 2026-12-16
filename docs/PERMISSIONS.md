# MedLog: Users, Roles and Study Permissions

MedLog has two independent permission layers that work together:

1. **Global roles** control what a user can do across the entire system.
2. **Study permissions** control what a user can do within a specific study.

---

## Global Roles

A user can hold zero or more of the following roles.

| Role | Config name | What the role allows |
|---|---|---|
| Admin | `medlog-admin` | Full access to everything. Implicit full access to all studies without needing an explicit study permission. Can manage users, studies, and all data. |
| User manager | `medlog-user-manager` | Can create, change and deactivate user accounts (accounts with rights beyond single studies only an admin changes) and give any study role on any study, study admin included. Sees all studies, but holds no data rights itself. Cannot give instance roles. See the note on delegation below. |
| Study coordinator | (none, use `ROLE_MAPPING` with role key `study_coordinator`) | Can create, clone and configure studies and give any study role on any study to other accounts, study admin included. Sees all studies, but holds no data rights itself. Cannot create or change user accounts and cannot give instance roles. See the note on delegation below. |

A user with no global role is a plain user. They can only access studies where they hold an explicit study permission.

Global roles can be assigned:
- Manually by an admin in the user management interface.
- Automatically on every OIDC login via `ROLE_MAPPING` (see below).

---

## Study Permissions

Study permissions are granted per user per study. A single record holds three independent flags.

| Flag | Default | What it allows |
|---|---|---|
| `is_study_viewer` | on | Read access to all data in the study. |
| `is_study_interviewer` | off | Everything a viewer can do, plus creating and editing interview entries. |
| `is_study_admin` | off | Everything a viewer can do, plus managing which users have access to this study. Does **not** grant system-wide user management. |

Flags are independent, so a user can for example be both an interviewer and a study admin without being a system-level user manager.

Study permissions can be set:
- Manually by a user manager or a study admin via the permissions interface.
- Automatically on every OIDC login via `STUDY_PERMISSION_MAPPING` (see below).

---

## What each role can do: quick reference

| Action | Plain user | Study admin | User manager | Admin |
|---|:---:|:---:|:---:|:---:|
| View study data | own studies only | own studies only | no (sees the studies, not their data) | all studies |
| Create interviews | if `is_study_interviewer` | if `is_study_interviewer` | no | yes |
| Delete interviews | own ones if `is_study_interviewer`, only without intakes and within `INTERVIEW_SELF_DELETE_WINDOW_HOURS` | any in own study | no | any |
| Manage study memberships | no | own study | all studies | all studies |
| Create / deactivate users | no | no | yes | yes |
| Assign global roles | no | no | no | yes |
| Revoke API tokens of other users | no | no | yes | yes |
| Access all studies without explicit permission | no | no | sees the studies, no data | yes |

**Delegation by user managers and study coordinators.** "No data rights" describes the role holder's own account, not a barrier. Nobody can give rights to their own account, but a study coordinator can give any study role, study admin included, to any other account. A user manager can additionally create an account with a password, or set the password of an account that holds only study grants and does not log in through the identity provider, and give that account any study role. Nothing in the access model stops either role from reaching study data that way. What stands in the way is the audit log, shown as "Verlauf" in the UI: every account change and every grant is recorded with who did it. Give these roles only to people you would also trust with the data, and review the audit log for grants they gave, above all to accounts a user manager created.

---

## OIDC Login Behaviour

When a user logs in via OIDC the following happens on **every** login, not just the first one.

### User profile

The fields below are always updated from the current OIDC claims.

| Field | Source claim |
|---|---|
| Display name | configured via `USER_DISPLAY_NAME_CLAIM` (default: `display_name`) |
| E-mail address | configured via `USER_MAIL_CLAIM` (default: `email`) |
| E-mail verified | standard `email_verified` claim |

### Global roles (`ROLE_MAPPING`)

The user's global roles are **fully replaced** with whatever the current OIDC group membership maps to. If a user was removed from every mapped group, all their OIDC-derived roles are removed on the next login.

Configuration example:

```json
"ROLE_MAPPING": {
  "idp-group-admins":       ["medlog-admin"],
  "idp-group-user-managers":["medlog-user-manager"]
}
```

Groups listed in `ROLE_MAPPING` are also matched directly against the role names `medlog-admin` / `medlog-user-manager` without needing an explicit mapping entry.

### Study permissions (`STUDY_PERMISSION_MAPPING`)

OIDC can grant and revoke specific permission flags on specific studies based on group membership.

Configuration example:

```json
"STUDY_PERMISSION_MAPPING": {
  "MyStudy": {
    "idp-group-interviewers": ["is_study_interviewer"],
    "idp-group-exporters":    ["is_study_viewer"],
    "idp-group-study-admins": ["is_study_admin"]
  }
}
```

Each key under the study name is an OIDC group. Its value is a list of permission flags to grant when the user is a member.

**OIDC only touches the flags it is configured to manage.** If the mapping for a study only mentions `is_study_interviewer`, the `is_study_admin` and `is_study_viewer` flags are never read or changed by OIDC, regardless of group membership.

#### Multiple groups, same study

A study can appear under multiple OIDC groups. The resulting permissions are the union of all matched groups. A user in both `idp-group-interviewers` and `idp-group-study-admins` gets both `is_study_interviewer` and `is_study_admin`. Losing membership in one group revokes only the flags that group was responsible for; the others remain.

#### Automatic study creation (`AUTO_CREATE_STUDY_FROM_MAPPING`)

By default, if a study named in `STUDY_PERMISSION_MAPPING` does not exist in the database, MedLog logs a warning and skips it. Setting `AUTO_CREATE_STUDY_FROM_MAPPING=true` on the provider instead creates the study automatically the first time any OIDC login triggers that mapping entry. This is convenient when studies are defined entirely through the OIDC configuration and do not need to be created manually beforehand.

---

## Permission management in the web client

When roles and study permissions come from OIDC group mappings, editing them in the web client is misleading: every change is overwritten on the user's next login. MedLog therefore tells the client to hide those controls.

Two independent signals carry that information:

* `GET /api/config/branding` returns `disable_ui_permission_management`. It is `true` exactly when `ACCESS_MANAGEMENT_MODE` is `idp`, where the identity provider manages all rights. In the default `mixed` mode (any OIDC mapping configured) rights from the identity provider and rights given in MedLog stand side by side, so the controls stay visible. The old setting `DISABLE_UI_PERMISSION_MANAGEMENT` still works: `true` means `idp` when an OIDC provider has a `ROLE_MAPPING` or `STUDY_PERMISSION_MAPPING`, otherwise `mixed`. `ACCESS_MANAGEMENT_MODE=idp` without any such mapping stops the start, because nobody could then get lasting rights.
* Every study returned by the API carries `oidc_managed_permissions` (the study role keys, such as `interviewer` or `study_admin`, that `STUDY_PERMISSION_MAPPING` gives on it, across all providers; old flags are reported as the role they translate to) and the convenience flag `is_oidc_permission_managed`. A mapping references the study by its key or, in the old form, by its exact display name. An empty list means no mapping references that study.

The split is deliberate: the global flag comes from `ROLE_MAPPING` (global roles), the per-study fields from `STUDY_PERMISSION_MAPPING`. A client hides a study's permission controls when *either* signal applies.

Both are hints for the web client. The API enforces the mode itself: in `idp` mode it refuses manual grants as well, except an emergency grant by an admin with a reason and an end within `ACCESS_BREAK_GLASS_MAX_DAYS`. Deactivating a user is *not* covered by this: nothing in the OIDC login path touches `deactivated`, so deactivation stays possible in every mode.

### Renaming an OIDC-mapped study

`STUDY_PERMISSION_MAPPING` should reference studies by their **key**, which does not change on rename. The old form, a reference by **display name**, is still accepted and matched exactly. A reference that is the key of one study and the display name of another counts for the study with that key; the server logs an error naming both studies, since a display name written before the upgrade can become the key of another study. Renaming a study mapped that way silently detaches it from the mapping: the study keeps the permissions it already has, but they are no longer synced, and with `AUTO_CREATE_STUDY_FROM_MAPPING` enabled the next login recreates a second study under the old name. `is_oidc_permission_managed` exists so the client can warn before such a rename.

---

## Manual permissions and OIDC: who wins?

A user manager can always grant permissions manually in addition to or instead of what OIDC provides. The two sources coexist as follows.

| Situation | Result |
|---|---|
| OIDC grants a flag, user manager also sets a **different** flag | Both are kept. OIDC revocation only affects the flag OIDC manages. |
| OIDC grants a flag, user manager explicitly sets the **same** flag | User manager takes ownership. OIDC will no longer revoke that flag, even if the user leaves the group. |
| OIDC revokes a flag, user manager had never touched it | Flag is revoked. |
| All OIDC-granted flags for a study are revoked and no manual flags remain | The permission record is deleted entirely. |

In short: once a user manager explicitly sets a flag, that flag belongs to the user manager and is immune to OIDC revocation. To remove it, the user manager (or an admin) must revoke it manually.

---

## First login and account creation

If `AUTO_CREATE_AUTHORIZED_USER` is enabled (the default), a MedLog account is created automatically on first OIDC login. The account inherits the display name, e-mail, and permissions derived from group membership at that moment.

If `PREFIX_USERNAME_WITH_PROVIDER_SLUG` is enabled, the username is prefixed with the OIDC provider's slug (e.g. `myidp_john.doe`) to avoid conflicts when multiple OIDC providers are configured. Every login finds its account by this prefixed name.

If `AUTO_CREATE_AUTHORIZED_USER` is disabled, only users who already have an account can log in via OIDC.

### Pre-registration

User management can create an account before its first OIDC login (`POST /api/user` with `"expected_auth_source": "oidc"`, no password). Rights can then be granted to it right away, also by study admins, who find it in the user directory. The first OIDC login with exactly that user name (including the provider prefix, if enabled) uses the account and its rights. This also works with `AUTO_CREATE_AUTHORIZED_USER` disabled, which makes pre-registration the way to admit individual people.

---

## Summary: permission sources

| Source | Global roles | Study permissions |
|---|---|---|
| Manual (admin) | Can assign any role | Can grant/revoke any flag |
| Manual (user manager) | Cannot assign global roles | Can grant/revoke any flag |
| Manual (study admin) | No | Can grant/revoke flags within own study |
| OIDC `ROLE_MAPPING` | Fully replaces on every login | No |
| OIDC `STUDY_PERMISSION_MAPPING` | No | Synced on every login; respects manual ownership |
