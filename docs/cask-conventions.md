# CaskFS Path Conventions

## Root Structure

```
/
├── bronze/         # Raw, immutable, append-only captures
├── silver/         # Derived products: final derivatives (thumbnails, tiles, HLS,
│                   # captions) plus intermediate work product (OCR, AI metadata)
├── gold/           # Access-controlled preservation/download products
└── workspace/      # Per-user staging (formerly user/)
    └── [username]/
        ├── [folder]/            # Workspace folders (see "Workspace Layout")
        ├── uploads/             # Raw ingest staging
        └── workspace/           # Temp working space
```

Medallion architecture — each layer answers a different question:

- **bronze** — what did we capture, and when? Immutable history.
- **silver** — what did the pipeline derive from it? References bronze binaries; no
  duplication. This includes the final derivative products the websites render, which
  every app and environment (e.g. dc-showcase dev and prod) reads from the same files.
- **gold** — what preservation/download products do we offer? Access-controlled,
  current-state-only, no history, and scoped per app/environment (see "Gold Layout").

## Item Identity

Item paths in CaskFS are **arbitrary**. The ARK is stored as:
- The `ark` property in the JSON-LD sidecar
- The `@id` of the JSON-LD document

The path is never parsed to derive the ARK. CaskFS is content-addressed (SHA-256), so
binaries referenced from bronze, silver, or gold are never duplicated on disk — later
layers point at the same underlying blob via `cask://` URIs.

## Bronze Layout

```
bronze/[group]/[collection]/
├── manifest.json                        # structural: collection type, time-format, item-structure hint
├── metadata.jsonld.json                 # domain: schema:Collection
└── [time]/                              # format is per-collection — see Time Dimension below
    ├── manifest.json                    # structural: item list + content hash, run timestamp
    └── box-1/folder-3/photograph.tiff   # item — internal path convention is arbitrary per source
        └── photograph.tiff.jsonld.json  # domain: minimal bronze sidecar
```

`[group]` segments collections by source/use-case for internal organization only
(e.g. `digital-collections`, `website-harvests`, `ae-data`). It is a namespacing
convenience — it carries no meaning downstream in silver or gold.

### Time Dimension

`[time]` format is chosen per collection, not fixed globally:

| Source type | Time format | Notes |
|---|---|---|
| Digital collections | `latest` only | One-shot archival ingest, never re-run — no history needed |
| Website harvests | Date (e.g. `2026-07-22`) | Each crawl is a new immutable snapshot |
| AE data | Year-week (e.g. `2026-W29`) | Matches the source's natural refresh cadence |

Every dated/keyed time-folder is an immutable snapshot — once written, never rewritten.
`latest`'s `manifest.json` lists every current item root plus a content hash per item.
A new harvest/dump run diffs its item list + hashes against the previous `latest`
manifest to find:

- **added** ARKs — register as new partitions, run the pipeline
- **removed** ARKs — no longer present in the batch — delete downstream (see below)
- **changed** ARKs — same ARK, different content hash — reprocess

### Ignored Files

Bronze keeps whatever the source delivered, but every pipeline skips OS clutter
in an item: it's never treated as a binary (no derivatives, no item record, no
"unrecognized media extension" failure), and the `bronze_collection_cask_audit`
sensor ignores it appearing or disappearing, so no item is reprocessed.

The list is `items.ignored_files`: comma-separated, case-insensitive filename
globs matched against the file's basename (see `digtk.lib.items.is_ignored_file()`).
Default:

```
.DS_Store,Thumbs.db,desktop.ini,*.lnk,._*
```

To change it, set `DIGTK_IGNORED_FILES` (in the compose `.env` or kustomize
`app.env`) or run `digtk config set items.ignored_files "<list>"`. The new value
**replaces** the default list, so include the defaults you still want, e.g.
`.DS_Store,Thumbs.db,desktop.ini,*.lnk,._*,*.tmp`.

## Silver Layout

Mirrors the bronze path exactly (`[group]/[collection]/[time]/[item]/`) but holds only
*derived* artifacts — no binaries. Sidecars reference the bronze original via its
`cask://` URI rather than copying it.

