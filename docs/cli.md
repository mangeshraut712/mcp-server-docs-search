# CLI reference

Every MCP tool can also be run from the terminal. The quick start and example output are in the [README](../README.md).

To inspect the index, run `mcp-server-docs-search list --root ./docs`. It prints
each document path and its headings. Use `--path-glob 'guides/*'` to select paths,
repeat `--exclude` to skip files, repeat `--ext` to index non-default extensions
(e.g. `--ext .adoc`, same as `search`), or add `--format json` for an array of
`{path, headings}` objects (an empty index returns `[]`).

On a large tree, `--limit N` prints only the first N documents, in the same
sorted order and with all of their headings. It applies after `--path-glob` and
to the JSON array too; `N` must be a positive integer, and without the flag every
matching document is printed.

Use `mcp-server-docs-search stats --root ./docs` for a summary without listing paths:

```text
Documents: 4
Sections: 14
Characters: 927
```

Add `--format json` for `{"documents": 4, "sections": 14, "characters": 927}`.

Add `--path-glob 'api/*'` to count one folder, with the same matcher `list` and `search` use. A glob that matches nothing prints zero counts and exits `0`, like an empty index.
`--root` accepts a directory or one supported file; repeat `--exclude` as with
search, and repeat `--ext` to include non-default extensions in the counts.
Empty or fully excluded indexes succeed with zero counts. Each call
refreshes the index before counting. `characters` counts Unicode characters in
stored section text after section splitting and text cleanup; it excludes
heading delimiter lines and trimmed whitespace, includes retained code, and is
neither a raw file byte count nor a model token estimate. The counts above are
for `examples/docs`.

Search text and `search_docs` report `Showing N of M hits` before the ranked results, highlighting matched query terms in snippets as `**term**` (leaving inline code spans untouched). The total counts matching sections after `path_glob` and `min_score` filtering, before the `top_k` limit; ranking and hit records are unchanged. MCP also exposes the count as `structuredContent.total_hits` (including zero when no sections match).

For scripts and editor integrations, `search --format json` returns an object with `total_hits` and `hits`. Each hit keeps `path`, `heading`, `start_line`, `end_line`, `score`, and `snippet`. No matches returns `{"total_hits": 0, "hits": []}` and exits with status 1.

**JSON migration:** search previously returned a bare array. Read the `hits` property instead (for example, change `jq '.[].path'` to `jq '.hits[].path'`). The `list --format json` array format is unchanged.

```bash
mcp-server-docs-search search "how do I rotate api keys" --root ./docs --format json
```

To limit results to part of the tree, `--path-glob` passes a glob (matched against paths relative to `--root`) through to the search — the same filter the `search_docs` MCP tool accepts as `path_glob`. Without it, everything is searched:

```bash
mcp-server-docs-search search "api keys" --root ./docs --path-glob "guides/*"
```

It works with both `--format text` and `--format json`. A glob that matches nothing prints `No matching sections.` (or `{"total_hits": 0, "hits": []}` with `--format json`) and exits with status 1.

Use `--snippet-width` (default `160`) to control the maximum snippet length in both `--format text` and `--format json`.

Search is case-insensitive by default. Add `--case-sensitive` (or `case_sensitive: true` on `search_docs`) to match query terms with exact case, so `AND` the operator does not match `and` in prose:

```bash
mcp-server-docs-search search "AND" --root ./docs --case-sensitive
```

To drop weak hits, set a positive finite BM25 cutoff with `--min-score` (or
`min_score` on `search_docs`). Scores equal to the threshold are kept; leaving
it unset preserves the current results. Filtering uses the full score before
display rounding. If every hit is filtered out, CLI search uses its normal
no-match response (exit 1, or `{"total_hits": 0, "hits": []}` with `--format json`); MCP returns
`No matching sections.` without an error.

```bash
mcp-server-docs-search search "api keys" --root ./docs --min-score 2.5
```

Add `--source-refs` to include the exact reference for each hit. Copy a hit's
path and `source_ref` from JSON (or text) to `read PATH --source-ref REF`, using
the same root and indexing options. The reference selects the exact occurrence
even if two sections share a heading. If a reference is stale, run search again.
Do not combine `--heading` and `--source-ref`. MCP accepts `source_refs: true`
and returns these selectors in text and in `structuredContent.hits`.

Read a whole doc, or just one section, from the terminal (same as the `read_doc` tool):

```bash
mcp-server-docs-search read guides/rate-limits.md --root ./docs
mcp-server-docs-search read guides/rate-limits.md --root ./docs --heading "Retrying"
```

`--heading` takes a section heading or a `Parent > Child` breadcrumb, and `--format json` outputs `{"path", "heading", "start_line", "end_line", "text"}`. A missing doc or heading prints `error: ...` and exits with code 2. `read` also takes the repeatable `--ext`, so a `search --ext .adoc` hit and `read manual.adoc --ext .adoc` build the same index.

`--root` also accepts one supported documentation file (`.md`, `.mdx`,
`.markdown`, `.rst`, or `.txt`). Only that file is indexed; result paths and
`read` arguments use its basename. Sibling files cannot be read through this
root. The same size and `--exclude` filters apply as for a directory root.
Missing roots and unsupported file types produce a clear error (exit code 2).

```bash
mcp-server-docs-search search "api keys" --root ./docs/guide.md
mcp-server-docs-search list --root ./docs/guide.md
mcp-server-docs-search read guide.md --root ./docs/guide.md
mcp-server-docs-search serve --root ./docs/guide.md
```


`read_doc` over stdio, fetching just one section:

```text
> {"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"read_doc","arguments":{"path":"guides/rate-limits.md","heading":"Retrying"}}}
< {"jsonrpc":"2.0","id":2,"result":{"content":[{"type":"text","text":"## Retrying\n\nBack off exponentially and respect `Retry-After`. Batch endpoints count as one request."}],"isError":false}}
```

For an exact section, start the server with `mcp-server-docs-search serve --root examples/docs`. After initialization, search with `source_refs: true`:

```text
> {"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"search_docs","arguments":{"query":"rotate api keys","source_refs":true,"top_k":1}}}
```

The first hit includes these fields in `structuredContent.hits` (response excerpt):

```json
{"path":"guides/authentication.md","source_ref":"v1:3:82eef6db254f2af8b08a99b9c6ddd725aed03d2f204cba98c8d85a2a11285481"}
```

Copy the path and reference into `read_doc` as follows:

```text
> {"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"read_doc","arguments":{"path":"guides/authentication.md","source_ref":"v1:3:82eef6db254f2af8b08a99b9c6ddd725aed03d2f204cba98c8d85a2a11285481"}}}
< {"jsonrpc":"2.0","id":3,"result":{"content":[{"type":"text","text":"## API keys\n\nCreate an API key in the dashboard under Settings > Keys. Send it in the `Authorization: Bearer <key>` header.\n"}],"isError":false}}
```

After a document edit, search again to obtain a fresh reference.
