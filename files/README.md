# Файлы продуктов

Сейчас здесь PDF-заглушки (создаёт `python tools/make_placeholders.py`).
Готовые PDF кладутся **по тем же путям**, что указаны в `products.yaml` (поле `file`), с заменой заглушки.
Имя, которое увидит покупатель в Telegram, задаётся полем `filename`, а не именем файла на диске.

| Продукт | Лид-магнит (бесплатно) | Платный файл |
|---|---|---|
| mama | files/mama/lead_pervyj_shag_10_minut.pdf | files/mama/paid_kurs_5_vecherov.pdf |
| plan2027 | files/plan2027/lead_planer_2027.pdf | files/plan2027/paid_planer_2027.pdf |
| slogi | files/slogi/lead_slogi_probnye.pdf | files/slogi/paid_slogi_trenazher.pdf |

Ограничение Telegram: бот отправляет файлы до 50 МБ.
После замены файла на сервере перезапуск не нужен: бот увидит новый размер или дату и загрузит файл заново.
