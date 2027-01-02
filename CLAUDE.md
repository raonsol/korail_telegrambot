# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Architecture Overview

KTX (Korean train) reservation automation with **two channels** — a Telegram bot and a web app (PWA) — sharing one channel-agnostic reservation domain. Reservations always run on the backend, with a dual-mode architecture supporting both lightweight subprocess execution and scalable distributed processing.

### Technology Stack

- **FastAPI**: Telegram webhook, web app REST API, worker callbacks, PWA static files
- **python-telegram-bot**: Telegram Bot API interactions
- **pykorail** (`==0.6.1+korail715`, vendored wheel `vendor/pykorail-0.6.1+korail715-py3-none-any.whl` - upstream 0.6.1 with our local patch): KTX reservation API client library (코레일톡 앱 API, curl_cffi 기반). Deleted from PyPI and GitHub on 2026-11-02 - there is no upstream
- **SQLAlchemy + Alembic**: Users, web sessions, reservations (+30-day history), push subscriptions; schema migrations run on web startup
  - SQLite (local / subprocess mode), PostgreSQL (Docker Celery mode)
- **Redis + Celery**: Optional distributed task processing system (MQ pattern)
- **React + Vite + vite-plugin-pwa** (`webapp/`): Installable PWA with offline shell and Web Push
- **Docker**: Multi-stage build (Node builds the PWA, Python image serves it)
- **uv** (>= 0.12, `pyproject.toml` + `uv.lock`): Python dependencies. `uv add <pkg>` / `uv lock --upgrade-package <pkg>` (bumps only that package); never edit `uv.lock` by hand. `make install` = `uv sync` (`.venv`, incl. the `dev` group); Docker installs the lock into the system Python (`uv export --locked` → `uv pip install --system --require-hashes`, uv removed afterwards); CI runs `uv sync --locked` + `uv run --no-sync pytest`. Docker and CI pin uv `0.12.19`

### Layers

```
Telegram ─webhook─▶ /message ─▶ telegramBot/bot.py (conversation state only) ─┐
Browser (PWA) ────▶ /api/*   ─▶ web/routes_*.py (session cookie + CSRF) ──────┤
                                                                              ▼
                     core/ (channel-agnostic)
                       ReservationService ─ Launcher ─▶ worker (subprocess | Celery)
                       AuthService / UserService            │  pykorail loop (core/runner.py)
                       Notifier ─▶ Telegram, SSE, Web Push  │
                          ▲                                 │
                          └── /internal/events ◀────────────┘ (per-reservation token)
```

### Execution Modes

#### Subprocess Mode (Default/Lightweight)
- **Purpose**: Single-user deployments, development, testing
- **Storage**: SQLite (`DATABASE_URL`, default `sqlite:///./korail_bot.db`) + in-memory conversation state (`userDict`)
- **Background Tasks**: one process per reservation, forked from a `multiprocessing` forkserver that preloads `telegramBot.worker` (~8MB PSS each instead of ~22MB for a fresh interpreter); entry `telegramBot.worker.run_process(spec, log_path)`; the spec travels over the forkserver socket/pipe (never argv)
- **Restart**: workers are `daemon=True`, so they stop with the web server (a non-daemon worker would make every shutdown/reload wait for all reservations). On startup `ReservationService.abort_interrupted()` marks leftover subprocess reservations `error` and notifies users. Do not patch `multiprocessing` internals to keep workers alive
- **Dependencies**: Minimal - only FastAPI web server
- **Scaling**: Vertical scaling only (single server)

#### Celery Mode (MQ Pattern, Distributed/Scalable)
- **Purpose**: Multi-user deployments, production environments
- **Storage**: PostgreSQL (Docker) for users/sessions/reservations; Redis as broker/result backend
- **Background Tasks**: `reservation_task(spec)` published with `task_id=reservation_id`
- **Worker pool**: `CELERY_POOL` (default `threads`; `prefork` optional). The CLI `--pool` default (prefork) overrides `app.conf.worker_pool`, so compose / Makefile pass `--pool=${CELERY_POOL:-threads}`. Concurrency = `CELERY_CONCURRENCY` or `MAX_CONCURRENT_RESERVATIONS`
- **Cancel**: `CeleryLauncher.cancel` writes `status=cancelled` to `reservation_task:{id}` (checked by `should_stop` before every attempt) and revokes; `terminate=True` only with prefork (threads cannot kill)
- **Worker restart detection** (keys in `core/task_state.py`):
  - graceful stop (deploy, `docker stop`): `worker_shutting_down` sets a flag → running tasks stop before their next attempt and report `error` ("예약 워커가 다시 시작되어...") within seconds (threads pool only; compose `stop_grace_period: 40s`)
  - crash / OOM / SIGKILL, or the stop report failed: each worker process refreshes `reservation_hb:{id}` (TTL 60s, every 15s) for its running tasks and deletes it when a task ends; the web server checks every 60s (`ReservationService.detect_lost_workers`) and marks reservations whose state is `running` but have no heartbeat as `error` + sets `cancelled` so a redelivered task does not start. Tasks that never started (no state key) or ran without Redis are left to the 30-min rule
- **Time limit**: the shared loop enforces `spec["max_duration"]` (`RESERVATION_TIMEOUT`, default 3600s) because the threads pool ignores Celery time limits; `visibility_timeout` = 2 × timeout so running tasks are not redelivered
- **Dependencies**: Redis, PostgreSQL, Celery workers
- **Scaling**: Horizontal scaling of workers

Both modes share the same retry loop (`core/runner.py::run_reservation`) and report to `/internal/events`.

**Unreported success** (the ticket is reserved even if the report is lost): `run_reservation` calls `on_success(train_info=, attempts=)` *before* reporting (subprocess: `logs/result_{id}.json`, Celery: `train_info`/`attempts` in `reservation_task:{id}`), then retries the success report with backoff for up to 10 min. Every web-side path that closes a silent reservation (`handle_process_exit`, `abort_interrupted`, `detect_lost_workers`, `expire_stale`) goes through `ReservationService._close_unreported`, which recovers that result (`launcher.recover_success`) as `success` before falling back to `error`. A late `success` report is also accepted over a system-set `error` (not over `cancelled`).

### Channels

- `ENABLE_TELEGRAM` (default true): Telegram bot + `/message` webhook. Requires bot token + webhook URL.
- `ENABLE_WEBAPP` (default false): `/api/*` + PWA at `/app/` (+ `/api/docs`). Requires HTTPS in production (service worker, push, `Secure` cookies).
- `/internal/events` (worker callbacks) is always mounted. Block `/internal` at the reverse proxy if possible.

### Environment Configurations

#### Local Execution (Port 8390)
- **Bot Token**: `BOTTOKEN_DEV` (development bot)
- **Webhook URL**: `WEBHOOK_URL_DEV`
- **Environment**: `IS_DEV=true` automatically set by Makefile (cookies are not `Secure`)
- **Purpose**: Local development and testing
- **Commands**: `make dev` (subprocess) / `make dev-mq` (Celery/MQ) / `make webapp-dev` (PWA dev server on 5173, proxies `/api` to 8390)

#### Docker/Production (Port 8391)
- **Bot Token**: `BOTTOKEN` (production bot)
- **Webhook URL**: `WEBHOOK_URL`
- **Environment**: `IS_DEV` not set (defaults to production)
- **Purpose**: Production deployment via Docker containers
- **Commands**: `make docker-compose-up` / `make docker-compose-up-mq`

### Key Components

#### Application Assembly
- **src/app.py**: Builds `Services`, the optional `TelegramBot`, and the FastAPI app (`web/factory.py::create_app`)
- **src/web/factory.py**: Lifespan (DB `migrate()` + ALLOW_LIST seed, housekeeping loop, webhook), router mounting
- **src/config.py**: Environment-based settings (`WebSettings`, `CelerySettings`)

