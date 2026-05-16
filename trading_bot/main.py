from __future__ import annotations

import asyncio
import os

from dotenv import load_dotenv

load_dotenv()

DEFAULT_DASHBOARD_HOST = "0.0.0.0"
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
DEFAULT_DASHBOARD_USERNAME = "admin"
DEFAULT_DASHBOARD_PASSWORD = "admin"


def _prepare_dashboard_access(host: str) -> None:
    os.environ.setdefault("DASHBOARD_HOST", host)
    os.environ.setdefault("DASHBOARD_USERNAME", DEFAULT_DASHBOARD_USERNAME)
    if host.strip().lower() not in _LOCAL_HOSTS:
        os.environ.setdefault("DASHBOARD_PASSWORD", DEFAULT_DASHBOARD_PASSWORD)


async def main() -> None:
    import uvicorn
    from web.dashboard import create_app

    host = os.environ.get("DASHBOARD_HOST", DEFAULT_DASHBOARD_HOST)
    port = int(os.environ.get("DASHBOARD_PORT", "8000"))
    _prepare_dashboard_access(host)
    app = create_app()
    server = uvicorn.Server(uvicorn.Config(
        app, host=host, port=port, log_level="info"
    ))
    print(f"\n✅ Interface disponible sur http://{host}:{port}")
    if host.strip().lower() not in _LOCAL_HOSTS:
        print(f"   Depuis une autre machine : http://IP_DU_SERVEUR:{port}")
        print(f"   Login : {os.environ['DASHBOARD_USERNAME']}")
        print(f"   Mot de passe : {os.environ.get('DASHBOARD_PASSWORD', DEFAULT_DASHBOARD_PASSWORD)}")
    print()
    await server.serve()


if __name__ == "__main__":
    asyncio.run(main())
