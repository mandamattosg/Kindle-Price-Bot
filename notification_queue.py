import logging
from decimal import Decimal

from alerts import build_affiliate_link
from database import (
    enqueue_notification,
    get_latest_capture_time,
    get_product_by_id,
    product_display_name,
)

MONEY_QUANTUM = Decimal("0.01")

# Exigências do Programa de Associados para exibir preço: horário da consulta
# junto ao preço e aviso de que preço e disponibilidade podem mudar.
PRICE_DISCLAIMER = (
    "Os preços e a disponibilidade dos produtos estão corretos na data e no "
    "horário indicados e poderão sofrer alterações."
)


def format_price_timestamp(captured_at_brasilia):
    """'Preço na Amazon.com.br em 11/12 às 14:11 (horário de Brasília).'"""
    return (
        "Preço na Amazon.com.br em "
        f"{captured_at_brasilia:%d/%m} às {captured_at_brasilia:%H:%M} "
        "(horário de Brasília)."
    )


def to_money(value):
    if value is None:
        return None
    return Decimal(str(value)).quantize(MONEY_QUANTUM)


def build_price_alert_message(product_name, old_price, new_price, prime=False, captured_at_brasilia=None):
    prime_tag = " (Oferta Prime)" if prime else ""
    timestamp = (
        f"🕒 {format_price_timestamp(captured_at_brasilia)}\n"
        if captured_at_brasilia is not None
        else ""
    )
    return (
        "🚨 KINDLE EM PROMOÇÃO AGORA!!\n\n"
        f"📖 {product_name}\n\n"
        f"💸 De: R$ {to_money(old_price):.2f}\n"
        f"🔥 Por: R$ {to_money(new_price):.2f}{prime_tag}\n\n"
        f"{timestamp}"
        f"{PRICE_DISCLAIMER}"
    )


def queue_price_alert(product_id, old_price, new_price, prime=False, target_users=None):
    product = get_product_by_id(product_id)

    if not product:
        logging.error("Produto %s nao encontrado para enfileirar alerta", product_id)
        return 0

    asin = product[1]
    product_name = product_display_name(product[2], product[3])

    users = target_users or []
    if not users:
        return 0

    # O preço "Por" é sempre o da última consulta do produto. Sem consulta
    # nas últimas 24h, o preço está vencido e o alerta não sai.
    capture = get_latest_capture_time(product_id)
    if capture is None:
        logging.warning(
            "Alerta do produto %s não enfileirado: nenhum preço consultado nas últimas 24h",
            product_id,
        )
        return 0
    captured_at, captured_at_brasilia = capture

    message = build_price_alert_message(
        product_name=product_name,
        old_price=old_price,
        new_price=new_price,
        prime=prime,
        captured_at_brasilia=captured_at_brasilia,
    )
    affiliate_link = build_affiliate_link(asin)

    queued = 0

    for user in users:
        if isinstance(user, tuple):
            if len(user) > 1:
                user_id = user[0]
            else:
                user_id = user[0]
        else:
            user_id = user

        queue_id = enqueue_notification(
            user_id=user_id,
            product_id=product_id,
            message=message,
            button_url=affiliate_link,
            old_price=to_money(old_price),
            new_price=to_money(new_price),
            is_prime=bool(prime),
            price_captured_at=captured_at,
        )

        if queue_id is not None:
            queued += 1

    return queued
