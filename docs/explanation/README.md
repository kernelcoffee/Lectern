# Explanation

Why Lectern is the way it is: the scope, the design, the trade-offs.

- [Functional specification](functional-spec.md): what Lectern must do, for whom, and what it will not do.
- [Architecture](architecture.md): the parts and how they fit, extension points, risks, testing strategy.
- [Server processes](server-processes.md): how servers are started, watched and stopped, and how Lectern shuts down.
- [Management protocol](management-protocol.md): how Lectern uses Mojang's Server Management Protocol.
- [Event timeline](timeline.md): what is recorded, why ids give the order, bursts, retention.
- [Backups](backups.md): how an archive stays consistent, when a scheduled backup is skipped, and what restore and upload refuse.
- [Container startup](container-startup.md): why the container starts as root and how it stops being root.
- [Request guard](request-guard.md): why Lectern checks the `Host` and `Origin` of every request.
- [Crafty Controller 4](crafty-4.md): what Lectern borrowed from it, and what it avoids.
- [mc-image-helper](mc-image-helper.md): the install patterns Lectern borrowed from it.
