"""Pytest setup: runs before app.py is imported."""
import os

# no background thread, no real Valkey/MinIO in unit tests
os.environ["DISABLE_BACKGROUND"] = "1"
os.environ.pop("VALKEY_HOST", None)
os.environ.pop("MINIO_ENDPOINT", None)
