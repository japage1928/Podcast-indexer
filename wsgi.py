"""WSGI entry point: `gunicorn wsgi:app`."""

from podhunter.web import create_app

app = create_app()
