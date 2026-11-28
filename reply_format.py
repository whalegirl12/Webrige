"""Turn conversational replies into separate WeChat text messages."""

import re

MAX_BUBBLES = 8
_BOUNDARY = re.compile(r'(?:[。！？!?]+|[；;]+|…{2,}|\.(?=\s|$))["”’」』）)\]】]*|\n+')
_PROTECTED = re.compile(
    r'https?://[^\s。！？；…<>"）】]+|'
    r'\b(?:[A-Za-z]\.){2,}|\b(?:Dr|Mr|Mrs|Ms|Prof|e\.g|i\.e)\.(?=\s)|'
    r'\[[^\]\n]+\]\([^\s)]+\)|'
    r'(?<!`)`[^`\n]+`'
)


def _sentences(text):
    protected = iter(_PROTECTED.finditer(text))
    token = next(protected, None)
    start = 0
    for match in _BOUNDARY.finditer(text):
        while token and token.end() <= match.start():
            token = next(protected, None)
        if token and token.start() <= match.start() < token.end():
            # Keep the URL or inline code, including its internal punctuation.
            ends_url = token.group().startswith(('https://', 'http://')) and match.end() == token.end()
            if not ends_url:
                continue
        end = match.end()
        part = text[start:end].strip()
        if part:
            yield part
        start = end
    if tail := text[start:].strip():
        yield tail


def wechat_bubbles(text):
    """Split short prose while keeping code blocks and ordered results readable."""
    text = text.strip().replace('\r\n', '\n').replace('\r', '\n')
    if not text:
        return []
    if '```' in text or re.search(r'(?m)^\s*(?:#{1,6}\s|\|.+\||[-*+]\s|\d+[.)]\s)', text):
        return [text]
    chunks = list(_sentences(text))
    bubbles = []
    for part in chunks:
        # A sentence-wide closing emoji belongs with its text, not in a bubble of its own.
        if bubbles and not re.search(r'\w', part):
            bubbles[-1] += ' ' + part
        else:
            bubbles.append(part)
    if len(bubbles) > MAX_BUBBLES:
        bubbles[MAX_BUBBLES - 1:] = [' '.join(bubbles[MAX_BUBBLES - 1:])]
    return bubbles
