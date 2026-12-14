# PDF remediation regression tests

These tests catch a change that makes tagging worse on a document that used to
come out right. Each case is a document plus the vision model's recorded replies
for it. The test tags the document again from those replies, with no network
call, and compares the result with the numbers stored for the case.

They run with the rest of the suite:

```bash
cd exec
uv run pytest tests/regression --no-cov
```

## What a case checks

- **Counts:** figures, figures with alt text, tables, table rows and header cells,
  headings, lists, list items, paragraphs, captions, bookmarks, images left
  untagged, words.
- **Reading order:** a digest of the text in tag order, plus any `order` lists in
  `case.json`: phrases that must be read in that order (for example, the end of
  the left column before the start of the right one).
- **Compliance:** veraPDF PDF/UA-1 result, when `verapdf` is installed.
- **Existing tags:** when the case has an `original.pdf`, what the existing-tags
  check says about the file as it arrived (usable or not, and why).

A case does not check the model's replies themselves, because those are recorded.
See "Checking descriptions against the model" below.

## Cases

| Where | What |
|---|---|
| `cases/` | Committed. `synthetic-manual` is a two-page manual drawn by `build_synthetic.py`: two columns, several figures in one image, a table, a chart with a caption. |
| `$DIGTK_REGRESSION_CORPUS` | Local only. Real documents that cannot go in a public repository. Set the variable to a folder and its cases run too. |

```bash
uv run python -m tests.regression list
uv run python -m tests.regression run            # every case
uv run python -m tests.regression run synthetic-manual
```

## Adding a real document

Run the document through the pipeline, pull the outputs, then record them:

```bash
export DIGTK_REGRESSION_CORPUS=~/regression-corpus
uv run python -m tests.regression record <name> \
  --source   <export>/accessibility/<file>.pdf/searchable.pdf \
  --replies  <export>/accessibility/<file>.pdf \
  --original <the PDF as received> \
  --title    "<document title>"
```

`--source` is the run's `searchable.pdf` because its fonts are already embedded,
which is what the tagger reads. Check the printed numbers against the tagged PDF
before trusting them as the baseline. To require a reading order, add an `order`
list to the case's `case.json`.

## When a test fails

The failure lists each number that moved. Open the tagged output and decide:

- **Worse:** fix the code.
- **Better or intended:** store the new numbers, and say why in the commit.

  ```bash
  uv run python -m tests.regression update <name>
  ```

A number can be given a range in `case.json` instead of an exact value, e.g.
`"untagged_images": {"max": 43}`. `update` keeps ranges as they are.

## Checking descriptions against the model

A case with a `live` block can ask Samwise again and check the descriptions with
loose rules: enough figures found, every alt text within the style rules, no two
figures on a page sharing one description, and words a page's descriptions must
mention.

```json
"live": {"pages": [1], "min_figures": 5, "mention": {"1": ["signal"]}}
```

```bash
DIGTK_REGRESSION_LIVE=1 uv run pytest tests/regression --no-cov -k model
```

This needs the Samwise key and network, so it is off by default.
