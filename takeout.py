#!/usr/bin/env python3
"""Google Takeout Photos -> content-addressed library with symlink views.

Pipeline:
  scan    stream .tgz archives, SHA-256 every regular file, record a
          manifest (SQLite). Nothing is extracted.
  apply   build/update a library from a manifest + the archives:
          each unique content is extracted once into objects/<aa>/<sha256>,
          and every album/date-folder occurrence becomes a relative symlink
          with its original name.
  verify  check the library index against the tree on disk.
  report  duplicate statistics for a manifest.
  info    (re)generate imageInfo.tsv metadata for an existing library.

Library layout:
  library/objects/<aa>/<sha256><ext>   real files (content-addressed)
  library/Google Photos/<folder>/<name>  relative symlinks to objects
  library/index.tsv                     path<TAB>sha256 per symlink, sorted
  library/imageInfo.tsv                 per-media metadata keyed by hash:
                                        hash, size, taken, type, people,
                                        description (see README)

Safety: apply is idempotent and additive. It never deletes anything and
never overwrites an existing file or symlink that does not match the plan.
Re-running on the same export is a no-op; running on a newer export writes
only the delta (new objects, new symlinks). Name assignments recorded in
index.tsv are never renumbered.

Complexity: O(total archive bytes) read, O(delta) written on update,
O(files) memory for the plan.

Requires Python 3.9+, standard library only.
"""
import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import tarfile
import time
import unicodedata
from collections import Counter, defaultdict

CHUNK = 1024 * 1024
STRIP_PREFIX = "Takeout/Google Photos/"
TREE_PREFIX = "Google Photos/"
SIDECAR_SUFFIX = ".supplemental-metadata.json"
INDEX_NAME = "index.tsv"
INFO_NAME = "imageInfo.tsv"
INFO_FIELDS = ("hash", "size", "taken", "type", "people", "description")
PARTIAL_MARK = ".partial-"


class PlanError(Exception):
    pass


# --------------------------------------------------------------------------
# Manifest (scan / report)
# --------------------------------------------------------------------------

def open_db(path):
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute(
        "CREATE TABLE IF NOT EXISTS archives "
        "(name TEXT PRIMARY KEY, files INTEGER, bytes INTEGER, done_at TEXT)")
    db.execute(
        "CREATE TABLE IF NOT EXISTS files "
        "(archive TEXT, path TEXT, size INTEGER, sha256 TEXT, ext TEXT)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_files_sha ON files(sha256)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_files_archive ON files(archive)")
    return db


def scan_archive(db, archive_path):
    """Hash one archive into the manifest. Resume-safe per archive."""
    name = os.path.basename(archive_path)
    if db.execute("SELECT 1 FROM archives WHERE name = ?",
                  (name,)).fetchone():
        print("skip (already done): %s" % name, flush=True)
        return
    # Discard partial rows from a previous interrupted run of this archive.
    db.execute("DELETE FROM files WHERE archive = ?", (name,))
    db.commit()

    start = time.time()
    n_files = 0
    n_bytes = 0
    rows = []
    with tarfile.open(archive_path, "r|gz") as tf:
        for member in tf:
            if not member.isfile():
                continue
            src = tf.extractfile(member)
            if src is None:
                continue
            h = hashlib.sha256()
            while True:
                chunk = src.read(CHUNK)
                if not chunk:
                    break
                h.update(chunk)
            ext = os.path.splitext(member.name)[1].lower()
            rows.append((name, member.name, member.size, h.hexdigest(), ext))
            n_files += 1
            n_bytes += member.size
            if len(rows) >= 5000:
                db.executemany("INSERT INTO files VALUES (?,?,?,?,?)", rows)
                rows = []
                print("  %s: %d files, %.1f GB read"
                      % (name, n_files, n_bytes / 1e9), flush=True)
    if rows:
        db.executemany("INSERT INTO files VALUES (?,?,?,?,?)", rows)
    db.execute("INSERT INTO archives VALUES (?,?,?,datetime('now'))",
               (name, n_files, n_bytes))
    db.commit()
    elapsed = max(time.time() - start, 0.001)
    print("done: %s: %d files, %.1f GB in %.1f min (%.0f MB/s)"
          % (name, n_files, n_bytes / 1e9, elapsed / 60,
             n_bytes / elapsed / 1e6), flush=True)


