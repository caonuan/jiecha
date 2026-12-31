"""独立运行的默认配置。只使用 jiecha 自己的数据和凭据。

出于聊天隐私保护，所有模型、向量与可选搜索客户端均固定仅访问本机回环地址，
强烈建议使用本地部署的大模型（如 llama.cpp、Ollama、vLLM），避免将私人聊天记录转发至第三方云端接口。
"""
import os
from pathlib import Path
import sys

ASSISTANT_NAME = "接茬"
SAMPLE_MEMBER = "星舟"
DEFAULT_STYLE = "像群友一样说话。闲聊简短自然，问正事先给结论，没把握时讲清楚。"
LOCK_PREFIX = "jiecha-"
CADENCE = "按提问的复杂程度决定篇幅。别替别人承诺，也别转述不相干的私事。"
HOME_ENV = "JIECHA_HOME"
HOME = Path(os.getenv(HOME_ENV, "~/.local/share/jiecha")).expanduser().absolute()
CONFIG = HOME / "config"
EVAL_ROOT = HOME / "eval"
EXAMPLE = Path(__file__).with_name("example.json")
KEY_ENV = "JIECHA_CHAT_KEY"
KEY_FILE_ENV = "JIECHA_CHAT_KEY_FILE"
KEY_FILE = CONFIG / "model.env"
REQUIRE_CHAT_KEY = False
CHAT_MODEL = os.getenv("JIECHA_CHAT_MODEL", "").strip()
FAST_MODEL = os.getenv("JIECHA_FAST_MODEL", "").strip()
FAST_KEY_ENV = "JIECHA_FAST_KEY"
VISION_MODEL = os.getenv("JIECHA_VISION_MODEL", "").strip()
EMBED_MODEL = os.getenv("JIECHA_EMBED_MODEL", "qwen3-embedding-0.6b").strip() or "qwen3-embedding-0.6b"


def _non_negative_int(name, default):
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    value = int(raw)
    if value < 0:
        raise ValueError(f"{name} 不能为负数")
    return value


EMBED_DIM = _non_negative_int("JIECHA_EMBED_DIM", 1024 if EMBED_MODEL == "qwen3-embedding-0.6b" else 0)
CHAT_EXTRA_BODY = (
    {"chat_template_kwargs": {"enable_thinking": False}}
    if os.getenv("JIECHA_DISABLE_THINKING", "").strip().lower() in ("1", "true", "yes")
    else {}
)
SEARCH_TOKEN_NAME = "JIECHA_SEARCH_TOKEN"
SEARCH_CLIENT_NAME = "jiecha"
SEARCH_FILE = CONFIG / "search.env"
QDRANT_FILE = CONFIG / "qdrant.yml"
QDRANT_KEY_ENV = "JIECHA_QDRANT_KEY"
QDRANT_COLLECTION = "/collections/jiecha_chunks"
PG_DATABASE = "jiecha"
PG_WRITER = "jiecha_writer"
PG_READER = "jiecha_reader"
PG_APP_NAME = "jiecha"
SPOOL = HOME / "spool"
SPEECH_PYTHON = os.environ.get("JIECHA_SPEECH_PYTHON", sys.executable)
SPEECH_MODEL_ENV = "JIECHA_SPEECH_MODEL"
TASKS_ENABLED = os.getenv("JIECHA_ENABLE_TASKS", "").strip().lower() in ("1", "true", "yes")
FETCH = None
EXTRA_CASES = None
TRACE_MODEL_TEXT = False
LEGACY_VIDEO_BEFORE = None
SLOT_ENDPOINT = None


def _port(name, default):
    value = int(os.getenv(name, default))
    if not 1 <= value <= 65535:
        raise ValueError(f"{name} 端口超出范围")
    return value


def _optional_port(name, fallback):
    raw = os.getenv(name, "").strip()
    return _port(name, fallback) if raw else fallback


CHAT_PORT = _port("JIECHA_CHAT_PORT", 8000)
FAST_PORT = _optional_port("JIECHA_FAST_PORT", CHAT_PORT)
EMBED_PORT = _port("JIECHA_EMBED_PORT", 8001)
SEARCH_PORT = _port("JIECHA_SEARCH_PORT", 8002)
QDRANT_PORT = _port("JIECHA_QDRANT_PORT", 6333)
if SEARCH_PORT in (CHAT_PORT, FAST_PORT, EMBED_PORT):
    raise ValueError("搜索服务端口必须与模型、向量端口分开，以免混用搜索凭据")


def text_model(mid, data):
    return (CHAT_MODEL or mid), False


def fast_model(mid, data):
    return (FAST_MODEL or mid), False


def vision_model(mid):
    return VISION_MODEL or mid


def archive_backend():
    return "sqlite"


def postgres_address():
    raise RuntimeError("未配置 PostgreSQL 桥接")


def postgres_driver():
    import psycopg
    return psycopg


def replay_cli():
    raise SystemExit("历史回放需由本地适配器提供。虚构评测请使用 python -m jiecha.eval")
