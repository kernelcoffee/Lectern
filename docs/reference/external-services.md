# External services

The third-party endpoints Lectern calls, one client each under `backend/lectern/providers/`. JSON and
XML responses are cached on disk in `LECTERN_DATA/cache/http`. Downloads are checksum-verified where
the service publishes a hash.

| Service | Used for | Hash checked |
|---|---|---|
| Mojang | vanilla jars, version list, player profiles and skins | SHA1 |
| Fabric | loader builds, server jar | none published |
| Quilt | loader builds, installer | none published |
| NeoForge, Forge | builds, installers | none |
| PaperMC | Velocity proxy builds | SHA256 |
| Modrinth | mods, resource packs, datapacks, modpacks | SHA512 |
| Vanilla Tweaks | generated packs | none |
| Adoptium | Java runtimes | none |

## Mojang

- Version manifest:
  `GET https://launchermeta.mojang.com/mc/game/version_manifest_v2.json`
- Per-version JSON (URL from manifest) → `downloads.server.url` = the vanilla server jar.
- Used to populate the MC-version picker and download vanilla jars.
- Required Java version: `javaVersion.majorVersion` in the per-version JSON.
- Player profiles: `GET https://api.mojang.com/users/profiles/minecraft/{name}` and
  `GET https://sessionserver.mojang.com/session/minecraft/profile/{uuid}`, which also leads to the skin.

## Fabric

Base: `https://meta.fabricmc.net/v2`

- Game versions: `GET /versions/game`
- Loader versions for a MC version: `GET /versions/loader/{mc}`
- **Ready-to-run server jar:**
  `GET /versions/loader/{mc}/{loader}/{installer}/server/jar` → downloadable Fabric server launcher.

## Quilt

Base: `https://meta.quiltmc.org/v3` (same shape as Fabric)

- Game versions: `GET /versions/game`
- Loader versions for a MC version: `GET /versions/loader/{mc}`
- Installer versions: `GET /versions/installer`
- Installer jar, from `https://maven.quiltmc.org/repository/release`:
  `/org/quiltmc/quilt-installer/{version}/quilt-installer-{version}.jar`. There is no direct server-jar
  endpoint, so Lectern runs the installer.

## NeoForge and Forge

Both publish a Maven version list and an installer jar that Lectern runs.

| | NeoForge | Forge |
|---|---|---|
| Base | `https://maven.neoforged.net/releases/net/neoforged/neoforge` | `https://maven.minecraftforge.net/net/minecraftforge/forge` |
| Versions | `/maven-metadata.xml` | `/maven-metadata.xml` |
| Installer | `/{version}/neoforge-{version}-installer.jar` | `/{mc}-{forge}/forge-{mc}-{forge}-installer.jar` |

## PaperMC

Base: `https://fill.papermc.io/v3`. Used for the Velocity proxy only; Paper servers are not supported.

- Versions: `GET /projects/velocity`
- Latest build, with its download URL and SHA256: `GET /projects/velocity/versions/{version}/builds/latest`

## Modrinth

Base: `https://api.modrinth.com/v2` (send a descriptive `User-Agent`)

- **Search:** `GET /search?query={q}&facets={facets}&limit=…&offset=…`
  - `facets` is a JSON array of AND-ed OR-groups, e.g.
    `[["project_type:mod"],["categories:fabric"],["versions:1.20.1"]]`
  - `project_type` = `mod` | `resourcepack` | `datapack` | `modpack`. Fabric/Quilt use `categories:fabric` /
    `categories:quilt`.
- **Project versions (for install/update):**
  `GET /project/{id|slug}/version?loaders=["fabric"]&game_versions=["1.20.1"]`
  → each version has `id`, `version_number`, `files[]` (`url`, `filename`, `hashes.sha512`),
  `dependencies[]` (`project_id`, `dependency_type`).
- **Update check:** the same call, keeping the newest version the item's release channel allows and
  comparing ids. The lookup by file hash is not used, because it cannot filter by channel.
- **Several projects at once:** `GET /projects?ids=["a","b"]`.
- **Categories:** `GET /tag/category`.
- **Verification:** SHA512 from `files[].hashes.sha512`.
- **`.mrpack` import:** the archive contains `modrinth.index.json`
  (`dependencies` → loader + MC versions; `files[]` → `path`, `downloads[]`, `hashes.sha512`,
  `env`) plus `overrides/` (config files copied verbatim).

## Vanilla Tweaks

Base: `https://vanillatweaks.net`. No official or stable API: these are the endpoints the website uses.
`{mc}` is major.minor (`1.20`), not a patch release.

- **Catalog:** `GET /assets/resources/json/{mc}/{rp|dp|ct}categories.json` — categories and pack ids
  for resource packs, datapacks and crafting tweaks.
- **Share code:** `GET /assets/server/sharecode.php?code={code}` → `{type, version, packs}`.
- **Generate:** `POST /assets/server/zip{resourcepacks|datapacks|craftingtweaks}.php` with form fields
  `packs={"category":["packId", …]}` and `version={mc}` → JSON `{ "status": "success",
  "link": "/download/…zip" }`.
- **Download:** `GET https://vanillatweaks.net{link}`. The datapacks download is a zip of datapack zips.

## Adoptium (Temurin)

- **Download JRE:**
  `GET https://api.adoptium.net/v3/binary/latest/{java_major}/ga/{os}/{arch}/jre/hotspot/normal/eclipse`
  (redirects to the archive).
- Lectern asks for the Java version Mojang declares for the Minecraft version. When Mojang declares
  none, it uses this mapping: `≤1.16 → 8`, `1.17 → 16`, `1.18–1.20.4 → 17`, `1.20.5+ → 21`. Velocity
  proxies always get Java 25.
- Extracted into `LECTERN_DATA/java/temurin-{major}/`, shared across servers.
