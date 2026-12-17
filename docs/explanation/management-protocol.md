# Management protocol

The Server Management Protocol (MSMP) is Mojang's JSON-RPC 2.0 over WebSocket, built into the Java
server since 1.21.9. Lectern prefers it to reading the console because it answers with data instead of
log lines whose wording changes between versions. The client is in `backend/lectern/servers/msmp.py`.

Nothing depends on it. The fallback order is:

1. **A connected client** is authoritative for the roster, drives `running` and `stopping`, and
   carries kicks, list changes, the pre-backup flush and live settings.
2. **The console** (roster lines, ready marker, `kick`, `whitelist`/`op`/`ban`, `save-all flush`) covers
   older versions, proxies and a dropped socket.
3. **Direct file edits** are the last rung for lists and settings.

## Version gate

`msmp.manages(type, mc_version)` — a non-proxy type on 1.21.9+. Versions
compare as `(major, minor, patch)` tuples, so `26.1` sorts after `1.21.11`; ids that don't
parse (snapshots) are not managed.

## Enablement

Every start of a managed server writes `management-server-enabled=true`,
`-host=127.0.0.1`, `-port`, `-tls-enabled=false` and `-secret` into `server.properties`
(`msmp.enable`; other keys kept). The secret is 40 alphanumerics, generated once and then
kept. The port is the previous one if still free, else the first free localhost port in
25585–25784 outside every other server's recorded game port, running servers' effective
game ports and registered management ports. Clone drops the secret and port so the copy
gets its own. If enablement fails (no free port, a symlinked `server.properties`) the
reason is published to the console and the server starts without a client.

## Port guard

Start refuses (`PortInUse`, naming the owner) a game port held by a running
server or by another server's management port, including a start still in flight.

## Managed keys

The five keys are `managed` in `properties.DEFINITIONS`; the Properties tab
shows them read-only and `PATCH …/properties` answers 422 for them, `null` removals
included. On unmanaged servers (proxies, < 1.21.9) they are left out of the definitions and
edit like any free-form key.

## Client

One `MsmpClient` per `ServerProcess`, created by the manager and closed when the
process exits. Connects to `ws://127.0.0.1:<port>` with `Authorization: Bearer <secret>`,
retrying with backoff (0.5 s doubling to 5 s, no cap: on 1.21.9–26.1 the port opens only
once the game is up, on 26.2+ before it). Each connection calls `rpc.discover` once and
records `info.version` as `schema_version`; `call(method, params, timeout=5.0)` sends
positional array params with an id. It raises `MsmpError` on a JSON-RPC error, no
connection or a drop, and its subclass `MsmpTimeout` when no answer came in time (the
request reached the server, which may still carry it out). Notifications (no id) go to the
process's callback.
Reconnects while the process lives, never raises into the lifecycle, logs at debug/info
only, never logs the secret.

## Roster

On connect the process seeds the roster from `minecraft:players`
(`Roster.sync`, which drops names the server did not report), replays joined/left
notifications that arrived during the call, then applies `players/joined` /
`players/left` as they come. Console parsing runs alongside: entries are keyed by name,
adds are idempotent (earliest `joined_at` wins, uuid filled when first learned), a
departure from either source removes. `bot` comes only from the console's `[local]` login
line and survives a protocol re-add. Protocol names must match the console name pattern,
so no roster key carries selector syntax into a console command.

## Status

`server/started` (or `server/status` reporting `started` at connect) reports
`running`; `server/stopping` reports `stopping`. The ready marker stays the fallback;
`ServerProcess` reports `running` at most once per process, so the `started` event is not
recorded twice, and every write still goes through `set_status`.

## Kick

Bots get Carpet's `player <name> kill`. A player with no reason and a connected
client goes through `minecraft:players/kick` (`[[{"name": name}]]`), falling back to the
console `kick` if the call fails or the reply doesn't list the player; a reason always uses
`kick <name> <reason>`.

## Player lists

Changes to the whitelist, operators and bans go through `api/players.py`. On a server that is not
`running` they edit the files. On a running one, Lectern tries three rungs in order:

1. **A connected client.** An add sends `minecraft:allowlist/add`, `operators/add` or `bans/add` with
   `[[component]]`, built from the registry name only: the server resolves the UUID per its own online
   mode, as the console does. A remove sends `[[{"name", "id": <dashed uuid>}]]` from the file entry, so
   an online-mode server does not look the name up again.
2. **The console command,** after an error or an unconfirmed reply: `ban <name> <reason>` with a reason,
   for example. An expiry cannot be expressed. Confirmed by polling the file.
3. **The file,** edited by `playerlists.add/remove`. Bans store the reason, default
   `Banned by an operator.`, and `expires` as `YYYY-MM-DD HH:MM:SS +0000`, default `forever`.

The client's reply is the resulting list. An add is confirmed when it holds the player by name
(case-insensitive) or undashed id, a remove when no entry carries that id (by name only for entries
without an id).

Operators get `permissionLevel` from `serversettings/operator_user_permission_level` (else the file's
`op-permission-level`, default 4, clamped 0–4) and `bypassesPlayerLimit: false`. Bans carry
`source: "Lectern"` and, when given, `reason` and `expires` (`YYYY-MM-DDTHH:MM:SSZ`).

The server rewrites the JSON file before answering, so reads always come from the files. The request
releases its DB session before waiting on the server.

## Live settings

Seven `server.properties` keys can change on a running server. `properties.LIVE_SETTINGS` maps them to
the protocol's names, and `msmp.setting_method(key)` builds `minecraft:serversettings/<name>/set`.

| Key | Protocol name |
|---|---|
| `motd` | `motd` |
| `difficulty` | `difficulty` |
| `max-players` | `max_players` |
| `view-distance` | `view_distance` |
| `white-list` | `use_allowlist` |
| `enforce-whitelist` | `enforce_allowlist` |
| `gamemode` | `game_mode` |

`PATCH …/properties` uses them only when the server is `running` with a connected client:

1. **Read the file,** because the server rewrites `server.properties` from its startup copy on every set.
2. **Send the sets** in request order, each with a typed value (`properties.live_value`: int, bool or
   string) and a 5 s timeout. A key counts as applied only when the answer equals the value sent (a
   hardcore world keeps `hard`). An error or another answer leaves the key to the file write.
3. **On a timeout, read the value back** (`serversettings/<name>`, 30 s). The sent value means applied.
   Anything else leaves the key unconfirmed, and no further set is tried.
4. **Write the file again:** the version from step 1, with the server's values for the keys it settled and
   the remaining keys added. Nothing is written when every key applied live and nothing else changed.

An unconfirmed set answers 504 after that write, naming the keys applied live and those saved for the next
start.

Every `server.properties` read-modify-write (the PATCH, the port in `PATCH /servers/{id}`, the server
resource pack, proxy linking) holds `properties.edit_lock(server_dir)`, so none lands between the PATCH's
read and its write.

## Backup flush

See [Backups: running server](backups.md#running-server).
