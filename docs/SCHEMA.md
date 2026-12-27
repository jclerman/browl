# SQLite databases

browl keeps three kinds of SQLite database, all in `DATA_DIR` on the `data` volume ([`DESIGN.md`](DESIGN.md) §2.1,
Data and persistence). Their tables and columns are documented in pages generated from the code:

| Database | Generated docs | Schema in code | Lifecycle |
| --- | --- | --- | --- |
| State | [`schema/state/`](schema/state/README.md) | `browl.jobs.MIGRATIONS` | Persistent and authoritative: the latest load job's state, and the served load's record, apart from it (§2.4), the users and their roles, and the JSON API's tokens (§2.11). One file, `DATA_DIR/state.sqlite3`. It records its schema version (`PRAGMA user_version`) and migrates forward from it when browl starts; a version newer than browl knows stops it. |
| Derived | [`schema/derived/`](schema/derived/README.md) | `browl.derived.SCHEMA` and `INDEXES` | Rebuilt from Fuseki's store, never authoritative: whole-ontology data computed once per load (§2.5). One file per generation, `DATA_DIR/derived/{generation}.sqlite3`, written whole by the pre-caching stage, renamed into place, then only read; deleted once its load is no longer served, or if the load fails (§2.4, Replacing the served load). No migrations: a file whose build keys (`build_key`) differ from the ones the running code computes isn't current, and is rebuilt. |
| Usages | [`schema/usages/`](schema/usages/README.md) | `browl.precache.usage_table.SCHEMA` | Rebuilt from Fuseki's store and the derived database, never authoritative: every usage of every entity in the Usage tab's order (§2.5, P-27c). One file per generation, `DATA_DIR/usages/{generation}.sqlite3`, built in the background once the generation is live, renamed into place once complete, then only read; deleted with its generation's derived database. No migrations: a file whose key (`meta.key`) differs from the one the running code computes isn't current, and is built again. |

## Changing a schema

- **State:** append a migration to `MIGRATIONS`; never edit one that has shipped.
- **Derived:** edit `SCHEMA` or `INDEXES`, or the pre-caching code, with no other step: the build keys
  (`browl.precache.keys`, [`DESIGN.md`](DESIGN.md) §2.5) cover the schema's SQL and the code that fills it, so a file
  built by other code isn't taken as current. For that, a hook's module imports only what the hook uses, as its key
  covers its import closure; the hook declares the settings it reads (`@hook("base_url", …)`), but never a secret, as
  the file would store a hash of it (`browl.precache.keys.settings_values` refuses a `SecretStr`); and it loads data
  files, such as queries, only through `browl.precache.core.sparql_file`, with a string literal.
  `tests/test_precache_keys.py` traces each hook to check the settings and files. Update `COLUMNS` in
  `tests/test_derived.py` with the schema.
- **Usages:** edit `SCHEMA` or the code in `browl.precache.usage_table`, with no other step: the file's key
  (`browl.precache.keys.usage_table_key`) covers that module's import closure, like a hook's, and the derived
  database's keys. It reads no settings, and loads its queries through `sparql_file`; `tests/test_precache_keys.py`
  traces its build.
- Then describe any new table or column in [`.tbls/state.yml`](../.tbls/state.yml),
  [`.tbls/derived.yml`](../.tbls/derived.yml) or [`.tbls/usages.yml`](../.tbls/usages.yml), and run
  `make schema-docs` to regenerate `docs/schema/`.

[tbls](https://github.com/k1LoW/tbls) generates the docs from empty databases that `scripts/schema_dbs.py` builds from
the code. `make check-schema-docs`, part of `make ci`, fails if the docs differ from what tbls would generate, or if a
table or column has no description. `make tbls` downloads the pinned tbls into `.cache/`.
