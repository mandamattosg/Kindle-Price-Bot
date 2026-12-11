import logging
import os
import re
import time
from datetime import datetime

import requests
from dotenv import load_dotenv
from notifications import send_admin_alert

from database import (
    acquire_notification_worker_lock,
    claim_pending_notifications,
    count_pending_notifications,
    create_tables,
    mark_notification_failed,
    mark_notification_sent,
    mark_user_blocked,
    purge_expired_price_data,
    requeue_notification,
    release_notification_worker_lock,
    reset_stuck_sending_notifications,
    upsert_user_product_state,
)

load_dotenv()

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")

PURGE_INTERVAL_SECONDS = 3600

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)


def _extract_retry_after_seconds(response):
    try:
        payload = response.json()
    except Exception:
        payload = None

    if isinstance(payload, dict):
        params = payload.get("parameters") or {}
        retry_after = params.get("retry_after")
        if retry_after is not None:
            return int(retry_after)

        description = str(payload.get("description") or "")
        match = re.search(r"retry after\s+(\d+)", description.lower())
        if match:
            return int(match.group(1))

    text = (response.text or "").lower()
    match = re.search(r"retry after\s+(\d+)", text)
    if match:
        return int(match.group(1))

    return None


def _build_keyboard(button_url):
    if not button_url:
        return None

    return {
        "inline_keyboard": [
            [
                {
                    "text": "📲 Ver oferta na Amazon",
                    "url": button_url,
                    "style": "primary"
                }
            ]
        ]
    }


def _send_queue_item(item):
    if not TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN nao configurado")

    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    payload = {
        "chat_id": str(item.telegram_id),
        "text": item.message,
    }

    keyboard = _build_keyboard(item.button_url)
    if keyboard is not None:
        payload["reply_markup"] = keyboard

    response = requests.post(url, json=payload, timeout=15)

    if response.status_code == 200:
        return "sent", None

    if response.status_code == 429:
        retry_after = _extract_retry_after_seconds(response) or 3
        return "retry", retry_after

    body = (response.text or "").lower()
    # "can't initiate conversation": a pessoa nunca deu /start neste bot
    # (ex.: usuário do bot antigo que ainda não migrou). Tratado como
    # bloqueio: volta a receber sozinho quando der /start.
    if response.status_code == 403 and (
        "bot was blocked by the user" in body
        or "bot can't initiate conversation with a user" in body
    ):
        return "blocked", None

    return "error", f"HTTP {response.status_code}: {response.text[:500]}"


def _process_item(item, max_retries):
    try:
        outcome, details = _send_queue_item(item)
    except Exception as exc:
        if item.retry_count + 1 >= max_retries:
            mark_notification_failed(item.id, str(exc)[:500])
            return "failed"

        delay = min(60, 2 ** min(item.retry_count + 1, 5))
        requeue_notification(item.id, delay, str(exc)[:500])
        return "requeued"

    if outcome == "sent":
        mark_notification_sent(item.id)
        if item.new_price is not None:
            upsert_user_product_state(
                item.user_id,
                item.product_id,
                last_seen_price=item.new_price,
                last_notified_price=item.new_price,
                pending_alert_old_price=None,
                pending_alert_new_price=None,
                pending_alert_prime=None,
            )
        return "sent"

    if outcome == "retry":
        delay_seconds = int(details) if details is not None else 3
        requeue_notification(item.id, max(delay_seconds, 1), "flood_wait")
        return "requeued"

    if outcome == "blocked":
        mark_notification_failed(item.id, "user_blocked_bot")
        try:
            # Para de enfileirar para esse usuário e descarta o que estava
            # pendente; os monitoramentos ficam guardados.
            mark_user_blocked(item.user_id)
        except Exception:
            logging.exception("Falha ao marcar user_id=%s como bloqueado", item.user_id)
        return "blocked"

    if item.retry_count + 1 >= max_retries:
        mark_notification_failed(item.id, str(details)[:500] if details else "send_failed")
        return "failed"

    delay = min(60, 2 ** min(item.retry_count + 1, 5))
    requeue_notification(item.id, delay, str(details)[:500] if details else "send_failed")
    return "requeued"


def _format_duration(seconds):
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}min {seconds}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}min"


def _summary_is_due(cycle_started_at, total_items, min_items, max_wait_seconds):
    """Resumo agrupado: sai com N envios acumulados ou após o tempo máximo."""
    if cycle_started_at is None or total_items == 0:
        return False
    if total_items >= min_items:
        return True
    return (datetime.now() - cycle_started_at).total_seconds() >= max_wait_seconds


def _send_cycle_summary(cycle_started_at, stats, total_items):
    summary_enabled = os.getenv("NOTIFICATION_WORKER_ADMIN_SUMMARY", "1").strip().lower() in {
        "1", "true", "yes", "on"
    }
    if not summary_enabled:
        return

    now = datetime.now()
    duration = _format_duration((now - cycle_started_at).total_seconds())
    # Bloqueados entram como "concluídos", mas não são listados aqui:
    # o total de bloqueios aparece no /relatorio.
    completed = stats["sent"] + stats["failed"] + stats["blocked"]
    success_rate = (stats["sent"] / total_items * 100) if total_items else 0
    failure_rate = (stats["failed"] / total_items * 100) if total_items else 0
    completion_rate = (completed / total_items * 100) if total_items else 0

    message = (
        "📬 Resumo do worker de notificações\n\n"
        f"Período: {cycle_started_at:%d/%m %H:%M} a {now:%H:%M} ({duration})\n"
        f"Progresso: {completed}/{total_items} ({completion_rate:.1f}%)\n"
        f"✅ Enviadas: {stats['sent']} ({success_rate:.1f}%)\n"
        f"🔁 Tentativas reenfileiradas: {stats['requeued']}\n"
        f"⛔ Falha definitiva: {stats['failed']} ({failure_rate:.1f}%)"
    )

    send_admin_alert(message)


