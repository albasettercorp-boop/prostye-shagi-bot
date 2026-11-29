"""Собирает витрину, оферту и политику (public/*.html) из черновиков в этой папке.
Запуск: python3 build_public.py /путь/к/public
"""
import pathlib
import re
import sys

import markdown

HERE = pathlib.Path(__file__).parent
OUT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "public")
OUT.mkdir(parents=True, exist_ok=True)

CSS = """body{font-family:Inter,Arial,sans-serif;max-width:760px;margin:0 auto;padding:24px 18px 60px;color:#1f2a24;line-height:1.55;background:#fbfaf7}
h1{color:#2f6b4f;margin-bottom:4px}h2,h3{color:#2f6b4f}a{color:#c8693a}hr{border:none;border-top:1px solid #e3ddd2;margin:28px 0}
li{margin:4px 0}"""


def page(title: str, md: str) -> str:
    md = re.sub(r"([^\n])\n(- |\d+\. )", r"\1\n\n\2", md)  # пустая строка перед списком
    html = markdown.markdown(md, extensions=["extra", "sane_lists", "nl2br"])
    return (f'<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title>'
            f"<style>{CSS}</style></head><body>{html}</body></html>")


def clean_legal(t: str) -> str:
    t = re.sub(r"^>.*\n", "", t, flags=re.M)
    t = re.sub(r"^# ⚠.*\n", "", t, flags=re.M)
    t = re.sub(r"\s*\[ЮРИСТУ:[^\]]*\]", "", t)
    t = re.sub(r"\s*\[Если на Сайте[^\]]*\]", "", t)
    rep = {"[дата]": "29.11.2026", "[24 часов]": "24 часов", "[14]": "14", "[3]": "3", "[5 лет]": "5 лет",
           "[1 год]": "1 год", "[@prostye_shagi_bot]": "@prostye_shagi_bot", " или командой [/stop]": "",
           "[ООО «ФёрстВДС» — уточнить юрлицо]": "FirstVDS", "ИНН: [...]": "ИНН: 263219557433",
           ", [Telegram]": "", " или в [Telegram]": "", ", Telegram: [...]": ""}
    for a, b in rep.items():
        t = t.replace(a, b)
    return re.sub(r"^- Telegram поддержки: \[\.\.\.\]\n", "", t, flags=re.M)


def showcase() -> str:
    sc = (HERE / "showcase.md").read_text()
    body = sc.split("## ТЕКСТ СТРАНИЦЫ", 1)[1].split("## Технические заметки", 1)[0]
    body = body.replace(
        "[Если курс продаётся по предзаказу: «Вечер 1 приходит сразу после оплаты, вечера 2–5 — [дата]».]",
        "Сейчас курс продаётся по предзаказу: вечер 1 приходит сразу после оплаты, вечера 2–5 — по мере выхода, в тот же чат.")
    body = body.replace("[990] ₽", "990 ₽").replace("[1 990] ₽", "1 990 ₽").replace("[1 090] ₽", "1 190 ₽")
    body = re.sub(r"Планер, чтобы цели на 2027 год не «слились» к середине января: \[[^\]]*\]\.",
                  "Планер, чтобы цели на 2027 год не «слились» к середине января: самотест «почему я сливаюсь», "
                  "1–3 цели вместо длинного списка, план первых 14 дней, как вернуться за 1 день после срыва, "
                  "трекер на 12 недель. Печатается на A4, на планшете работает кликабельное оглавление.", body)
    body = re.sub(r"\*\*3\. «Слоги без слёз».*?start=slogi\)\n", "", body, flags=re.S)  # тренажёр — когда будет готов
    body = re.sub(r"^- Тренажёр «Слоги без слёз» \+ курс.*\n", "", body, flags=re.M)
    body = re.sub(r"^- Telegram поддержки: \[@\.\.\.\]\n", "", body, flags=re.M)
    body = re.sub(r"^Отвечаем \[[^\]]*\]\.\n", "", body, flags=re.M)
    return body


pages = {
    "index.html": ("Простые шаги — цифровые материалы в PDF", showcase()),
    "offer.html": ("Публичная оферта — Простые шаги", clean_legal((HERE / "offer_draft.md").read_text())),
    "privacy.html": ("Политика обработки персональных данных — Простые шаги",
                     clean_legal((HERE / "privacy_draft.md").read_text())),
}
for name, (title, md) in pages.items():
    left = re.findall(r"\[[^\]]*\](?!\()", md)
    if left:
        print(f"[!] {name}: остались заглушки {left}")
    (OUT / name).write_text(page(title, md))
    print("ok", name)
