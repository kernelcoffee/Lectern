# On-disk layout

Everything Lectern stores lives in one configurable directory, `LECTERN_DATA`:

```
LECTERN_DATA/
├── lectern.sqlite                 # application database
├── java/
│   └── temurin-{major}/          # shared JREs, keyed by Java major version
├── cache/                         # http/ (provider responses), avatars/ (player faces)
├── backups/
│   └── {server_id}/{timestamp}.zip   # OUTSIDE server dirs (see the backup guard)
│                                     # (+ transient *.part while an upload streams in)
└── servers/
    └── {server_id}/
        ├── server.jar, velocity.jar, libraries/ ...   # depends on the server type
        ├── eula.txt
        ├── server.properties   # management-server-* keys rewritten at start (1.21.9+)
        │                       # (the server itself rewrites it on a live setting)
        ├── mods/          # mods (disabled files suffixed .disabled)
        ├── plugins/       # items of kind plugin
        ├── resourcepacks/
        ├── world/ ...
        └── .lectern/
            ├── manifest.json   # per-server content manifest (see below)
            └── *.part          # transient file-manager upload staging
```

The database's `Server.server_jar` column names the jar or JVM arguments file a server starts from.
Why backups sit outside the server directories: [Backups](../explanation/backups.md#path-traversal-guard).

## Content manifest

`.lectern/manifest.json` in each server directory lists the installed content. Example:

```json
{
  "items": [
    {
      "id": "0f3c…",
      "kind": "mod",
      "source": "modrinth",
      "project_id": "P7dR8mSH",
      "version_id": "abc123",
      "version_number": "0.92.0+1.20.1",
      "slug": "fabric-api",
      "name": "Fabric API",
      "filename": "fabric-api-0.92.0.jar",
      "side": "both",
      "sha512": "…",
      "game_version": "1.20.1",
      "loader": "fabric",
      "channel": "release",
      "enabled": true,
      "pinned": false
    }
  ]
}
```

| Field | Values |
|---|---|
| `id` | Lectern's id of the item, the same as in the `ContentItem` table |
| `kind` | `mod`, `plugin`, `resourcepack` or `datapack`; modpack items can also be `shaderpack` or `config` |
| `source` | `modrinth`, `vanillatweaks`, `mrpack` (came with a modpack) or `upload` |
| `project_id`, `version_id`, `slug` | the Modrinth project and build; `null` for other sources |
| `version_number` | the readable version, when there is one |
| `name`, `filename` | display name, file name in the directory of its kind |
| `side` | `client`, `server` or `both` |
| `sha512` | checksum of the file |
| `game_version`, `loader` | what the build was chosen for |
| `channel` | least stable release type an update may use: `release`, `beta` or `alpha` |
| `enabled` | `false` when the file is suffixed `.disabled` |
| `pinned` | `true` when update checks skip the item |
| `mrpack_name`, `mrpack_version`, `mrpack_path` | modpack items only: the pack, its version, the file's path in it |
| `vt_packs`, `vt_fingerprint`, `vt_type` | Vanilla Tweaks items only: the selection, its hash, the pack type |

Key fields are mirrored into the `ContentItem` table for fast queries. How Lectern uses the manifest
is explained in [Architecture](../explanation/architecture.md#the-manifest-as-a-reconciliation-input).
