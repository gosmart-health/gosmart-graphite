# Docker Support & Release Guide

All Docker build files, compose definitions, and release scripts live in `./docker/`.

Target Docker Hub repository:
- `imanabu/gosmart-graphite` (`docker push imanabu/gosmart-graphite:<tagname>`)
- Target platforms: `linux/amd64`, `linux/arm64`

## Quick Start (Local Build & Run)

### 1. Build for your local architecture

**Windows 11 (PowerShell 7):**

```powershell
./docker/release.ps1 -Load
```

**Linux / macOS (Bash):**

```bash
./docker/release.sh --load
```

### 2. Run with Docker or Docker Compose

Run the full stack (**GRAPHITE + Neo4j**) using Docker Compose from the repository root:

```bash
docker compose -f docker/docker-compose.yml up -d --build
```

Or run the standalone container against an external Neo4j instance:

```bash
docker run --rm -p 8086:8086 -p 11112:11112 \
  -e GOSMART_GS_DB_CONNECTION_URI=bolt://host.docker.internal:7687 \
  -e GOSMART_GS_DB_PASSWORD=your_password \
  imanabu/gosmart-graphite:0.1.0
```

Verify the service health endpoint:

```bash
curl http://127.0.0.1:8086/api/v1/health
```

## Multi-Arch Build & Manual Release to Docker Hub

### Dry run (preview tags and `docker buildx` command)

```powershell
# PowerShell 7 (Windows 11)
./docker/release.ps1 -DryRun -Push -Latest
```

```bash
# Bash (Linux / macOS)
./docker/release.sh --dry-run --push --latest
```

### Multi-arch build only (verifies both `linux/amd64` and `linux/arm64` without pushing)

```powershell
# PowerShell 7 (Windows 11)
./docker/release.ps1
```

```bash
# Bash (Linux / macOS)
./docker/release.sh
```

### Publish to Docker Hub

Log in interactively (`docker login`) or set `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN`, then run:

```powershell
# PowerShell 7 (Windows 11)
./docker/release.ps1 -Push -Latest
./docker/release.ps1 -Push -Tag 0.1.0 -Latest
```

```bash
# Bash (Linux / macOS)
./docker/release.sh --push --latest
./docker/release.sh --push --tag 0.1.0 --latest
```

## CI/CD Integration

The GitHub Actions workflow [`.github/workflows/docker-release.yml`](../.github/workflows/docker-release.yml) calls `./docker/release.sh`:
- **Pull requests to `main`**: Runs multi-arch (`linux/amd64,linux/arm64`) **build-only** validation (does not push).
- **Pushes to `main` / `v*` tags**: Runs build-only by default (no auto-push). To enable automatic Docker Hub publishing, configure repository secrets `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` and set repository variable `DOCKERHUB_AUTO_RELEASE=true`.
- **Manual trigger (`workflow_dispatch`)**: Allows triggering a build or `--push` directly from the GitHub Actions UI.