```
silver/[group]/[collection]/[time]/[item]/
├── public-frontend-derivatives/ # final derivatives the websites render (see below)
│   ├── images/<filename>/images/{manifest.json, small.jpg, medium.jpg, large.jpg, tiled.tif}
│   ├── <pdf-filename>/images/<n>/...
│   ├── <video-filename>/streaming/...
│   └── <audio-filename>/...
├── captions/                   # WebVTT captions for video/audio sources
├── ocr/                        # showcase-only (digtk showcase image|pdf derivatives)
│   ├── manifest.json
│   ├── prep.jpg                # OCR-ready image: resized, 300 DPI, fuzz-whitened.
│   │                           # Named prep-deskew.jpg instead if the derivatives
│   │                           # pipeline's OCR-driven orientation check (below)
│   │                           # selected the deskewed candidate.
│   ├── ocr.djvu
│   └── ocr-stats.json
├── text/                       # digtk ocr tesseract (see "Root-Level Tool Outputs")
│   ├── ocr.hocr
│   ├── transcript.txt
│   └── ocr-result.json
├── accessibility/              # digtk accessibility alt-text / tag-pdf
├── split-spreads/              # digtk split-spreads detect / apply
└── metadata/
    ├── manifest.json
    ├── ai-metadata.jsonld.json    # AI-generated draft
    └── human-metadata.jsonld.json # Human input (partial — only touched fields)
```

Silver holds two kinds of output side by side:

- **Final derivative products** — `public-frontend-derivatives/` (the small/medium/large
  set and deep-zoom tile every image and PDF page publishes, video HLS ladders, audio
  transcodes and waveforms) and `captions/`. The digital_website pipeline writes
  them straight from bronze into silver. The item-level record describing them
  (`item.jsonld.json`) is not in silver — it's built afterward, into gold (see
  "Gold Layout"). They are **not app-scoped**: dc-showcase dev and prod (and any other
  app) reference the identical files, served through the dc-showcase gateway's
  `/cask/api/fs/<path>` prefix (e.g. `/cask/api/fs/silver/preservica/haeger/latest/tree/<item>/public-frontend-derivatives/...`).
  Whether the public can see them is decided per collection/item, not per
  environment, so a public item is equally visible from dev and prod.
- **Intermediate work product** — `ocr/`, `text/`, `metadata/`, and the other
  tool outputs: inputs to later steps (OCR text feeds the AI-metadata step) rather
  than something the webapp renders directly.

`ocr/` is reused (not media-specific) across image, PDF, video, and audio items alike
— see the PDF/video/audio subsections below for how each format's own outputs land.

Every source image gets its own nested directory under silver's
`public-frontend-derivatives/images/`, named after its own bronze filename — this
holds regardless of whether the item has one source image or several, so there's no
filename-prefixing scheme to disambiguate a multi-image item; each source's
small/medium/large set and manifest just live in their own directory instead. `ocr/`
and `metadata/` are unaffected by this and remain flat, shared silver
directories.

### Scan Orientation

`digtk showcase image derivatives` (the command `gold_dcs_process_item` runs per image file) decides an item's
scan orientation once, using a real OCR comparison rather than a fixed rule: it
generates both a deskewed and non-deskewed OCR-prep candidate, runs Tesseract
against each, and keeps whichever has both a higher word count and a higher (or
equal) median confidence. That single decision is then applied consistently to
every thumbnail width and to the published OCR-prep image, so an item is never
right-side-up in one derivative and skewed in another. The decision and the
comparison stats that drove it are recorded in each source's own
`public-frontend-derivatives/images/<filename>/images/manifest.json`'s `params`
(`deskew_selected`, `stats`) for auditability.

This comparison logic lives in `digtk.lib.ocr_utils` (driven by
`digtk.models.prep.select_orientation()`) and is deliberately shared, not
derivatives-specific: the root-level `digtk ocr tesseract` and `digtk accessibility
tag-pdf` commands run the same comparison themselves, in-process, to build their own
OCR-prep images, with no dependency on anything the derivatives step published.
`digtk.models.digital_website.pdf` reuses the exact same primitive independently per
page (see "PDF Pagination" below).

### Root-Level Tool Outputs

`digtk ocr`, `digtk accessibility` and `digtk split-spreads` are not showcase
commands: they prepare their own inputs from the item's source binaries
(`digtk.models.prep` — staging, PDF rasterization, orientation, OCR-prep and a resized
vision-model image, all in a temp dir) and never read `ocr/` or
`public-frontend-derivatives/`. Their outputs, each with lineage straight back to the
source binary:

```
[item]/
├── text/                          # digtk ocr tesseract
│   ├── ocr.hocr, transcript.txt, ocr-result.json          # image item
│   │   ([stem]-ocr.hocr etc. when the item has several images)
│   └── page-NNN/{ocr.hocr, transcript.txt, ocr-result.json}  # per PDF page
│       ([pdf-stem]/text/page-NNN/ when the item has other binaries too)
├── accessibility/
│   ├── [stem-]alt-text.json                   # alt-text, per image
│   └── [pdf-filename]/
│       ├── [page]/alt-text.json, layout.json  # alt-text / tag-pdf --tables, per page
│       ├── [page]/text-layer.json             # tag-pdf's cached text layer, per page
│       └── tagged.pdf                         # tag-pdf
└── split-spreads/
    ├── gutters.json, review/, review-sheets/  # detect
    └── pages/                                 # apply (display only; later steps use originals)
```

