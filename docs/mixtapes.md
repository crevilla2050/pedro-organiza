# Mixtapes and JSON interchange

Mixtapes are free Core functionality stored in the active catalog's existing
`playlists` and `playlist_tracks` tables. They refer to catalog file records;
they do not copy, edit, move or remove audio. One file can appear multiple
times and in multiple Mixtapes. Entry IDs identify individual occurrences.

Commands output JSON on success; `export --output` writes it to the requested
file instead of stdout. For example:

```sh
pedro mixtape create "Evening Drive" --description "A quiet sequence"
pedro mixtape list
pedro mixtape add "Evening Drive" --database-id YOUR_DATABASE_UUID --ids 42,17,42
pedro mixtape show "Evening Drive"
pedro mixtape reorder "Evening Drive" --entry ENTRY_ID --to-position 1
pedro mixtape remove "Evening Drive" --entry ENTRY_ID
pedro mixtape duplicate "Evening Drive" "Evening Drive Copy"
pedro mixtape rename "Evening Drive Copy" "Late Drive"
pedro mixtape export "Evening Drive" --output evening.json
pedro mixtape validate evening.json
pedro mixtape import evening.json --name "Imported Drive"
pedro mixtape delete "Late Drive"
```

Use the database UUID returned by `show` or the existing catalog inspection
commands. `delete` deletes the definition and membership rows only. Export
defaults to stdout; `--output` creates a new file and refuses to overwrite an
existing path. These CLI capabilities have no licensing or entitlement checks.

## JSON schema: `pedro.mixtape.v1`

```json
{
  "schema": "pedro.mixtape.v1",
  "name": "Evening Drive",
  "metadata": {"description": "A quiet sequence"},
  "entries": [
    {"database_id": "a164cb08-b619-4e03-895a-0d03a9e6c341", "file_id": 42},
    {"database_id": "b254cb08-b619-4e03-895a-0d03a9e6c342", "file_id": 17}
  ]
}
```

The root object requires `schema`, a nonblank `name` and an `entries` array.
`metadata` is optional and currently supports only a string `description`,
because that is what the existing database schema can persist. Each entry
must contain exactly a canonical lowercase UUID v4 `database_id` and a positive
SQLite-range integer `file_id`. Unknown fields, paths, unsupported metadata,
invalid IDs and malformed schemas are rejected explicitly. Array order and
repeated references are significant. No checksum, signature or generated-only
field is required: valid documents can be authored by hand.

`validate` checks structure without opening a catalog. A multi-database file
can pass this check. Import is a separate transaction: H.2 accepts entries
only when every UUID matches the active catalog and every file ID exists in
that catalog. Foreign or missing catalog references fail atomically. No
fallback to a filesystem path or another database is attempted. If a catalog
record exists but the audio is missing or inaccessible, the entry is retained
and `show` reports its availability. Availability is a point-in-time check of
the catalog path and read access, not verification of the audio's identity or
contents; an external process can replace a file independently of Pedro.

Export includes only the supported Mixtape metadata and ordered references;
database-local entry IDs and timestamps are not portable. `show` exposes
entry IDs for occurrence-specific edits. Names use the existing database's
unique constraint. The existing `pedro.playlist.v1` playback and validation
format is unchanged and is not automatically interpreted as this format.
Playing a stored Mixtape directly is not yet wired to `pedro play`; the existing
`pedro.playlist.v1` playback workflow remains available independently.

## Catalog identity and future multi-library work

The UUID and file ID identify a file-backed catalog record, not an independent
recording. Backups, restores and relocations retain the UUID. Consequently,
divergent copies of a catalog can share both UUID and file IDs; this pair
cannot distinguish such forks. Do not automatically reset an identity or repair
an incompatible catalog. A deliberate database-fork policy needs separate
design and authorization.

H.2 changes no database schema and stores only local file IDs. A possible
future additive migration is a membership table whose ordered occurrence rows
carry `(playlist_id, position, database_id, file_id)` and a local occurrence ID,
with a registry that resolves the UUID to an explicitly registered catalog.
Foreign catalog references cannot be enforced with a local SQLite foreign key;
resolution, unavailability and registry changes must be validated explicitly.
Migration, concurrency, backup and entitlement-expiry behavior require review
before implementation. Existing Mixtapes, playback and CLI JSON import/export
must remain accessible if a GUI entitlement expires. No multi-library or
commercial behavior is implemented here.
