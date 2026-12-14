# Project rules for contributors and coding agents

These rules apply to every change in this repository, written by people or by coding agents.
When existing code breaks one of them, do not copy the pattern; fix it when you touch that code
anyway.

## Readability first

Code is read far more often than it is written. Optimise for the next reader.

* **No unnecessary abbreviations.** Write names out in full: `capability`, `context`,
  `study_id`, `interview`, `grant`, `row`, `event`, not `cap`, `ctx`, `sid`, `iv`, `g`, `r`,
  `e`. This includes loop and comprehension variables and caught exceptions (`error`, not
  `exc`/`e`). No short import aliases such as `Capability as C`. Accepted exceptions are
  conventions everybody knows: `sa` for SQLAlchemy, `i` only as a plain integer counter, and
  database name prefixes such as `ix_`, `uq_`, `ck_`.
* **Names say what happens.** A function or method name tells the reader what it returns or
  does without reading the body: `get_if_belongs_to_study`, `list_access_states`,
  `assert_can_delete_interview`, not `get_in_study`, `load`, `check2`. Booleans read as a
  statement (`is_deactivated`, `has_intakes`).
* **Comments explain why, not what.** Say why a rule exists or why the obvious way does not work.
  Do not narrate the code line by line.
* Keep functions small enough to be understood without scrolling; prefer one clear path over
  clever shortcuts.

## Clear separation of layers (backend)

`MedLog/backend/medlogserver/` is split into layers. Each layer only talks to the ones below it.

| Layer | Folder | Holds | Does not hold |
|---|---|---|---|
| Models | `model/` | SQLModel tables, API request and response models, pure validation | queries, HTTP |
| Database access | `db/` | every query, in CRUD classes (`...CRUD`), one module per table or topic | HTTP status codes, access decisions |
| Access control | `access/` | capabilities, roles, the pure resolver, route guards, ownership rules | `select()` or any other query |
| API | `api/` | FastAPI routes: parse the request, call guards and CRUDs, shape the response | queries, business rules that belong in `db/` or `access/` |
| Worker | `worker/` | background jobs, calling CRUDs | |
| Migrations | `db_migrations/` | Alembic revisions | imports of current app models for data changes |

* **Queries live in `db/`.** A route or an access helper that needs data calls a CRUD method
  (for example `InterviewCRUD.get_if_belongs_to_study`). If no fitting method exists, add one to
  the CRUD class instead of writing the query in place.
* **Access decisions live in `access/`.** Routes declare their rule (`RequireStudy`,
  `RequireGlobal`, `RequireAnyStudy`, `public`, `login_only`, `in_handler`); they never check
  role names themselves. The route registry test refuses a route without a rule.
* Objects addressed through a study in the path are loaded only through that study, so an id of
  another study answers 404 exactly like a missing one.

## Database and migrations

* Every schema change ships with an Alembic revision that runs on SQLite and PostgreSQL, and a
  test that runs it on both (`tests/tests_*migration*.py`).
* Data migrations use typed `sa.table()` constructs (SQLite stores UUIDs as hex), freeze the
  values they depend on inside the revision, and are idempotent where a database built from the
  current models (`create_all`) may already contain the change.
* The export format of study data does not change without an explicit decision.

## Tests

* Run the backend suite on both databases (`run_backend_tests_with_sqlite.sh`,
  `run_backend_tests_with_postgres.sh`) before a change is considered done.
* Tests that need neither the live server nor the shared test database carry
  `pytestmark = pytest.mark.no_live_server`; database tests of that kind use the `isolated_db`
  fixture.
* Name tests after the required behaviour (`test_interviewer_can_not_delete_interview_of_someone_else`), not
  after the mechanism.
* No test waits for a timeout: check preconditions once and fail early with a clear message.

## Texts

* UI texts are German. Code, comments, commit messages and developer docs are English.
* Refusals (403) carry a reason the UI can show: what is missing and who can do it instead.
