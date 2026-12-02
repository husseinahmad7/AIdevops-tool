# Repository work

The supported CLI/host runner lives in `src/aidevops`; the original FastAPI
microservices are an optional legacy demonstration, not deployment authorities.

Use `uv sync --extra dev --extra mcp`, `uv run pytest tests/core`, and
`uv run ruff check src tests/core tests/integration` for core development.
The executable fixture is `examples/full-stack`.

Docker integration tests require a deliberately disposable real Docker host.
Podman packaging and simulated-runtime tests do not prove Docker, systemd,
reboot, TLS, or off-host restoration behavior. Keep those evidence types explicit.

Never fix an operational failure by reporting generated or synthetic success.
Keep approval at the host boundary and keep runtime secret values out of artifacts.
