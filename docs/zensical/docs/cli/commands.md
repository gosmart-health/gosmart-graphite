# Core Commands

Top-level commands exposed by `gosmart-graphite` (and its alias `gosmart-gs`),
defined in
[`src/gosmart_graphite/cli.py`](https://github.com/gosmart-health/gosmart-graphite/blob/main/src/gosmart_graphite/cli.py).

---

## `start`

Start the FastAPI backend server (HTTP API, OpenAPI docs, MCP SSE endpoints, and
DICOM C-STORE SCP).

```bash
uv run gosmart-graphite start [OPTIONS]
```

| Option | Short | Type | Required | Default | Description |
|:-------|:------|:-----|:---------|:--------|:------------|
| `--host` | `-h` | `str` | No | `GOSMART_GS_HOST` | Bind host (overrides `GOSMART_GS_HOST`) |
| `--port` | `-p` | `int` | No | `GOSMART_GS_PORT` | HTTP port (overrides `GOSMART_GS_PORT`) |
| `--reload` / `--no-reload` | — | `bool` | No | `--reload` (`true`) | Enable or disable Uvicorn auto-reload |

**Example:**

```bash
uv run gosmart-graphite start --host 0.0.0.0 --port 8086 --no-reload
```

---

## `health`

Check connectivity and health of Neo4j, the Pykka DICOM ingestion actor, storage
root configuration, DICOM C-STORE SCP settings, and log rotation.

```bash
uv run gosmart-graphite health
```

Takes no arguments or options.

---

## `mock`

Generate a realistic mock DICOM instance, save it to configured storage, and
ingest its metadata hierarchy into Neo4j. If Neo4j is offline, the file is still
saved to disk with a warning.

```bash
uv run gosmart-graphite mock [OPTIONS]
```

| Option | Short | Type | Required | Default | Description |
|:-------|:------|:-----|:---------|:--------|:------------|
| `--patient-id` | `-p` | `str` | No | `PT-CLI-001` | Patient ID |
| `--patient-name` | `-n` | `str` | No | `DOE^JANE` | Patient Name (DICOM PN format) |
| `--modality` | `-m` | `str` | No | `CT` | Modality (e.g., `CT`, `MR`) |
| `--desc` | `-d` | `str` | No | `CLI Mock Study` | Study Description |

**Example:**

```bash
uv run gosmart-graphite mock --patient-id PT-DEMO-001 --patient-name "SMITH^JOHN" --modality MR --desc "Brain MRI"
```

---

## `ingest`

Ingest a local DICOM (`.dcm`) file into configured storage and the Neo4j
knowledge graph.

```bash
uv run gosmart-graphite ingest FILE_PATH [OPTIONS]
```

| Parameter | Short | Type | Required | Default | Description |
|:----------|:------|:-----|:---------|:--------|:------------|
| `FILE_PATH` | — | `str` (arg) | **Yes** | — | Path to local DICOM (`.dcm`) file |
| `--actor` | `-a` | `bool` | No | `false` | Process asynchronously via the Pykka `DicomIngestionActor` |

**Examples:**

```bash
uv run gosmart-graphite ingest /path/to/file.dcm
uv run gosmart-graphite ingest /path/to/file.dcm --actor
```

---

## `patients`

List patients indexed in the Neo4j knowledge graph.

```bash
uv run gosmart-graphite patients [OPTIONS]
```

| Option | Short | Type | Required | Default | Description |
|:-------|:------|:-----|:---------|:--------|:------------|
| `--limit` | `-l` | `int` | No | `50` | Maximum number of patients to return |

---

## `query`

Run an arbitrary Cypher query against Neo4j and display JSON results.

```bash
uv run gosmart-graphite query CYPHER
```

| Parameter | Type | Required | Description |
|:----------|:-----|:---------|:------------|
| `CYPHER` | `str` (arg) | **Yes** | Cypher query string to execute |

**Example:**

```bash
uv run gosmart-graphite query "MATCH (p:Patient) RETURN p.patient_id LIMIT 10"
```

See the [Cypher Query Guide](../getting-started/cypher-query-guide.md) for
common query patterns and soft-deletion semantics.

---

## `echo`

Perform a DICOM `C-ECHO` verification ping against a remote PACS / SCP.

```bash
uv run gosmart-graphite echo [OPTIONS]
```

| Option | Short | Type | Required | Default | Description |
|:-------|:------|:-----|:---------|:--------|:------------|
| `--host` | `-h` | `str` | No | `127.0.0.1` | Target SCP host |
| `--port` | `-p` | `int` | No | `11112` | Target SCP port |
| `--called-aet` | — | `str` | No | `None` | Target SCP AE Title |

**Example:**

```bash
uv run gosmart-graphite echo --called-aet REMOTE_AE --host 192.168.1.100 --port 104
```

---

## `send`

Send one or more DICOM instances to a remote AE Title using the `StoreSCUActor`.

```bash
uv run gosmart-graphite send TARGET --dest-aet DEST_AET [OPTIONS]
```

| Parameter | Short | Type | Required | Default | Description |
|:----------|:------|:-----|:---------|:--------|:------------|
| `TARGET` | — | `str` (arg) | **Yes** | — | Path to a DICOM file or directory (globs `**/*.dcm`), or a SOP Instance UID |
| `--dest-aet` | `-d` | `str` | **Yes** | — | Destination AE Title (e.g., `MDICOM`) |
| `--host` | `-h` | `str` | No | `None` | Target SCP host (resolved from Neo4j if omitted) |
| `--port` | `-p` | `int` | No | `None` | Target SCP port (resolved from Neo4j if omitted) |
| `--calling-aet` | `-a` | `str` | No | `None` | Calling AE Title |
| `--timeout` | `-t` | `float` | No | `60.0` | Timeout in seconds |

**Example:**

```bash
uv run gosmart-graphite send /path/to/dicom/ --dest-aet REMOTE_AE --host 192.168.1.100 --port 104
```

---

## `mcp`

Run the standalone Model Context Protocol (MCP) server over SSE, StreamableHTTP,
or STDIO.

```bash
uv run gosmart-graphite mcp [OPTIONS]
```

| Option | Short | Type | Required | Default | Description |
|:-------|:------|:-----|:---------|:--------|:------------|
| `--transport` | `-t` | `str` | No | `sse` | Transport mode: `sse`, `streamable-http` (aliases: `http`, `streamable`), or `stdio` |
| `--port` | `-p` | `int` | No | `8001` | Port for standalone HTTP/SSE MCP server |
| `--host` | `-h` | `str` | No | `0.0.0.0` | Host for standalone HTTP/SSE MCP server |

**Examples:**

```bash
uv run gosmart-graphite mcp --transport sse --port 8001
uv run gosmart-graphite mcp --transport streamable-http --port 8001
uv run gosmart-graphite mcp --transport stdio
```

See [MCP (AI Agents)](../mcp/index.md) for client configuration and the full
[Tool Catalog](../mcp/tools.md).