For an ARK these land under the item's silver location; for a workspace item, under
its workspace folder's `derivatives/` (see "Workspace Layout").

### Multi-Format Items

An item's bronze binaries can legitimately span more than one media format under one
ARK — real example: an archival transfer supplying **both** a compiled PDF and
per-page TIFF masters for the same physical document, both handed over directly by
the archiving team, neither one derived from the other. `digtk.lib.items.resolve()`
returns every bronze binary regardless of format; each format-specific pipeline
(`digtk.models.digital_website.image`, `.pdf`, `.video`, `.audio`, `.captions`)
filters down to its own subset via
`digtk.models.digital_website.pipeline.filter_binaries_by_format()` and ignores the rest,
so running `digtk showcase image derivatives <ark>` and `digtk showcase pdf derivatives <ark>`
independently against such an item is both safe and the intended way to process it —
**each format gets the full derivative workflow run against it, redundantly**,
matching how the legacy DAMS/Fedora pipeline handled this shape (its
per-Fedora-binary-resource workflow triggering had no cross-binary dedup either).
There's no auto-detecting dispatch command — invoke the relevant per-format commands
directly for a multi-format item; there's currently no Dagster orchestration that
automatically runs every applicable format for one item either, that's out of scope
until it's actually needed.

When the item's search index document is built (`digtk.lib.showcase_index`), every
format present among its bronze binaries contributes its own
`argonath:sourceGroup`-tagged associatedMedia entries, read back from that format's
published manifests — so running the image pipeline and the PDF pipeline against the
same item leaves both sets of entries in the document, not just the most recently run one.

### PDF Pagination

`digtk showcase pdf derivatives` rasterizes every page of a PDF bronze item (via PyMuPDF,
normalized to a fixed target pixel width regardless of the PDF's native page size),
then runs each rasterized page through the same thumbnail/deskew/OCR-prep pipeline
described above for images — a rasterized page is just a local image file by that
point. Each source PDF gets its own directory under `public-frontend-derivatives/`,
named after its own bronze filename (sibling to `images/`, not nested inside it —
a PDF is a different kind of source than a plain image); within that, each page
publishes into its own plain 1-indexed subdirectory:

```
silver/[group]/[collection]/[time]/[item]/
├── public-frontend-derivatives/
│   ├── images/                      # sibling to document.pdf/ below — holds plain image sources
│   │   └── ...
│   └── document.pdf/                # named after the source's own bronze filename
│       └── images/
│           ├── manifest.json         # aggregate: page count, per-page orientation summary
│           ├── 1/{manifest.json, small.jpg, medium.jpg, large.jpg}
│           └── 2/...
└── ocr/
    ├── manifest.json
    ├── page-000/{manifest.json, prep.jpg or prep-deskew.jpg, ocr.djvu, ocr-stats.json}
    └── page-001/...
```

**One ARK covers the whole PDF; pages are never independently ARK-addressable.**
The plain 1-indexed page directory (`1/`, `2/`, ...) is purely an internal
derivative-generation detail — the PDF binary itself remains the source of record
(no page gets an "original" reference the way a plain image derivative would). This
is a deliberately different, lighter-weight model than the "Multi-Part Items"
convention below, which mints a real ARK per part for cases that need independently
citable/searchable pages. Use `parts/` when a document's individual pages need their
own identity; use plain PDF pagination when they don't.

OCR-prep images are unaffected by this restructuring and still publish under the
older zero-padded `ocr/page-NNN` scheme, with their own separate aggregate manifest
at `ocr/manifest.json` — the two aggregate manifests (`.../images/manifest.json` for
the small/medium/large set, `ocr/manifest.json` for OCR-prep) summarize the same
per-page orientation decisions independently, since they're published as separate
`digtk.lib.derivative.write()` calls. A rare multi-PDF item (more than one PDF
sharing an ARK) is disambiguated for free by this scheme — each PDF's own filename
is already its own top-level directory name, so no additional stem-prefixing is
needed there. OCR's flat `page-NNN` naming still nests by source filename stem in
that case: `{stem}/ocr/page-000/...`.

### Deep-Zoom Tiles

`digtk showcase image derivatives`/`digtk showcase pdf derivatives` generate a pyramidal
(multi-resolution), tiled TIFF via ImageMagick's `ptif:` output coder as part of
their standard set — ported byte-for-byte from the reference
dams/services/image-utils pipeline's `generate-image-products.sh`
(`TILED_TIF_OPTS`: 256px tiles, JPEG-compressed, capped at 3072px wide). Intended
for IIIF-style deep-zoom viewing (the legacy system served these through IIPImage
Server + a Leaflet frontend). dc-showcase runs an IIPImage server against the
shared CaskFS storage, but serving argonath's tiles through it isn't wired up yet:
the `clientMedia.tiled.iiif` URL `digtk.lib.showcase_index` writes
(`/svc:cask-iiif/<encoded silver path>`) has no matching route in the dc-showcase
gateway, so deep zoom doesn't work until that route exists.

Publishes as `tiled.tif`, alongside (not in a separate directory from) the
small/medium/large set, sharing that directory's manifest:

```
silver/[group]/[collection]/[time]/[item]/
└── public-frontend-derivatives/
    ├── images/
    │   └── photograph.tiff/
    │       └── images/{manifest.json, small.jpg, medium.jpg, large.jpg, tiled.tif}
    └── document.pdf/
        └── images/1/{manifest.json, small.jpg, medium.jpg, large.jpg, tiled.tif}
```

Runs on the full-resolution source (or, for a PDF, the full-resolution rasterized
page from `digtk.lib.pdf_render`) — not a downscaled derivative, and independent
of that source's own deskew decision — matching the reference pipeline exactly.
`tiled.tif` isn't represented as its own `associatedMedia` entry (it's a TIFF
pyramid, not a flat viewable JPEG like the others) — only the small/medium/large
set gets ImageObject entries.

