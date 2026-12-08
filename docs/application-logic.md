# Application Logic

## Core Concepts

DZDMedLog is built around five nested entities. Understanding how they relate to each other is the key to understanding the whole application.

```
Study
 └── Event  (a visit / timepoint, e.g. "Baseline", "Month-6")
      └── Interview  (one session per proband per event)
           └── Intake  (one medication entry per interview)
                └── Drug  (looked up from the drug database)
```

### Study

A **Study** is the top-level container. All data lives inside a study. An instance of MedLog can host multiple studies simultaneously. Each study has its own set of users and permissions (see [Permissions](../PERMISSIONS.md)).

A study can be **cloned** (`POST /api/study/{study_id}/clone`, admins only): the clone gets its own name but reuses the setup of the source study, meaning its proband-ID configuration (pattern, error text, normalization, example) and a copy of its complete event structure. Collected data (interviews, intakes) and study permissions are never copied, so a clone starts empty like a freshly created study.

### Event

An **Event** represents a timepoint or visit within a study — for example `Baseline`, `Visit-1`, `Month-6`. Events are ordered and define the structure of data collection over time.

### Proband

A **Proband** is a study participant. Probands are identified by a freeform string ID (case-insensitive by default, configurable via `PROBAND_IDS_CASE_SENSETIVE`). MedLog does not store any personal information about the proband beyond this ID — the ID is expected to be a pseudonym.

### Interview

An **Interview** is one data-collection session: a specific proband at a specific event. An interviewer opens an interview, records all current medications, then closes it. Interviews track start/end time and whether the proband has taken any medications at all.

The answer "no medications taken" (`proband_has_taken_meds` = `false`) and intakes exclude each other: adding an intake switches the answer to `true`, and the answer can only be changed to `false` while the interview has no intakes.

**Deleting interviews:** study admins can delete any interview, together with its intakes. The interviewer who created an interview can delete it themselves while it has no intakes and only within `INTERVIEW_SELF_DELETE_WINDOW_HOURS` hours (default 168, which is 7 days) after it was entered into MedLog. The window counts from when the interview was entered, not from the interview date. The API returns the end of the window as `self_delete_until_utc`.

### Intake

An **Intake** is a single medication entry within an interview. It records:

- The drug (looked up from the drug database)
- Daily dose and dosing interval
- Start and end date of the medication period

Custom / off-label drugs that are not in the drug database can be entered as free-text entries.

#### Plausibility rules

Beyond checking which fields are present and which are mutually exclusive, the backend
rejects combinations of values that cannot be true. A violation returns **422** with a
`detail` object naming the `rule` that broke and the `fields` it concerns, so the client can
show a hint on the right input:

```json
{
  "detail": {
    "rule": "consumed_today_with_past_end_date",
    "fields": ["consumed_meds_today", "intake_end_date"],
    "msg": "'consumed_meds_today' is 'Yes', but 'intake_end_date' is before 2026-06-15, ...",
    "reference": "interview_date",
    "reference_date": "2026-06-15",
    "context": {
      "today": "2026-06-20",
      "interview_date": "2026-06-15",
      "earliest_plausible_date": "1950-01-01"
    }
  }
}
```