def report(db):
    total_files, total_bytes = db.execute(
        "SELECT COUNT(*), COALESCE(SUM(size),0) FROM files").fetchone()
    uniq_files, uniq_bytes = db.execute(
        "SELECT COUNT(*), COALESCE(SUM(size),0) FROM "
        "(SELECT sha256, MAX(size) AS size FROM files GROUP BY sha256)"
    ).fetchone()
    print("archives scanned : %d"
          % db.execute("SELECT COUNT(*) FROM archives").fetchone()[0])
    print("total files      : {:,}".format(total_files))
    print("total bytes      : %.1f GB" % (total_bytes / 1e9))
    print("unique files     : {:,}".format(uniq_files))
    print("unique bytes     : %.1f GB" % (uniq_bytes / 1e9))
    print("duplicate files  : {:,}".format(total_files - uniq_files))
    print("duplicate bytes  : %.1f GB (%.1f%% of export)"
          % ((total_bytes - uniq_bytes) / 1e9,
             (total_bytes - uniq_bytes) / max(total_bytes, 1) * 100))
    print("\nby extension (files / GB / unique GB):")
    for ext, cnt, b, ub in db.execute(
            "SELECT ext, COUNT(*), SUM(size), "
            "(SELECT COALESCE(SUM(size),0) FROM (SELECT MAX(size) AS size "
            " FROM files f2 WHERE f2.ext = files.ext GROUP BY sha256)) "
            "FROM files GROUP BY ext ORDER BY SUM(size) DESC LIMIT 15"):
        print("  %-10s %10s  %8.1f  %8.1f"
              % (ext or "(none)", "{:,}".format(cnt), b / 1e9, ub / 1e9))
    print("\nby top folder (files / GB):")
    folders = Counter()
    folder_bytes = Counter()
    for path, size in db.execute("SELECT path, size FROM files"):
        parts = path.split("/")
        key = "/".join(parts[:2]) if len(parts) > 1 else parts[0]
        folders[key] += 1
        folder_bytes[key] += size
    for key, b in folder_bytes.most_common(15):
        print("  %-50s %10s  %8.1f" % (key, "{:,}".format(folders[key]),
                                       b / 1e9))


def load_manifest(db_path):
    """All manifest rows in scan order: (rowid, archive, path, size, sha)."""
    if not os.path.exists(db_path):
        raise PlanError("manifest not found: %s" % db_path)
    db = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    try:
        return db.execute(
            "SELECT rowid, archive, path, size, sha256 FROM files "
            "ORDER BY rowid").fetchall()
    finally:
        db.close()


# --------------------------------------------------------------------------
# Planning
# --------------------------------------------------------------------------

def tree_path(archive_path):
    """Archive member path -> library tree path (symlink location)."""
    if archive_path.startswith(STRIP_PREFIX):
        return TREE_PREFIX + archive_path[len(STRIP_PREFIX):]
    return archive_path


def fold(path):
    """Comparison key with APFS-like semantics: NFC + case-insensitive."""
    return "/".join(unicodedata.normalize("NFC", part).casefold()
                    for part in path.split("/"))


def split_name(name):
    """Split a filename into (stem, suffix) for numbering.

    The number goes before the extension; for JSON sidecars it goes before
    '.supplemental-metadata.json' (and after the media extension) so the
    sidecar name still pairs with its media file by prefix:
      IM000860.JPG.supplemental-metadata.json
        -> IM000860(1).JPG.supplemental-metadata.json
    """
    if name.endswith(SIDECAR_SUFFIX):
        stem = name[:-len(SIDECAR_SUFFIX)]
        if "." in stem:
            base, _, stem_ext = stem.rpartition(".")
            return base, "." + stem_ext + SIDECAR_SUFFIX
        return stem, SIDECAR_SUFFIX
    if "." in name:
        base, _, ext = name.rpartition(".")
        return base, "." + ext
    return name, ""


NUMBERED_RE = re.compile(r"^(.*)\((\d+)\)$")


def numbered_variants(path):
    """Yield path, then path with (1), (2), ... inserted before suffix."""
    directory, _, name = path.rpartition("/")
    stem, suffix = split_name(name)
    prefix = directory + "/" if directory else ""
    yield path
    n = 1
    while True:
        yield "%s%s(%d)%s" % (prefix, stem, n, suffix)
        n += 1


