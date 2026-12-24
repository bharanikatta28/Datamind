import os

from dotenv import load_dotenv

from llm_provider import build_llm

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

GEMINI_MODEL = os.getenv(
    "GEMINI_MODEL",
    "gemini-3.5-flash-lite"
)

if not DATABASE_URL:
    raise ValueError("DATABASE_URL is missing")

for _name in ("DATABASE_URL", "READ_ONLY_DATABASE_URL", "WRITE_DATABASE_URL"):
    _url = (os.getenv(_name) or "").strip()
    if _url and not _url.lower().startswith(("postgresql://", "postgresql+")):
        raise ValueError(
            f"{_name} must be a PostgreSQL URL (postgresql+psycopg://...). "
            "DataMind supports PostgreSQL only."
        )

llm = build_llm(os.environ)