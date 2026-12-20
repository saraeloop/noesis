# Noēsis Docs (Mintlify)

This is the Mintlify site for the Noēsis documentation. The [quickstart](quickstart.mdx) covers the published `noesis-core` package. The API reference tracks `main`.

## Local preview

Install the Mintlify CLI:

```bash
npm i -g mintlify
```

Start the dev server from `docs/`:

```bash
cd docs
mintlify dev
```

Preview at `http://localhost:3000`.

## Link checks

```bash
cd docs
mintlify broken-links
```

## Notes

- The site configuration lives in `docs/docs.json`.
- Content is MDX under `docs/`.
- Run `python scripts/gen_schema.py --check` from the repository root to validate the published JSON schemas and compare event and prompt copies with their sources.

For CLI help: `mintlify --help` or see the [Mintlify docs](https://mintlify.com/docs).
