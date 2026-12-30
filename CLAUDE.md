This is an aaPanel plugin.

## Versioning

`info.json`'s `versions` field must follow [semantic versioning](https://semver.org) (`MAJOR.MINOR.PATCH`).

On **every** change to this plugin, bump `versions` in `info.json` as part of the same commit:

- **PATCH** (`x.y.Z`) — bug fixes, internal refactors, no user-visible behavior change.
- **MINOR** (`x.Y.0`) — new backward-compatible functionality (new plugin actions, new UI, new options).
- **MAJOR** (`X.0.0`) — breaking changes (removed/renamed actions, incompatible config/data format changes).

Never leave `versions` unchanged when other files in this plugin are modified.

## ZIP file

`dist/antweb_ssh_migrate.zip` is what people download and import in aaPanel. After **every** change, also to `info.json`, run
`python3 build.py` and commit the ZIP file with the change. Add new plugin files to `FILES` in `build.py`.
