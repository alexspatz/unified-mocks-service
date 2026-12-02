"""Таблицы задач RB-моков.

Три таблицы, по одной на ключ идемпотентности:
- rb_payment_tasks: ключ (kiosk_id, order_id);
- rb_fiscal_tasks:  ключ (kiosk_id, operation, order_id), operation sell или sellReturn;
- rb_print_tasks:   ключ (kiosk_id, document_kind, object_id).

Чеки и печать разнесены по двум таблицам, как в реальном фискальном шлюзе
(fiscal_tasks и print_tasks), а не собраны в одну с двумя частичными индексами:
у ключей разные колонки, а частичные индексы пишутся по-разному для SQLite и
Postgres. Гонку двух одинаковых POST решает уникальный индекс: второй INSERT
получает IntegrityError и перечитывает строку (spec v8 §7.1 шаг 4).

Колонки названы так же, как поля тела ответа 200.
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import BigInteger, Boolean, Float, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from rbst.db import Base, UTCDateTime

AWAITING = "AWAITING"

# BIGINT в Postgres; в SQLite автоинкремент работает только у INTEGER PRIMARY KEY.
_PK = BigInteger().with_variant(Integer, "sqlite")


class RbPaymentTask(Base):
    __tablename__ = "rb_payment_tasks"
    __table_args__ = (UniqueConstraint("kiosk_id", "order_id", name="ux_rb_payment_tasks_key"),)

    payment_id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    kiosk_id: Mapped[str] = mapped_column(String(50))
    order_id: Mapped[int] = mapped_column(BigInteger)
    session_id: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default=AWAITING, index=True)
    error_code: Mapped[Optional[str]] = mapped_column(String(64))
    error_message: Mapped[Optional[str]] = mapped_column(Text)
    auth_code: Mapped[Optional[str]] = mapped_column(String(16))
    rrn: Mapped[Optional[str]] = mapped_column(String(16))
    transaction_id: Mapped[Optional[str]] = mapped_column(String(32))
    terminal_transaction_id: Mapped[Optional[str]] = mapped_column(String(32))
    terminal_id: Mapped[Optional[str]] = mapped_column(String(16))
    merchant_id: Mapped[Optional[str]] = mapped_column(String(32))
    response_code: Mapped[Optional[str]] = mapped_column(String(20))
    response_message: Mapped[Optional[str]] = mapped_column(Text)
    amount: Mapped[int] = mapped_column(BigInteger)
    approved_amount: Mapped[Optional[int]] = mapped_column(BigInteger)
    currency_code: Mapped[str] = mapped_column(String(3), default="643")
    payment_date: Mapped[datetime] = mapped_column(UTCDateTime)
    send_attempted_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime)
    completed_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime)
    field_90_raw: Mapped[Optional[str]] = mapped_column(Text)
    customer_receipt: Mapped[Optional[str]] = mapped_column(Text)
    merchant_receipt: Mapped[Optional[str]] = mapped_column(Text)


class _FiscalColumns:
    """Общие колонки чека и печати."""

    task_id: Mapped[int] = mapped_column(_PK, primary_key=True, autoincrement=True)
    kiosk_id: Mapped[str] = mapped_column(String(50))
    payload_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default=AWAITING, index=True)
    error_code: Mapped[Optional[str]] = mapped_column(String(64))
    error_message: Mapped[Optional[str]] = mapped_column(Text)
    device_error_code: Mapped[Optional[str]] = mapped_column(String(50))
    device_error_message: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    send_attempted_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime)
    completed_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime)
    resolved_by: Mapped[Optional[str]] = mapped_column(String(20))


class RbFiscalTask(_FiscalColumns, Base):
    __tablename__ = "rb_fiscal_tasks"
    __table_args__ = (UniqueConstraint("kiosk_id", "operation", "order_id", name="ux_rb_fiscal_tasks_key"),)

    operation: Mapped[str] = mapped_column(String(16))   # sell | sellReturn
    order_id: Mapped[int] = mapped_column(BigInteger)
    total: Mapped[float] = mapped_column(Float)          # сумма payments, рубли
    document_printed: Mapped[Optional[bool]] = mapped_column(Boolean)
    fiscal_params: Mapped[Optional[dict]] = mapped_column(JSON)


class RbPrintTask(_FiscalColumns, Base):
    __tablename__ = "rb_print_tasks"
    __table_args__ = (UniqueConstraint("kiosk_id", "document_kind", "object_id", name="ux_rb_print_tasks_key"),)

    operation = "print"
    document_kind: Mapped[str] = mapped_column(String(64))
    object_id: Mapped[int] = mapped_column(BigInteger)
    order_id: Mapped[Optional[int]] = mapped_column(BigInteger)
