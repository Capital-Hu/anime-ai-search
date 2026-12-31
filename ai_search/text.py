import json
import re

_PUNCT = re.compile(r"[\s\W_]+", re.UNICODE)
_SEASON = re.compile(r"第[一二三四五六七八九十\d]+[季部期]")


def norm(title: str) -> str:
    """比较标题用：忽略大小写、标点、空格和「第N季」。"""
    raw = title or ""
    return _PUNCT.sub("", _SEASON.sub("", raw)).lower() or _PUNCT.sub("", raw).lower()


def norm_full(title: str) -> str:
    """同上，但保留季数，用来区分「第一季」和「第二季」。"""
    return _PUNCT.sub("", title or "").lower()


def parse_json(text: str, kind: type):
    """容忍 ```json 包裹和前后杂字；类型不符则抛 ValueError。"""
    left, right = ("{", "}") if kind is dict else ("[", "]")
    start, end = text.find(left), text.rfind(right)
    if start < 0 or end < start:
        raise ValueError("no json")
    value = json.loads(text[start : end + 1])
    if not isinstance(value, kind):
        raise ValueError("wrong json type")
    return value