`digtk.lib.image_magick.tile()` is still available directly for anyone scripting
around this, but there's no standalone `digtk showcase image|pdf tile` command — running
just the tile step alone would overwrite that directory's manifest with one
describing only `tiled.tif`, so regenerating it is a `derivatives()`/`generate()`
re-run.

### Image Manifest Content

Each source image's `public-frontend-derivatives/images/<filename>/images/manifest.json`
(and, for a PDF page, its `document.pdf/images/<n>/manifest.json`) carries a richer
set of top-level keys beyond the generic manifest shape (see "manifest.json"
below) — `original`, `small`, `medium`, `large`, `tiled`, and `ocr`, each a
`{"size", "url"}` pair:

```json
{
  "written_at": "2026-06-24T10:00:00Z",
  "status": "success",
  "command": ["digtk", "image", "derivatives", "ark:/87287/d7abc1234"],
  "params": { "widths": [256, 512, 1024], "orientation": { "deskew_selected": false, "stats": {} } },
  "outputs": ["small.jpg", "medium.jpg", "large.jpg", "tiled.tif"],
  "duration_s": null,
  "original": {
    "size": { "width": "2797", "height": "3561" },
    "url": "cask://bronze/g/c/latest/item/photograph.tiff"
  },
  "small": {
    "size": { "width": "256", "height": "326" },
    "url": "cask://silver/g/c/latest/item/public-frontend-derivatives/images/photograph.tiff/images/small.jpg"
  },
  "medium": { "size": { "width": "512", "height": "652" }, "url": "cask://.../medium.jpg" },
  "large": { "size": { "width": "1024", "height": "1304" }, "url": "cask://.../large.jpg" },
  "tiled": {
    "size": [
      { "width": "3072", "height": "3911" },
      { "width": "1536", "height": "1955" },
      { "width": "768", "height": "977" }
    ],
    "url": "cask://silver/g/c/latest/item/public-frontend-derivatives/images/photograph.tiff/images/tiled.tif"
  },
  "ocr": {
    "size": { "width": "1024", "height": "1304" },
    "imageSize": "large",
    "url": "cask://silver/g/c/latest/item/ocr/ocr.djvu"
  }
}
```

This simulates the equivalent content the legacy DAMS/Fedora pipeline's manifest
carried, matching its "size" width/height convention exactly — stringified, not
plain ints — via `pipeline.size_as_strings()` (shared with the PDF manifest content
below), with two deliberate differences:

- **`url` is a `cask://` reference URI** (see caskfs's docs/ld.md "Reference Binary
  File" convention — the same scheme `associatedMedia.contentUrl` already uses),
  not a Fin-proxy/GCS-proxy/IIIF-server path. Serving URLs are derived from it
  later: `digtk.lib.showcase_index` turns these into the dc-showcase gateway's
  `/cask/api/fs/<path>` URLs (and a deep-zoom `images.tiled.iiif` URL) when it
  builds an item's Elasticsearch document, so `tiled` has no `iiif` field here.

`ocr` matches legacy's shape: it points at the page's DjVu XML text layer in
silver's `ocr/` (`ocr.djvu`, or `<stem>-ocr.djvu` for a multi-image item — see
`digtk.models.prep.output_name()`), with `imageSize: "large"` and `size` set to the
large image's dimensions, since the word coordinates are scaled to that image. The
showcase's BookReader needs exactly this per page (`showcase_index` copies it into
each page's `clientMedia.images.ocr`); a page without it isn't shown. The OCR-prep
JPEG (`ocr/prep.jpg` or `prep-deskew.jpg` — see "Scan Orientation" above) is a
separate intermediate output, not referenced from this manifest.

