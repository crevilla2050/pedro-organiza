# Temporarily unavailable filesystem operations

Directory cleanup and artwork writes remain disabled because they bypass the approved, locked and journaled execution authority. `cleanup_after_apply` may still inspect directories in dry-run mode; its apply command and execution function fail closed. Image normalization remains available in `return_bytes=True` mode. Writing normalized images, embedding artwork into MP3/FLAC/MP4 files, and copying artwork into album folders are disabled. The artwork utility's dry-run uses in-memory image normalization and does not write temporary artwork files.

The source for these operations remains in place for a later, separately approved implementation. They must not be re-enabled until routed through the execution authority and covered by the corresponding safety tests.

Target inspection uses an advisory permissions check and does not create or delete a test file. Changing the quarantine configuration does not create a directory; an existing quarantine root must be explicitly selected for a reviewed operation.
