# `admin` Module CLI

Out-of-band disaster recovery and administrative utility defined in
[`src/gosmart_graphite/cli/admin.py`](https://github.com/gosmart-health/gosmart-graphite/blob/main/src/gosmart_graphite/cli/admin.py).

Invoke directly via Python module syntax (not mounted under `gosmart-graphite`):

```bash
uv run python -m gosmart_graphite.cli.admin <subcommand> [OPTIONS]
```

!!! caution "Host-Level Access Control"
    Host-level access (shell, `.env` files, raw Neo4j ports) grants
    out-of-band administrative power. Restrict it to infrastructure
    administrators.

For containerized recovery using `GOSMART_GS_FORCE_ADMIN_PASSWORD_RESET` and
superuser bootstrapping details, see
[Bootstrapping & Administration](../configuration/administration.md).

---

## `list-admins`

List all users possessing the `PLATFORM_ADMIN` system role (including inactive
accounts).

```bash
uv run python -m gosmart_graphite.cli.admin list-admins
```

Takes no arguments or options.

---

## `reset-password`

Reset password for an existing user out-of-band. Password must be at least 8
characters long.

```bash
uv run python -m gosmart_graphite.cli.admin reset-password --email EMAIL_OR_ID [OPTIONS]
```

| Option | Short | Type | Required | Default | Description |
|:-------|:------|:-----|:---------|:--------|:------------|
| `--email` | `-e` | `str` | **Yes** | — | User primary email or User ID |
| `--password` | `-p` | `str` | No | `None` | New plaintext password (prompts interactively with confirmation if omitted) |
| `--acted-by` | — | `str` | No | `cli:admin` | Audit actor identifier |

**Example:**

```bash
uv run python -m gosmart_graphite.cli.admin reset-password --email admin@gosmart.health
```

---

## `create-admin`

Create a new `PLATFORM_ADMIN` user and affiliate it with the Catch-All group
with the `Admin` group role. Password must be at least 8 characters long.

```bash
uv run python -m gosmart_graphite.cli.admin create-admin --username USERNAME --email EMAIL [OPTIONS]
```

| Option | Short | Type | Required | Default | Description |
|:-------|:------|:-----|:---------|:--------|:------------|
| `--username` | `-u` | `str` | **Yes** | — | Unique username |
| `--email` | `-e` | `str` | **Yes** | — | Primary email address |
| `--password` | `-p` | `str` | No | `None` | Password (prompts interactively with confirmation if omitted) |
| `--display-name` | `-d` | `str` | No | `None` (defaults to `username`) | Display name |
| `--acted-by` | — | `str` | No | `cli:admin` | Audit actor identifier |

**Example:**

```bash
uv run python -m gosmart_graphite.cli.admin create-admin \
    --username emergency_admin \
    --email emergency@gosmart.health
```

---

## `create-api-key`

Generate a scoped API key for a user out-of-band. The raw key is printed once to
stdout and cannot be retrieved again.

```bash
uv run python -m gosmart_graphite.cli.admin create-api-key --email EMAIL_OR_ID [OPTIONS]
```

| Option | Short | Type | Required | Default | Description |
|:-------|:------|:-----|:---------|:--------|:------------|
| `--email` | `-e` | `str` | **Yes** | — | User primary email or User ID |
| `--name` | `-n` | `str` | No | `CLI Operator Key` | Name/description for the API key |
| `--scopes` | `-s` | `str` | No | `*` | Comma-separated scopes |
| `--expires-days` | — | `int` | No | `None` (never) | Expiration in days from now |
| `--acted-by` | — | `str` | No | `cli:admin` | Audit actor identifier |

**Example:**

```bash
uv run python -m gosmart_graphite.cli.admin create-api-key \
    --email admin@gosmart.health \
    --name "AntiGravity Agent Key" \
    --scopes "mcp:full,graph:read" \
    --expires-days 90
```