def run_worker_forever():
    create_tables()

    # Num deploy, o worker novo sobe antes do antigo desligar. Espera a trava
    # ser liberada em vez de sair na hora (senão o serviço fica sem worker).
    lock_wait_seconds = float(os.getenv("NOTIFICATION_WORKER_LOCK_WAIT_SECONDS", "180"))
    waited = 0.0
    lock_conn = acquire_notification_worker_lock()
    while lock_conn is None and waited < lock_wait_seconds:
        if waited == 0:
            logging.info("Outro notification worker ativo; aguardando ele encerrar...")
        time.sleep(5)
        waited += 5
        lock_conn = acquire_notification_worker_lock()

    if lock_conn is None:
        logging.warning(
            "Outro notification worker continua ativo após %.0fs. Encerrando este processo.",
            waited,
        )
        send_admin_alert(
            "⚠️ Notification worker não iniciou: outro worker segurou a trava "
            f"por mais de {waited:.0f}s. Confira o serviço Alertas de oferta."
        )
        return

    batch_size = int(os.getenv("NOTIFICATION_WORKER_BATCH_SIZE", "15"))
    poll_interval = float(os.getenv("NOTIFICATION_WORKER_POLL_INTERVAL", "1.5"))
    batch_sleep = float(os.getenv("NOTIFICATION_WORKER_BATCH_SLEEP", "0.6"))
    max_retries = int(os.getenv("NOTIFICATION_WORKER_MAX_RETRIES", "5"))
    # Resumo ao admin agrupado: só sai com N mensagens acumuladas ou depois
    # de X minutos desde a primeira mensagem ainda não reportada.
    summary_min_items = max(1, int(os.getenv("NOTIFICATION_WORKER_SUMMARY_MIN_ITEMS", "15")))
    summary_max_wait_seconds = 60 * float(os.getenv("NOTIFICATION_WORKER_SUMMARY_MAX_WAIT_MINUTES", "60"))

    recovered = reset_stuck_sending_notifications()
    if recovered > 0:
        logging.warning("Worker recuperou %s item(ns) presos em sending.", recovered)

    logging.info(
        "Notification worker iniciado (batch_size=%s, poll_interval=%.2fs)",
        batch_size,
        poll_interval,
    )

    cycle_started_at = None
    cycle_item_ids = set()
    cycle_stats = {
        "sent": 0,
        "requeued": 0,
        "failed": 0,
        "blocked": 0,
    }
    had_activity_in_cycle = False
    last_purge_at = 0.0

    try:
        while True:
            # Licença da Creators API: preços com mais de 24h são apagados.
            # O cron também limpa, mas o worker garante isso mesmo se o cron
            # falhar por um dia.
            if time.monotonic() - last_purge_at >= PURGE_INTERVAL_SECONDS:
                last_purge_at = time.monotonic()
                try:
                    purged = purge_expired_price_data()
                    logging.info("Preços com mais de 24h apagados: %s", purged)
                except Exception:
                    logging.exception("Falha ao apagar preços com mais de 24h")

            items = claim_pending_notifications(batch_size=batch_size)

            if not items:
                if had_activity_in_cycle and _summary_is_due(
                    cycle_started_at,
                    len(cycle_item_ids),
                    summary_min_items,
                    summary_max_wait_seconds,
                ):
                    _send_cycle_summary(
                        cycle_started_at,
                        cycle_stats,
                        len(cycle_item_ids),
                    )
                    cycle_started_at = None
                    cycle_item_ids = set()
                    cycle_stats = {
                        "sent": 0,
                        "requeued": 0,
                        "failed": 0,
                        "blocked": 0,
                    }
                    had_activity_in_cycle = False

                time.sleep(max(poll_interval, 0.2))
                continue

            if cycle_started_at is None:
                cycle_started_at = datetime.now()

            for item in items:
                cycle_item_ids.add(item.id)
                result = _process_item(item, max_retries=max_retries)
                if result in cycle_stats:
                    cycle_stats[result] += 1
                had_activity_in_cycle = True

            cycle_total = len(cycle_item_ids)
            total_processed = sum(cycle_stats.values())
            completed = (
                cycle_stats["sent"]
                + cycle_stats["failed"]
                + cycle_stats["blocked"]
            )
            success_rate = cycle_stats["sent"] / cycle_total * 100
            failure_rate = cycle_stats["failed"] / cycle_total * 100
            completion_rate = completed / cycle_total * 100
            pending_after_batch = count_pending_notifications()

            logging.info(
                "Progresso: concluido=%s/%s (%.1f%%) | tentativas=%s | "
                "enviadas=%s (%.1f%%) | falhas=%s (%.1f%%) | "
                "bloqueados=%s | reenfileiradas=%s | pendentes_prontas=%s",
                completed,
                cycle_total,
                completion_rate,
                total_processed,
                cycle_stats["sent"],
                success_rate,
                cycle_stats["failed"],
                failure_rate,
                cycle_stats["blocked"],
                cycle_stats["requeued"],
                pending_after_batch,
            )

            time.sleep(max(batch_sleep, 0.0))
    finally:
        release_notification_worker_lock(lock_conn)


if __name__ == "__main__":
    run_worker_forever()
