# `configure` Subcommands

Runtime configuration commands persisted in Neo4j, defined in
[`src/gosmart_graphite/cli/configure.py`](https://github.com/gosmart-health/gosmart-graphite/blob/main/src/gosmart_graphite/cli/configure.py).

Each subcommand accepts a **single JSON object** (JSON arrays and scalar values
are rejected). On a fresh database where the default group (`GoSmart Health`)
does not yet exist, the CLI automatically initializes schema constraints and
bootstraps the default `(:System)` and `(:Group)` nodes before saving.

---

## Shared Options

All three `configure` subcommands share the same options:

| Option | Short | Type | Required | Default | Description |
|:-------|:------|:-----|:---------|:--------|:------------|
| `--file` | `-f` | `Path` | **Yes** | — | Path to a JSON file containing a single configuration object |
| `--assign` | `-a` | `str` | No | `GoSmart Health` | Target Group ID, name, or code to associate with the configuration |
| `--acted-by` | — | `str` | No | `cli:configure` | Audit actor identifier recorded on the Neo4j node/relationship |
| `--test-id` | — | `str` | No | `None` | Optional ephemeral test identifier |

---

## `configure llm-config`

Register or overwrite a purpose-tagged `(:LLM_Config)` node from a JSON file and
assign it to a Group.

```bash
uv run gosmart-graphite configure llm-config --file PATH [OPTIONS]
```

**Examples:**

```bash
uv run gosmart-graphite configure llm-config --file devop-scripts/llm_config.template.json
uv run gosmart-graphite configure llm-config --file /path/to/llm_config.json --assign "GoSmart Health"
```

See [LLM Configurations](../configuration/llm-configurations.md) for JSON fields
and tag semantics.

---

## `configure dicom-config`

Register a `(:DICOMConfiguration)` node from a JSON file and assign it to a
Group.

```bash
uv run gosmart-graphite configure dicom-config --file PATH [OPTIONS]
```

**Examples:**

```bash
uv run gosmart-graphite configure dicom-config --file devop-scripts/dicom_config.template.json
uv run gosmart-graphite configure dicom-config --file /path/to/my_dicom_config.json --assign <group_id>
```

See [DICOM Configurations](../configuration/dicom-configurations.md) for JSON
fields and SCP/SCU role definitions.

---

## `configure fhir-config`

Register a `(:FHIRConfiguration)` node from a JSON file and assign it to a
Group.

```bash
uv run gosmart-graphite configure fhir-config --file PATH [OPTIONS]
```

**Examples:**

```bash
uv run gosmart-graphite configure fhir-config --file devop-scripts/fhir_config.template.json
uv run gosmart-graphite configure fhir-config --file /path/to/my_fhir_config.json --assign <group_id>
```

See [FHIR Configuration](../configuration/fhir-configuration.md) for JSON fields
and polling settings.
