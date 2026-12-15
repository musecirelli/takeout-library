// Node tests for photoLibraryViewer's pure data logic.
// Run: node --test tests/viewer.test.js
"use strict";
const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const html = fs.readFileSync(
  path.join(__dirname, "..", "photoLibraryViewer.html"), "utf8");
const script = html.match(/<script>([\s\S]*)<\/script>/)[1];
const sandbox = { module: { exports: {} }, console };
vm.runInNewContext(script, sandbox);
const V = sandbox.module.exports;

const INDEX = [
  "# comment",
  "Google Photos/Album A/IMG_1.jpg\taaaa",
  "Google Photos/Album A/IMG_1.jpg.supplemental-metadata.json\tbbbb",
  "Google Photos/Photos from 2022/IMG_1.jpg\taaaa",
  "Google Photos/Photos from 2022/PXL_20221223_193746746.jpg\tcccc",
  "Google Photos/Album B/movie.mp4\tdddd",
  "Google Photos/Album B/old.avi\teeee",
  "Google Photos/Family & friends /IMG_2.jpg\tffff",
].join("\n");

const INFO = [
  "# hash\tsize\ttaken\ttype\tpeople\tdescription",
  "aaaa\t1000\t1671824266\tjpg\tAthena Cirelli;Anthony Cirelli\tCake\\ttab",
  "cccc\t2000\t\tjpg\t\t",
  "dddd\t3000000\t1600000000\tmp4\tSteve\t",
  "eeee\t4000\t\tavi\t\t",
  "ffff\t500\t1500000000\tjpg\t\t",
].join("\n");

function library() {
  return V.buildLibrary(V.parseIndexTsv(INDEX), V.parseImageInfoTsv(INFO));
}

test("parses TSVs with escaping", () => {
  const info = V.parseImageInfoTsv(INFO);
  assert.strictEqual(info.get("aaaa").description, "Cake\ttab");
  assert.deepEqual(info.get("aaaa").people,
    ["Athena Cirelli", "Anthony Cirelli"]);
  assert.strictEqual(info.get("cccc").taken, null);
});

test("albums, years, No Album; sidecars excluded", () => {
  const lib = library();
  assert.deepEqual(lib.albums.map(a => a.name).sort(),
    ["Album A", "Album B", "Family & friends "]);
  assert.deepEqual(lib.years.map(y => y.name), ["Photos from 2022"]);
  // cccc occurs only in a date folder -> No Album. aaaa is in Album A.
  assert.deepEqual(lib.noAlbum.entries.map(e => e.hash), ["cccc"]);
  const albumA = lib.albums.find(a => a.name === "Album A");
  assert.strictEqual(albumA.entries.length, 1); // sidecar not an entry
  assert.strictEqual(albumA.cover.hash, "aaaa");
});

test("filename date fallback", () => {
  const lib = library();
  const entry = lib.noAlbum.entries[0];
  assert.strictEqual(entry.taken, Date.UTC(2022, 11, 23) / 1000);
});

test("grouping year/month, unknown last", () => {
  const lib = library();
  const all = lib.albums.flatMap(a => a.entries)
    .sort((a, b) => (b.taken || 0) - (a.taken || 0));
  const groups = V.groupByYearMonth(all);
  assert.deepEqual(groups.map(g => g.year),
    ["2022", "2020", "2017", "Unknown date"]);
  assert.strictEqual(groups[0].months[0].month, "2022-12");
});

test("search by person, album, date, filename", () => {
  const lib = library();
  assert.deepEqual(
    V.searchLibrary(lib, "athena").map(e => e.hash), ["aaaa"]);
  assert.deepEqual(
    V.searchLibrary(lib, "album b").map(e => e.hash).sort(),
    ["dddd", "eeee"]);
  assert.deepEqual(
    V.searchLibrary(lib, "2020-09").map(e => e.hash), ["dddd"]);
  assert.deepEqual(
    V.searchLibrary(lib, "movie").map(e => e.hash), ["dddd"]);
});

test("path encoding keeps slashes, encodes segments", () => {
  assert.strictEqual(
    V.encodePath("Google Photos/Family & friends /IMG_2.jpg"),
    "Google%20Photos/Family%20%26%20friends%20/IMG_2.jpg");
});

test("viewer defines its web components, no external resources", () => {
  for (const tag of ["album-card", "photo-tile", "lightbox-viewer"]) {
    assert.ok(html.includes(`customElements.define("${tag}"`), tag);
  }
  // Strip comments and data URIs (favicon SVG xmlns is an identifier,
  // not a fetched URL) before checking for external resources.
  const stripped = html.replace(/<!--[\s\S]*?-->/g, "")
    .replace(/data:image\/svg\+xml,[^"]*/g, "data:,");
  assert.ok(!/https?:\/\//.test(stripped), "no external URLs");
  // Regression: month plan items carry `label`, not `month` (rendered
  // "Invalid Date" headings when appendBatch read item.month).
  assert.ok(!html.includes("item.month"), "no item.month reads");
  // Regression: lightbox metadata panel must reset on open, not leak
  // shown-state across close/reopen.
  assert.ok(/open\(entries, index, fromRect\) \{[^}]*classList\.remove\("shown"\)/s
    .test(html), "panel resets on lightbox open");
});

test(".mp is motion video, paired with .MP.jpg poster", () => {
  assert.ok(V.VIDEO_TYPES.has("mp") && V.BROWSER_VIDEO.has("mp"));
  assert.ok(!V.IMAGE_TYPES.has("mp"));
  const idx = [
    "Google Photos/Album/PXL_1.MP\tm1",
    "Google Photos/Album/PXL_1.MP.jpg\ts1",
    "Google Photos/Album/PXL_2.MP\tm2",
    "Google Photos/Album/PXL_3(1).MP\tm3",
    "Google Photos/Album/PXL_3(1).MP.jpg\ts3",
  ].join("\n");
  const info = [
    "m1\t4000000\t1700000000\tmp\t\t",
    "s1\t6000000\t1700000000\tjpg\t\t",
    "m2\t4000000\t1700000000\tmp\t\t",
    "m3\t4000000\t1700000000\tmp\t\t",
    "s3\t6000000\t1700000000\tjpg\t\t",
  ].join("\n");
  const lib = V.buildLibrary(V.parseIndexTsv(idx), V.parseImageInfoTsv(info));
  const byHash = Object.fromEntries(
    lib.albums[0].entries.map(e => [e.hash, e]));
  assert.strictEqual(byHash.m1.poster,
    "Google Photos/Album/PXL_1.MP.jpg");
  assert.strictEqual(byHash.m2.poster, null);       // unpaired: info card
  assert.strictEqual(byHash.m3.poster,
    "Google Photos/Album/PXL_3(1).MP.jpg");          // numbered variant
  assert.strictEqual(byHash.s1.poster, null);
});

test("favicon baked in, spinner lower-right, tile retry", () => {
  assert.ok(/<link rel="icon" href="data:image\/svg\+xml,/.test(html),
    "data-URI favicon");
  assert.ok(/\.spinner \{ position: absolute; right: [^;]+; bottom: /.test(html),
    "spinner absolute lower-right");
  assert.ok(html.includes("attempt < 2"), "tile load retries twice");
  assert.ok(html.includes("unavailableNoted"), "unavailable note once");
  assert.ok(html.includes("media.animate(frames"),
    "lightbox open uses Web Animations API");
});
