# Lancer Advancer code map

## Runtime at a glance

Lancer Advancer is a two-player, server-authoritative board game. Django serves two standalone HTML pages; Channels/Daphne supplies lobby and room WebSockets. There is no frontend package manager, bundler, framework, or generated client code: classic JavaScript files run directly in the browser.

All authoritative rooms and channel groups are process-local. The only durable browser value is the anonymous player token in `localStorage`; rooms are intentionally lost on restart/redeploy.

## Entrypoints and route surface

### HTTP (`config/urls.py` -> `game/views.py`)

| Route | Method | Handler | Behavior |
| --- | --- | --- | --- |
| `/` | GET | `lobby` | Renders `game/lobby.html` with the current build id. |
| `/host` | POST | `host` | Requires form field `token`, creates a waiting room, announces `rooms_update` to the lobby group, and returns `{"room_id": ...}`. GET is rejected; a missing token returns 400. |
| `/<room_id>` | GET | `game` | Renders `game/game.html` with `room_id` and build id. This catch-all is last. Room existence is deliberately checked over WebSocket, so even an unknown id initially renders. |

Templates use Django's CSRF token for `/host`; `lobby.js` exposes it as the `X-CSRFToken` request header.

### WebSockets (`config/asgi.py` -> `game/routing.py` -> `game/consumers.py`)

ASGI initializes Django before importing consumers, then routes HTTP to Django and WebSockets through `AllowedHostsOriginValidator` and `URLRouter`.

| Endpoint | Consumer | Channel group | Purpose |
| --- | --- | --- | --- |
| `/ws/lobby/` | `LobbyConsumer` | `lobby` | Sends `server_info`, the current `rooms` list, later room-list updates, and heartbeat `ping` messages. |
| `/ws/room/<room_id>/?token=<token>` | `GameConsumer` | `room_<room_id>` | Authenticates the anonymous seat, sends `welcome` plus `state`, accepts game intents, and broadcasts state/game-over events. The room id route permits `[\w-]+`; the trailing slash is part of both socket routes. |

A room socket is accepted before validation so `server_info` can still trigger a client upgrade. Missing token, unknown room, and third-player connections then receive `error` and close. Valid roles are `host` and `guest`.

Client -> server actions are `roll_dice`, `stage_move` (`piece`, `die_index`), `unstage_move` (`piece`), `arm_die` (`die_index`, negative to put the die back down), `confirm_moves`, `pass_turn`, `fight_roll`, `resign`, and the no-op heartbeat reply `pong`. Server -> room messages are `server_info`, `ping`, `welcome`, `state`, `game_over`, `error`, and the non-fatal `notice`.

## Main execution flow

1. **Lobby:** `lobby.html` loads only `lobby.js`. The script gets/creates `localStorage["la_token"]`, opens `/ws/lobby/`, and renders waiting rooms oldest first.
2. **Create:** Host click POSTs the token to `/host`. `GameStore.create_room` generates a short upper-case room code (4 characters, no look-alike glyphs); the browser navigates to `/<room_id>`. Codes are canonicalised to upper case on the way in, so a hand-typed lower-case code still finds the room and the same channel group.
3. **Seat:** The room page reuses `la_token`. The first token becomes host and receives a private waiting state. A second distinct token fills the guest seat, changes the room to `playing`, randomly selects the first turn, updates the lobby, and broadcasts state to both players. Matching tokens reconnect to their existing roles.
4. **Play:** `game.js` sends an intent through `net.js`. `GameConsumer.receive` delegates to a `GameStore` method; accepted mutations advance `state_version` and broadcast `GameStore.state_dict(room)`. Rejected/illegal intents produce no broadcast.
5. **Render:** `net.js` rejects stale versions, derives move/fight overlays, sequences dice/hop/joust animations, then stores the canonical state and calls `game.js`/`render.js`/`dice.js` to redraw controls and canvas. The browser does not commit authoritative moves itself.
6. **Assign dice:** during the select phase a die is either dragged onto a piece or picked up first: tapping a die (in the tray or on a piece) or dropping a drag away from any piece marks that die as picked up, highlights it in the tray, rings the pieces the server preview allows it to move to, and the next tap on one of the player's pieces stages it. Picking a die up releases it from the piece it still sits on, so the server preview describes it as free; a tap that arrives before that release is confirmed is queued and sent once the server confirms it. The die in hand is server state (`arm_die`), so the waiting player sees the same outlines the mover sees. While a die is in hand, the pieces it can move keep the flashing outline, the ones it cannot move get a solid orange outline, and a piece that already carries a staged die keeps its solid blue selection outline because it has already moved. Without a die in hand nothing is interactable yet, so the remaining pieces carry no outline at all, and the same holds once every die has been assigned. Whenever the staged assignment would start a fight, the server sends it in `imminent_fights` and the board draws a dimmed crossed-lance emblem in that column, so the player sees the coming fight before confirming.
7. **Finish:** Promoting all four pieces or resigning broadcasts final state plus a separate `game_over` message. `net.js` displays the result overlay.
8. **Connection lifecycle:** Consumers send a build-id ping every 15 seconds. The room client closes a socket after two missed intervals and retries every 1.5 seconds, up to 40 attempts. A build-id mismatch reloads the lobby or returns a room client to the lobby. Disconnecting the host of a still-empty waiting room deletes it; established rooms remain in memory for token-based reconnection. A room consumer also runs a one-second turn-clock task that ends the game if the player who had to act ran out of time.

