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
* These rules apply to TypeScript and Vue just as to Python. The `use` prefix of the API
  functions in `MedLog/frontend/composables/` is a project convention, not a reason to shorten
  anything else; `props`, `emit` and `event` are fine as they are.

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
* Frontend: use npm with `package-lock.json`, the Node version from `.nvmrc` and exact
  dependency versions. `npm run lint` and `npm run build` (which runs the type check) pass in
  `MedLog/frontend` before a change is considered done, as in CI. There is no frontend test
  suite yet, so also try the change in the browser (`npm run dev`, which proxies `/api` to the
  backend on `localhost:8888`).

## Clear separation of layers (frontend)

`MedLog/frontend/` is a Nuxt 3 single page app (`ssr: false`) built with Nuxt UI 2, Pinia and
Tailwind. It reaches the backend only through the client that `nuxt-open-fetch` generates from
`MedLog/openapi.json`.

| Layer | Folder | Holds | Does not hold |
|---|---|---|---|
| Pages | `pages/` | one route each: read the route params, load data through stores or API functions, arrange components, report errors | reusable UI, request details |
| Components | `components/`, grouped by topic (`Interview/EditModal.vue` becomes `<InterviewEditModal>`) | reusable UI; data comes in through props, changes go out through emits or `defineModel` | API calls, route parsing |
| API functions | `composables/` | one backend call per file, named `use<Verb><Thing>` (`useGetInterview`, `usePatchStudy`) | UI state, toasts |
| Stores | `stores/` | state shared by several pages (current user, studies, access, config), loaded through API functions | state of a single page |
| Helpers | `utils/`, `type-helper.ts`, `constants.ts` | pure functions, type guards for API errors, option lists with German labels | API calls |
| Plugins | `plugins/` | app wide hooks (401 leads to the login page, global error toast) | |

* **API calls live in `composables/`.** A page, component or store that needs data calls an API
  function. If no fitting function exists, add one instead of calling the client in place.
* An API function calls `$medlogapi`, not `useMedlogapi`: the latter is built on `useFetch`,
  which is meant for component setup, while these functions run from click handlers and store
  actions. Each file has one named export with the file's name and a declared return type; the
  function returns the typed data and throws on error.
* Types come from `#open-fetch-schemas/medlogapi`. Never write a request or response type by hand
  that the schema already has. A backend change to the API regenerates `MedLog/openapi.json` in
  the same change, and the frontend must still build afterwards.
* Nothing is loaded from third parties at runtime: icons are bundled (`icon.provider: 'none'`)
  and fonts come from `public/fonts`. An icon that only a Nuxt UI stock component uses is not
  found by the icon scan, so add it to `icon.clientBundle.icons` in `nuxt.config.ts`.

## Access in the UI

* The UI decides what to show from the capabilities the server reports
  (`GET /api/user/me/access`, `GET /api/study/{study_id}/access/me`), read through one store.
  Pages and components never check role names or role flags.
* Hiding a control is a convenience, not protection. The server decides, so every action still
  handles a 403.
* Show the `detail` of a refusal (`AccessDeniedResponse`, already German) as it is, through
  `useGetErrorMessage`; do not replace it with a generic text.

## Components, errors and types (frontend)

* Components and pages use `<script setup lang="ts">`. Props and emits are declared with types:
  `defineProps<{ ... }>()` with `withDefaults`, `defineEmits<{ save: [value: ...] }>()`, and
  `defineModel` for `v-model`.
* Use Nuxt UI (`U...`) and the shared pieces (`DZDUIModal`, `ConfirmationModal`, `ErrorMessage`)
  before building a new widget. Layout uses Tailwind classes; `<style scoped>` only holds what
  Tailwind cannot express, and empty style blocks are removed.
* Option lists for API enums live in `constants.ts`, typed by the schema enum.
* **Errors are reported where the action started.** The page or component catches the error and
  shows a toast with a German title saying what failed and
  `description: useGetErrorMessage(error)`. `plugins/error-handler.ts` is a fallback for what
  slipped through, not the plan. A 401 is handled centrally; do not handle it locally.
* TypeScript runs strict and the build type checks. No `any`, no `@ts-ignore`, and no
  `eslint-disable` without a comment saying why. Narrow `unknown` errors with the guards in
  `type-helper.ts`; use `as` only where the type system cannot know, such as route params.

## Texts

* UI texts are German. Code, comments, commit messages and developer docs are English.
* Refusals (403) carry a reason the UI can show: what is missing and who can do it instead.
