# takeout-library

Turn a Google Photos Takeout export into a deduplicated, content-addressed
library that keeps Google's album/date-folder structure as symlinks.

A Takeout export contains every photo once per album it belongs to, plus a
copy in its `Photos from YYYY` folder, plus JSON metadata sidecars. In a
large library most of the export is byte-identical duplicates. This tool
extracts each unique file exactly once and recreates every folder entry as
a relative symlink, so albums stay browsable at the cost of the unique set
only.

## Requirements

Python 3.9 or newer, standard library only. No installation step.

## Usage

```sh
# 1. Hash every file in the export into a manifest (nothing extracted).
#    Resume-safe per archive: re-running skips finished archives.
./takeout.py scan manifest.db takeout-*.tgz

# Duplicate statistics for a manifest.
./takeout.py report manifest.db

# 2. Build the library. --dry-run prints the plan and writes nothing;
#    it needs only the manifest, not the archives.
./takeout.py apply --dry-run ~/library manifest.db
./takeout.py apply ~/library manifest.db takeout-*.tgz

# 3. Check the library: every symlink resolves to its object.
#    --hashes additionally re-hashes every object.
./takeout.py verify ~/library
./takeout.py verify --hashes ~/library
```

Archives are streamed sequentially in the order given; list them in export
part order for deterministic name assignment (see Collisions).

## Library layout

```
library/
  objects/<aa>/<sha256><ext>            real files, named by content hash
  Google Photos/<album>/<name>          relative symlinks to objects
  Google Photos/Photos from YYYY/<name> relative symlinks to objects
  index.tsv                             one line per symlink:
                                        <tree path>\t<sha256>, sorted
```

- Objects are sharded by the first two hex digits of the SHA-256 so no
  directory holds the whole library. The extension comes from the file's
  first occurrence in the export.
- Symlinks are relative, so the whole `library/` tree can be moved or
  renamed as a unit.
- `index.tsv` is the complete map from tree paths to content. The symlink
  tree can be rebuilt from `objects/` + `index.tsv` alone.
- Archive paths outside `Takeout/Google Photos/` keep their full path in
  the tree.

## Updating from a newer export

Takeout has no delta export; a new export is the whole library again.
The update is still incremental on disk:

```sh
./takeout.py scan manifest-2027.db takeout-*.tgz   # new export
./takeout.py apply ~/library manifest-2027.db takeout-*.tgz
```

`apply` diffs the new manifest against `index.tsv` by content hash:
objects already in the store are skipped, only new content is extracted,
and only new folder entries get new symlinks. Existing name assignments
are never renumbered. Nothing is ever deleted — the library is additive,
so photos removed from Google Photos remain in the library. Reading the
new export costs O(total archive bytes); writing costs O(delta).

## Collisions

Google's exporter reuses the same path for different content (camera
filename reuse inside one album, e.g. two different `IM000860.JPG`), and
produces case-only variants (`IMAG0093.JPG` / `IMAG0093.jpg`) that collide
on case-insensitive filesystems. Extracting an export naively overwrites
those files.

Here, the first content (in manifest scan order) keeps the plain name and
later contents get `(1)`, `(2)`, ... inserted before the extension —
the same convention Google itself uses when it catches a clash. For JSON
sidecars the number goes before `.supplemental-metadata.json`
(`IM000860(1).JPG.supplemental-metadata.json`) so a sidecar still pairs
with its media file by name prefix. Names already taken, including
Google's own `(1)` names, are skipped. Collision detection is
case-insensitive and Unicode-normalizing (NFC), matching APFS semantics.

Numbering is assigned per (folder, filename, content) and recorded in
`index.tsv`. On update, recorded assignments are honoured first, so a
name only gains a new number when genuinely new, different content
arrives in the same folder under the same filename. Re-running the same
export adds nothing.

## Safety properties

- **Never overwrites.** If a planned symlink path is occupied by a real
  file, or an existing symlink/object does not match the plan, `apply`
  aborts before writing. Conflicts are reported, not resolved silently.
- **Hash-verified extraction.** Each object is streamed to a temp file in
  its shard directory, SHA-256 checked against the manifest, then
  atomically renamed into place.
- **Idempotent and resume-safe.** State is derived from `index.tsv` plus
  the filesystem; there is no separate state database. `index.tsv` is
  written last, atomically (temp file + rename). A crash mid-apply leaves
  at most extracted objects and correct-but-unindexed symlinks, both of
  which the next run recognises and adopts without renumbering. Orphaned
  temp files (`*.partial-*`) are cleaned at the start of the next apply.
- **Deterministic.** Same archives in the same order + empty library
  directory produce the identical tree and index.
- **Additive.** No command deletes library content.

## Complexity

`scan` and `apply` read O(total archive bytes) and use O(files) memory
for the plan. `apply` writes O(delta) on update. `verify` is O(entries),
or O(object bytes) with `--hashes`.

## Tests

```sh
python3 -m unittest discover
```

Tests build synthetic `.tgz` archives in a temp directory and cover
cross-album deduplication, same-path and case-variant collisions, sidecar
numbering, idempotent re-runs, delta updates without renumbering,
dry-run, verify failure detection, overwrite refusal, and crash resume.
