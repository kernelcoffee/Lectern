# Request guard

Lectern has no login, because it is built for a trusted LAN. But the admin's browser sits on that LAN
and carries requests for any page it opens, so a web page from outside could use it to send console
commands, change servers, or reach the API through DNS rebinding. The guard keeps a foreign page from
driving Lectern through the browser. The rules themselves are in
[Configuration](../reference/configuration.md#host-and-origin-check).

## Where it runs

`RequestGuard` (`backend/lectern/request_guard.py`) is added last in `create_app`, so it runs first:
before CORS, any `/api` route, any `/ws` socket and the static SPA. It is a pure ASGI middleware because
`BaseHTTPMiddleware` never sees WebSocket scopes. Lifespan scopes pass through.

## What it compares

- Both sides are normalised (lower case, port and IPv6 brackets stripped, trailing dot removed),
  so ports are ignored. A missing, repeated or malformed `Host`, an unbracketed IPv6 `Host`,
  and a repeated or malformed `Origin` are refused; a missing `Origin` passes. The private ranges
  are spelled out rather than `ip.is_private`, which
  also covers documentation ranges such as 203.0.113.0/24.
- Startup warnings are logged from `lifespan` (`lectern.main`): one when `*` is set, one per
  ignored entry that is not a host name or IP address.

## Refusal

Each distinct refused value is logged once at WARNING; at most 256 values are remembered (oldest
forgotten first), so a flood of made-up hosts cannot grow memory.

## Limit

A cross-site simple `GET` (`<img>`, `<script>`, a link) carries no `Origin` and faces only the Host
rule, so `GET` routes must stay free of side effects.
