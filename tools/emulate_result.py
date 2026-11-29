"""Эмуляция уведомления Robokassa на ResultURL для запущенного бота.

Берёт заказ из базы бота, подписывает уведомление паролем №2 (тестовым, если
заказ создан в тестовом режиме) и отправляет его на ResultURL — ровно так, как это
делает Robokassa. Нужен для проверки выдачи файла без реальной оплаты.

Примеры (из папки проекта, с заполненным .env):
  # создать заказ, как будто человек нажал «Оплатить» (печатает ссылку Robokassa)
  python tools/emulate_result.py --create --tg 123456789 --product mama
  # «оплатить» заказ: отправить подписанный ResultURL на локальный сервер
  python tools/emulate_result.py --inv 100000
  # то же на боевом адресе и методом GET
  python tools/emulate_result.py --inv 100000 --url https://pay.example.ru/robokassa/result --method GET

ВНИМАНИЕ: --inv отметит заказ оплаченным и бот выдаст файл. Используйте только на
своих тестовых заказах (лучше с RK_IS_TEST=1).
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

from app import robokassa as rk  # noqa: E402
from app.config import load_catalog, load_settings  # noqa: E402
from app.db import DB  # noqa: E402


class NullMessenger:
    async def send_text(self, *a, **kw):
        return "ok"

    async def send_file(self, *a, **kw):
        return "ok"


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--inv", type=int, help="номер заказа (InvId), который «оплатить»")
    ap.add_argument("--create", action="store_true", help="создать заказ и показать ссылку на оплату")
    ap.add_argument("--tg", type=int, help="Telegram ID покупателя (для --create)")
    ap.add_argument("--product", help="ключ продукта (для --create)")
    ap.add_argument("--kind", default="s", choices=["s", "b"], help="s — продукт, b — пакет (для --create)")
    ap.add_argument("--url", default="", help="адрес ResultURL (по умолчанию локальный сервер)")
    ap.add_argument("--method", default="POST", choices=["POST", "GET"])
    args = ap.parse_args()

    load_dotenv(ROOT / ".env")
    s = load_settings()
    db = DB(s.db_path, s.rk_inv_id_start)

    if args.create:
        from app.funnel import Funnel
        if not (args.tg and args.product):
            sys.exit("--create требует --tg и --product")
        f = Funnel(s, load_catalog(s.products_file), db, NullMessenger())
        link = f.pay_link(args.kind, args.product, args.tg)
        d = f.open_pay_link(link.rsplit("/", 1)[1])
        if d.action != "redirect":
            sys.exit(f"Заказ не создан: {d.page}")
        print(f"Создан заказ InvId={d.order.id} на {d.order.amount} ₽ ({d.order.kind})")
        print(f"Короткая ссылка из бота: {link}")
        print(f"Ссылка Robokassa: {d.url}")
        return

    if not args.inv:
        sys.exit("Укажите --inv <номер заказа> или --create")
    order = db.get_order(args.inv)
    if not order:
        sys.exit(f"Заказ {args.inv} не найден в {s.db_path}")
    _, p2 = s.rk_passwords(order.is_test)
    if not p2:
        sys.exit("Не задан пароль №2 для режима заказа в .env")
    params = {
        "OutSum": f"{order.amount:.6f}",
        "InvId": str(order.id),
        "Fee": "0.00",
        "PaymentMethod": "BankCard",
        "Shp_kind": order.kind,
        "Shp_product": order.product_key,
        "Shp_tg": str(order.tg_id),
    }
    params["SignatureValue"] = rk.hash_hex(
        rk.result_signature_base(params["OutSum"], params["InvId"], p2, params), s.rk_hash_algo
    ).upper()
    url = args.url or f"http://{s.http_host}:{s.http_port}/robokassa/result"

    import aiohttp
    async with aiohttp.ClientSession() as http:
        if args.method == "POST":
            resp = await http.post(url, data=params)
        else:
            resp = await http.get(url, params=params)
        body = await resp.text()
    print(f"{args.method} {url} -> HTTP {resp.status}: {body}")
    print("Ожидается: HTTP 200 и OK" + str(order.id))


if __name__ == "__main__":
    asyncio.run(main())
