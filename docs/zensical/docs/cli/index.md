# CLI Reference

Gosmart.Health GRAPHITE ships a Typer-based command-line interface registered
under two identical entrypoints:

- `gosmart-graphite`
- `gosmart-gs` (short alias)

Run commands inside the project environment with `uv run`:

```bash
uv run gosmart-graphite --help
uv run gosmart-gs --help
```

Pass `--help` to any command or subcommand group to see live option signatures
and descriptions:

```bash
uv run gosmart-graphite migrate --help
uv run gosmart-graphite migrate start --help
```

## Command Groups

| Entrypoint / Group | Source | Purpose |
|:-------------------|:-------|:--------|
| [`gosmart-graphite <command>`](commands.md) | `cli.py` | Start the server, check health, ingest/mock DICOM, query Neo4j, run `C-ECHO` / `C-STORE` SCU, or run standalone MCP |
| [`gosmart-graphite configure`](configure.md) | `cli/configure.py` | Register or overwrite group-scoped `LLM_Config`, `DICOMConfiguration`, and `FHIRConfiguration` nodes in Neo4j |
| [`gosmart-graphite migrate`](migrate.md) | `cli/migrate.py` | Plan, run, monitor, reconcile, purge, and roll back bidirectional storage migrations (local ↔ GCS / S3 / Azure) |
| [`python -m gosmart_graphite.cli.admin`](admin.md) | `cli/admin.py` | Out-of-band disaster recovery: list/create Platform Administrators, reset passwords, and generate API keys |

!!! note "Administrative Module Entrypoint"
    `gosmart_graphite.cli.admin` is an `argparse`-based module and is **not**
    mounted as a subcommand of `gosmart-graphite`. Invoke it with
    `uv run python -m gosmart_graphite.cli.admin`.

## Where to Go Next

<div class="grid cards" markdown>

- :material-console: **[Core Commands](commands.md)**

  `start`, `health`, `mock`, `ingest`, `patients`, `query`, `echo`, `send`, `mcp`.

- :material-cog-outline: **[configure](configure.md)**

  Persist `llm-config`, `dicom-config`, and `fhir-config` JSON definitions in Neo4j.

- :material-swap-horizontal: **[migrate](migrate.md)**

  All 12 storage migration subcommands, required parameters, and safety flags.

- :material-shield-account: **[admin](admin.md)**

  Out-of-band administrator recovery and API key provisioning.

</div>
