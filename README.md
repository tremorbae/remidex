# RemiDex

Plays BeetleBoy and BeetleCraft on RemiliaNET for you, tracks quests/trophies/analytics, and relays Global Chat, Activity Feed, RemiCast, and Gallery batch uploads.

**Use it at [remidex.xyz](https://remidex.xyz)** (invite-only). Not made by Remilia.

## Layout

```
hosted/web.py       Public web server, auth/invites, Neon Postgres sync, scheduler, Browser Relay hub
dashboard.py        Per-user local dashboard HTTP/SSE server (serves dashboard.html & signin.html)
dashboard.html      Dashboard UI (vanilla HTML/CSS/JS)
signin.html         Sign-in and invite claim UI
poke_browser.py     Per-user bot CLI entrypoint (--round, --sign-in) and compatibility re-exports
quests.py           Quest definitions, guides, and progress evaluation
store.py            SQLite history store (daily counts, views, feed seen, Cheeseman log, log trimming)
remidex/            Core bot package
  places.py         Filesystem layout (REMIDEX_DATA, REMIDEX_HOME, shared/, users/)
  core.py           Constants, JSON/byte atomic writes, file locking, handle/timestamp/user helpers
  settings.py       overrides.json schema validation and defaults (including poke/friend settings)
  relay.py          HTTP client for routing RemiliaNET calls through the Browser Relay hub
  browser.py        HTTP session client and direct sign-in flow
  state.py          Game snapshot, card refresh/invalidation, level tracking, avatar/icon caching
  recipes.py        Recipe book loading, crafting planner, shared craft stats learning
  beetle.py         BeetleBoy claims/hunts and manual claim-now queue
  craft.py          BeetleCraft decision engine, hammer selection, sacrifice rules
  social.py         Pokes, friend requests, discovery, activity feed & RemiCast watchers
  chat.py           Global Chat REST/WebSocket merge, formatting, and outbound queue
  gallery.py        RemiliaDB Gallery batch upload queue and Retry-After backoff
  loop.py           Round runner, timers, orphan cleanup, and dashboard sync
extension/          Chrome MV3 Companion extension (auto-pairs with RemiDex and relays RemiliaNET requests/SSE/WS)
  shared.js         Helpers shared between the service worker and content script
seed/               Initial shared craft statistics seeded once into shared/
catalog.json        Community item catalog metadata
recipes.json        BeetleCraft recipes and item groups
tests/              Offline test suite (run.py, support.py, offline.py, test_*.py)
```

## How it runs

One process, `hosted/web.py`, runs the site on Render (see `Dockerfile`):
- Serves the sign-in page and proxies each signed-in user to their own `dashboard.py` process.
- Schedules short bot rounds (`poke_browser.py --round`) and coordinates the Browser Relay hub for the `extension/` Companion.
- Watches RemiliaNET's activity feed and RemiCast stream (plus accepts live SSE/WS pushes from the Companion).

Runtime data lives under `REMIDEX_DATA` (`/data` in Docker): per-user folders in `users/<handle>/` and shared data (recipe stats, activity feed, icon cache) in `shared/`. When `DATABASE_URL` is set, invites, sessions, user snapshots, and shared recipe state sync to Neon Postgres across ephemeral deploys.

Key environment variables:
- `REMIDEX_DATA` — base data directory (default `/data`)
- `REMIDEX_HOSTS` — comma-separated allowed hostnames
- `REMIDEX_INVITES` — comma-separated invited handles (`*` for open)
- `REMIDEX_ADMINS` — comma-separated admin handles for `/api/invites`
- `DATABASE_URL` — optional Neon Postgres connection string for lossless deploys
- `PORT` — HTTP listen port (default `10000`)

## Companion extension

Load `extension/` as an unpacked extension in Chrome (`chrome://extensions` with Developer Mode enabled). Open your signed-in RemiDex tab to auto-pair, and keep `https://www.remilia.net` open to relay live requests, Activity Feed SSE, RemiCast status, and Global Chat WebSocket updates directly from your browser session.

## Tests

```bash
python3 tests/run.py
```

All tests run offline against temporary directories and fake data.
