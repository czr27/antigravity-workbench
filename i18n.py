from contextvars import ContextVar, Token

_LANG_VAR: ContextVar[str] = ContextVar("agwb_lang", default="zh")


def get_lang() -> str:
    val = _LANG_VAR.get()
    return "en" if val == "en" else "zh"


def set_lang(lang: str) -> Token:
    normalized = "en" if str(lang or "").strip().lower().startswith("en") else "zh"
    return _LANG_VAR.set(normalized)


def reset_lang(token: Token) -> None:
    _LANG_VAR.reset(token)


def tr(zh: str, en: str) -> str:
    return en if get_lang() == "en" else zh
