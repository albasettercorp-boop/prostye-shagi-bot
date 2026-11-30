"""Проверки ограничений Telegram для текстов бота (общие для тестов).

https://core.telegram.org/bots/api#html-style — разрешённые теги;
https://core.telegram.org/bots/api#sendmessage — текст 1-4096 знаков после разбора разметки;
https://core.telegram.org/bots/api#sendphoto — подпись 0-1024 знака после разбора разметки;
https://core.telegram.org/bots/api#inlinekeyboardbutton — callback_data 1-64 байта.
"""
from __future__ import annotations

import html
import re

TG_MAX_TEXT, TG_MAX_CAPTION, TG_MAX_CALLBACK = 4096, 1024, 64

TG_TAGS = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "span", "tg-spoiler", "a",
           "tg-emoji", "code", "pre", "blockquote"}


def tg_html_errors(text: str) -> list[str]:
    errs: list[str] = []
    for m in re.finditer(r"&", text):
        if not re.match(r"&(lt|gt|amp|quot|#\d+|#x[0-9a-fA-F]+);", text[m.start():]):
            errs.append(f"неэкранированный & в «…{text[max(0, m.start() - 10):m.start() + 10]}…»")
    stack: list[str] = []
    rest = []
    pos = 0
    for m in re.finditer(r"<[^<>]*>", text):
        rest.append(text[pos:m.start()])
        pos = m.end()
        mm = re.fullmatch(r'<(/?)([a-z-]+)((?:\s+[a-z-]+="[^"]*")*)\s*>', m.group(0))
        if not mm:
            errs.append(f"непонятный тег {m.group(0)!r}")
            continue
        closing, name, attrs = mm.groups()
        if name not in TG_TAGS:
            errs.append(f"тег <{name}> Telegram не поддерживает")
        if closing:
            if not stack or stack[-1] != name:
                errs.append(f"незакрытый/лишний </{name}>")
            else:
                stack.pop()
        else:
            if name == "a":
                href = re.search(r'href="([^"]*)"', attrs or "")
                if not href or not re.match(r"https?://\S+$", href.group(1)):
                    errs.append(f"ссылка без нормального href: {m.group(0)!r}")
            stack.append(name)
    rest.append(text[pos:])
    if stack:
        errs.append(f"незакрытые теги: {stack}")
    plain = "".join(rest)
    if "<" in plain or ">" in plain:
        errs.append("неэкранированный < или > в тексте")
    return errs


def visible(text: str) -> str:
    return html.unescape(re.sub(r"<[^<>]*>", "", text or ""))


def utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2
