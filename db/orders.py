# db/orders.py
from aiogram import Bot
import asyncio
from sqlalchemy import select, func
from sqlalchemy.orm import selectinload

from db.couriers import get_courier_by_id
from db.database import async_session, Courier, Order
from db.converters import order_to_dict
from db.ml_assign import calculate_knn_distribution
from keyboard.courer_key import courier_main_kb


async def add_order(order_data: dict, dispatcher_id: int) -> int:
    async with async_session() as session:
        order = Order(
            address=order_data["address"],
            client_name=order_data["client_name"],
            client_phone=order_data["client_phone"],
            price=order_data["price"],
            lat=order_data.get("lat"),  # <--- ДОБАВИЛИ
            lon=order_data.get("lon"),
            enterprise_id=order_data["enterprise_id"],
            status="🕒 Ожидает курьера",
            created_by_id=dispatcher_id
        )
        session.add(order)
        await session.commit()
        await session.refresh(order)
        return order.id


async def get_all_orders() -> list[dict]:
    async with async_session() as session:
        result = await session.execute(
        select(Order).options(selectinload(Order.courier),
        selectinload(Order.enterprise),
        ).order_by(Order.id)
        )
        return [order_to_dict(o) for o in result.scalars().all()]


async def get_order_by_id(order_id: int) -> dict | None:
    async with async_session() as session:
        result = await session.execute(
            select(Order).options(selectinload(Order.courier),
            selectinload(Order.enterprise),
            ).order_by(Order.id)
        )
        order = result.scalar_one_or_none()
        return order_to_dict(order) if order else None


async def get_available_orders() -> list[dict]:
    async with async_session() as session:
        result = await session.execute(
            select(Order).options(selectinload(Order.courier),
            selectinload(Order.enterprise),
            ).order_by(Order.id)
        .where(Order.status == "🕒 Ожидает курьера")
        .where(Order.courier_id.is_(None))
        .order_by(Order.id)
        )
        return [order_to_dict(o) for o in result.scalars().all()]


async def get_orders_by_courier(courier_id: int) -> list[dict]:
    async with async_session() as session:
        result = await session.execute(
            select(Order).options(selectinload(Order.courier),
            selectinload(Order.enterprise),
            ).order_by(Order.id)

            .where(Order.courier_id == courier_id)
            .order_by(Order.id)
        )
        return [order_to_dict(o) for o in result.scalars().all()]


async def assign_courier(order_id: int, courier_id: int) -> bool:
    async with async_session() as session:
        order_result = await session.execute(select(Order).where(Order.id == order_id))
        order = order_result.scalar_one_or_none()

        courier_result = await session.execute(select(Courier).where(Courier.id == courier_id))
        courier = courier_result.scalar_one_or_none()

        if not order or not courier:
            return False
        if courier.status != "approved":
            return False
        if courier.is_busy:
            return False
        if order.courier_id is not None:
            return False
        if order.status != "🕒 Ожидает курьера":
            return False
        if not courier.is_on_shift:
            return False
        order.courier_id = courier.id
        order.status = "🏃 Едет в ресторан"
        courier.is_busy = True
        await session.commit()
        return True


async def mark_order_picked_up(order_id: int) -> bool:
    """
    Специальная функция: меняет статус заказа на 'В пути' (курьер забрал из ресторана).
    Возвращает True, если всё прошло успешно.
    """
    async with async_session() as session:
        # Ищем заказ
        result = await session.execute(select(Order).where(Order.id == order_id))
        order = result.scalar_one_or_none()

        # Проверяем, что заказ существует и он действительно ждет получения
        if not order or order.status != "🏃 Едет в ресторан":
            return False

        order.status = "🚚 В пути"
        await session.commit()
        return True


async def complete_order(order_id: int) -> bool:
    async with async_session() as session:
        result = await session.execute(
            select(Order).options(selectinload(Order.courier)).where(Order.id == order_id)
        )
        order = result.scalar_one_or_none()
        if not order:
            return False
        if order.courier is not None:
            order.courier.is_busy = False
        order.status = "✅ Доставлен"
        order.delivered_by_id = order.courier_id
        order.courier_id = None
        await session.commit()
        return True