`thumbnails()` (the ad hoc `digtk showcase image thumbnail` command) does not generate this
content — only `generate()`/`derivatives()`'s full run has the tile and OCR-prep
context this needs.

### PDF Manifest Content

`digtk showcase pdf derivatives` gives each page's own
`public-frontend-derivatives/<pdf-filename>/images/<n>/manifest.json` the same kind
of rich content as an image's manifest (above) — `small`/`medium`/`large`/`tiled`/
`ocr` keys, each a `{"size", "url"}` pair — plus two PDF-specific keys, `page` and
`extractDensity`. There's no `original` key here: unlike a plain image derivative,
a PDF page has no separate original binary to reference (the PDF itself is the
source of record — see "PDF Pagination" above).

```json
{
  "written_at": "2026-06-24T10:00:00Z",
  "status": "success",
  "command": ["digtk", "pdf", "derivatives", "ark:/87287/d7abc1234", "--widths", "256,512,1024"],
  "params": { "widths": [256, 512, 1024], "page": 69, "orientation": { "deskew_selected": false, "stats": {} } },
  "outputs": ["small.jpg", "medium.jpg", "large.jpg", "tiled.tif"],
  "duration_s": null,
  "page": 70,
  "extractDensity": 600,
  "small": {
    "size": { "width": "256", "height": "333" },
    "url": "cask://silver/g/c/latest/item/public-frontend-derivatives/document.pdf/images/70/small.jpg"
  },
  "medium": { "size": { "width": "512", "height": "667" }, "url": "cask://.../medium.jpg" },
  "large": { "size": { "width": "1024", "height": "1333" }, "url": "cask://.../large.jpg" },
  "tiled": {
    "size": [
      { "width": "3072", "height": "4000" },
      { "width": "1536", "height": "2000" },
      { "width": "768", "height": "1000" }
    ],
    "url": "cask://silver/g/c/latest/item/public-frontend-derivatives/document.pdf/images/70/tiled.tif"
  },
  "ocr": {
    "size": { "width": "1024", "height": "1333" },
    "imageSize": "large",
    "url": "cask://silver/g/c/latest/item/ocr/page-069/ocr.djvu"
  }
}
```

The aggregate `public-frontend-derivatives/<pdf-filename>/images/manifest.json`
additionally carries a `"pages"` array — every page's own rich content above,
composed in page order — mirroring the legacy pipeline's per-PDF composite
manifest, alongside this codebase's own existing aggregate fields (`params.pages`,
`params.orientation`, etc. — see "PDF Pagination" above).

One deliberate difference from the legacy format, beyond the one already called
out for images: **`page` is 1-indexed**, matching this codebase's own `images/<n>/`
directory numbering (see "PDF Pagination" above) — legacy used a 0-indexed page
number matching its own 0-indexed directory scheme (`images/0/`, `images/1/`, ...).
This keeps `page` self-consistent with the directory it actually lives in rather
than literally porting legacy's numbering. `ocr` follows the image manifest's shape
(above); each page's DjVu lands in its own `ocr/page-NNN/` directory, so it's never
stem-prefixed.

### Video Streaming

