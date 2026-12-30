from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import uvicorn

from dicorina.__main__ import main
from dicorina.app import create_app
from dicorina.config import load_config


def test_console_entrypoint_pins_httptools_and_uvloop(monkeypatch) -> None:
    """uvicorn's "auto" falls back to h11/asyncio as soon as either wheel is
    missing, and the only symptom would be a slower DICOMweb path."""
    run = MagicMock()
    cfg = SimpleNamespace(http=SimpleNamespace(bind_host="127.0.0.1", bind_port=8000), logging=None)
    monkeypatch.setenv("DICORINA_CONFIG", "unused.toml")
    monkeypatch.setattr(uvicorn, "run", run)
    monkeypatch.setattr("dicorina.__main__.load_config", lambda _: cfg)
    monkeypatch.setattr("dicorina.__main__.configure_logging", lambda _: None)

    main()

    assert run.call_args.args == ("dicorina.asgi:app",)
    assert run.call_args.kwargs["loop"] == "uvloop"
    assert run.call_args.kwargs["http"] == "httptools"


@pytest.mark.asyncio
async def test_snapshot_reports_the_executor_from_startup(app_client, caplog) -> None:
    """uvloop keeps its lazily built default executor out of reach of Python
    introspection; the lifespan installs one so ``executor=`` is never ``none``."""
    _, ctx = app_client
    with caplog.at_level(logging.INFO, logger="dicorina.stats"):
        ctx["app"].state.snapshot.log_once()

    assert "executor=0/" in caplog.text


@pytest.mark.asyncio
async def test_app_boots_from_example_config(tmp_path, fake_pacs, free_port) -> None:
    """The shipped example config validates and the app's lifespan starts cleanly."""
    import httpx

    scp_port = free_port()
    scp_port2 = free_port()
    cfg_text = f"""
[pacs]
host = "127.0.0.1"
port = {fake_pacs.port}
aet = "{fake_pacs.aet}"

[pool]

[[pool.members]]
aet = "DICORINA1"
port = {scp_port}

[[pool.members]]
aet = "DICORINA2"
port = {scp_port2}

[scp]
bind_ip = "127.0.0.1"

[dimse]
listen_ip = "127.0.0.1"
listen_port = {free_port()}

[http]
bind_host = "127.0.0.1"
bind_port = {free_port()}

[cache]
dir = "{tmp_path / "cache"}"

[healthcheck]
interval_seconds = 9999.0
"""
    cfg_file = tmp_path / "dicorina.toml"
    cfg_file.write_text(cfg_text, encoding="utf-8")

    app = create_app(load_config(cfg_file))
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://t") as c,
    ):
        assert (await c.get("/health")).status_code == 200
        assert app.state.dimse.is_running
        assert [m.aet for m in app.state.config.pool.members] == ["DICORINA1", "DICORINA2"]
        assert app.state.pool.aets == ["DICORINA1", "DICORINA2"]