#### Core Domain (`src/core/`)
- **egress.py**: Korail request egresses (`KORAIL_EGRESSES`, proxies or direct). `EgressPool.for_account` pins each Korail account to one egress (rendezvous hash, not stored in the DB); gates share per-egress pacing (`KORAIL_EGRESS_RPM`) and block backoff (5→15→30→60 min after code -2000): `FileGate` (subprocess, `logs/egress_{id}.json`), `RedisGate` (Celery, `egress_*` keys), `MemoryGate`. A blocked egress pauses; reservations never fail over to another egress (one account from many IPs is itself a macro signal)
- **reservations.py** `ReservationService`: start / cancel / list / worker events / stale expiry / 30-day purge
  - Issues `reservation_id` (uuid hex) and a per-reservation callback token (only its SHA-256 is stored)
  - Limits: `MAX_CONCURRENT_RESERVATIONS` (global), `MAX_RESERVATIONS_PER_USER` (admin exempt), `KORAIL_EGRESS_MAX_ACTIVE` (per egress, applies to admin too)
  - Spec carries `egress_id`, `egress_proxy` (CeleryLauncher encrypts it to `egress_proxy_enc`; a task that cannot decrypt it reports `error` instead of going direct), `egress_rpm`
- **launchers.py**: `SubprocessLauncher` (forkserver `Process`, sentinel wait thread → `handle_process_exit`; `start()` and exit-code reads share one lock because forkserver exit codes can be read from the pipe only once; cancel = SIGTERM to that PID only, never `killpg` - workers share the web server's process group), `CeleryLauncher` (encrypts Korail password for the broker), `create_launcher()` (falls back to subprocess if Redis is unreachable)
- **trains.py** `TrainSearchService`: timetable for choosing trains (web train sheet, Telegram train list). Korail search needs no login, so it uses no password, only the account's egress + device (`device_for`), skips the station-master check, shares the egress gate with workers (`egress.wait_for_slot`: waits up to 8 s, else `TRAIN_SEARCH_BUSY`; a block response pauses the egress and raises `KorailUnavailable`), and caches identical queries for 30 s across users (`core.cache.TTLCache`). One call = one Korail page (~10 trains); `next_start` is the HHMM to ask for next (the last train's departure, so the boundary train comes again and callers dedupe; `None` = end of day)
- **korail_account.py** `KorailAccountService`: "내 승차권" (web `/tickets`, Telegram `/mytickets`) - the account's unpaid reservations (incl. waitlists) and issued tickets straight from Korail (`reservations.all()` / `tickets.all()`), also ones made outside 코레일봇 (linked to our record by `korail_rsv_id` via `ReservationService.korail_links`). Uses the caller's password (web session / chat login) and `core.auth.korail_session` (shared with `default_korail_cancel`: the account's egress + device, blocked-egress check, login failure → `raise_login_failure`, block response → egress pause, -8204 → `KORAIL_APP_OUTDATED`, other errors → `error_code`). Takes an egress slot (`egress.wait_for_slot`, ≤ 8 s, else `KORAIL_ACCOUNT_BUSY`) before login and before every HTTP request after it (pykorail fetches details per item, N+1 requests; `_pace_korail_requests` wraps `get`/`post` of that client's curl_cffi session from `_http_session`). Results are cached per account for 60 s (`TTLCache`); refresh bypasses it. After a Korail cancel `reservations.korail_changed(korail_id, rsv_id)` → `forget` drops just that reservation from the cache (or the whole entry if the result is unknown), and a fetch already in flight is not cached (generation check). When Korail rejects the password (`KorailLoginFailed.rejected` from `ReserveHandler.loginRejected`), the same password is not tried again for 10 min (a web session can hold a password changed in the Korail app; Korail locks after 5 failures). Links come from `korail_links(korail_id, rsv_ids)` (indexed `korail_rsv_id`, migration `0008`). Never return `ticket_no` (it contains the refund password). Past/cancelled history and refunds are not offered (pykorail has no API / out of scope)
- **app_settings.py** `AppSettingsService`: admin-editable operating settings (admin web "설정" tab, `GET/PATCH /api/admin/settings`, `null` resets). Defaults come from env (`setting_definitions(settings)`); only overrides are stored in `app_settings` (migration `0006`) and loaded in `Services.init_storage()`. `services.apply_settings` pushes values into live objects: reservation limits + `EgressPool.max_active` / `set_rpm` apply immediately; worker loop options (`interval`, `max_attempts`, `relogin_after_errors`, `same_error_limit`, `progress_every`) travel in `spec["runner"]` (read by `runner.runner_options`) and `max_duration` / `egress_rpm` in the spec, so running reservations keep their start values. `max_duration_minutes` cannot exceed env `RESERVATION_TIMEOUT` (Celery visibility timeout). Stored values out of range are ignored on load
- **korail_health.py** `KorailHealthService`: daily Korail communication check (코레일 통신 점검) - one real train search (서울→부산, tomorrow 09:00, no login needed) + a login with the admin Korail account (`ADMIN_KORAIL_ID`/`ADMIN_KORAIL_PW`; no password → search only; no id → no check), on that account's egress + device, sharing the egress gate (a block response pauses the egress; a paused egress is recorded as `EGRESS_PAUSED` without a request). It never reserves. `korail_health_loop` (web lifespan, every 60 s) calls `run_due()`: the first tick at or after `korail_check_hour` KST (admin setting, default 8) with no scheduled record for that KST date runs it, so a restart does not repeat it. A first failure is stored as `retry` and checked once more after `RETRY_DELAY` (6 min, longer than the first block backoff) before it becomes `failed`. Alerts go only for a confirmed scheduled failure and for the first `ok` after an alerted failure (`KorailCheck.alert`), through `alert` (= `TelegramBot.alert_admins` → chats in `admin_chats`, registered when a chat logs in with ADMINPW; kept in the DB because `userDict` is lost on restart). A password Korail rejected (`LoginFailedError` with a real code) is not retried and never sent again while unchanged (HMAC fingerprint `login_rejected_fp`, Korail locks after 5 failures) until the admin presses "로그인 다시 확인" (`force_login`). Records (`korail_checks`, migration `0010`, 30 days) are shown in the admin web "통신 점검" tab (`GET /api/admin/korail-checks`, `POST /api/admin/korail-checks/run` = manual check: one attempt, no failure alert). Scheduled only when `KORAIL_HEALTH_CHECK` is on (default: on unless `IS_DEV`)
- **runner.py**: Worker-side loop shared by subprocess and Celery (`CallbackReporter` → `/internal/events`). Must not import DB/web modules.
- **auth.py** `AuthService`: web login (DB user check → throttle → Korail login), admin login, server-side sessions (token hash in DB, Fernet-encrypted Korail password), CSRF token
- **users.py** `UserService`: user DB (replaces `ALLOW_LIST`), Telegram chat linking
- **notifier.py**: `Notifier` fan-out, `SSEBroker`, `WebPushChannel` (`TelegramBot.deliver` is also a channel)
- **result_text.py**: reads train / route / fare from `result_text` for the Telegram and Web Push messages (`parse_result_text`, `None` for any other text → the raw text is sent; the web app's counterpart is `format.ts` `parseResultText`). Telegram result messages use HTML parse mode: `html.escape` every inserted value
- **models.py / schemas.py / db.py / crypto.py / errors.py / vapid.py**
- **src/version.py**: Internal version (`VERSION = "vX.Y"`) - single source for the bot start message and the Docker image tag (`Makefile` reads it)

#### Web API (`src/web/`)
- `routes_auth.py` (`/api/auth/*`), `routes_reservations.py`, `routes_stations.py` (cached 공공데이터 search), `routes_trains.py` (`GET /api/trains?date&src&dst&start&train_type&nearby`, session required), `routes_korail.py` (`GET /api/korail/account?refresh=`, `POST /api/korail/reservations/{rsv_id}/cancel` → 204 - session credentials; the client then GETs the list again, served from the updated cache), `routes_events.py` (SSE), `routes_push.py`, `routes_admin.py` (user management; `PATCH /api/admin/users/{id}` changes only the sent fields: `name`, `is_active` (false revokes sessions), `telegram_notify`, `telegram_linked: false` (unlink; linking happens only via bot login). The phone/user id is the Korail login id and is not editable), `routes_internal.py` (`/internal/events`), `static.py` (`/app/*` SPA fallback + cache headers)
- `deps.py`: `korail_session` cookie (HttpOnly, SameSite=Lax), `X-CSRF-Token` required on non-GET; `client_ip()` (login throttling) uses the peer address only - never read `X-Forwarded-For` directly. uvicorn (`fastapi run/dev`, proxy headers on by default) rewrites it only for `FORWARDED_ALLOW_IPS` (default 127.0.0.1; compose sets `172.16.0.0/12` for the Docker gateway)
- Errors are returned as `{"code": ..., "message": ...}` (`core/errors.py` → HTTP status)

#### Telegram Bot (`src/telegramBot/`)
- **bot.py**: Conversation state machine only (`userDict`); calls `ReservationService`; `deliver()` sends results
  - Admin-only commands (after ADMINPW login in that chat): `/users`, `/adduser`, `/deluser`, `/cancelall`, `/allusers`; `/status` shows all users only to admins (others see their own count)
- **tasks.py**: `reservation_task(spec)`; Redis `reservation_task:{task_id}` guard against duplicate execution; `Heartbeat` thread + `worker_shutting_down` handler (restart detection)
- **worker.py**: Subprocess entry point `run_process(spec, log_path)` (stdout/stderr → `logs/worker_{id8}.log`); `python -m telegramBot.worker` still reads a spec from stdin for manual runs
- **korail_client.py** (pykorail): `ReserveHandler.login` (bool + `loginError` reason) / `reserve_single_attempt` / `close`
  - Korail server block responses (code -2000) arrive as pykorail's `AccessRestrictedError`; `ReserveHandler` logs them at ERROR (`코레일 서버 차단 응답 ...`, status, stage 로그인/조회/예약, egress id)
  - `FATAL_ERRORS` (`StationNotFoundError`, `PastDepartureError`): `reserve_single_attempt` returns `fatal: True` → `core/runner.py` reports `failed` immediately
  - **Chosen trains (차편 선택)**: a reservation holds 1-3 trains (`MAX_TRAINS`) in priority order = the order the user picked them (`ReservationRequest.trains`: `TrainChoice{train_no, train_type, dep_time, arr_time, dep_station, arr_station}` → `reservations.trains` JSON, migration `0011` → `spec["trains"]` → `reserve_single_attempt(trains=)`). There is no time-range mode: `dep_time` / `max_dep_time` are just the earliest / latest chosen departure; reservations made before this have `trains` empty and show the range, and a queued Celery job without `trains` reports `error`. `_attempt_trains` searches from the earliest chosen train not seen yet (one search covers ~10 trains, so 1-3 searches per attempt), reserves the highest-priority train with a seat once every higher priority has been looked at, and never touches a train that was not chosen (`_is_target`: train number + station pair). It searches with `include_no_seats=True`. Departed trains are skipped; all departed → `fatal`. Searches 2+ call `beforePage` first: `core/runner.py` passes one that takes an egress slot (`KORAIL_EGRESS_RPM`) and checks cancel/max duration; if it says stop, the attempt returns `stopped: True` and the runner returns that stop result
  - **Nearby stations (인근역)** is opt-in per reservation like the waitlist: `ReservationRequest.include_nearby` → `reservations.include_nearby` (migration `0007`) → `spec["include_nearby"]` → `reserve_single_attempt(includeNearby=)` → `trains.search(include_nearby_stations=)`. Korail then also returns trains between nearby stations (the app's "인접역"); the same train comes once per station pair, so a chosen train is identified with its `dep_station`/`arr_station` too. It is a filter on the train list in both channels (`TrainQuery.include_nearby`); `ReservationRequest` keeps it only when a chosen train really uses other stations. Success messages tell the user to check the actual stations in the train info; the web detail ticket shows the stations parsed from `result_text` (`parseResultText` `depStation`/`arrStation`)
  - `NeedToLoginError` (P058, session expired): `reserve_single_attempt` returns `needs_login: True` → `core/runner.py` relogs in right away
  - Korail code `-8204` ("최신 버전으로 업데이트", app version / anti-macro policy change since 2026-10-21, `is_app_outdated`): also `fatal` with `APP_OUTDATED_MESSAGE` (attempt), `ReserveHandler.loginAppOutdated` → `KorailUnavailable` `KORAIL_APP_OUTDATED` 503 (web/Telegram login - not counted as a password failure, Korail cancel, 내 승차권), `KORAIL_APP_OUTDATED` 503 (train list). pykorail 0.6 (new DynaPath token for app 7.0.10) cleared the 2026-10-21 block (search verified 2026-11-22; 0.4.0 still gets -8204). If it comes back, the fix has to be made in the vendored wheel
  - `core/runner.py` stops with `error` when the same unexpected error (not 열차 없음/매진/block) repeats `SAME_ERROR_LIMIT` (10) times in a row; the count survives re-logins and resets on any other result. Equal to `relogin_after_errors` (10), so a single repeated error stops before the periodic re-login (session errors still re-login on the first occurrence)
  - `create_korail_client(proxy_url, *, device=)` sets the proxy on pykorail's curl_cffi session only; on `AccessRestrictedError` `reserve_single_attempt` returns `blocked: True`, `login()` sets `loginBlocked` → `core/runner.py` reports the block to the egress gate and waits (cancel / max duration checked every 5s, `progress` every 5 min so the 30-min stale rule does not fire)
  - Web/Telegram login checks use the account's egress (`core.auth.default_korail_login`); a blocked login raises `KorailUnavailable` (503) and is not counted as a password failure
  - **Waitlist (예약대기)** is opt-in per reservation: `ReservationRequest.allow_waitlist` (default false; forced false for `special_only`, see `WAITLIST_SEAT_TYPES`) → `reservations.allow_waitlist` (migration `0005`) → `spec["allow_waitlist"]` → `reserve_single_attempt(allowWaitlist=)`. Telegram asks it in state 13 (between seat type 10 and confirm 11, callbacks `waitlist_on/off`, skipped for `special_only`); the web form has a checkbox with a "예약대기란?" explanation. Each attempt first reserves a chosen train with seats (priority order); only if every chosen train is sold out does it register a waitlist on the highest-priority train with `has_waiting_list()` (no seats + flag 9) and return `waiting: True`. Korail's flag is general-class only, so the waitlist is always requested with `GENERAL_ONLY` (also for `special` = SPECIAL_FIRST) and `special_only` never waitlists. pykorail's `create()` registers a waitlist only for trains without any seat
- **messages.py**, **calendar_keyboard.py**, **time_keyboard.py** (hour to list trains from), **train_keyboard.py** (train list: rank numbers, paging, filters), **station_keyboard.py**

#### Web App (`webapp/`)
- Vite + React + TypeScript, TanStack Query, react-router (basename `/app`)
- `src/sw.ts`: Workbox precache (offline shell), push + notificationclick handlers (`injectManifest`)
- Screens: login (user/admin), home (active + 30-day history), new reservation, detail, 내 승차권 (`TicketsPage`, tab bar: 결제 대기 with pay/cancel, 발권 완료 with car/seat; loads only on open or refresh), settings (push/Telegram notify/theme/install), admin (desktop tables: all reservations with search/filter/sort/bulk cancel, users with add / edit dialog / delete, 통신 점검 = Korail communication check records + 지금 점검, operating settings form)
- Design system "코레일봇" (rail blue, route line `.kb-route` + ticket `.kb-ticket` motifs): `src/styles/` holds the design handoff CSS verbatim (`colors/typography/spacing/base/components/motifs.css`, all `kb-*` classes + `--*` tokens); app-specific layout goes in `src/styles/app.css` only. Fonts (Pretendard, Martian Mono) are loaded from CDNs in `index.html`
- iOS zoom: Safari zooms into a focused input under 16px and stays zoomed (the page then pans sideways), so `app.css` forces inputs/selects to ≥ 16px on `pointer: coarse`, and `html { touch-action: manipulation }` stops double-tap zoom on fast stepper/calendar taps (pinch zoom still works). Do not add `maximum-scale` to the viewport
- On-screen keyboard: it shrinks only `visualViewport`, not `dvh`, so `Sheet` (`useKeyboardInset`) sets `--keyboard-inset` / `--viewport-shift` on the backdrop: the sheet keeps its place and height, and its content ends above the keyboard. The station sheet uses `Sheet fill` with a fixed search field and only `.kb-station-results` scrolling, so typing or new results never move the field
- Motion (no animation library):
  - Screen transitions use the View Transitions API, wrapped by hand because `BrowserRouter` cannot use react-router's `viewTransition` (data routers only). Every navigation the user or app triggers goes through `useTransitionNavigate()` / `TransitionLink` (`src/navigation.tsx`), never a bare `navigate` / `<Link>` (declarative `<Navigate>` redirects are fine). Going to the current location replaces instead of pushing (like `<Link>`), and a second request while the first has not rendered yet is ignored (double tap = one history entry). Directions: `push` (in from the right), `pop` (in-app back button only - browser swipe-back is left alone so it does not animate twice), `tab` (short crossfade, tab bar pinned). `motion.ts runNavTransition` sets `<html data-nav>` for the CSS in `app.css` "모션" and waits for `RouteTransitions` (`useLayoutEffect` on the location key) to report the new route. `RouteTransitions` also sends push to the top and restores the scroll position on back. Browsers without the API (iOS 17 and older) navigate instantly
  - Shared ticket: `view-transition-name: kb-ticket` (`.kb-vt-ticket`, at most one per screen) is on the detail ticket and the new-reservation ticket form, and on a home card only after it was tapped (`setSharedTicket` / `useIsSharedTicket`, cleared after the back transition). The detail query starts from the list cache (`initialData`), so the ticket exists while the transition runs
  - `Sheet` / `Dialog` take `open` and stay mounted through the close animation, showing their last content (`useLastWhileOpen`); render them with `open={...}`, not `{x && <Sheet>}`, or there is no close animation. Sheets close by dragging down: touch events, only when the content is scrolled to the top; inputs and `[data-no-sheet-drag]` are excluded
  - `components/Motion.tsx`: `AnimatedList` (items expand in and collapse out; keep it mounted when the list becomes empty), `useStatusFlash(status, settled)` (stamp / shake when a reservation ends while on screen; the detail ticket passes `isFetchedAfterMount` so a cached value refreshing to an old result does not flash; on home the card that enters the history list flashes, only if it was seen in the freshly fetched active list), `TickNumber` (the attempts count)
  - Every animation has a `prefers-reduced-motion` fallback (short fade or none). Animate `transform` / `opacity` only, and keep horizontal movement inside the 16px page gutter (horizontal overflow makes iOS pan)
- iOS stale paint: iOS WebKit can keep the old picture of a ticket (filter + mask + looping animations inside) after its content changed, e.g. "대기 중" stays while attempts go up. `motion.ts` `repaintTicket` rebuilds the ticket's renderers (iOS only) when the status changes (`useTicketRepaint` in `RouteLine`) and when a screen transition ends. Server status and attempts always arrive together, so if they disagree on screen, suspect painting
- Theme: `<html data-theme="light|dark">`, set before render by an inline script in `index.html` and by `src/theme.ts` (system / light / dark, localStorage `theme`)
- New reservation = an empty ticket that is the form: tapping a field opens a bottom sheet (station grid + search, month calendar, train list, seat), no separate confirm step. The departure date defaults to today (also after 초기화). The train sheet (`components/TrainPicker.tsx`) lists trains from `GET /api/trains` (`useInfiniteQuery`, "이후 열차 더 보기" follows `next_start`, 30 s stale time) in a box that fills the fixed-height sheet (`Sheet fill`). The hour buttons only move the list; KTX만 / 모든 열차 / 인근역 포함 filter it. The list starts at the chosen hour, so it is `data-no-sheet-drag` (pulling down at its top must not close the sheet; drag the title area instead) and shows "이전 열차 보기" at the top (moves to the previous hour button). Up to 3 trains (`MAX_TRAINS`, same as the server) are numbered in selection order = priority; sold-out trains can be picked. Tapping 차편 while a station or the date is empty opens that picker first with a hint and continues to the train list after the pick (`towardTrains`). Changing a station or the date clears the selection, and a filter drops trains that no longer match, always with a notice (`role="status"`)
- Seat choice (`components/SeatPicker.tsx`): 일반실/특실 toggles + a priority choice when both are on; `format.ts` `seatSelectionFrom` / `toSeatType` map it to the same four `seat_type` values the API and Telegram use (both → `general`/`special`, one → `*_only`, none → blocked in the form)
- `format.ts` `parseResultText` reads train no. / times / fare / payment deadline from `result_text` (pykorail `Reservation` repr) for display only; it must tolerate any other text
- Dates/times are validated in **KST** on both client and server; the departure date may be at most `MAX_DAYS_AHEAD` (60) days ahead - Korail sells only 2 months ahead (`core/schemas.py`, `NewReservationPage.tsx` and the Telegram date step share the value)
- Icons: `public/icon.svg` is the app symbol (ticket design, B안) and also the in-app logo (`Layout.tsx` `Logo`); after changing it run `npm run generate-icons` (PWA PNGs + favicon, background `#1a56d6` in `pwa-assets.config.ts`)

### Docker Architecture

#### Profile-Based Service Management
- **`subprocess` Profile**: `web` only (SQLite at `./data`)
- **`celery` Profile**: `web_celery`, `redis`, `postgres`, `worker` (+ `flower`)

#### Container Configuration
- **Network**: Uses `korail_prod_network` bridge network
- **Port Mapping**: Port 8391 for production Docker deployment
- **Image**: Multi-stage — `node:22-alpine` builds `webapp/dist` → copied to `/app/webapp_dist`

#### Service Definitions
```yaml
# Subprocess Mode Services
web: FastAPI application (subprocess mode, SQLite volume ./data)

# MQ Mode Services
web_celery: FastAPI application (Celery mode), INTERNAL_CALLBACK_URL=http://web_celery:8391/internal/events
redis: Message broker and result backend (REQUIRED for MQ) - internal only (no host port), healthcheck gates web_celery/worker
postgres: Users / sessions / reservation history (REQUIRED for MQ web_celery) - internal only (no host port), healthcheck gates web_celery
worker: Celery worker (threads pool by default, --pool=${CELERY_POOL:-threads}) (REQUIRED for MQ)
flower: Web-based monitoring (OPTIONAL - for debugging)
```

**Important Notes:**
- **PostgreSQL**: Now used by `web_celery` (healthcheck-gated). Workers do not access the DB.
- **Beat**: Removed (2026-09-27). No periodic tasks are defined; housekeeping runs inside the web process. `docker-compose-up-mq` (`--remove-orphans`) removes an old `beat` container.
- **Flower**: Only needed during development/debugging to monitor MQ tasks.

### State Management Architecture

```python
# DB (SQLAlchemy, core/models.py) - both modes
users              # id = account_key (phone digits; admin Korail account may be email/membership no.), is_active, telegram_chat_id, telegram_notify, korail_device_profile, korail_android_id (unique)
web_sessions       # id = sha256(cookie token), encrypted Korail password, csrf_token, expires_at
reservations       # id = reservation_id, owner_id, origin, chat_id, status, runner_ref, attempts, trains, allow_waitlist, waitlisted, include_nearby, korail_rsv_id, pay_deadline, pay_reminded_at, korail_cancelled_at, korail_paid_at, ...
push_subscriptions # Web Push endpoints per user
korail_checks      # daily Korail communication check records (30 days): status ok|failed|retry, failed_step, error_code, search_ms, login_ms, alert
admin_chats        # Telegram chats that receive operator alerts (logged in with ADMINPW)

# In-memory (bot.py) - Telegram conversation only
userDict = {}      # chat_id -> {inProgress, lastAction, userInfo{korailId, korailPw, ownerId, isAdmin}, trainInfo}
subscribes = []    # chats receiving broadcast notifications
```

Reservation status: `queued → running → success | failed | error | cancelled`.

**After a success (예약 후 관리)**: the worker reports the Korail reservation number and payment deadline with `success` (`korail_client.reservation_details` → `korail_rsv_id`, `pay_deadline` as KST `YYYYMMDDHHMMSS`; also kept in the unreported-success result file / Redis state). They are stored as `reservations.korail_rsv_id` / `pay_deadline` (naive UTC). Waitlists have no deadline; a "same reservation already exists" success has neither.
- `ReservationService.cancel_korail` cancels it on Korail (`reservations.find` + `cancel`, via `core.auth.default_korail_cancel` on the account's egress and device) and sets `korail_cancelled_at` (the reservation stays `success`). It needs the password of the Korail account that made it (web: the session's encrypted password, `POST /api/reservations/{id}/korail-cancel`; Telegram: the `kcancel_{id}` button on the success message resolves the reservation (owner/chat check) to its `korail_rsv_id` and joins the `/mytickets` confirm/cancel flow below (`kres_y_{rsv}`; `kcancel_yes_{id}` from older confirm messages still cancels); no verified chat login → asks to `/start` again) and refuses another account. `cancel_korail` only checks access and calls `cancel_korail_rsv`. Not in Korail's unpaid list (paid / cancelled / expired) → 409
- `ReservationService.cancel_korail_rsv` cancels by Korail reservation number for "내 승차권" (any unpaid reservation of the caller's account, made by 코레일봇 or not) and marks matching 코레일봇 records `korail_cancelled_at` like `cancel_korail`. Telegram uses only the chat's verified login (`userInfo["korailLogin"]`, set after a successful Korail login and cleared when a new phone/password is entered - `korailId`/`korailPw` hold unverified input) for `/mytickets` and the Korail cancel buttons. `/mytickets` shows up to 10 items per kind (Telegram's 4096-char limit; transfer legs share one cancel button) and lists them with `kres_c_{rsv}` → confirm `kres_y_{rsv}` buttons, a Korail payment URL button and `kres_r` refresh (after a cancel, `kres_l` shows the list from the updated cache)
- `ReservationService.notify_payment_deadlines` runs every 60s in `housekeeping_loop` and notifies once (`pay_reminded_at`) when the deadline is ≤ 5 min away (`PAYMENT_REMINDER_LEAD`), skipping waitlists, Korail-cancelled and paid (`korail_paid_at`) ones. Before sending it checks Korail once per account (`korail_status` = `KorailAccountService.overview(refresh=True)`) with a stored password (`korail_passwords` providers: `AuthService.korail_passwords` from unexpired web sessions, `TelegramBot.korail_passwords` from verified chat logins; at most `PAYMENT_CHECK_MAX_PASSWORDS` (2) tried, a password Korail rejects is dropped at its source so a restart does not retry it: `korail_password_rejected` hooks → `AuthService.forget_korail_password` deletes those web sessions, `TelegramBot.forget_korail_password` clears the chat login; a password "내 승차권" is holding for 10 min moves on to the next candidate). Each reservation is handled on its own: an error while preparing one releases its claim (`pay_reminded_at`) for the next run and does not drop the others. Not in the unpaid list → no reminder (Telegram and Web Push alike); in the ticket list → also `korail_paid_at`. No password / block / busy / other error → the reminder is sent as before (fail open)
- `korail_paid_at` (migration `0009`) is also set whenever "내 승차권" fetches the account and a 코레일봇 reservation is in the issued tickets (`KorailAccountService.on_tickets` → `ReservationService.mark_korail_paid`, same-account records only). A paid reservation is not `korail_cancellable`; the web detail shows "결제 완료" instead of the payment prompt
- These go out as `ReservationEvent(kind="payment_reminder" | "korail_cancelled")` (status changes are `kind="status"`; `is_terminal_change` is only true for those). Telegram sends both (a cancel made in Telegram is not echoed), Web Push sends only the reminder, SSE sends every event
A waitlist registration is `success` with `waitlisted=true` (worker reports `waiting: true`; also kept in the unreported-success result file / Redis state). Notifications and the web UI then say "예약대기 신청" instead of "20분 안에 결제" - check `waitlisted` wherever success is presented.
On startup, active `subprocess` reservations → `error` (their workers stopped with the previous server). Celery mode: lost-worker check every 60s (see Celery Mode). Housekeeping (every 10 min): RUNNING idle > 30 min or QUEUED > 24 h → `error`; terminal reservations older than `RESERVATION_RETENTION_DAYS` (default **30**) are deleted; expired sessions are deleted.

The DB schema is managed by Alembic (`src/core/migrations`, `alembic.ini` at the repo root). The web server runs `Database.migrate()` on startup:
- empty DB → `create_all` from the current models + stamp `head`
- pre-Alembic DB (tables but no `alembic_version`) → stamp baseline `0001`, then upgrade
- otherwise → upgrade to `head`

Any model change needs a revision in `src/core/migrations/versions/` (`DATABASE_URL=... uv run alembic revision --autogenerate -m "..."`, then review it; `alembic check` must report nothing). Keep fresh (`create_all`) and migrated schemas identical - e.g. declare indexes with `index=True` so names match `ix_<table>_<column>`. `env.py` uses `render_as_batch=True` for SQLite. Workers never touch the DB, so only the web server migrates.

### Multiple Reservation Support (Important!)

**Design Philosophy**: Each reservation is completely independent, identified by the `reservation_id` issued by `ReservationService`.

- `runner_ref` holds the PID (subprocess) or Celery task id (== `reservation_id`); it is only used for cancellation.
- Celery Redis guard key: `reservation_task:{task_id}` (task_id == reservation_id), status `running` (HSETNX) / `completed` / `cancelled`, with TTL; heartbeat `reservation_hb:{task_id}`
- Worker callbacks carry `reservation_id` + token → only that reservation is updated
- Same user can run several reservations at once, from Telegram and the web (per-user limit applies)
- Telegram cancel menu: callback data `cancel_{reservation_id}` or `cancel_all`
- Owner vs. chat: Telegram lists reservations where `owner_id == logged-in phone` OR `chat_id == this chat`; the web lists by `owner_id`; admin can use `scope=all`

**Never key reservation state by chat_id or user** — a second reservation would overwrite the first.

### Configuration-Based Initialization

```python
services = build_services(settings, use_celery)   # core/services.py
# use_celery=True  -> CeleryLauncher (Redis ping OK) else SubprocessLauncher
bot = TelegramBot(token, services)                 # if ENABLE_TELEGRAM
services.notifier.add(bot)
app = create_app(settings, services, bot)
```

**Important Note on Environment Variables:**
- The `.env` file should NOT set `USE_CELERY` to avoid conflicts
- The Makefile exports `.env` (`-include .env` + `export`) and sets `USE_CELERY` on the command line, which wins over `.env` (`uv run` does not load `.env` itself; pydantic-settings prefers real env vars over `env_file`)
- This ensures `make dev` and `make run` always use subprocess mode
- And `make dev-mq` and `make run-mq` always use Celery mode (MQ pattern)
- `WEBAPP_ENC_KEY` must be identical for the web server and Celery workers (workers decrypt the password)

### Station Search Feature

Station names are selected via an API-driven search + selection flow (Telegram inline keyboard / web autocomplete), preventing typo-related reservation failures.

#### Data Source
- **API**: 공공데이터포털 (`apis.data.go.kr/B551457/run/v2/codes2`)
- **Search Method**: `cond[type::EQ]=stn_cd` + `cond[value::LIKE]={query}` (partial match)
- **Pagination**: `numOfRows=6`, navigated via inline keyboard buttons / "더 보기" on the web
- **Auth**: `DATAGOV_API_KEY` environment variable (서비스키)
- **Web**: `GET /api/stations?q=&page=` with a 24h in-process cache

#### Flow (Steps 5-6 in Conversation)
```
User types "광" → _input_src_station() → API search → inline keyboard:
  [광주열분] [광주송정]
  [광천]     [광운대]
  [대광리]
  [◀️ 이전] [1/5] [다음 ▶️]

User clicks "광주송정" → _select_src_station() → trainInfo["srcLocate"] = "광주송정"
User types new text → searches again (lastAction stays at 5 until selection)
```

#### Callback Data Formats
- Station selection: `station_src;역이름` or `station_dst;역이름`
- Pagination: `stn_page;station_src;검색어;페이지번호`

#### Key Implementation
- **`station_keyboard.py`**: `search_stations()` (async httpx call) + `create_station_keyboard()` (2-column layout)
- **`bot.py`**: `_input_src/dst_station()` triggers search, `_select_src/dst_station()` finalizes selection
- **Two-phase flow**: Text input = search (lastAction unchanged), button click = select (lastAction advances)
- **`webapp/src/pages/NewReservationPage.tsx` `StationPicker`**: same rule — a station is confirmed only when chosen from the grid (recent + major stations before searching)

### Conversation Flow Architecture (Telegram)

1. **User Authentication**: Phone number must be an active user in the DB
2. **Korail Login**: Account credential validation (links `telegram_chat_id` to the user)
3. **Interactive Selection**: date, stations, start hour (state 7), train list (state 8, one message edited in place; callbacks `trn;{listId};{action}[;index]`, a button of an older list is ignored by `listId`; typing HHMM moves the list), seat type (`general`/`general_only`/`special`/`special_only`), waitlist on/off (not asked for `special_only`)
4. **Reservation Execution**: `ReservationService.start(..., origin="telegram", chat_id=...)`
5. **Status Updates**: worker → `/internal/events` → `Notifier` (Telegram/SSE/Web Push)
6. **Completion Handling**: `TelegramBot.deliver()` sends the result and resets `userDict` if no reservation remains

The web app submits the same fields in one form (`ReservationRequest` validates both channels).

### Background Task Processing

#### Subprocess Flow
```
ReservationService -> SubprocessLauncher (forkserver Process, spec pickled over its socket) -> worker.run_process -> core/runner.py -> Korail API
                   <- POST /internal/events {reservation_id, token, status, ...}
```

#### MQ Flow
```
ReservationService -> CeleryLauncher (apply_async, task_id=reservation_id) -> Redis -> Celery worker
                   -> core/runner.py -> Korail API
                   <- POST INTERNAL_CALLBACK_URL {reservation_id, token, status, ...}
```

## Development Commands

### Setup and Installation
```bash
make setup-uv         # Install uv for the current user
make install          # uv sync: install deps (incl. dev group) into .venv from uv.lock
```

### Local Development (Port 8390, IS_DEV=true, uses BOTTOKEN_DEV)
```bash
# Development - Subprocess mode (simple, single process)
make dev              # Run development server

# Development - Celery mode (MQ pattern) (distributed, multiple processes)
make dev-mq       # Starts Redis + Worker + Flower + Web (ALL-IN-ONE)
make dev-mq-stop  # Stop Worker + Flower (Redis stays running)
```

### Local Production (Port 8391, IS_DEV=false, uses BOTTOKEN)
```bash
# Production - Subprocess mode
make run              # Run production server

# Production - Celery mode (MQ pattern)
make run-mq       # Starts Redis + Worker + Flower + Web (ALL-IN-ONE)
make run-mq-stop  # Stop Worker + Flower (Redis stays running)
```

### Individual Service Management (Advanced)
```bash
make redis-start           # Start local Redis server
make redis-stop            # Stop local Redis server
make celery-worker-start   # Start Celery worker in background
make celery-worker-stop    # Stop Celery worker
make celery-flower-start   # Start Flower monitoring UI (http://localhost:5555)
make celery-flower-stop    # Stop Flower monitoring UI
```

### Docker Compose Operations (Production)
```bash
make docker-build              # Build Docker image
make docker-push               # Publish Docker image

make docker-compose-up         # Start subprocess mode
make docker-compose-up-mq  # Start Celery mode (MQ pattern) (RECOMMENDED for production)
make docker-compose-down       # Stop all services
# docker-compose-up(-mq) recreates only changed containers (up -d --build). It first removes only the services
# the target mode does not use (the other mode's services) to avoid port clashes, and
# fails fast if host port 8391/5555 is taken by something outside this compose project (e.g. a local server)
# They set BUILDX_NO_DEFAULT_ATTESTATIONS=1: default provenance attestations make every build a new image ID,
# which would recreate all app containers even without code changes (build.provenance in compose is ignored by compose v5)
make docker-compose-logs       # Show logs from running services

# Code Changes - IMPORTANT: Always use --build when code changes
docker compose down
docker compose --profile celery up -d --build     # Rebuild and start Celery mode (MQ pattern)
docker compose --profile subprocess up -d --build # Rebuild and start subprocess mode
```

### Web App (PWA)
```bash
make webapp-install   # npm ci in webapp/
make webapp-dev       # Vite dev server http://localhost:5173/app/ (proxies /api to 8390; run `make dev` too)
make webapp-build     # Build webapp/dist (served by FastAPI at /app when ENABLE_WEBAPP=true)
make vapid-keys       # Generate VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY for Web Push
```

### Code Quality
```bash
make lint             # Format code with black (dev group pins black==25.9.0, same as CI - change both together)
make test             # All Python tests (TEST_DATABASE_URL=postgresql://... to run DB tests on Postgres)
cd webapp && npm run build   # Typecheck (tsc) + build
```

### Important Notes About Local MQ Mode

When running `make dev-mq` or `make run-mq`:
1. **Redis** starts automatically (local daemon process)
2. **Celery worker** starts automatically in background
3. **Flower UI** starts automatically in background (port 5555)
4. **FastAPI web** starts in foreground (you'll see logs)
5. Press `Ctrl+C` to stop web server
6. **IMPORTANT**: Run `make dev-mq-stop` or `make run-mq-stop` to cleanup

**Cleanup behavior:**
- `make dev-mq-stop` or `make run-mq-stop` stops **Worker + Flower only**
- **Redis stays running** for faster subsequent startups
- To stop Redis manually: `make redis-stop`

If you forget to run the stop command:
- **Redis** will keep running (can be stopped with `make redis-stop`)
- **Celery worker** will keep running in background
- **Flower** will keep running in background
- Run the cleanup command to stop worker and Flower

### Prerequisites for Local MQ Mode

You must have Redis installed on your system:
```bash
# Ubuntu/Debian
sudo apt install redis-server

# macOS
brew install redis
```

**Redis Management:**
- Docker Compose Redis is not published to the host, so local Redis (localhost:6379) and Docker can run side by side
- `make redis-start` / `redis-stop` detect local Redis with `redis-cli ping` (not `pgrep`, which also matches Redis inside containers)
- Local `make dev/run(-mq)` check that their web port (8390/8391) is free first; local Flower is skipped if 5555 is taken
- Use `make redis-start` to start Redis (runs as daemon process)
- Use `make redis-stop` to stop Redis when needed
- Redis will automatically start when running `make dev-mq` or `make run-mq`
- Redis persists between development sessions for faster startups (stop manually if needed)

### Command Summary

| Command | Mode | Port | Bot Token | Services Started |
|---------|------|------|-----------|------------------|
| `make dev` | Development | 8390 | DEV | Web only (subprocess) |
| `make dev-mq` | Development | 8390 | DEV | Redis + Worker + Flower + Web |
| `make run` | Production | 8391 | PRODUCTION | Web only (subprocess) |
| `make run-mq` | Production | 8391 | PRODUCTION | Redis + Worker + Flower + Web |
| `make docker-compose-up-mq` | Production | 8391 | PRODUCTION | All services in Docker |
| `make webapp-dev` | Development | 5173 | - | PWA dev server (API proxied to 8390) |

## Environment Variables

### Required Variables for Local Execution
```bash
BOTTOKEN_DEV          # Development Telegram bot token (for local execution)
WEBHOOK_URL_DEV       # Development webhook URL (for local execution)
ALLOW_LIST            # Phone numbers seeded into the user DB on startup (DB is the source of truth afterwards)
                      # ADMIN_KORAIL_ID is also added on startup as an active row (device identity storage)
ADMINPW               # Admin password for privileged access (Telegram + web admin login)
```

### Channels / Web App Variables
```bash
ENABLE_TELEGRAM       # true (default) / false
ENABLE_WEBAPP         # false (default) / true
DATABASE_URL          # default sqlite:///./korail_bot.db (postgresql://... is mapped to psycopg)
WEBAPP_ENC_KEY        # Korail password encryption secret (REQUIRED in production; same value for workers)
SESSION_TTL_HOURS     # "로그인 유지" session lifetime, default 168
COOKIE_SECURE         # override Secure cookie flag (default: not IS_DEV)
FORWARDED_ALLOW_IPS   # proxies whose X-Forwarded-For is trusted (uvicorn; default 127.0.0.1, compose 172.16.0.0/12)
WEBAPP_ORIGIN         # only if the PWA is served from another origin (enables CORS for it)
INTERNAL_CALLBACK_URL # worker -> web callback (default http://127.0.0.1:{8390|8391}/internal/events)
VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY / VAPID_SUBJECT   # Web Push (make vapid-keys)
MAX_RESERVATIONS_PER_USER   # default 3 (admin exempt)
RESERVATION_TIMEOUT         # max seconds one reservation keeps trying (both modes), default 3600
RESERVATION_RETENTION_DAYS  # default 30
KORAIL_EGRESSES             # Korail egresses "id=proxy_url,..." (id alone = direct), default: one direct egress
KORAIL_EGRESS_RPM           # searches per minute per egress (all its reservations, 1-3 searches per attempt), default 60, 0 = unlimited
KORAIL_EGRESS_MAX_ACTIVE    # concurrent reservations per egress, default 0 = unlimited
LOGIN_MAX_FAILURES / LOGIN_LOCK_MINUTES   # default 3 per 10 min (Korail locks after 5)
KORAIL_HEALTH_CHECK         # daily Korail communication check (search + admin account login); default: on in production, off with IS_DEV
```

### Production Variables (Docker Environment)
```bash
BOTTOKEN              # Production Telegram bot token
WEBHOOK_URL           # Production webhook URL
```

### MQ Mode Variables
```bash
USE_CELERY            # Enable Celery mode (MQ pattern) (true/false)
REDIS_URL             # Redis connection URL
CELERY_BROKER         # MQ broker URL
CELERY_RESULT_BACKEND # MQ result backend URL
CELERY_POOL           # threads (default) / prefork - web server and workers must agree (cancel method)
CELERY_CONCURRENCY    # worker slots, default MAX_CONCURRENT_RESERVATIONS
```

### Station Search API
```bash
DATAGOV_API_KEY       # 공공데이터포털 API 서비스키 (역 검색용)
```

### Korail Client (pykorail) Notes
- pykorail was deleted from PyPI and GitHub on 2026-11-02 (no reason published), so it is installed from the wheel in `vendor/` (`[tool.uv.sources]` path source; `uv.lock` pins its sha256; the original PyPI 0.6.1 file was `5d1055a4...c61b8`; the Dockerfile copies `vendor/` before `uv export`). There is no upstream to upgrade from: if 코레일 changes the app again, patch the wheel contents and repack it under a new local version. Never `uv add pykorail` from an index - the freed name could be re-registered by anyone
- 0.6 renamed model attributes: `Reservation.rsv_id` → `pnr_no`, `seat_no_count` → `seat_count` (Reservation and Ticket), `Korail.logined` → `is_logged_in`; the old names emit `DeprecationWarning` and are to be removed. Our own names (`korail_rsv_id`, API `rsv_id`) are unchanged. `test_pykorail_model_fields_we_read` pins the fields we read. Since 0.6 the Android ID is part of the anti-bot token, so the fixed per-account device matters even more. `KorailError.msg` now defaults to "코레일 요청이 실패했습니다" instead of `None`
- **Local patch `0.6.1+korail715` (2026-12-26)**: since about 2026-12-22 Korail answers 403 / code -2000 (or resets the connection) to 0.6.1's request token. Checked against the real server with an unauthenticated search: the same request passes once the token envelope ends at `iid` (no `mf`/`bd`/`sl`/`sb`/`kl`/`ec`), which is what KORAIL-py-SDK 0.1.4 sends for app 7.1.5. The patch changes only `pykorail/auth/dynapath.py` (`_plaintext`), `constants.py` (`APP_DISPLAY_VERSION` 7.1.5, `DYNAPATH_SDK_VERSION` 2.0.3), `_version.py` and the dist-info version. To repack: unzip the wheel, edit, rename the dist-info folder, `python -m wheel pack <dir>`, replace the file in `vendor/`, update `pyproject.toml` (pin + path) and run `uv lock`. `test_vendored_pykorail_is_patched_for_app_7_1_5` pins the patched values. Login, reserve and cancel were not verified at patch time
- pykorail is pinned (`==0.6.1+korail715`). The only private API used in production code is the curl_cffi session behind `client._api._session._session` (`korail_client._http_session`), where the proxy is set (pykorail has no proxy option and says it never will). Since 0.4.0 `client._api._session` is an `IdempotentSession` wrapper: setting `proxies` on it is silently ignored and every request goes direct, so `_http_session` raises unless it reaches a curl_cffi session. `test_proxy_applies_only_to_korail_session` and `test_pykorail_raises_access_restricted_for_block_body` pin these contracts - re-check them when upgrading. pykorail's `Korail` does not use `NetFunnelHelper` (the NetFunnel queue) and neither do we
- Since 0.3.0, typed errors keep the server's message (`NeedToLoginError` may read "로그아웃되었습니다 (P058)" with no "login" word), so `reserve_single_attempt` returns `needs_login: True` for `NeedToLoginError` and `core/runner.py` relogs in on that flag (the word check stays as a fallback)
- Since 0.3.0, a login stuck on Korail's password change notice (same password for 6+ months, code `WRC000420`) raises `PasswordChangeRequiredError` (subclass of `LoginFailedError`; 0.2.2 treated it as a successful login and every later call failed with P058). `ReserveHandler` sets `loginPasswordChange` and shows `PASSWORD_CHANGE_MESSAGE`; `default_korail_login` raises `KorailPasswordChangeRequired` (403), which is not counted as a login failure (credentials are correct)
- License: pykorail 0.3.1+ is MIT plus a "Commercial Gain Restriction" (no fees, subscriptions or ad revenue for booking/waitlist services built on it; violations terminate the license). Keep this project free
- Since 0.2.1, a non-Korail HTTP 4xx/5xx body raises `HttpStatusError` (a `TransportError`, not `KorailError`); `ReserveHandler.loginError` shows it as "코레일 서버가 요청을 거절했습니다: ...", not as a password error
- Since 0.2.1, every `Korail()` without `device_profile`/`android_id` signs with a freshly generated synthetic Android ID (0.2.0 used one fixed ID for everyone) and the User-Agent is always `korailtalk`
- **Device identity (Android ID)**: Korail blocks accounts that share an Android ID, and a new ID on every login looks like a new phone. Each Korail account therefore uses one fixed device `{"profile_id", "android_id"}` from `UserService.korail_device(korail_id)`:
  - issued on first use (`random_profile()`) and stored in `users.korail_device_profile` / `users.korail_android_id` (unique; written only while NULL so concurrent first logins agree)
  - the admin Korail account (`ADMIN_KORAIL_ID`) also gets a `users` row (`ensure_admin_account()`, on startup and whenever its device is needed, so a deleted row is re-added with a new device). It is added active (name "관리자 코레일 계정"), so a phone-number admin account can also log in as a regular user (per-user limit applies there); an existing row (e.g. the admin's phone is a registered user) is left as is
  - `users.id` is `core.schemas.account_key(korail_id)`: phone → digits, email → lowercase, other ids (membership number) → stripped (up to 50 chars, migration `0003`). `UserService` lookups use `account_key`
  - an account without a row gets `None` (pykorail makes a one-off ID) and a warning is logged
  - used by every login: web/admin login (`AuthService._korail_login`), Telegram login (`default_korail_login(..., device=)` → `ReserveHandler(..., device=)`), and workers (`ReservationService` puts it in `spec["korail_device"]`; `run_reservation` builds `ReserveHandler(proxy_url, egress_id, device=)`, so re-logins keep the same egress and device)
  - never call `create_korail_client()` / `ReserveHandler()` without the device in production code
- Phone numbers are accepted with or without hyphens (also spaces/dots) everywhere (`is_valid_phone`, `PHONE_FORMAT_HINT`); user ids are stored as digits, and Korail receives `010-1234-5678` (pykorail 0.2.1 strips the hyphens and sends the phone login flag)
- `login()` raises `LoginFailedError` instead of returning `False`; `ReserveHandler.login()` still returns a bool and keeps a user-facing reason in `ReserveHandler.loginError`
- Korail server block (anti-macro) responses look like `{"code": -2000, "id", "message"}`; since 0.2.2 pykorail raises `AccessRestrictedError` (subclass of `HttpStatusError`) for them whatever the HTTP status (403 observed), so they are never mistaken for a wrong password or "no trains". pykorail drops the `id` (a trace value) and the URL, so the block log has neither. Cloudflare WARP egress (container and host proxy mode) was blocked with -2000 while direct egress worked, so WARP support was removed; use proxies on lines you own (`KORAIL_EGRESSES`)
- pykorail's fallback "아이디 또는 비밀번호가 올바르지 않습니다" (code `None`) means the server sent no reason - real wrong-password responses carry a code such as `WRR000101`
- `make korail-login-check` pipes `scripts/check_korail_login.py` into the running web container to diagnose ADMIN_KORAIL_ID/PW (env values as received, raw server response)
- Station names are validated against Korail's station master before searching (`StationNotFoundError`)
- Searching a past time raises `PastDepartureError`; `_attempt_trains` skips chosen trains that have departed, and `TrainSearchService` searches from now (KST) when today's start time is past
- `TrainType` / `ReserveOption` are plain string constants (same values as korail2), safe for the worker spec (subprocess forkserver / Celery JSON)

### Optional Variables
```bash
ADMIN_KORAIL_ID       # Default Korail username for admin quick-login
ADMIN_KORAIL_PW       # Default Korail password for admin quick-login
```

## Testing and Quality Assurance

### Manual Testing Focus Areas
- **Complete reservation flow**: End-to-end user journey testing
- **Mode switching**: Verify subprocess and Celery mode (MQ pattern) functionality
- **Error handling**: Network failures, invalid credentials, API changes
- **Process management**: Background task lifecycle and cleanup
- **Environment isolation**: Dev and prod environment separation

### Performance Monitoring
- **Subprocess mode**: Monitor process spawning and memory usage
- **Celery mode (MQ pattern)**: Use Flower for task monitoring and worker health
- **Resource usage**: Monitor container resource consumption
- **Response times**: Webhook response latency and task completion times

### Critical Testing Scenarios
1. **Authentication flow**: Phone number verification and Korail login (Telegram + web, throttling)
2. **Reservation process**: Date/time selection and background execution
3. **Error recovery**: Network failures and session timeouts
4. **Concurrent usage**: Multiple users in Celery mode (MQ pattern)
5. **Environment switching**: Dev to prod deployment verification
6. **PWA**: install, offline shell, push permission after first reservation, update prompt

## Architecture Decisions and Rationales

### Why Dual Mode Architecture?
- **Subprocess Mode**: Simplifies deployment for single users
- **MQ Mode**: Enables scalability for multi-user scenarios
- **Configuration-based**: Clean separation without code duplication

### Capacity (measured 2026-09-26, see `docs/capacity-review.md`)
- Subprocess mode is memory-bound: ~8MB PSS per concurrent reservation since the forkserver switch (2026-09-27; was ~22MB); CPU ~0.04% of a core each; the web server is not a bottleneck
- Celery prefork pre-allocates every slot (~35MB each); Celery threads (default since 2026-09-27) is ~0.3MB per reservation and cancels cooperatively via Redis (stops within one attempt interval)
- The practical ceiling for both modes is Korail's per-IP request limit, not server resources
- Keep worker imports light: `telegramBot/__init__.py` must not import `bot.py`

### Why Docker Profiles?
- **Resource optimization**: Only run necessary services
- **Environment isolation**: Prevent port conflicts and resource contention
- **Simplified deployment**: Single command deployment for different modes

### Why a Channel-Agnostic Core?
- Telegram and the web app share one reservation implementation (`core/`), so limits, validation, callbacks and history behave identically
- Adding a channel means adding an adapter + a `Notifier` channel, not touching workers

### Why a Database (SQLite / PostgreSQL)?
- Users are managed at runtime (admin screen, `/adduser`) instead of redeploying `ALLOW_LIST`
- Web sessions and reservation history (30 days) must survive restarts
- Subprocess mode stays lightweight with SQLite; Celery mode uses PostgreSQL from the compose stack

### Why Server Sessions (not JWT)?
- The Korail password must be kept (encrypted) server-side for workers to re-login
- Immediate revocation on logout / user deactivation

Always run `make lint` before committing changes to maintain code formatting consistency.

Write pull request titles and descriptions in Korean, ending sentences in noun form (명사형 종결, e.g. "~추가", "~변경", "~확인", "~함"), not polite verb endings ("~합니다", "~한다").

## Service Optimization Recommendations

### MQ Profile Services
```yaml
Services needed: web_celery, redis, postgres, worker
Optional: flower (for debugging only; published on 5555 without auth - keep it off public networks)
Removed: beat (no periodic tasks; add it back only if a beat_schedule is introduced)
```

## Important Notes for AI Assistant

1. **Mode Selection**: Always consider whether changes affect subprocess mode, Celery mode (MQ pattern), or both
2. **Environment Awareness**: Be mindful of local (IS_DEV=true) vs Docker/production configurations
3. **Docker Profiles**: Remember to use appropriate profiles when testing Docker setups
4. **State Management**: Understand the different storage mechanisms for each mode
5. **Configuration Over Detection**: Use configuration parameters instead of ImportError patterns
6. **Resource Considerations**: Subprocess mode should remain lightweight, Celery mode (MQ pattern) can use more resources
7. **Reservation identity**: Always use `reservation_id`; never key reservation state by chat_id/user. Workers must only talk to the web server via `/internal/events`.
8. **Secrets**: Never pass the Korail password via argv or log it; subprocess gets it via the forkserver socket (process args), Celery gets `korail_pw_enc`.
9. **Both channels**: Changes to reservation rules belong in `core/` (and `ReservationRequest` validation), not in `bot.py` or `web/`.
10. **Docker Build Strategy**: **CRITICAL** - When code changes, ALWAYS use `docker compose up -d --build` to ensure containers get updated code. All services use `build: .` context and share the same codebase. Never manually rebuild individual services or use complex docker build/tag workflows. The correct process is:
   ```bash
   docker compose down
   docker compose --profile celery up -d --build     # For Celery mode (MQ pattern)
   docker compose --profile subprocess up -d --build # For subprocess mode
   ```
