# Файлы продуктов

Сейчас здесь PDF-заглушки (создаёт `python tools/make_placeholders.py`).
Готовые PDF кладутся **по тем же путям**, что указаны в `products.yaml` (поле `file`), с заменой заглушки.
Имя, которое увидит покупатель в Telegram, задаётся полем `filename`, а не именем файла на диске.

| Продукт | Лид-магнит (бесплатно) | Платный файл |
|---|---|---|
| mama | files/mama/lead_besplatnye_prompty.pdf (+ видео-урок files/mama/urok_mini_produkt.mp4, до 50 МБ, кладётся руками) | files/mama/paid_gid_20_formatov.pdf |
| plan2027 | files/plan2027/lead_planer_2027.pdf | files/plan2027/paid_planer_2027.pdf |
| slogi | files/slogi/lead_slogi_hodilka.pdf | files/slogi/paid_slogi_trenazher.pdf |

Ограничение Telegram: бот отправляет файлы до 50 МБ.
После замены файла на сервере перезапуск не нужен: бот увидит новый размер или дату и загрузит файл заново.
