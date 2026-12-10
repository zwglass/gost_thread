"""Environment-driven ASGI entry point for direct Uvicorn deployments."""

from gost_thread.http_api.app import create_app

app = create_app()