async def cancel_order(order_id: int, reason: str = "Отменен") -> bool:
    async with async_session() as session:
        result = await session.execute(
            select(Order).options(selectinload(Order.courier)).where(Order.id == order_id)
        )
        order = result.scalar_one_or_none()
        if not order:
            return False
        if order.courier is not None:
            order.courier.is_busy = False
        order.status = f"❌ Отменен ({reason})"
        order.courier_id = None
        await session.commit()
        return True


async def auto_assign_loop(bot: Bot, dispatcher_tg_id: int | None = None):
    print("🤖 Фоновый алгоритм автоназначения запущен...")

    while True:
        try:
            async with async_session() as session:
                # 1. Берем новые заказы
                orders_res = await session.execute(
                    select(Order).options(selectinload(Order.enterprise)).where(
                        Order.status == "🕒 Ожидает курьера",
                        Order.lat.is_not(None),
                        Order.lon.is_not(None),
                    )
                )
                orders = orders_res.scalars().all()

                # Если заказов нет — сразу спим
                if not orders:
                    await asyncio.sleep(10)
                    continue

                # 2. Берем курьеров
                couriers_res = await session.execute(
                    select(Courier).where(
                        Courier.status == "approved",
                        Courier.is_on_shift == True
                    )
                )
                couriers = couriers_res.scalars().all()

                # Если курьеров нет — сразу спим
                if not couriers:
                    await asyncio.sleep(10)
                    continue

                # 3. ПРОВЕРКА ДО KNN: считаем реальную загрузку
                courier_loads = {}
                available_couriers = []  # <--- Список только тех, кому можно дать заказ

                for c in couriers:
                    count_res = await session.execute(
                        select(func.count(Order.id)).where(
                            Order.courier_id == c.id,
                            Order.status == "🚚 В пути" or Order.status =="🏃 Едет в ресторан",

                        )
                    )
                    real_load = count_res.scalar()
                    courier_loads[c.id] = real_load

                    # Синхронизируем флаг is_busy
                    limit = c.max_orders or 5
                    c.is_busy = real_load >= limit

                    # Если у курьера есть свободные слоты — добавляем в список
                    if real_load < limit:
                        available_couriers.append(c)

                # Если все курьеры забиты — спать
                if not available_couriers:
                    await asyncio.sleep(10)
                    continue

                # 4. Готовим данные ТОЛЬКО для доступных курьеров
                orders_data = [
                    {
                        "id": o.id,
                        "ent_lat": o.enterprise.lat,
                        "ent_lon": o.enterprise.lon,
                        "cli_lat": o.lat,
                        "cli_lon": o.lon,
                    }
                    for o in orders
                    if o.enterprise and o.lat is not None and o.lon is not None
                ]
                couriers_data = [
                    {"id": c.id, "max_orders": c.max_orders}
                    for c in available_couriers
                ]

                # 5. Запускаем KNN
                distribution = calculate_knn_distribution(orders_data, couriers_data, courier_loads)

                if distribution:
                    for order_id, courier_id in distribution.items():
                        await session.execute(
                            Order.__table__.update().where(Order.id == order_id).values(
                                courier_id=courier_id,
                                status="🏃 Едет в ресторан",
                            )
                        )
                        await session.execute(
                            Courier.__table__.update().where(Courier.id == courier_id).values(
                                is_busy=True,
                            )
                        )
                    await session.commit()
                    print(f"✅ Автоназначение: распределено {len(distribution)} заказов.")
                    for order_id, courier_id in distribution.items():
                        await _notify_courier(bot, order_id, courier_id)  # ← внутри цикла
        except Exception as e:
            print(f"⚠️ Ошибка в цикле автоназначения: {e}")

        # Пауза в конце цикла
        await asyncio.sleep(10)
async def _notify_courier(bot: Bot, order_id: int, courier_id: int) -> None:
    courier = await get_courier_by_id(courier_id)

    if courier is None:
        print(f"⚠️ Курьер {courier_id} не найден — уведомление не отправлено")
        return

    tg_id = courier.get("telegram_id")
    if not tg_id:
        print(f"⚠️ У курьера {courier_id} нет telegram_id — уведомление не отправлено")
        return

    try:
        await bot.send_message(
            chat_id=int(tg_id),
            text="Тебе назначен новый заказ!",
            reply_markup=courier_main_kb()
        )
    except Exception as e:
        print(f"⚠️ Не удалось уведомить курьера {courier_id} о заказе {order_id}: {e}")