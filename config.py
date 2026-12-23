from dataclasses import dataclass
from pathlib import Path
import os

from dotenv import load_dotenv


# Cargar automáticamente el archivo .env ubicado en la raíz del proyecto
load_dotenv(Path(__file__).resolve().parent / ".env")


@dataclass(frozen=True)
class Settings:
    fmtrack_base_url: str
    fmtrack_api_key: str
    fmtrack_api_key_inter: str
    luca_base_url: str
    luca_api_key: str
    luca_login_cookie: str
    luca_gps_concurrency: int


settings = Settings(
    fmtrack_base_url=os.getenv("FMTRACK_BASE_URL", "").rstrip("/"),
    fmtrack_api_key=os.getenv("FMTRACK_API_KEY", ""),
    fmtrack_api_key_inter=os.getenv("FMTRACK_API_KEY_INTER", ""),
    luca_base_url=os.getenv("LUCA_BASE_URL", "").rstrip("/"),
    luca_api_key=os.getenv("LUCA_API_KEY", ""),
    # Cookie de sesión de LUCA ("nombre=valor"): LUCA_Backend la reenvía al
    # NAS, que la exige para /reportes_nas/* (sin ella responde 401).
    luca_login_cookie=os.getenv("LUCA_LOGIN_COOKIE", "").strip(),
    luca_gps_concurrency=int(os.getenv("LUCA_GPS_CONCURRENCY", "2")),
)