import json
from pathlib import Path

_I18N_DIR = Path(__file__).parent
_CATALOGS: dict[str, dict] = {}


def _load(lang: str) -> dict:
    if lang not in _CATALOGS:
        path = _I18N_DIR / f"{lang}.json"
        if not path.exists():
            path = _I18N_DIR / "en.json"
        _CATALOGS[lang] = json.loads(path.read_text(encoding="utf-8"))
    return _CATALOGS[lang]


def t(key: str, lang: str = "en", **kwargs) -> str:
    """Lookup a dot-separated i18n key and format placeholders."""
    data = _load(lang if lang in ("en", "fa") else "en")
    node: object = data
    for part in key.split("."):
        if isinstance(node, dict) and part in node:
            node = node[part]
        else:
            return key
    text = str(node)
    return text.format(**kwargs) if kwargs else text