`digtk showcase video derivatives` transcodes a video bronze item into an HLS
adaptive-bitrate stream (multiple resolution rungs plus a master playlist) — many
small files, not a simple width-keyed set like image thumbnails. Each source video
gets its own directory under `public-frontend-derivatives/`, named after its own
bronze filename (same disambiguation-for-free pattern a PDF's own directory uses),
holding a `streaming/` subdirectory:

```
silver/[group]/[collection]/[time]/[item]/
└── public-frontend-derivatives/
    └── movie.mp4/
        └── streaming/
            ├── manifest.json
            ├── playlist.m3u8          # master playlist, always written once every rung is done
            ├── 360p.m3u8 + 360p.mp4
            ├── 480p.m3u8 + 480p.mp4
            ├── 720p.m3u8 + 720p.mp4
            └── 1080p.m3u8 + 1080p.mp4
```

This is the only derivative `digtk showcase video derivatives` generates — there's no
ffmpeg-extracted poster frame. A video item's thumbnail, if it needs one, comes
from a companion image bronze binary supplied directly by the archiving team (e.g.
a `.jpg` alongside the `.mp4`), processed independently by `digtk showcase image
derivatives` under the ordinary Multi-Format Items convention (above) — its
small/medium/large set lands at `public-frontend-derivatives/images/<that
filename>/images/...`, same as any other image source, entirely unrelated to the
video's own `streaming/` directory.

In the search index document each source video becomes one VideoObject, whose
`identifier` (the source binary's filename stem) is how its caption is matched to it
(see "Captions/Transcripts" below) — it's not itself meant as a public identifier.

### Audio Transcoding and Waveforms

`digtk showcase audio derivatives` transcodes an audio bronze item to another format and
renders a waveform image. Each source audio file gets its own directory under
`public-frontend-derivatives/`, named after its own bronze filename (same
disambiguation-for-free pattern PDF/video use) — flat inside, with no further
nested content-kind subfolder, since this is the only kind of output audio
produces here:

```
silver/[group]/[collection]/[time]/[item]/
└── public-frontend-derivatives/
    └── interview.wav/
        ├── manifest.json
        ├── converted.mp3
        └── waveform-1024x256.png
```

### Captions/Transcripts

`digtk showcase video derivatives`/`digtk showcase audio derivatives` run local Whisper ASR against
every source video/audio file as part of their standard derivative set —
`digtk.models.digital_website.captions.transcribe_sources()` is called directly
using the sources already staged for HLS or transcode/waveform generation (no
separate staging pass), producing a WebVTT caption file per source. Shared by
both media types (Whisper pulls audio from a video file itself via ffmpeg
internally), captions land in their own `captions/` subdirectory — in silver,
alongside the streaming/transcode output they caption, since a caption is itself a
final derivative product like the others:

```
silver/[group]/[collection]/[time]/[item]/
└── captions/
    ├── manifest.json
    └── output-en.vtt
```

Machine-generated and unreviewed: when the search index document is built, each
caption is attached to the matching VideoObject/AudioObject associatedMedia entry
(matched by the `identifier` stem — see above) as a nested `caption` MediaObject.

There's no standalone `digtk captions transcribe` command — captions are always
generated as part of `derivatives()`, controllable via that command's
`--language`/`--model` flags. Image and PDF items have no equivalent — captions
don't apply to a still image or an unrasterized document page.

## Gold Layout

Gold holds **preservation and download products** — e.g. Preservica "Preservation"
masters, and anything offered as an authenticated download — behind access control.
It is **current-state only** (no `[time]`) and **app-scoped**: its first segment is
the consuming app/environment (`[app]`, e.g. `digital-dev`, `digital-prod` — matches
`dagster/lib/configs.py`'s `GOLD_APPS`) in place of bronze/silver's `[group]`, so each
environment's records are promoted independently.

```
gold/[app]/
├── collections/             # pipeline-written collection imports
│   └── [collection]/        # see below
├── static-assets/           # app-owned site config, seeded by dc-showcase
│   ├── hero-banner.json     # (services/client/bin/init-cask.js)
│   ├── hero-banner/
│   ├── browse-by.json
│   └── browse-by/
└── edits/                   # app-owned admin edits
    ├── featured-collections.json
    └── collections/
        └── [collection]/
            └── featured-image.jpg       # set from dc-showcase's collection page

gold/[app]/collections/[collection]/
├── collection.jsonld.json   # domain: the collection's canonical record (no hasPart)
└── [item]/
    └── ...                  # see below

gold/[app]/collections/[collection]/[item]/
├── manifest.json        # structural: which bronze snapshot this was promoted from
├── item.jsonld.json     # domain: the item's canonical record — DC fields + associatedMedia
├── Preservation/        # preservation/download products: every bronze binary,
│   └── page_001.tif     # at the same path it has under the bronze item folder
└── Access/
    └── page_001.jpg
```

Every bronze binary of the item is promoted next to its record, keeping its
path under the bronze item folder (for Preservica, the `Access/`/`Preservation/`
representation folders). Sidecars and Preservica JSON files are not promoted.
These gold copies are what the website offers as downloads.

`item.jsonld.json` is written only here, only by `digtk showcase build-item`
(`digtk.models.digital_website.item_record`, Dagster's `pdc_generate_item_record`
step) — never in bronze or silver. `[app]` is build-item's `--project` /
`DIGTK_SHOWCASE_GOLD_PROJECT` (default `digital-dev`). The record is a flat JSON-LD
`{"@id": <ark>, "@graph": [...]}` document assembled in one pass from bronze only:
descriptive fields from the item's bronze `<binary>.jsonld.json` sidecar, or mapped
from the bronze folder's `metadata.json` Dublin Core (see `digtk.lib.dc_mapping`);
identifiers from `identifiers.json`, the Preservica entity ref and the record's own
gold path; `isPartOf` its collection's ark; and one bare `{@id, contentUrl}` node
per preservation master, pointing at its gold copy (an ImageList for a
multi-image item). Silver's
renditions/streams are not carried in the record — the search index
(`digtk.lib.showcase_index`) reads those from silver directly. Its `manifest.json`
records the bronze folder it was built from (`"bronze"`), which is how
`digtk.lib.items.resolve()` gets from the record's ARK back to the item's bronze
location (preferring the configured `[app]` when several hold a record).

`collection.jsonld.json` is written only by `digtk showcase build-collection`
(`digtk.models.digital_website.collection_record`, run by Dagster's
`gold_dcs_collection_rollup`). It is built from the bronze collection root's
`tree/metadata.json` (Dublin Core, falling back to the Preservica title/description)
and `tree/identifiers.json` (the collection ark plus any call number). Its root node's
`@id` is the same `https://digital.ucdavis.edu/collection/<ark>` URI items point at via
`isPartOf`. The link is one way: the collection record has no `hasPart` back to items.
`digtk showcase es upsert-collection` indexes it into the showcase collection index.

`[collection]` mirrors bronze and silver, minus the time segment. CaskFS is
content-addressed, and promotion uses its server-side copy (`digtk.lib.fs.copy()`),
so a preservation master in gold is the same blob as its bronze original, not a
second copy on disk.

**Dev vs. prod.** Silver is shared: derivatives live once in silver and both
environments render the same files, and a publicly accessible collection/item is
equally visible from dev and prod. Gold is per environment: each `[app]` holds its
own promoted item records and download binaries.

### How content arrives

Content reaches silver and gold by one of two paths, depending on the content type:

- **Direct-write → silver.** The `digital_website` derivative pipeline
  (`public-frontend-derivatives/`, `captions/`) writes straight from bronze into
  silver — these are final derivative products with no review gate.
  `manifest.json` in each process directory records the run/command that produced
  it (see "manifest.json" below).
- **Built and promoted → gold.** Once the derivative steps are done,
  `digtk showcase build-item` promotes the item's bronze binaries into gold (see
  above) and builds the item record (`item.jsonld.json`) pointing at them. Because
  gold has no time dimension, its `manifest.json` is the only durable record of
  which bronze snapshot a given entry was promoted from. `argonath publish` re-runs this
  for a whole collection, and `argonath unpublish` deletes the collection's
  `gold/[app]/collections/[collection]/` folder (including its `collection.jsonld.json`;
  the featured image under `edits/` stays) and its ES documents; `--purge-silver` also deletes
  its silver website derivatives, unless another `[app]` still has the collection.

## Workspace Layout

A workspace folder holds scans staged before they have an ARK or a bronze copy,
so the root-level tools can run on them (`digtk workspace`, see
`digtk.models.workspace`):

```
workspace/[username]/[folder]/
├── source/                 # staged source binaries, as uploaded (digtk workspace add)
│   ├── scan-01.tif         # files directly in a directory = one item
│   └── folder-3/           # each subdirectory holding files = its own item
│       └── page-01.tif
└── derivatives/            # every tool output, mirroring source/'s item paths
    ├── text/, accessibility/, split-spreads/      # for source/'s own item
    └── folder-3/text/, ...                       # for source/folder-3
```

No time dimension and no sidecars. Outputs follow "Root-Level Tool Outputs" above.
Workspace folders are what Dagster's `workspace` partitions list (`workspace/[username]/[folder]`).
A workspace folder isn't necessarily a collection: it can be part of one, or span several.

Usernames starting with `_` are reserved for system scratch space and are never listed as
workspace folders (so never become partitions). `/workspace/_scratch/[job id]/` is where
`digtk remediate-pdf` (Dagster's `workspace_pdf_remediation`) runs the tools on a copy of
one PDF. Besides `source/` and `derivatives/` it holds `remediation/`: the job's
`manifest.json` (paths, steps, tool options, page count, written by `init`) and one
`pages-<range>.json` status file per `page` run. Per-page results (alt text, the tag-pdf text
layer in `accessibility/<pdf>/<page>/text-layer.json`, layouts, figures) are cached under
`derivatives/`, so page ranges can run in separate processes before `finish` assembles the
tagged PDF. The folder is deleted when `run` or `finish` ends.

The bridge service (`services/bridge`) keeps each request in the requesting user's
workspace as `remediation-[YYYYMMDDTHHMMSS]-[rand]/`, with `request.json` (client, context,
files, run ids, `expiresAt`), the uploaded PDFs in `input/` and the tagged PDFs in `output/`.
It has no `source/` directory, so it isn't a workspace folder in the sense above. These folders
are temporary: the `bridge-cleanup` CronJob deletes them once they expire.

## Multi-Part Items

Multi-part items (books, documents) follow the same pattern under a `parts/`
subdirectory — each part (e.g. a page) is its own item with its own ARK, sidecar,
and process directories, linked to the parent via `hasPart`/`isPartOf`.

The same convention covers hierarchical web content: a crawled page is an item
like any other, linked to its site's collection ARK via `isPartOf`. No separate
modeling is needed for website hierarchy versus multi-part archival items.

**Not the same thing as PDF pagination** (see "PDF Pagination" above): a PDF
bronze item's pages are `public-frontend-derivatives/<pdf-filename>/images/<n>`/
`ocr/page-NNN` subdirectories under one ARK, with no per-page ARK and no `parts/` —
a lighter-weight model for pages that don't need independent identity. Use this
`parts/` convention instead when individual pages/parts genuinely need their own
ARK (independently citable or searchable).

## Structural vs. Domain Metadata

Every level (collection, time-folder, item, process directory) keeps exactly two
kinds of file, never merged into one:

| File | Content | Never contains |
|---|---|---|
| `manifest.json` | Structural/system: CaskFS layout facts, pipeline run records, item lists + hashes, promotion status | schema.org / descriptive fields |
| `metadata.jsonld.json` / `<item>.jsonld.json` | Domain: schema.org descriptive metadata about the collection or item | Pipeline state, run history, promotion status |
| `gold/[app]/collections/[collection]/collection.jsonld.json` | Domain: the collection's canonical record — one collection node (descriptive fields, identifiers), no `hasPart` | Pipeline state, run history, item lists |
| `gold/[app]/collections/[collection]/[item]/item.jsonld.json` | Domain: the item's canonical record — an `@graph` of the item node (descriptive fields, identifiers, `isPartOf`) and one node per preservation master (referencing its gold copy via `cask://` — see "Gold Layout" above) | Pipeline state, run history, promotion status |

This is a deliberate reaction against LDP's convention of mixing container/structural
triples with a resource's own descriptive triples in one graph — CaskFS keeps them as
physically separate files at every level instead.

## Sidecar Convention

Every binary has a sibling `.jsonld.json` sidecar:

```json
{
  "@context": {
    "@vocab": "https://schema.org/",
    "argonath": "https://lib.ucdavis.edu/argonath/ns#"
  },
  "@id": "ark:/87287/d7abc1234",
  "ark": "ark:/87287/d7abc1234",
  "@type": "Photograph",
  "name": "...",
  "identifier": [
    { "@type": "PropertyValue", "propertyID": "ARK",    "value": "ark:/87287/d7abc1234" },
    { "@type": "PropertyValue", "propertyID": "box",    "value": "1" },
    { "@type": "PropertyValue", "propertyID": "folder", "value": "3" }
  ],
  "argonath:fieldSources": {
    "name": "human",
    "description": "ai",
    "dateCreated": "hybrid",
    "subject": "ai-approved"
  }
}
```

### Field Sources

The `argonath:fieldSources` map records per-field provenance:

| Value | Meaning |
|---|---|
| `ai` | AI generated, not yet reviewed |
| `human` | Fully human-authored |
| `ai-approved` | AI draft accepted as-is by a human |
| `hybrid` | AI draft edited by a human |

## manifest.json

Each structural file records the run/state relevant to its level — for a process
directory:

```json
{
  "written_at": "2026-06-24T10:00:00Z",
  "status": "success",
  "command": ["digtk", "image", "thumbnail", "ark:/87287/d7abc1234", "--widths", "256,512,1024"],
  "params": { "widths": [256, 512, 1024] },
  "outputs": ["small.jpg", "medium.jpg", "large.jpg"],
  "duration_s": 1.4
}
```

Manifests persist beyond Dagster's run retention window and are the durable
record of what was run, when, and what it produced.

A Preservica-sourced collection's own manifest.json additionally records
`preservicaRootRef` (see `digtk.models.collection.preservica_import()`) — the
same ref that keys its row in the Postgres collection registry (a separate,
Dagster-partition-tracking concern; see `docs/preservica-identifiers.md`).

Some process directories' manifests carry additional top-level keys beyond this
generic shape — `digtk.lib.utils.write_manifest()`'s `opts['extra']` merges them
in verbatim, since what "extra" content means is specific to the caller, not
something this shared helper interprets. See "Image Manifest Content" above for
the one case that currently uses this (`original`/`small`/`medium`/`large`/
`tiled`/`ocr`).

## ARK Format

- NAAN: `87287` (UC Davis Library)
- Shoulder: `d7`
- Format: `ark:/87287/d7[noid]`
- argonath doesn't mint ARKs: an item's ARK comes from its source system (Preservica's
  identifiers, copied into bronze's `identifiers.json`) and is first used by the gold
  item record (see "Gold Layout")
