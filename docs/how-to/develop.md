# Develop Lectern

Run Lectern from source with hot reload, and check a change before you propose it.

## With Docker or Podman

```bash
docker compose -f docker-compose.dev.yml up
```

- Backend: <http://localhost:8000> (health at `/api/health`)
- Web UI (Vite, proxies `/api` and `/ws`): <http://localhost:5173>

## Without containers

Backend, with Python 3.11 or later:

```bash
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
LECTERN_DATA=./data uvicorn lectern.main:app --reload
```

Web UI, in a second terminal, with Node 24:

```bash
cd frontend
npm install
npm run dev                    # http://localhost:5173
```

## Stop the development server

Press Ctrl+C **once** and wait: running Minecraft servers are stopped gracefully, as in the container. A
second Ctrl+C skips that. [Shutdown with Lectern](../explanation/server-processes.md#shutdown-with-lectern)
explains this, and what happens when the terminal closes.

## Check a change

| Where | Command | Checks |
|---|---|---|
| `backend/` | `ruff check .` | lint |
| `backend/` | `python -m pytest -q` | unit tests |
| `frontend/` | `npm run lint` | types |
| `frontend/` | `npm test` | unit tests |
| `frontend/` | `npm run build` | types and production build |
| `frontend/` | `npm run test:e2e` | browser tests against a real backend; needs `backend/.venv` |
| `frontend/` | `npm run test:e2e:full` | the same, plus a real Java download and server install |

The browser tests use ports 8010 and 5174 and keep their data in `.e2e-data/`, so a running development
stack is not touched. The full tier also needs port 25565 free.

## Test the production image

```bash
scripts/container-smoke.sh --build lectern:smoke
```

The script builds the image, then starts real containers with a unique name prefix and checks the default
start, the upgrade from a root-owned named volume and bind mount, a second start, links pointing outside,
an interrupted handover, the refusals, `user:`, the health check, and that `docker stop` exits 0. It removes
what it created. It uses `docker`; set `CONTAINER_ENGINE=podman` for Podman. CI runs it on pull requests.

The structure of the code is described in [Architecture](../explanation/architecture.md).