def read_index(library_dir):
    """Existing index.tsv -> list of (path, sha256). Empty if none."""
    index_path = os.path.join(library_dir, INDEX_NAME)
    entries = []
    if not os.path.exists(index_path):
        return entries
    with open(index_path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.rstrip("\n")
            if not line or line.startswith("#"):
                continue
            path, sep, sha = line.partition("\t")
            if not sep or not sha:
                raise PlanError("malformed index line: %r" % line)
            entries.append((path, sha.strip()))
    return entries


def write_index(library_dir, entries):
    """Atomically replace index.tsv (temp file + rename, same directory)."""
    index_path = os.path.join(library_dir, INDEX_NAME)
    tmp = index_path + PARTIAL_MARK + str(os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write("# takeout library index: tree path <TAB> sha256\n")
        fh.write("# one line per symlink; objects live in objects/<aa>/\n")
        for path, sha in sorted(entries):
            fh.write("%s\t%s\n" % (path, sha))
    os.rename(tmp, index_path)


class Plan(object):
    """Result of planning an apply against a manifest + existing index."""

    def __init__(self):
        self.objects = {}       # sha -> {"size": int, "ext": str}
        self.links = []         # [{"path": final tree path, "sha": sha,
                                #   "original": tree path, "renamed": bool}]
        self.renamed = []       # [(original, final)]
        self.existing_entries = []  # index entries kept as-is
        self.occurrences = 0


def build_plan(rows, existing_entries):
    """Assign every distinct (tree path, content) a final symlink path.

    Deterministic: occurrences are processed in manifest scan order.
    Existing index assignments are honoured first and never renumbered;
    a new content claiming a taken name gets the next free (n).
    """
    plan = Plan()
    plan.occurrences = len(rows)
    plan.existing_entries = list(existing_entries)

    taken = {}        # folded final path -> sha
    by_dir_sha = defaultdict(list)  # (folded dir, sha) -> [final paths]
    for path, sha in existing_entries:
        taken[fold(path)] = sha
        directory = path.rpartition("/")[0]
        by_dir_sha[(fold(directory), sha)].append(path)

    assigned = {}     # folded final path -> link dict (this plan)
    seen_pairs = set()
    # Every plain (original) tree path in the manifest is reserved: a
    # numbered candidate must never claim a name that some occurrence
    # owns outright (e.g. Google's own IMG(1).jpg), or that occurrence
    # would itself be forced into a rename when its turn comes.
    plain_paths = set()
    for _, _, path, _, _ in rows:
        plain_paths.add(fold(tree_path(path)))
    existing_by_fold = {}
    for path, sha in existing_entries:
        existing_by_fold.setdefault(fold(path), (path, sha))

    for rowid, archive, path, size, sha in rows:
        if sha not in plan.objects:
            ext = os.path.splitext(path)[1].lower()
            # Guard against pathological extensions in object names.
            if len(ext) > 16 or "/" in ext:
                ext = ""
            plan.objects[sha] = {"size": size, "ext": ext}
        tree = tree_path(path)
        if (not tree or tree.startswith("/") or ".." in tree.split("/")
                or "\t" in tree or "\n" in tree):
            raise PlanError("unsafe path in manifest: %r" % path)
        pair = (fold(tree), sha)
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)

        final = None
        # Reuse an existing assignment for this content in this folder
        # under the same name modulo a (n) suffix. This absorbs Google
        # reshuffling its own (1) numbering between exports instead of
        # accumulating a new numbered link per export.
        directory, _, name = tree.rpartition("/")
        stem, suffix = split_name(name)
        for existing_path in by_dir_sha.get((fold(directory), sha), []):
            e_name = existing_path.rpartition("/")[2]
            e_stem, e_suffix = split_name(e_name)
            m = NUMBERED_RE.match(e_stem)
            e_base = m.group(1) if m else e_stem
            if fold(e_base) == fold(stem) and fold(e_suffix) == fold(suffix):
                final = existing_path
                break
        if final is None:
            for rank, candidate in enumerate(numbered_variants(tree)):
                folded = fold(candidate)
                holder = taken.get(folded)
                if rank == 0:
                    if holder is None:
                        final = candidate
                        taken[folded] = sha
                        break
                    if holder == sha:
                        # Same content already holds this name (case
                        # variant): collapse to that entry, keeping the
                        # spelling already on record.
                        final = existing_by_fold.get(folded,
                                                     (candidate, sha))[0]
                        break
                    continue  # taken by different content: number it
                # Numbered candidate: skip names owned outright by some
                # occurrence, and names taken by different content.
                if folded in plain_paths and folded not in existing_by_fold:
                    continue
                if holder is None:
                    final = candidate
                    taken[folded] = sha
                    break
                if holder == sha and folded in existing_by_fold:
                    # Assignment recorded by a previous apply.
                    final = existing_by_fold[folded][0]
                    break
                # Otherwise keep numbering: collapsing onto an entry
                # planned from a different original path would lose a
                # distinct folder entry.
        if fold(final) in assigned:
            continue  # collapsed onto an entry already planned
        link = {"path": final, "sha": sha, "original": tree,
                "renamed": fold(final) != fold(tree)}
        assigned[fold(final)] = link
        plan.links.append(link)
        if link["renamed"]:
            plan.renamed.append((tree, final))

    # Layout sanity: no file path may be a directory prefix of another,
    # and no component may exceed the 255-byte filesystem limit.
    all_paths = [link["path"] for link in plan.links]
    all_paths += [p for p, _ in existing_entries]
    path_set = set(fold(p) for p in all_paths)
    problems = []
    for path in sorted(set(all_paths)):
        parts = path.split("/")
        for i in range(1, len(parts)):
            if fold("/".join(parts[:i])) in path_set:
                problems.append(
                    "file/directory conflict: %s is a file but also a "
                    "parent of %s" % ("/".join(parts[:i]), path))
                break
        for part in parts:
            if len(part.encode("utf-8")) > 255:
                problems.append("component over 255 bytes: %s" % path)
                break
    if problems:
        shown = problems[:50]
        extra = ("\n  ... and %d more" % (len(problems) - 50)
                 if len(problems) > 50 else "")
        raise PlanError("%d layout problem(s):\n  %s%s"
                        % (len(problems), "\n  ".join(shown), extra))
    return plan


# --------------------------------------------------------------------------
# Library state on disk
# --------------------------------------------------------------------------

def object_relpath(sha, ext):
    return os.path.join("objects", sha[:2], sha + ext)


def scan_objects(library_dir):
    """Map sha -> object filename for objects present on disk."""
    found = {}
    objects_dir = os.path.join(library_dir, "objects")
    if not os.path.isdir(objects_dir):
        return found
    for shard in os.listdir(objects_dir):
        shard_dir = os.path.join(objects_dir, shard)
        if not os.path.isdir(shard_dir):
            continue
        for name in os.listdir(shard_dir):
            if PARTIAL_MARK in name:
                continue
            sha = name.split(".")[0]
            if len(sha) == 64:
                found[sha] = name
    return found


def link_target(library_dir, link_path, object_name, sha):
    """Relative symlink target from a tree path to its object."""
    object_path = os.path.join(library_dir, "objects", sha[:2], object_name)
    link_dir = os.path.join(library_dir, os.path.dirname(link_path))
    return os.path.relpath(object_path, start=link_dir)


def assess(library_dir, plan):
    """Compare plan with disk. Returns stats; raises PlanError on conflict.

    A conflict is anything already on disk that the plan would have to
    overwrite or change. Missing items are fine (they will be created).
    """
    on_disk = scan_objects(library_dir)
    stats = {
        "objects_total": len(plan.objects),
        "objects_present": 0,
        "objects_new": 0,
        "objects_new_bytes": 0,
        "links_total": len(plan.links),
        "links_present": 0,
        "links_new": 0,
        "renamed": len(plan.renamed),
    }
    object_names = {}   # sha -> filename (existing or planned)
    for sha, info in plan.objects.items():
        if sha in on_disk:
            name = on_disk[sha]
            full = os.path.join(library_dir, "objects", sha[:2], name)
            if os.path.islink(full) or not os.path.isfile(full):
                raise PlanError("object path is not a regular file: %s"
                                % full)
            if os.path.getsize(full) != info["size"]:
                raise PlanError(
                    "existing object with wrong size, refusing to "
                    "overwrite: %s (%d != %d)"
                    % (full, os.path.getsize(full), info["size"]))
            stats["objects_present"] += 1
        else:
            name = sha + info["ext"]
            stats["objects_new"] += 1
            stats["objects_new_bytes"] += info["size"]
        object_names[sha] = name

    for link in plan.links:
        dest = os.path.join(library_dir, link["path"])
        target = link_target(library_dir, link["path"],
                             object_names[link["sha"]], link["sha"])
        link["target"] = target
        if os.path.islink(dest):
            if os.readlink(dest) == target:
                stats["links_present"] += 1
            else:
                raise PlanError(
                    "existing symlink points elsewhere, refusing to "
                    "change: %s -> %s (plan: %s)"
                    % (dest, os.readlink(dest), target))
        elif os.path.lexists(dest):
            raise PlanError(
                "symlink path occupied by a real file/directory, "
                "refusing: %s" % dest)
        else:
            stats["links_new"] += 1
    return stats, object_names


def print_plan(stats, plan):
    total_bytes = sum(i["size"] for i in plan.objects.values())
    print("occurrences in manifest : {:,}".format(plan.occurrences))
    print("objects (unique content): {:,}  ({:.1f} GB)".format(
        stats["objects_total"], total_bytes / 1e9))
    print("  already present       : {:,}".format(stats["objects_present"]))
    print("  to extract            : {:,}  ({:.1f} GB)".format(
        stats["objects_new"], stats["objects_new_bytes"] / 1e9))
    print("symlinks (tree entries) : {:,}".format(stats["links_total"]))
    print("  already present       : {:,}".format(stats["links_present"]))
    print("  to create             : {:,}".format(stats["links_new"]))
    print("numbered for collisions : {:,}".format(stats["renamed"]))
    for original, final in plan.renamed[:5]:
        print("  e.g. %s  ->  %s" % (original, final))


# --------------------------------------------------------------------------
# Apply
# --------------------------------------------------------------------------

def extract_object(src, library_dir, sha, object_name, expected_size):
    """Stream src into the object store, hash-verified, atomic rename."""
    shard_dir = os.path.join(library_dir, "objects", sha[:2])
    os.makedirs(shard_dir, exist_ok=True)
    dest = os.path.join(shard_dir, object_name)
    tmp = os.path.join(shard_dir, object_name + PARTIAL_MARK
                       + str(os.getpid()))
    h = hashlib.sha256()
    written = 0
    try:
        with open(tmp, "wb") as fh:
            while True:
                chunk = src.read(CHUNK)
                if not chunk:
                    break
                h.update(chunk)
                fh.write(chunk)
                written += len(chunk)
        if written != expected_size or h.hexdigest() != sha:
            raise PlanError(
                "hash/size mismatch extracting object %s: %d bytes, "
                "sha256 %s (manifest: %d bytes)" % (sha, written,
                                                    h.hexdigest(),
                                                    expected_size))
        os.rename(tmp, dest)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def clean_partials(library_dir):
    """Remove orphaned temp files from interrupted runs (our pattern)."""
    objects_dir = os.path.join(library_dir, "objects")
    if not os.path.isdir(objects_dir):
        return
    for shard in os.listdir(objects_dir):
        shard_dir = os.path.join(objects_dir, shard)
        if not os.path.isdir(shard_dir):
            continue
        for name in os.listdir(shard_dir):
            if PARTIAL_MARK in name:
                os.unlink(os.path.join(shard_dir, name))


def apply(library_dir, manifest_path, archive_paths, dry_run):
    rows = load_manifest(manifest_path)
    existing_entries = read_index(library_dir)
    plan = build_plan(rows, existing_entries)
    stats, object_names = assess(library_dir, plan)
    print_plan(stats, plan)
    if dry_run:
        print("dry run: nothing written")
        return 0
    if stats["objects_new"] and not archive_paths:
        raise PlanError(
            "%d object(s) need extracting but no archives were given"
            % stats["objects_new"])

    os.makedirs(library_dir, exist_ok=True)
    clean_partials(library_dir)

    # Which (archive, path) occurrences can supply each missing object?
    missing = set()
    on_disk = scan_objects(library_dir)
    for sha in plan.objects:
        if sha not in on_disk:
            missing.add(sha)
    member_shas = {}
    for _, archive, path, _, sha in rows:
        member_shas.setdefault((archive, path), sha)

    extracted = 0
    extracted_bytes = 0
    for archive_path in archive_paths:
        name = os.path.basename(archive_path)
        start = time.time()
        n_extracted = 0
        n_bytes = 0
        n_seen = 0
        with tarfile.open(archive_path, "r|gz") as tf:
            for member in tf:
                if not member.isfile():
                    continue
                if (name, member.name) not in member_shas:
                    raise PlanError(
                        "%r in %s is not in the manifest; archive/manifest "
                        "mismatch, aborting" % (member.name, name))
                n_seen += 1
                # Find this member's hash via the manifest rows for it.
                sha = member_shas[(name, member.name)]
                if sha in missing:
                    src = tf.extractfile(member)
                    if src is None:
                        raise PlanError("cannot read %r" % member.name)
                    extract_object(src, library_dir, sha,
                                   object_names[sha],
                                   plan.objects[sha]["size"])
                    dest = os.path.join(library_dir, "objects", sha[:2],
                                        object_names[sha])
                    os.utime(dest, (member.mtime, member.mtime))
                    missing.discard(sha)
                    n_extracted += 1
                    n_bytes += plan.objects[sha]["size"]
                if n_seen % 5000 == 0:
                    print("  %s: %d files processed, %d objects extracted"
                          % (name, n_seen, n_extracted), flush=True)
        elapsed = max(time.time() - start, 0.001)
        print("done: %s: %d objects extracted (%.1f GB) in %.1f min"
              % (name, n_extracted, n_bytes / 1e9, elapsed / 60),
              flush=True)
        extracted += n_extracted
        extracted_bytes += n_bytes

    if missing:
        raise PlanError(
            "%d object(s) were not found in the given archives; library "
            "left without new symlinks/index (extracted objects are kept "
            "and will be reused on re-run)" % len(missing))

    # Create symlinks. Index is written last, atomically: a crash here
    # leaves correct-but-unindexed links, which the next run recognises
    # (same deterministic plan) and adopts without renumbering.
    created = 0
    for link in plan.links:
        dest = os.path.join(library_dir, link["path"])
        if os.path.islink(dest):
            continue  # assess() already verified the target
        parent = os.path.dirname(dest)
        if parent:
            os.makedirs(parent, exist_ok=True)
        os.symlink(link["target"], dest)
        created += 1

    entries = dict(existing_entries)
    for link in plan.links:
        entries[link["path"]] = link["sha"]
    write_index(library_dir, sorted(entries.items()))

    sizes = {sha: obj["size"] for sha, obj in plan.objects.items()}
    info_total, info_added = update_image_info(
        library_dir, sorted(entries.items()), sizes)

    print("TOTAL: {:,} objects extracted ({:.1f} GB), {:,} symlinks "
          "created, {:,} index entries".format(
              extracted, extracted_bytes / 1e9, created, len(entries)))
    print("imageInfo.tsv: {:,} media rows ({:,} new)".format(
        info_total, info_added))
    print("Run `verify` to check the finished library.")
    return 0



# --------------------------------------------------------------------------
# imageInfo.tsv (per-media metadata, keyed by hash)
# --------------------------------------------------------------------------
#
# index.tsv is the structural record (path -> hash) and its format is
# frozen. Metadata lives separately in imageInfo.tsv, one row per unique
# media file: hash, size, taken, type, people, description.
#   taken       photoTakenTime epoch seconds from the JSON sidecar,
#               empty when no sidecar (or no timestamp) is available
#   type        filename extension, lowercase, no dot
#   people      ';'-joined names from sidecars
#   description first non-empty sidecar description
# Fields are TSV-escaped (\\, \t, \n, \r). Rows are sorted by hash.
# Updates merge: existing rows are kept, blank fields may be filled in,
# new hashes are added, nothing is removed.
#
# Sidecar pairing, per media tree path in index.tsv:
#   <name>.supplemental-metadata.json          (normal, incl. our (n)
#                                               numbering, which keeps
#                                               media/sidecar prefix pairing)
#   <stem>.supplemental-metadata.json          for -edited/_edited media,
#                                               which share the original's
#                                               sidecar
#   <stem>.<ext>.supplemental-metadata(n).json Google's own numbering,
#                                               where the (n) lands after
#                                               'supplemental-metadata'
# When several sidecars describe the same content (one per album
# occurrence), people are unioned, the first non-empty description wins,
# and the earliest non-zero taken timestamp wins.

def tsv_escape(value):
    return (str(value).replace("\\", "\\\\").replace("\t", "\\t")
            .replace("\n", "\\n").replace("\r", "\\r"))


def tsv_unescape(value):
    out = []
    i = 0
    while i < len(value):
        char = value[i]
        if char == "\\" and i + 1 < len(value):
            nxt = value[i + 1]
            out.append({"t": "\t", "n": "\n", "r": "\r",
                        "\\": "\\"}.get(nxt, nxt))
            i += 2
        else:
            out.append(char)
            i += 1
    return "".join(out)


def read_image_info(library_dir):
    """Existing imageInfo.tsv -> {sha: {field: value}} ({} if none)."""
    info_path = os.path.join(library_dir, INFO_NAME)
    rows = {}
    if not os.path.exists(info_path):
        return rows
    with open(info_path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.rstrip("\n")
            if not line or line.startswith("#"):
                continue
            fields = [tsv_unescape(f) for f in line.split("\t")]
            if len(fields) != len(INFO_FIELDS):
                raise PlanError("malformed imageInfo line: %r" % line)
            row = dict(zip(INFO_FIELDS, fields))
            rows[row["hash"]] = row
    return rows


def write_image_info(library_dir, rows):
    """Atomically replace imageInfo.tsv (temp file + rename)."""
    info_path = os.path.join(library_dir, INFO_NAME)
    tmp = info_path + PARTIAL_MARK + str(os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write("# takeout library image info, one row per unique "
                 "media file\n")
        fh.write("# " + "\t".join(INFO_FIELDS) + "\n")
        fh.write("# taken = photoTakenTime epoch seconds (may be empty); "
                 "people ';'-joined; fields TSV-escaped\n")
        for sha in sorted(rows):
            row = rows[sha]
            fh.write("\t".join(tsv_escape(row.get(field, ""))
                                for field in INFO_FIELDS) + "\n")
    os.rename(tmp, info_path)


def sidecar_candidates(media_path):
    """Index paths that may hold this media file's JSON sidecar."""
    directory, _, name = media_path.rpartition("/")
    prefix = directory + "/" if directory else ""
    candidates = [media_path + SIDECAR_SUFFIX]
    stem, dot, ext = name.rpartition(".")
    if dot:
        for marker in ("-edited", "_edited"):
            if stem.endswith(marker):
                candidates.append(prefix + stem[:-len(marker)]
                                  + "." + ext + SIDECAR_SUFFIX)
        match = NUMBERED_RE.match(stem)
        if match:
            # Google's numbering: IMG(1).jpg pairs with
            # IMG.jpg.supplemental-metadata(1).json
            candidates.append(
                "%s%s.%s.supplemental-metadata(%s).json"
                % (prefix, match.group(1), ext, match.group(2)))
    return candidates


def compute_image_info(library_dir, entries, sizes=None):
    """Metadata rows for every media hash in index entries.

    entries: [(tree path, sha)]. sizes: optional {sha: size} (from a
    manifest plan); otherwise object file sizes on disk are used.
    Sidecar JSON is read from the object store.
    """
    by_path = {}
    by_folded_path = {}
    for path, sha in entries:
        by_path[path] = sha
        by_folded_path.setdefault(fold(path), sha)
    on_disk = scan_objects(library_dir)
    sidecar_cache = {}

    def sidecar_json(sha):
        if sha not in sidecar_cache:
            data = None
            name = on_disk.get(sha)
            if name is not None:
                full = os.path.join(library_dir, "objects", sha[:2], name)
                try:
                    with open(full, "r", encoding="utf-8") as fh:
                        data = json.load(fh)
                except (OSError, ValueError):
                    data = None
            sidecar_cache[sha] = data if isinstance(data, dict) else None
        return sidecar_cache[sha]

    rows = {}
    for path, sha in entries:
        name = path.rpartition("/")[2]
        ext = os.path.splitext(name)[1].lower()
        if ext == ".json":
            continue  # sidecars/album metadata are not media rows
        row = rows.get(sha)
        if row is None:
            if sizes is not None and sha in sizes:
                size = sizes[sha]
            elif sha in on_disk:
                size = os.path.getsize(os.path.join(
                    library_dir, "objects", sha[:2], on_disk[sha]))
            else:
                size = ""
            row = {"hash": sha, "size": str(size), "taken": "",
                   "type": ext.lstrip("."), "people": "",
                   "description": "", "_people": []}
            rows[sha] = row
        for candidate in sidecar_candidates(path):
            sidecar_sha = by_path.get(candidate)
            if sidecar_sha is None:
                sidecar_sha = by_folded_path.get(fold(candidate))
            if sidecar_sha is None:
                continue
            data = sidecar_json(sidecar_sha)
            if data is None:
                continue
            taken = data.get("photoTakenTime") or {}
            timestamp = taken.get("timestamp") if isinstance(
                taken, dict) else None
            try:
                timestamp = int(timestamp)
            except (TypeError, ValueError):
                timestamp = 0
            if timestamp > 0 and (not row["taken"]
                                  or timestamp < int(row["taken"])):
                row["taken"] = str(timestamp)
            for person in data.get("people") or []:
                pname = person.get("name") if isinstance(person, dict) \
                    else None
                if pname and pname not in row["_people"]:
                    row["_people"].append(pname)
            if not row["description"] and data.get("description"):
                row["description"] = str(data["description"])
            break  # first paired sidecar per occurrence is authoritative
    for row in rows.values():
        row["people"] = ";".join(row.pop("_people"))
    return rows


def update_image_info(library_dir, entries, sizes=None):
    """Merge freshly computed rows into imageInfo.tsv; write atomically.

    Existing rows are kept (blank fields filled from computed data),
    new hashes added, nothing removed. Returns (total, added).
    """
    existing = read_image_info(library_dir)
    computed = compute_image_info(library_dir, entries, sizes)
    added = 0
    for sha, row in computed.items():
        if sha not in existing:
            existing[sha] = row
            added += 1
        else:
            for field in INFO_FIELDS:
                if not existing[sha].get(field) and row.get(field):
                    existing[sha][field] = row[field]
    write_image_info(library_dir, existing)
    return len(existing), added


def info(library_dir):
    entries = read_index(library_dir)
    if not entries:
        raise PlanError("no index entries in %s" % library_dir)
    total, added = update_image_info(library_dir, entries)
    print("imageInfo.tsv: {:,} media rows ({:,} new)".format(total, added))
    return 0


# --------------------------------------------------------------------------
# Verify
# --------------------------------------------------------------------------

def verify(library_dir, verify_hashes):
    entries = read_index(library_dir)
    if not entries:
        raise PlanError("no index entries in %s" % library_dir)
    on_disk = scan_objects(library_dir)
    problems = []
    referenced = {}
    for path, sha in entries:
        referenced[sha] = referenced.get(sha, 0) + 1
        dest = os.path.join(library_dir, path)
        if sha not in on_disk:
            problems.append("object missing for %s (sha %s)" % (path, sha))
            continue
        object_path = os.path.join(library_dir, "objects", sha[:2],
                                   on_disk[sha])
        if not os.path.islink(dest):
            problems.append("not a symlink: %s" % dest)
            continue
        if os.path.realpath(dest) != os.path.realpath(object_path):
            problems.append("symlink resolves elsewhere: %s -> %s "
                            "(expected %s)"
                            % (dest, os.path.realpath(dest), object_path))
    object_bytes = 0
    hashed = 0
    for sha in referenced:
        if sha not in on_disk:
            continue
        object_path = os.path.join(library_dir, "objects", sha[:2],
                                   on_disk[sha])
        object_bytes += os.path.getsize(object_path)
        if verify_hashes:
            h = hashlib.sha256()
            with open(object_path, "rb") as fh:
                while True:
                    chunk = fh.read(CHUNK)
                    if not chunk:
                        break
                    h.update(chunk)
            hashed += 1
            if h.hexdigest() != sha:
                problems.append("object hash mismatch: %s" % object_path)
    unreferenced = len([s for s in on_disk if s not in referenced])
    print("index entries : {:,}".format(len(entries)))
    print("objects       : {:,} referenced ({:.1f} GB), {:,} unreferenced "
          "on disk".format(len(referenced), object_bytes / 1e9,
                           unreferenced))
    if verify_hashes:
        print("hashes checked: {:,}".format(hashed))
    if problems:
        print("PROBLEMS: %d" % len(problems))
        for problem in problems[:50]:
            print("  %s" % problem)
        if len(problems) > 50:
            print("  ... and %d more" % (len(problems) - 50))
        return 1
    print("verify: OK - every symlink resolves to its object"
          + (", all object hashes match" if verify_hashes else ""))
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="takeout.py",
        description="Google Takeout Photos -> content-addressed library "
                    "with symlink album views.")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("scan", help="hash archives into a manifest DB")
    p.add_argument("manifest")
    p.add_argument("archives", nargs="+")

    p = sub.add_parser("report", help="duplicate statistics for a manifest")
    p.add_argument("manifest")

    p = sub.add_parser("apply", help="build/update a library")
    p.add_argument("library")
    p.add_argument("manifest")
    p.add_argument("archives", nargs="*",
                   help="archives to extract new objects from "
                        "(not needed for --dry-run or a no-op update)")
    p.add_argument("--dry-run", action="store_true",
                   help="print the plan and write nothing")

    p = sub.add_parser("info", help="(re)generate imageInfo.tsv metadata "
                                    "for an existing library")
    p.add_argument("library")

    p = sub.add_parser("verify", help="check a library against its index")
    p.add_argument("library")
    p.add_argument("--hashes", action="store_true",
                   help="re-hash every referenced object")

    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 2
    try:
        if args.command == "scan":
            db = open_db(args.manifest)
            for archive in args.archives:
                scan_archive(db, archive)
            report(db)
            return 0
        if args.command == "report":
            report(open_db(args.manifest))
            return 0
        if args.command == "apply":
            return apply(args.library, args.manifest, args.archives,
                         args.dry_run)
        if args.command == "info":
            return info(args.library)
        if args.command == "verify":
            return verify(args.library, args.hashes)
    except PlanError as exc:
        print("ERROR: %s" % exc, file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
