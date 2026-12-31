"""Make text from outside (web pages, the AI, OpenRouter) safe to print or log."""


def make_printable_line(text: str) -> str:
    """One line of printable characters, so the text can't fake output or drive a terminal."""
    return "".join(filter(str.isprintable, " ".join(text.split())))
