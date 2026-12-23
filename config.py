import json
import os
from pathlib import Path
from typing import Dict

APP_DIR = Path(__file__).resolve().parent
SETTINGS_PATH = APP_DIR / "settings.json"
ENV_PATH = APP_DIR / ".env"
MODELS_DIR = APP_DIR / ".models"
LOCAL_INDEX_DIR = APP_DIR / ".cache"

DEFAULT_VAULT_DIR = Path.home() / "BubbleVault"

# Local offline ONNX embedding model (~90MB, 512-dim, ~4ms/note on CPU)
DEFAULT_EMBED_MODEL = "BAAI/bge-small-zh-v1.5"
EMBED_DIM = 512

# Files <= 30MB are copied into Vault/assets (SHA256-deduped) so attachments never break
MAX_COPY_FILE_BYTES = 30 * 1024 * 1024
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}


def _load_dotenv() -> Dict[str, str]:
    """Lightweight .env loader (no external dependency required)."""
    env_vals: Dict[str, str] = {}
    if not ENV_PATH.exists():
        return env_vals
    try:
        for raw in ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k:
                env_vals[k] = v
    except Exception:
        pass
    return env_vals


def _env(key: str, dotenv: Dict[str, str], default: str = "") -> str:
    return (os.environ.get(key) or dotenv.get(key) or default).strip()


def load_settings() -> dict:
    dotenv = _load_dotenv()
    defaults = {
        "vault_dir": _env("BUBBLENOTE_VAULT_DIR", dotenv, str(DEFAULT_VAULT_DIR)),
        "web_host": _env("BUBBLENOTE_WEB_HOST", dotenv, "127.0.0.1"),
        "web_port": int(_env("BUBBLENOTE_WEB_PORT", dotenv, "8766") or "8766"),
        "llm_provider": _env("BUBBLENOTE_LLM_PROVIDER", dotenv, "openai_compatible"),
        "api_key": _env("BUBBLENOTE_API_KEY", dotenv) or _env("OPENAI_API_KEY", dotenv),
        "base_url": _env("BUBBLENOTE_BASE_URL", dotenv)
        or _env("OPENAI_BASE_URL", dotenv, "https://api.openai.com/v1"),
        "main_model": _env("BUBBLENOTE_MAIN_MODEL", dotenv, "gpt-4o-mini"),
        "fast_model": _env("BUBBLENOTE_FAST_MODEL", dotenv, "gpt-4o-mini"),
        "acp_executable": _env("BUBBLENOTE_ACP_CLI", dotenv, ""),
        "acp_main_thought": _env("BUBBLENOTE_ACP_MAIN_THOUGHT", dotenv, "high"),
        "acp_fast_thought": _env("BUBBLENOTE_ACP_FAST_THOUGHT", dotenv, "low"),
        "embed_model": _env("BUBBLENOTE_EMBED_MODEL", dotenv, DEFAULT_EMBED_MODEL),
        "async_speaker_lookup": True,
    }
    if SETTINGS_PATH.exists():
        try:
            data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k, v in data.items():
                    # Environment variables take precedence for API secrets if set
                    if k == "api_key" and defaults["api_key"]:
                        continue
                    if v is not None and v != "":
                        defaults[k] = v
        except Exception:
            pass
    return defaults


def save_settings(cfg: dict) -> None:
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, SETTINGS_PATH)


def get_vault_dir() -> Path:
    cfg = load_settings()
    p = Path(os.path.expanduser(str(cfg.get("vault_dir") or DEFAULT_VAULT_DIR)))
    p.mkdir(parents=True, exist_ok=True)
    return p


def get_web_url() -> str:
    cfg = load_settings()
    host = cfg.get("web_host") or "127.0.0.1"
    port = int(cfg.get("web_port") or 8766)
    return f"http://{host}:{port}"
