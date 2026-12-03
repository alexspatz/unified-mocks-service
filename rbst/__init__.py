"""RB-моки: платёжный и фискальный шлюзы по модели задач (RB Payment, RB Fiscal).

POST создаёт задачу и отвечает 202 PENDING, GET опрашивает по ключу, по
терминальному состоянию уходит подписанный вебхук, повтор POST с тем же ключом
идемпотентен. Описание и отличия от реальных шлюзов: docs/RB_GATEWAY_MOCKS.md.

Подключение в main.py: app.include_router(rbst.router), rbst.startup() и
rbst.shutdown() в lifespan.
"""
from __future__ import annotations

from rbst.settings import register_services, settings

register_services()

from rbst import core, db, feed, fiscal, payment, webhook  # noqa: E402
from rbst.routes import router  # noqa: E402

ENGINES = (payment.engine, fiscal.receipt_engine, fiscal.print_engine)


async def startup() -> None:
    """Поднять базу и закрыть задачи, оставшиеся в AWAITING с прошлого запуска
    (SERVICE_RESTART). Ошибка базы не роняет сервис: старые моки продолжают
    работать, RB-маршруты отвечают 503 DB_UNAVAILABLE."""
    try:
        await db.start(settings.database_url)
    except Exception as exc:  # noqa: BLE001
        print(f"⚠️ RB mocks database unavailable, RB routes answer 503 until it is back: "
              f"{type(exc).__name__}: {exc}")
        return
    try:
        closed = 0
        for engine in ENGINES:
            closed += await engine.recover()
        print(f"✅ RB mocks database ready, tasks closed with SERVICE_RESTART: {closed}")
    except Exception as exc:  # noqa: BLE001
        print(f"⚠️ RB mocks database is open, but closing AWAITING tasks failed: {type(exc).__name__}: {exc}")


async def shutdown() -> None:
    await core.cancel_background()
    await webhook.close()
    feed.reset()
    for engine in ENGINES:
        engine.reset()
    await db.stop()


__all__ = ["router", "startup", "shutdown", "settings"]