## Server modules and state boundaries

| File | Responsibility |
| --- | --- |
| `manage.py` | Django management entrypoint; selects `config.settings`. |
| `config/settings.py` | Loads `.env`; environment parsing; `BUILD_ID` and heartbeat settings; Daphne/Channels/staticfiles setup; in-memory channel layer; SQLite default; DEBUG-dependent static storage and secure cookies. |
| `config/asgi.py` | Real deployment/dev ASGI composition for HTTP and WebSockets. Import order initializes Django before consumers. |
| `config/wsgi.py` | Compatibility/tooling WSGI entrypoint only; not the realtime deployment path. |
| `config/urls.py` | The three HTTP routes above. |
| `config/__init__.py` | Empty package marker. |
| `game/apps.py` | Django app configuration. |
| `game/game_logic.py` | Framework-independent board geometry, loop/promotion rules, projected staging collisions, fight detection/knockback, and random dice helpers. It has no Django/Channels or room mutation dependencies. |
| `game/store.py` | `Room` and `AttachResult` dataclasses, process-wide `GameStore` singleton, room/seat lifecycle, room-code generation/normalisation, all turn/fight mutations, and `state_dict` wire serialization. A non-async `threading.Lock` protects short mutations shared by HTTP threads and the ASGI event loop. |
| `game/consumers.py` | Socket lifecycle, token validation, action dispatch, channel-group fan-out, heartbeat tasks, and game-over messages. It does not implement board geometry. |
| `game/routing.py` | Lobby and room WebSocket URL patterns. |
| `game/views.py` | Lobby/game rendering and room creation; imports the lobby group name from consumers for announcements. |
| `game/version.py` | Current build id. DEBUG folds in the newest mtime below `game/static` and `game/templates`; production uses the process/deployment id. |
| `game/__init__.py` | Empty package marker. |
| `scripts/dev.sh` | Local dev server control: `start`, `stop`, `restart`, `status`, `logs`. Runs `manage.py runserver` on port 8080 under `setsid` so it survives the shell, records the pid in `.run/devserver.pid`, and kills the whole process group (Django's reloader child included) on stop. Creates `.venv` and `.env` on first use. |
| `scripts/deploy.sh` | Fly.io deployment: checks login, ensures a `DJANGO_SECRET_KEY` secret exists, warns when more than one machine runs, runs `manage.py check` and the test suite, deploys, then verifies the site and its static assets. `--dry-run` and `--skip-tests` are supported. |

### Authoritative game representation

- The board is 4 rows x 6 columns. Canonical coordinates equal the host's view; the guest transform is `(r, c) -> (3 - r, 5 - c)` and is its own inverse.
- Each role has four pieces represented internally by indices on its own 12-cell loop, starting at `[7, 8, 9, 10]`. `state_dict` converts those indices to canonical `[row, column]` coordinates for both clients.
- Visiting loop index 7 promotes a piece, including passing through it; promoting all four wins. Movement and fights never remove pieces from the arrays.
- Room status is `waiting`, `playing`, or `over`. While playing, phase is `roll` -> `select` -> either opponent `roll` or `fight` -> opponent `roll`.
- Two dice are staged as piece -> die-index assignments. Insertion order is committed move order. Legality projects all staged destinations while treating vacated starts as empty; unused dice must be used when any legal assignment remains, otherwise Pass is allowed.
- Only moved pieces trigger center-row fights. Fights queue in move order. Each side rolls once; normal pieces roll one die and promoted pieces roll two and keep the maximum. The attacker wins ties. An unpromoted attacker defeating a promoted defender demotes it. The loser returns to its outer row at the same local column, displacing occupants through `apply_knockback`.
- `gl.apply_staged` projects a staged assignment onto piece indices without mutating the room, and `gl.project_fights` turns that projection into the fights it would start. `confirm_moves` and `pass_turn` commit exactly this projection, so the committed outcome and the preview can never disagree.
- Loop indices are canonical, i.e. `0..LOOP_LEN-1`; `gl.normalize_index` maps anything else onto it. The outer row starts at index 7, so the last column is index 0 and not 12: `gl.fight_landing_index` normalizes, and `gl.apply_knockback` normalizes both the landing index and the stored indices before it walks the push chain.
- A fight is resolved in one store call, and `GameStore._try_resolve_fight` puts the fight dice back if the resolution ever fails, so a failed resolution can never leave a room where both sides have spent their die and nobody may roll again. `GameStore.heal_room` resolves a fight that was left with both dice spent and no result; the room consumer calls it on connect, so a reconnecting player always comes back to a playable room.
- `state_dict` is the client/server schema boundary: version/status/turn/phase, dice and staged assignments, the die each player holds in hand, legal previews and paths, committed-move arrows, promotion flags, disk positions, fight state/results, imminent fights, action permissions, the end reason, and the turn clock. Update its consumers when changing this payload.
- The turn clock is authoritative and server-side: `Room.turn_deadline`/`turn_deadline_role` hold the deadline for whoever has to act, `GameStore._arm_turn_deadline` (re)starts it at every phase change, and `GameStore.check_turn_timeout` ends the game in favour of the opponent when it expires. The room consumer runs a one-second timer task that calls it, so a player who idles or disconnects loses. The clock belongs to the phase, not to individual actions: staging a die does not extend it. `settings.TURN_SECONDS` (env `DJANGO_TURN_SECONDS`, default 60, 0 disables it) sets the length.

## Templates and browser entrypoints

Both templates are complete standalone documents: there is no base template, inheritance, or `{% block %}` structure. Both load the same stylesheet and `{% static %}` assets.

| Template | Bootstrap and code loaded |
| --- | --- |
| `game/templates/game/lobby.html` | Defines `window.CSRF_TOKEN` and `window.SERVER_BUILD_ID`, then loads `game/js/lobby.js`. Contains Host button and open-room list. |
| `game/templates/game/game.html` | Defines room/build ids and SVG URLs as `window.*`, then loads the nine room scripts below in exact order. Contains the canvas, two tray dice plus fight trays, one 3D die that `dom.js` clones, action buttons, and result/error overlay. |

### Room JavaScript graph (load order is part of the contract)

```text
constants.js -> dom.js -> state.js -> helpers.js -> assets.js
             -> render.js -> dice.js -> net.js -> game.js (entrypoint)

lobby.html -> lobby.js (separate, standalone IIFE; does not use window.Game)
```

Every room file is an IIFE sharing `window.Game`; there are no `import`/`export` statements.

| Order | File | Global/export and role |
| ---: | --- | --- |
| 1 | `game/static/game/js/constants.js` | `Game.constants`: board dimensions/colors, heartbeat/reconnect limits, 3D face normals/orientations, and pip layouts. |
| 2 | `game/static/game/js/dom.js` | `Game.dom`: required element/canvas bindings, reduced-motion query, face metadata, and the cloned second 3D die. Requires constants and the game DOM at load time. |
| 3 | `game/static/game/js/state.js` | `Game.session`: room/build bootstrap, `wsUrl`, and the shared `la_token` from localStorage. This is session bootstrap, not live game state. |
| 4 | `game/static/game/js/helpers.js` | `Game.helpers`: canonical/local 180-degree transforms and shared cell, coordinate, color, and disk accessors. |
| 5 | `game/static/game/js/assets.js` | `Game.assets`: `Image` objects, readiness flags, derived silhouette canvases/data URLs, and idempotent `ensureLoaded(onAssetReady)`. |
| 6 | `game/static/game/js/render.js` | Registers `Game.createRenderModule(deps)`. The returned API owns DPR-aware canvas rendering, disks/arrows/fight emblems, the piece outlines (flashing ring for the pieces a die in hand can move, solid orange ring for the pieces it cannot, no ring while no die is in hand, for the mover and the waiting player alike), and render-related turn predicates. `drawFightEmblem` is the single place fight emblems are placed and sized; `drawFightHighlight` renders pending/resolved fights and `drawImminentFightEmblems` renders the select-phase preview. |
| 7 | `game/static/game/js/dice.js` | Registers `Game.createDiceModule(deps)`. The returned API owns tray/fight dice, rolling face cycles, 3D transitions, depth shading, the highlight of the die in hand (the local player's or the opponent's, which the server reports), and reduced-motion behavior. |
| 8 | `game/static/game/js/net.js` | Registers `Game.createNetModule(deps)`. The returned API owns WebSocket connect/send/watchdog/reconnect, build upgrades, message dispatch, state application, and dice/move/fight animation sequencing. |
| 9 | `game/static/game/js/game.js` | Browser entrypoint/composition root. Validates all modules, owns mutable runtime variables behind the getter/setter `stateBridge`, constructs render/dice/net APIs with explicit dependencies, maps pointer input to intents, updates status/buttons, and starts with `assets.ensureLoaded(drawBoard)`, `drawBoard()`, and `connect()`. |

`lobby.js` duplicates the small token and WebSocket-URL helpers rather than loading the room module stack. It independently handles lobby reconnect and build-id reloads.

## Styles and static assets

- `game/static/game/css/styles.css` is the sole stylesheet for lobby, controls, board sizing, tray/drag states, 3D dice geometry, and result overlay. The lobby background is a CSS mask using `../img/lobby-background-image.svg`; canvas artwork itself is drawn by JavaScript.
- `game/static/game/img/knight-icon-lance-up.svg` and `knight-icon-lance-down.svg` are recolored into dark/white canvases for piece icons and orientation/flip animation.
- `game/static/game/img/lance-background.svg`, `helmet-background.svg`, and `check-background.svg` are board decorations.
- `game/static/game/img/lance-battle.svg` and `clash.svg` are pending/resolved fight emblems.
- `game/static/game/img/victory.svg` and `defeat.svg` supply result-overlay icons, with black silhouette data URLs generated in `assets.js`.
- `game/static/game/img/lobby-background-image.svg` is used only by the lobby CSS mask.
- `attribution.md` records artwork sources/licenses.

Production runs `collectstatic` into ignored `staticfiles/`; hashed/compressed manifest storage is active only when DEBUG is false. Source assets belong under `game/static/game/`, not in the generated output.

## Tests and focused verification

| File | Coverage and harness |
| --- | --- |
| `game/tests/test_game_logic.py` | Pure geometry/legality tests for loops and symmetry, promotion crossings, dice, staged collisions, fight detection, and knockback. Uses `SimpleTestCase` and patched randomness. |
| `game/tests/test_consumers.py` | Two-client integration through `WebsocketCommunicator(URLRouter(...))` on one event loop. Covers seating, turns, staging/confirm/pass, promotion victory, fights, resignation, invalid connections, and lobby lists. Bypasses `AllowedHostsOriginValidator`; resets the singleton and directly arranges room indices for scenarios. |
| `game/tests/test_views.py` | HTTP rendering, room creation/token validation, and method restrictions with `SimpleTestCase`. |
| `game/tests/__init__.py` | Empty test package marker. |

No database, Redis, browser, external service, or frontend dependency install is needed for the Python suite.

```sh
.venv/bin/python manage.py check
.venv/bin/python manage.py test
.venv/bin/python manage.py test game.tests.test_game_logic
.venv/bin/python manage.py test game.tests.test_consumers.GameConsumerTests.test_host_then_guest_starts_game
DJANGO_DEBUG=false .venv/bin/python manage.py collectstatic --noinput
```

## Configuration and deployment files

| File | Role |
| --- | --- |
| `requirements.txt` | Only Python dependency manifest: Django 5.0-5.1, Channels 4, Daphne 4, WhiteNoise 6, and python-dotenv. No lockfile. |
| `.env.example` | Local DEBUG, secret, allowed-host, and CSRF values. `settings.py` auto-loads an optional `.env` and otherwise supplies local defaults. |
| `Dockerfile` | Python 3.12 image; installs requirements, runs `DJANGO_DEBUG=false python manage.py collectstatic --noinput`, and starts one Daphne process on `${PORT:-8080}` using `config.asgi:application`. Its comments explicitly require one instance. |
| `fly.toml` | Fly app/TLS/service/vm settings for `lancer-advancer`; production host/CSRF/DEBUG values, port 8080, auto-stop off, and at least one running machine. Do not scale without replacing process-local room/channel state. |
| `.gitignore` | Excludes `.env`, virtualenvs, SQLite, caches, and generated `staticfiles/`. |
| `.dockerignore` | Excludes virtualenvs, VCS metadata, SQLite, generated static output, caches, and all Markdown docs from the Docker build context. |

## Change map

- **Rules or coordinates:** change `game_logic.py` and its tests; if transitions or payloads change, also update `store.py`, consumer tests, and the relevant client state/render path.
- **Socket protocol:** update `GameConsumer.receive`/group handlers, `net.js` message handling, and the sender in `game.js` or `lobby.js` as applicable.
- **Room script/module wiring:** preserve `game.html` order and update `game.js` module validation, `stateBridge`, and factory dependency injection together.
- **Artwork:** add the source SVG, expose its URL in `game.html` if used by canvas code, load/derive it in `assets.js`, consume it in render/net code, and verify `collectstatic`. Keep `attribution.md` current for third-party art.
