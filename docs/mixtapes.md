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

## Mixtape HTTP API

Every request must include `X-Pedro-Database-Id` with the UUID of the active
catalog. The existing `GET /startup/current-db` response supplies it as
`environment.database_id`, including for an empty catalog. A different active
catalog is rejected with HTTP 409. Catalog UUIDs
are preserved in backups and clones; divergent copies with the same UUID cannot
be distinguished by this mechanism. Write transactions check the UUID again
after obtaining their SQLite write lock.

| Method | Path | JSON body |
| --- | --- | --- |
| GET | `/mixtapes` | — |
| POST | `/mixtapes` | `{"name":"Drive","description":"Evening"}` |
| GET | `/mixtapes/{id}` | — |
| PATCH | `/mixtapes/{id}` | `{"name":"Night drive"}` |
| POST | `/mixtapes/{id}/duplicate` | `{"name":"Copy"}` |
| POST | `/mixtapes/{id}/entries` | `{"database_id":"<UUID>","file_ids":[42,42]}` |
| DELETE | `/mixtapes/{id}/entries/{entry_id}` | — |
| PATCH | `/mixtapes/{id}/entries/{entry_id}` | `{"position":1}` |
| DELETE | `/mixtapes/{id}` | — |
| POST | `/mixtapes/import` | A `pedro.mixtape.v1` JSON object |
| GET | `/mixtapes/{id}/export` | — |

Mixtape IDs and membership entry IDs are stable catalog identifiers. Entries
in the detail response are ordered and carry both IDs, their position,
recording database/file identity, display metadata and availability; physical
paths are omitted. Missing audio does not remove membership. Export returns the
same path-free interchange manifest as the CLI. Import rejects unsupported
foreign-catalog references atomically; it does not accept server paths.
Malformed requests return 400 or 422, absent Mixtapes or entries return 404,
and conflicts or stale identities return 409. The API does not copy, modify or
delete audio.

## Stored Mixtape playback

`pedro play --mixtape "Evening Drive"` takes an ordered membership snapshot
from the active catalog, then resolves each occurrence by that catalog UUID and
file ID before invoking `ffplay`. Repeated entries play repeatedly. Unavailable
entries are reported and skipped; a Mixtape with no playable entries returns a
nonzero exit status. A catalog switch stops the current player and prevents the next occurrence.
No supplied manifest path is used for this command. Editing the saved Mixtape
after playback begins does not alter the snapshot.

The existing `GET /mixtapes/{id}` API is the queue source for the Starter UI.
Each ordered entry includes its membership `entry_id`, catalog `database_id`,
`file_id`, display metadata, and `availability`. A client snapshots these
entries before playback, identifies an occurrence by membership ID, and streams
through the existing `/audio/{file_id}?database_id=<UUID>` endpoint. No new API
or schema is required. The UI skips entries known to be unavailable, stops when
its catalog identity changes or cannot be verified, and does not mutate audio.
