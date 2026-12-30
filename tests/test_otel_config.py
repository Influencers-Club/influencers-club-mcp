import os
import subprocess
import sys

import pytest

# A stand-in for the internal ic_otel package, which CI for this public repo cannot install.
FAKE = (
    "import sys, types\n"
    "calls = []\n"
    "pkg = types.ModuleType('ic_otel')\n"
    "pkg.starlette = types.ModuleType('ic_otel.starlette')\n"
    "pkg.starlette.instrument_app = lambda app, **kw: calls.append(app)\n"
    "sys.modules.update({'ic_otel': pkg, 'ic_otel.starlette': pkg.starlette})\n"
)
MISSING = "import sys\nsys.modules['ic_otel'] = None\ncalls = []\n"
START = (
    "import importlib.metadata as m\n"
    "m.version = lambda _name: '1.2.3'\n"
    "from influencers_club_mcp import server\n"
    "app = server.mcp.streamable_http_app() if server.HTTP_MODE else None\n"
    "print(calls == [app])"
)


@pytest.mark.parametrize(
    "package, transport, endpoint, instrumented",
    [
        (FAKE, "http", "http://collector.invalid", True),
        (FAKE, "http", "", False),
        (FAKE, "stdio", "http://collector.invalid", False),
        (MISSING, "http", "http://collector.invalid", False),
    ],
)
def test_only_a_configured_hosted_server_sends_telemetry(package, transport, endpoint, instrumented):
    # A fresh process: the transport is read once, when server.py is imported.
    env = {**os.environ, "MCP_TRANSPORT": transport, "OTEL_EXPORTER_OTLP_ENDPOINT": endpoint, "SENTRY_DSN": ""}
    result = subprocess.run(
        [sys.executable, "-c", package + START], env=env, capture_output=True, text=True, timeout=60
    )
    assert result.stdout.strip() == str(instrumented), result.stderr
    assert ("telemetry is off" in result.stderr) == (package is MISSING)
