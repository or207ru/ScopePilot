"""ScopePilot FastAPI app."""
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()
# Print each real model call in the terminal. Read by the SDK on import, so set it first.
os.environ.setdefault("ANTHROPIC_LOG", "info")

from fastapi import FastAPI  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402

from app import business, calls  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent

app = FastAPI(title="ScopePilot")
app.include_router(business.router)
app.include_router(calls.router)

app.mount("/data", StaticFiles(directory=ROOT / "data"), name="data")
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static_files")
app.mount("/", StaticFiles(directory=ROOT / "static", html=True), name="static")
