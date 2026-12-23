"""Read-only HTTP JSON API for the Gochujang Observatory.

The API is an independent service: it reads the canonical SQLite database and
the harness status exports, never writes, and never talks to the model server.
"""

from __future__ import annotations

API_VERSION = "v1"
API_RELEASE = "0.1.0"