`reference_date` is the date the broken rule compared against and `reference` names which
date that is, so a client can put it into its own translated message ("Das Interview wurde
am 15.06.2026 begonnen ...") instead of falling back to the English `msg`. It is `null` for
the rules that compare no date (the ordering and dose rules). `context` holds every
reference date, for a message that needs more than the one the rule used.

Two moving reference dates are used (the date floor below is the third, constant one):

- **The current UTC date** for the "not in the future" rules. Nothing can be recorded for a
  day that has not happened yet, so these have no tolerance: tomorrow is a future date. The
  server has no way of knowing the interviewer's timezone, so in a deployment east of UTC
  the local date is rejected during the first hours of the local day (in Germany between
  00:00 and 01:00 or 02:00 local time), when it is still "tomorrow" in UTC.
- **The day the parent interview was started** (`interview_start_time_utc`) for the "taken
  today" rules. "Today" in the question "was this medication taken today?" is the day the
  proband answered it. Using the server date instead would turn a correct answer into a
  contradiction as soon as an interview stays open across midnight, an interview is entered
  retroactively, or an entry is corrected on a later day. The interview timestamp is stored
  as naive UTC while interviewers work in local time, so these comparisons get one day of
  tolerance in both directions.

| Rule | Rejected because | `reference` |
| --- | --- | --- |
| `end_date_before_start_date` | `intake_end_date` is before `intake_start_date`. Both on the same day is a valid one-day intake. | `null` |
| `start_date_in_future` | The intake has not begun yet, so it cannot be recorded. | `today` |
| `end_date_in_future` | The intake cannot have ended yet. | `today` |
| `consumed_today_with_past_end_date` | `consumed_meds_today` is `Yes` although the intake had already ended on the day of the interview. | `interview_date` |
| `consumed_today_with_future_start_date` | `consumed_meds_today` is `Yes` although the intake had not begun on the day of the interview. | `interview_date` |
| `dose_per_day_negative` | `dose_per_day` is negative. `0` is allowed and is used when the daily dose is unknown. | `null` |
| `as_needed_dose_unit_negative` | `as_needed_dose_unit` is negative. `0` is allowed and is used when the dose is unknown. | `null` |
| `start_date_implausibly_old`, `end_date_implausibly_old` | The date is before the floor `EARLIEST_PLAUSIBLE_DATE` (currently 1950-01-01), which catches typos such as year `0202`. | `earliest_plausible_date` |

These combinations are explicitly **allowed**:

- `consumed_meds_today` of `No` or `UNKNOWN` with any date combination. Not having taken
  the medication today does not contradict an ongoing intake.
- `intake_end_date_option = ONGOING` with any `consumed_meds_today` answer.
- `intake_start_date_option` / `intake_end_date_option` set instead of an exact date. The
  option carries no date, so the rules that need one are skipped.
- Start and end date on the same day.

### Imprecise dates (month only, year only)

When only the month or the year of an intake start or end is known, the date is sent with
`intake_start_date_precision` / `intake_end_date_precision` set to `month` or `year` instead
of a placeholder day. The date is stored as the first day of the period (`2024-03-01` for
March 2024, `2024-01-01` for 2024). The precision defaults to `day` when a date is sent
without it, is `null` when a date option is set instead of a date, and is only accepted
together with its date or date option. Start and end may have different precisions.

An imprecise date stands for a period, and a rule only fails if it is violated for every day
of that period:

| Precision | Earliest day | Latest day |
| --- | --- | --- |
| `day` | the date | the date |
| `month` | 1st of the month | last day of the month |
| `year` | January 1st | December 31st |

| Rule | Compares |
| --- | --- |
| `end_date_before_start_date` | latest end < earliest start |
| `start_date_in_future`, `end_date_in_future` | earliest day > today, so the current month or year is allowed |
| `consumed_today_with_past_end_date` | latest end < interview date minus tolerance |
| `consumed_today_with_future_start_date` | earliest start > interview date plus tolerance |
| `start_date_implausibly_old`, `end_date_implausibly_old` | latest day < `EARLIEST_PLAUSIBLE_DATE` |

Dates entered before the precision existed are exact days. Placeholder days entered before
(usually the 15th) are indistinguishable from real ones and stay as they are.

The rules are collected in `MedLog/backend/medlogserver/model/intake_rules.py` and are
enforced in `IntakeCRUD`, which every write goes through. On **PATCH** they are evaluated
against the *merged* record (stored row plus payload), so a partial update that only sends
`intake_end_date` is still checked against the stored start date. A PATCH only triggers the
rules that concern a field it actually sends: a record that was correct when it was entered
can become contradictory purely through the passage of time, and correcting an unrelated
field weeks later must not be blocked by that.

Existing rows are **not** migrated. The rules apply to new writes only, so contradictory
records created before this validation existed stay as they are.

---

## Workflow

1. An **admin** or **user manager** creates a study and assigns users to it.
2. An **interviewer** selects a study and opens a new interview for a proband at a given event.
3. The interviewer can copy medication entries from the proband's last interview to save time.
4. The interviewer searches the drug database and adds intake entries one by one.
5. The interviewer closes the interview.
6. An **admin** or **study viewer** can export the collected data (see [Export](#export)).

---

## Authentication

> [!IMPORTANT]
> **MedLog requires an external OIDC/OAuth2 provider for production use.**
> A built-in local user system exists, but it is intentionally incomplete: there is no self-registration UI and no plans to add one. Local accounts are intended for development and initial admin bootstrapping only — not as a standalone auth solution.
>
> If you have a strong need for full local-user management without an external identity provider, [open an issue](https://github.com/DZD-eV-Diabetes-Research/DZDMedLog/issues) and let us know.

MedLog supports two login methods:

- **OIDC providers** *(required for production)* — one or more OpenID Connect providers (Keycloak, Authentik, Azure AD, …). Configured via `AUTH_OIDC_PROVIDERS`. Roles and study permissions are derived automatically from OIDC group membership on every login.
- **Local accounts** *(development / bootstrapping only)* — username + password stored in the MedLog database. No self-registration. Accounts can only be created manually by an admin. Can be disabled entirely via `AUTH_BASIC_LOGIN_IS_ENABLED=false` once an OIDC provider is configured.

For OIDC setup details see [Configuration](configuration.md#oidc).

Scripts and other programs authenticate with **API tokens** instead of a browser session. Users can create long-lived, named tokens for their own account if `API_TOKEN_MANAGEMENT_ENABLED` is set, and user managers can revoke the tokens of any user.

Full documentation: [API Tokens](api-tokens.md)

---

## Users, Roles & Permissions

MedLog has a two-layer permission model:

- **Global roles** — `medlog-admin` and `medlog-user-manager`, controlling system-wide capabilities.
- **Study permissions** — per-user, per-study flags: `is_study_viewer`, `is_study_interviewer`, `is_study_admin`.

Full documentation: [PERMISSIONS.md](docs/PERMISSIONS.md)

---

## Drug Database

MedLog requires a drug database to power the medication search. The database is pluggable via the `DRUG_IMPORTER_PLUGIN` setting.

New releases of the drug data are imported by the background worker, automatically or when an administrator starts the update. Until an import has finished, the search keeps using the previous complete release. Failed or interrupted imports are cleaned up and tried again.

Where the drug database provides active substances (MMI Pharmindex), the search also finds drugs by their active substances, matched from the start of a word. Drugs found only through a substance are ranked after the drugs found through their name, codes or other searchable fields, and are marked in the hit list; unlisted drugs entered by users still come last.

Full documentation: [Drug Database](drug-database.md)

---

## Export

Study data (interviews and intakes) can be exported as CSV. Exports are triggered through the web interface by users with at least viewer access. The export job runs in the background worker and the result file is cached in `EXPORT_CACHE_DIR`.

The CSV export has one row per intake. Interviews without intakes (for example answered
with "no meds taken", `interview_proband_has_taken_meds` = `False`) are exported too: one
row per interview after the intake rows, with empty intake and drug columns. In the JSON
export these entries have `intake` set to `null` and empty `drug_codes` / `drug_attrs`.

When an intake is added to an interview that was answered with "no meds taken",
`proband_has_taken_meds` of the interview is set to `true`.

Interviews with `interview_proband_has_taken_meds` = `True` but no intakes can still
occur, for example when an interview was started but never completed, or was entered a
second time under another event. Read them as "unknown", not as "takes no drugs": the
answer may have been wrong, or the intakes were never entered.

Intake start and end dates are exported with the precision they were entered with (see
[Imprecise dates](#imprecise-dates-month-only-year-only)), shown here for the start date:

| Column | Day | Month | Year |
| --- | --- | --- | --- |
| `intake_start_date` | `2024-03-10` | `2024-03` | `2024` |
| `intake_start_date_precision` | `day` | `month` | `year` |
| `intake_start_date_earliest` | `2024-03-10` | `2024-03-01` | `2024-01-01` |
| `intake_start_date_latest` | `2024-03-10` | `2024-03-31` | `2024-12-31` |

`intake_start_date` / `intake_end_date` can therefore contain `YYYY-MM` or `YYYY`. Analysis
scripts that need a full date use the `_earliest` / `_latest` columns. The JSON export has
the same keys and values.

With the MMI Pharmindex, the export has the active substance columns `drug_attr_value_wirkstaerke`
(directly after `drug_attr_value_atc`) and `drug_attr_value_wirkstoffe` with
`drug_attr_reference_code_wirkstoffe` (the MMI molecule IDs, at the end of the drug columns).
They are filled only for intakes on drugs of a release imported with a MedLog version that
reads active substances; intakes on drugs of earlier releases have them empty. See
[Active substances](drug-database.md#active-substances).

---

## Background Worker

A background worker process runs alongside the web server and handles:

- Importing / updating the drug database
- Running export jobs
- Cleaning up expired API tokens, stale logins and old job records

By default the web server starts the worker in a second OS process, after the database migrations and before it serves requests, and stops it when it shuts down. For containerised deployments with multiple replicas it can be separated: set `BACKGROUND_WORKER_START_IN_EXTRA_PROCESS=false` on the web server instances and run a dedicated worker container with `python main.py --run_worker_only`.

Exactly one background worker may run per MedLog instance. When the worker starts, it treats a drug data import that is still marked as running as interrupted: it marks the import as failed, removes its partial drug data and imports the release again (up to `DRUG_IMPORTER_MAX_IMPORT_ATTEMPTS` times). A second worker would do this to an import that is in fact still running.

---

## API

The backend exposes a fully documented REST API. When the server is running, the interactive API docs are available at:

```
http://<host>:<port>/docs
```
