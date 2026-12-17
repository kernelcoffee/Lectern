# Run Lectern behind a reverse proxy

Reach Lectern through a public name such as `mc.example.org`.

Lectern has no login. Put access control in the proxy, or keep the name reachable only through a VPN,
before you expose it.

1. Point the proxy at Lectern's port, `8000`, and let it forward WebSocket upgrades: the console and the
   live status use them.
2. List the public name in `docker-compose.yml`:

   ```yaml
   services:
     lectern:
       environment:
         LECTERN_ALLOWED_HOSTS: mc.example.org
   ```

   Separate several names or IP addresses with commas. List the public name even when the proxy rewrites
   `Host` to something internal: the browser's `Origin` still carries the public name.
3. Apply it:

   ```bash
   docker compose up -d
   ```

Opening `https://mc.example.org` now shows the dashboard, and a server's console connects.

If you get `403` with a message naming `LECTERN_ALLOWED_HOSTS`, the name in the message is not listed.
If the log warns that an entry is ignored, it is not a plain host name or IP address: remove any
`https://`, port or path.

`LECTERN_ALLOWED_HOSTS=*` switches the check off. Only use it if something else already keeps foreign
pages out; [Request guard](../explanation/request-guard.md) explains what it protects against. The exact
rules are in [Configuration](../reference/configuration.md#host-and-origin-check).
