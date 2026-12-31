"""配置、词表、prompt 都按文件修改时间热加载。"""
import os
from pathlib import Path

import yaml
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
_cache: dict[Path, tuple[float, object]] = {}


def _load(path: Path, parse):
    mtime = path.stat().st_mtime
    hit = _cache.get(path)
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        value = parse(path.read_text(encoding="utf-8"))
    except yaml.YAMLError:
        if hit:  # 改坏了就继续用上一份
            return hit[1]
        raise
    _cache[path] = (mtime, value)
    return value


def cfg() -> dict:
    return _load(ROOT / "config.yaml", yaml.safe_load)


def lexicon() -> dict[str, list[str]]:
    return _load(ROOT / "lexicon.yaml", yaml.safe_load)


def prompt(name: str) -> str:
    return _load(ROOT / "prompts" / f"{name}.md", str.strip)


def secret(name: str) -> str:
    if os.environ.get(name):
        return os.environ[name]
    env = dotenv_values(ROOT / ".env")
    if env.get(name):
        return env[name]
    if env.get("LLM_ENV_FILE"):
        value = dotenv_values((ROOT / env["LLM_ENV_FILE"]).resolve()).get(name)
        if value:
            return value
    raise RuntimeError(f"缺少 {name}，请在 .env 里配置")
