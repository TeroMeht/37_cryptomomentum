from pathlib import Path
from pydantic_settings import BaseSettings
import os

class Settings(BaseSettings):

    # --- OKX API ---
    OKX_API_KEY: str
    OKX_SECRET_KEY: str
    OKX_PASSPHRASE: str
    OKX_FLAG: str # 1 = demo trading (simulated funds), 0 = live
    OKX_BASE_URL: str

    # --- Execution ---
    INST_ID: str
    EQUITY: float       # initial equity for the strategy
    RUN_DELAY_S: int           # wait after a 4h close before acting

    TIMEZONE: str

    class Config:
        ENV_REPO = Path(os.getenv(
            "ENV_REPO",
            "C:/codebase/env-repo" if os.name == "nt" else "/home/tero/etc/env-repo"
        ))

        env_file = ENV_REPO / "37_cryptomomentum.env"
        env_file_encoding = "utf-8"
        case_sensitive = True


settings = Settings()
