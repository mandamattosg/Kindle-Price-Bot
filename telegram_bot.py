from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup
)

from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    ChatMemberHandler,
    ConversationHandler,
    MessageHandler,
    ContextTypes,
    filters
)

import httpx
import httpcore

from telegram.error import (
    NetworkError,
    TimedOut
)

import logging
import traceback
from datetime import datetime, date
from notifications import send_admin_alert
from dotenv import load_dotenv
import os


from database import (
    get_active_products,
    save_user,
    get_user_by_telegram_id,
    add_user_product,
    get_user_products,
    get_last_prices,
    get_product_price_history,
    initialize_user_product_state,
    get_active_product_promotion_state,
    deactivate_product_promotion_state,
    set_product_promotion_stop_date,
    get_best_price_info,
    get_report_stats,
    get_users_with_active_monitorings,
    enqueue_coupon_notifications_bulk,
    get_users_who_received_product_alert,
    enqueue_notifications_bulk,
    get_products_lowest_prices,
    get_alert_approval_request,
    resolve_alert_approval_request,
    get_product_availability,
    OUT_OF_STOCK,
    product_display_name,
    set_user_blocked_by_telegram_id,
)

from alerts import build_affiliate_link
from price_api import process_product, PriceResult
from notification_queue import queue_price_alert
from promotion_approval import dispatch_approved_promotion_alerts, is_promotion_approval_enabled

load_dotenv()

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")

# Bot para onde os usuários do bot antigo foram migrados. Só quando este
# processo roda como ele é que o contato conta como "migrou" (users.migrated_at).
NEW_BOT_USERNAME = "ereaderbymands_bot"

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
# O httpx registra cada chamada com a URL inteira, que contém o token do bot.
logging.getLogger("httpx").setLevel(logging.WARNING)


def is_running_as_new_bot(update: Update) -> bool:
    try:
        username = update.get_bot().username
    except Exception:
        return False
    return (username or "").lower() == NEW_BOT_USERNAME


def ensure_user(update: Update):
    user = update.effective_user

    if user is None:
        logging.warning(
            "ensure_user chamado sem effective_user: %s",
            update.to_dict()
        )
        return

    save_user(
        telegram_id=user.id,
        username=user.username,
        mark_migrated=is_running_as_new_bot(update),
    )

def is_admin_user(update: Update):
    admin_id = os.getenv("ADMIN_TELEGRAM_ID")

    if not admin_id or update.effective_user is None:
        return False

    return str(update.effective_user.id) == str(admin_id)

async def error_handler(update, context):

    error = context.error

    # Erros temporários de rede: apenas registra no log
    if isinstance(
        error,
        (
            httpx.ReadError,
            httpcore.ReadError,
            TimedOut,
            NetworkError
        )
    ):
        logging.warning("Erro temporário de rede: %s", error)

        send_admin_alert(
            "⚠️ Erro temporário de rede\n"
            #f"{error_text[:3000]}"
        )

        return

    logging.error(
        "❌ Erro no bot",
        exc_info=error
    )

    try:
        error_text = "".join(
            traceback.format_exception(
                type(error),
                error,
                error.__traceback__
            )
        )

        send_admin_alert(
            "🚨 ERRO NO BOT\n\n"
            f"{error_text[:3000]}"
        )

    except Exception:
        pass

# =========================
# MENSAGEM PADRÃO
# =========================

WELCOME_MESSAGE = (
    "🤖 Olá! Eu monitoro preços de Kindle na Amazon "
    "e te aviso quando eles baixarem!\n\n"

    "Comandos disponíveis:\n\n"

    "/kindle → escolher um Kindle para monitorar\n"
    "/status → ver seus monitoramentos ativos\n"
    "/remover → parar de monitorar um Kindle\n"
    "/ajuda → mostrar esta mensagem novamente"
)


def get_welcome_message(update: Update):
    message = WELCOME_MESSAGE
    if is_admin_user(update):
        message = message.replace(
            "/ajuda → mostrar esta mensagem novamente",
            "/ajuda → mostrar esta mensagem novamente\n/manual → registrar preços manualmente (admin)\n/relatorio → relatório de uso do bot (admin)\n/cupom → enviar mensagem para usuários ativos (admin)\n/lembrete → reenviar aviso para quem recebeu alerta (admin)\n/resumo → enviar resumo de campanha (admin)\n/encerraroferta → parar alertas dessa promoção a partir de uma data (admin)"
        )
    return message


# =========================
# KEYBOARD DE PRODUTOS
# =========================

def build_products_keyboard(prefix: str = "track_"):
    products = get_active_products()
    keyboard = []
    products_by_name = {}

    for product in products:
        products_by_name.setdefault(product[2], []).append(product)

    for name, family_products in products_by_name.items():
        if has_multiple_colors(family_products):
            product_id = family_products[0][0]
            button_text = name
            callback_data = f"{prefix}family_{product_id}"
        else:
            product_id, _, _, color = family_products[0]
            button_text = format_product_name(name, color)
            callback_data = f"{prefix}{product_id}"

        keyboard.append([
            InlineKeyboardButton(
                text=button_text,
                callback_data=callback_data
            )
        ])

    return InlineKeyboardMarkup(keyboard)


def build_product_colors_keyboard(prefix: str, family_product_id: int):
    products = get_active_products()
    selected_product = next(
        (product for product in products if product[0] == family_product_id),
        None
    )
    if selected_product is None:
        return None

    family_name = selected_product[2]
    family_products = [
        product for product in products if product[2] == family_name
    ]
    if not has_multiple_colors(family_products):
        return None

    keyboard = [
        [
            InlineKeyboardButton(
                text=format_product_name(name, color, include_color=True),
                callback_data=f"{prefix}{product_id}"
            )
        ]
        for product_id, _, name, color in family_products
    ]
    keyboard.append([
        InlineKeyboardButton(
            text="⬅️ Voltar",
            callback_data=f"{prefix}back"
        )
    ])
    return InlineKeyboardMarkup(keyboard)


def format_product_name(
    name: str,
    color: str | None,
    include_color: bool = False
):
    if include_color and color:
        return f"{name} — {color}"
    return product_display_name(name, color)


async def handle_family_navigation(query, prefix: str) -> bool:
    """Trata os callbacks de voltar/abrir família; retorna True se tratou."""
    if query.data == f"{prefix}back":
        await query.edit_message_reply_markup(
            reply_markup=build_products_keyboard(prefix=prefix)
        )
        return True

    if query.data.startswith(f"{prefix}family_"):
        try:
            family_product_id = int(query.data.removeprefix(f"{prefix}family_"))
        except ValueError:
            await query.message.reply_text("❌ Família de produtos inválida.")
            return True

        reply_markup = build_product_colors_keyboard(
            prefix=prefix,
            family_product_id=family_product_id
        )
        if reply_markup is None:
            await query.message.reply_text(
                "❌ Família não encontrada ou sem variações ativas."
            )
            return True

        await query.edit_message_reply_markup(reply_markup=reply_markup)
        return True

    return False


def format_selected_product_name(product, products):
    _pid, _asin, name, color = product
    return format_product_name(
        name,
        color,
        include_color=has_multiple_colors([p for p in products if p[2] == name])
    )


def has_multiple_colors(products):
    return len({product[3] for product in products if product[3]}) > 1


def get_multi_color_family_names(products):
    products_by_name = {}
    for product in products:
        products_by_name.setdefault(product[2], []).append(product)
    return {
        name for name, family_products in products_by_name.items()
        if has_multiple_colors(family_products)
    }


# =========================
# START
# =========================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user

    ensure_user(update)

    logging.info(
        f"Novo usuário: {user.id} (@{user.username})"
    )

    message = get_welcome_message(update)

    # Quem veio do bot antigo já chega com os monitoramentos salvos.
    try:
        monitorings = len(get_user_products(user.id) or [])
    except Exception:
        logging.exception("Falha ao contar monitoramentos de %s", user.id)
        monitorings = 0

    if monitorings:
        if monitorings == 1:
            kept = "Seu monitoramento continua ativo"
        else:
            kept = f"Seus {monitorings} monitoramentos continuam ativos"
        message += (
            f"\n\n✅ {kept}: você já vai voltar a receber "
            "os alertas. Use /status para ver."
        )

    await update.message.reply_text(message)


# =========================
# AJUDA
# =========================

async def ajuda(update: Update, context: ContextTypes.DEFAULT_TYPE):

    ensure_user(update)

    await update.message.reply_text(get_welcome_message(update))


# =========================
# KINDLE
# =========================

async def kindle(update: Update, context: ContextTypes.DEFAULT_TYPE):

    ensure_user(update)

    reply_markup = build_products_keyboard()

    await update.message.reply_text(
        "📖 Qual Kindle você quer monitorar?",
        reply_markup=reply_markup
    )


# =========================
# RELATORIO (ADMIN)
# =========================

async def relatorio(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin_user(update):
        await update.message.reply_text("⛔ Comando disponível apenas para o administrador.")
        return

    stats = get_report_stats()

    if not stats:
        await update.message.reply_text("❌ Não foi possível obter as estatísticas.")
        return

    if stats["top_product"]:
        top_name = product_display_name(stats["top_product"], stats["top_product_color"])
        top = f"{top_name} ({stats['top_product_count']} usuário(s))"
    else:
        top = "—"

    total = stats["total_users"] or 0
    blocked = stats["blocked_users"] or 0
    blocked_pct = (blocked / total * 100) if total else 0

    # Só aparece depois do corte para o bot novo (old_bot_status preenchido).
    migration = ""
    if stats["migration_cohort"]:
        migrated = stats["migrated_users"] or 0
        not_migrated = stats["not_migrated_users"] or 0
        old_active = migrated + not_migrated
        migrated_pct = (migrated / old_active * 100) if old_active else 0
        migration = (
            "🔀 Migração do bot antigo\n"
            f"• Migraram para o bot novo: {migrated} ({migrated_pct:.1f}%)\n"
            f"• Ainda não migraram: {not_migrated}\n"
            f"• Novos usuários desde o corte: {stats['new_since_cutover']}\n\n"
        )

    # Texto simples (sem Markdown): nomes de produto podem ter caracteres
    # que quebram a formatação.
    msg = (
        "📊 Relatório do Bot\n\n"
        "👥 Usuários\n"
        f"• Total: {total}\n"
        f"• Novos nos últimos 7 dias: {stats['new_users_7d']}\n"
        f"• Novos nos últimos 30 dias: {stats['new_users_30d']}\n"
        f"• Monitorando ao menos 1 Kindle (ativos): {stats['users_monitoring']}\n\n"
        "🚫 Bloqueios\n"
        f"• Bloquearam o bot: {blocked} ({blocked_pct:.1f}% do total)\n"
        f"• Bloqueados que tinham monitoramento: {stats['blocked_with_monitorings']}\n"
        f"• Bloqueios nos últimos 30 dias: {stats['blocked_users_30d']}\n\n"
        f"{migration}"
        f"🏆 Produto mais monitorado: {top}\n\n"
        "ℹ️ Bloqueios são detectados quando o Telegram avisa o bot ou quando "
        "um envio falha; quem bloqueou não recebe mais mensagens nem conta "
        "como ativo."
    )

    await update.message.reply_text(msg)


async def track_bot_membership(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Registra bloqueio/desbloqueio do bot em conversas privadas."""
    member_update = update.my_chat_member
    if member_update is None or member_update.chat.type != "private":
        return

    new_status = member_update.new_chat_member.status
    telegram_id = member_update.from_user.id

    try:
        if new_status == "kicked":
            set_user_blocked_by_telegram_id(telegram_id, blocked=True)
            logging.info("Usuário %s bloqueou o bot", telegram_id)
        elif new_status == "member":
            set_user_blocked_by_telegram_id(
                telegram_id,
                blocked=False,
                mark_migrated=is_running_as_new_bot(update),
            )
            logging.info("Usuário %s desbloqueou o bot", telegram_id)
    except Exception:
        logging.exception("Falha ao registrar bloqueio/desbloqueio de %s", telegram_id)


# =========================
# MANUAL (ADMIN)
# =========================

MANUAL_SELECT, MANUAL_PRICES = range(2)

async def manual(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin_user(update):
        await update.message.reply_text(
            "❌ Você não tem permissão para usar este comando."
        )
        return ConversationHandler.END

    ensure_user(update)

    reply_markup = build_products_keyboard(prefix="manual_")

    await update.message.reply_text(
        "🛠️ Selecione o produto para lançar o preço manualmente:",
        reply_markup=reply_markup
    )

    return MANUAL_SELECT


async def manual_select_product(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if not is_admin_user(update):
        await query.answer("Sem permissão", show_alert=True)
        return ConversationHandler.END

    if query.data is None or not query.data.startswith("manual_"):
        await query.message.reply_text(
            "❌ Seleção inválida. Tente novamente."
        )
        return ConversationHandler.END

    if query.data == "manual_back":
        await query.edit_message_reply_markup(
            reply_markup=build_products_keyboard(prefix="manual_")
        )
        return MANUAL_SELECT

    if query.data.startswith("manual_family_"):
        try:
            family_product_id = int(query.data.removeprefix("manual_family_"))
        except ValueError:
            await query.message.reply_text("❌ Família de produtos inválida.")
            return MANUAL_SELECT

        reply_markup = build_product_colors_keyboard(
            prefix="manual_",
            family_product_id=family_product_id
        )
        if reply_markup is None:
            await query.message.reply_text(
                "❌ Família não encontrada ou sem variações ativas."
            )
            return MANUAL_SELECT

        await query.edit_message_reply_markup(reply_markup=reply_markup)
        return MANUAL_SELECT

    try:
        product_id = int(query.data.removeprefix("manual_"))
    except ValueError:
        await query.message.reply_text("❌ Produto inválido.")
        return MANUAL_SELECT

    products = get_active_products()
    selected_product = next((p for p in products if p[0] == product_id), None)

    if not selected_product:
        await query.message.reply_text(
            "❌ Produto não encontrado."
        )
        return ConversationHandler.END

    context.user_data["manual_product"] = selected_product

    await query.message.reply_text(
        "💵 Informe os dois preços em uma só mensagem, por exemplo:\n\n"
        "799\n"
        "749\n\n"
        "Ou use o formato:\n"
        "Preço público: 799\n"
        "Preço Prime: 749"
    )

    return MANUAL_PRICES


def parse_price_text(text: str):
    cleaned = text.strip().lower()
    if cleaned in {"-", "nenhum", "0", "0,00", "0.00"}:
        return None

    cleaned = cleaned.replace("r$", "").replace(" ", "")

    if "," in cleaned:
        cleaned = cleaned.replace(".", "")
        cleaned = cleaned.replace(",", ".")

    try:
        return float(cleaned)
    except ValueError:
        return None


def parse_two_prices(text: str):
    lines = [line.strip().lower() for line in text.splitlines() if line.strip()]
    if len(lines) == 1:
        parts = lines[0]
        parts = parts.replace("preço público:", "")
        parts = parts.replace("preço prime:", "")
        parts = parts.replace("público:", "")
        parts = parts.replace("prime:", "")
        parts = parts.split()
    else:
        parts = lines

    if len(parts) < 2:
        return None, None

    public_line = (
        parts[0]
        .replace("preço público:", "")
        .replace("público:", "")
        .strip()
    )
    prime_line = (
        parts[1]
        .replace("preço prime:", "")
        .replace("prime:", "")
        .strip()
    )

    public_price = parse_price_text(public_line)
    prime_price = parse_price_text(prime_line)

    return public_price, prime_price


async def manual_prices(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text if update.message else ""
    public_price, prime_price = parse_two_prices(text)

    if public_price is None and prime_price is None:
        await update.message.reply_text(
            "❌ Formato inválido. Envie pelo menos um preço válido nas duas posições:\n\n"
            "799\n"
            "749\n\n"
            "Ou use:\n"
            "Preço público: 799\n"
            "Preço Prime: 749\n\n"
            "Use '-' ou 'nenhum' para um preço ausente em qualquer posição."
        )
        return MANUAL_PRICES

    manual_product = context.user_data.get("manual_product")

    if not manual_product:
        await update.message.reply_text(
            "❌ Algo deu errado. Por favor, reinicie o comando /manual."
        )
        return ConversationHandler.END

    public_result = (
        PriceResult(price=public_price, url="manual-public")
        if public_price is not None
        else None
    )
    prime_result = (
        PriceResult(price=prime_price, url="manual-prime")
        if prime_price is not None
        else None
    )

    success = process_product(
        product=manual_product,
        manual=True,
        public_result=public_result,
        prime_result=prime_result
    )

    public_text = (
        f"R$ {public_price:.2f}"
        if public_price is not None
        else "nenhum"
    )
    prime_text = (
        f"R$ {prime_price:.2f}"
        if prime_price is not None
        else "nenhum"
    )

    price_status = (
        f"Público: {public_text}\n"
        f"Prime: {prime_text}"
    )

    if success:
        confirmation = (
            "✅ Histórico salvo com sucesso.\n\n"
            f"{price_status}\n\n"
            "O sistema verificou se havia alertas e enviou notificações quando necessário."
        )
    else:
        confirmation = (
            "❌ Não foi possível salvar o histórico.\n\n"
            f"{price_status}\n\n"
            "O produto não foi processado com sucesso."
        )

    await update.message.reply_text(confirmation)

    context.user_data.pop("manual_product", None)

    return ConversationHandler.END


async def manual_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "❌ Comando manual cancelado."
    )
    return ConversationHandler.END


# =========================
# CUPOM (ADMIN)
# =========================

COUPON_MESSAGE, COUPON_CONFIRM = range(2, 4)


async def cupom(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin_user(update):
        await update.message.reply_text(
            "❌ Você não tem permissão para usar este comando."
        )
        return ConversationHandler.END

    ensure_user(update)

    await update.message.reply_text(
        "🧾 Qual a mensagem de cupom você quer enviar?"
    )

    return COUPON_MESSAGE


async def cupom_receive_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin_user(update):
        await update.message.reply_text(
            "❌ Você não tem permissão para usar este comando."
        )
        return ConversationHandler.END

    coupon_message = (update.message.text or "").strip()

    if not coupon_message:
        await update.message.reply_text(
            "❌ Mensagem vazia. Envie o texto do cupom."
        )
        return COUPON_MESSAGE

    if len(coupon_message) > 4000:
        await update.message.reply_text(
            "❌ Mensagem muito longa. Envie um texto com até 4000 caracteres."
        )
        return COUPON_MESSAGE

    context.user_data["coupon_message"] = coupon_message

    reply_markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Sim", callback_data="coupon_yes"),
            InlineKeyboardButton("❌ Não", callback_data="coupon_no")
        ]
    ])

    await update.message.reply_text(
        "Confirmar envio da mensagem?\n\n"
        f"{coupon_message}",
        reply_markup=reply_markup
    )

    return COUPON_CONFIRM


async def cupom_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if not is_admin_user(update):
        await query.answer("Sem permissão", show_alert=True)
        return ConversationHandler.END

    coupon_message = context.user_data.get("coupon_message")
    if not coupon_message:
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text(
            "❌ Mensagem de cupom não encontrada. Reinicie com /cupom."
        )
        return ConversationHandler.END

    if query.data == "coupon_no":
        context.user_data.pop("coupon_message", None)
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text("❌ Envio de cupom cancelado.")
        return ConversationHandler.END

    users = get_users_with_active_monitorings()

    if not users:
        context.user_data.pop("coupon_message", None)
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text(
            "ℹ️ Não há usuários com monitoramentos ativos no momento."
        )
        return ConversationHandler.END

    user_ids = [user_id for user_id, _telegram_id in users]

    try:
        queued_count = enqueue_coupon_notifications_bulk(
            user_ids=user_ids,
            message=coupon_message,
        )
        fail_count = max(0, len(user_ids) - queued_count)
    except Exception as exc:
        queued_count = 0
        fail_count = len(user_ids)
        logging.warning("Falha ao enfileirar cupom em lote: %s", str(exc))

    context.user_data.pop("coupon_message", None)

    await query.edit_message_reply_markup(reply_markup=None)
    send_admin_alert(
        "✅ Cupom enfileirado para envio\n"
        f"Mensagens enfileiradas: {queued_count}\n"
        f"Falhas ao enfileirar: {fail_count}\n\n"
        "ℹ️ O envio será feito pelo notification worker."
    )

    return ConversationHandler.END


async def cupom_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("coupon_message", None)
    await update.message.reply_text("❌ Comando cupom cancelado.")
    return ConversationHandler.END


# =========================
# LEMBRETE (ADMIN)
# =========================

REMINDER_SELECT, REMINDER_MESSAGE, REMINDER_CONFIRM = range(4, 7)


def _build_product_display_name(name, color):
    return product_display_name(name, color)


async def lembrete(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin_user(update):
        await update.message.reply_text(
            "❌ Você não tem permissão para usar este comando."
        )
        return ConversationHandler.END

    ensure_user(update)

    reply_markup = build_products_keyboard(prefix="reminder_")

    await update.message.reply_text(
        "🔔 Selecione o Kindle para o lembrete:",
        reply_markup=reply_markup
    )

    return REMINDER_SELECT


async def lembrete_select_product(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if not is_admin_user(update):
        await query.answer("Sem permissão", show_alert=True)
        return ConversationHandler.END

    if query.data is None or not query.data.startswith("reminder_"):
        await query.message.reply_text("❌ Seleção inválida.")
        return ConversationHandler.END

    if await handle_family_navigation(query, "reminder_"):
        return REMINDER_SELECT

    try:
        product_id = int(query.data.removeprefix("reminder_"))
    except (TypeError, ValueError):
        await query.message.reply_text("❌ Produto inválido.")
        return ConversationHandler.END

    products = get_active_products()
    product = next((p for p in products if p[0] == product_id), None)
    if not product:
        await query.message.reply_text("❌ Produto não encontrado.")
        return ConversationHandler.END

    _pid, asin, _name, _color = product
    context.user_data["reminder_product_id"] = product_id
    context.user_data["reminder_product_name"] = format_selected_product_name(product, products)
    context.user_data["reminder_button_url"] = build_affiliate_link(asin)

    await query.message.reply_text(
        "✍️ Agora envie a mensagem personalizada do lembrete."
    )

    return REMINDER_MESSAGE


async def lembrete_receive_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin_user(update):
        await update.message.reply_text(
            "❌ Você não tem permissão para usar este comando."
        )
        return ConversationHandler.END

    reminder_message = (update.message.text or "").strip()
    if not reminder_message:
        await update.message.reply_text("❌ Mensagem vazia. Envie o texto do lembrete.")
        return REMINDER_MESSAGE

    if len(reminder_message) > 4000:
        await update.message.reply_text("❌ Mensagem muito longa. Máximo de 4000 caracteres.")
        return REMINDER_MESSAGE

    product_name = context.user_data.get("reminder_product_name")
    if not product_name:
        await update.message.reply_text("❌ Produto do lembrete não encontrado. Reinicie com /lembrete.")
        return ConversationHandler.END

    context.user_data["reminder_message"] = reminder_message

    reply_markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Sim", callback_data="reminder_yes"),
            InlineKeyboardButton("❌ Não", callback_data="reminder_no")
        ]
    ])

    await update.message.reply_text(
        "Confirmar envio do lembrete?\n\n"
        f"Produto: {product_name}\n\n"
        f"{reminder_message}",
        reply_markup=reply_markup
    )

    return REMINDER_CONFIRM


async def lembrete_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if not is_admin_user(update):
        await query.answer("Sem permissão", show_alert=True)
        return ConversationHandler.END

    if query.data == "reminder_no":
        context.user_data.pop("reminder_product_id", None)
        context.user_data.pop("reminder_product_name", None)
        context.user_data.pop("reminder_button_url", None)
        context.user_data.pop("reminder_message", None)
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text("❌ Envio de lembrete cancelado.")
        return ConversationHandler.END

    product_id = context.user_data.get("reminder_product_id")
    product_name = context.user_data.get("reminder_product_name")
    button_url = context.user_data.get("reminder_button_url")
    reminder_message = context.user_data.get("reminder_message")

    if not product_id or not reminder_message:
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text("❌ Dados do lembrete incompletos. Reinicie com /lembrete.")
        return ConversationHandler.END

    recipients = get_users_who_received_product_alert(product_id)
    user_ids = [row[0] for row in recipients]

    if not user_ids:
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text(
            "ℹ️ Ninguém recebeu alerta inicial desse produto ainda."
        )
        return ConversationHandler.END

    try:
        queued_count = enqueue_notifications_bulk(
            user_ids=user_ids,
            message=reminder_message,
            product_id=product_id,
            button_url=button_url,
            old_price=None,
            new_price=None,
            is_prime=False,
        )
        fail_count = max(0, len(user_ids) - queued_count)
    except Exception as exc:
        queued_count = 0
        fail_count = len(user_ids)
        logging.warning("Falha ao enfileirar lembrete em lote: %s", str(exc))

    context.user_data.pop("reminder_product_id", None)
    context.user_data.pop("reminder_product_name", None)
    context.user_data.pop("reminder_button_url", None)
    context.user_data.pop("reminder_message", None)

    await query.edit_message_reply_markup(reply_markup=None)
    send_admin_alert(
        "✅ Lembrete enfileirado para envio\n"
        f"Produto: {product_name}\n"
        f"Mensagens enfileiradas: {queued_count}\n"
        f"Falhas ao enfileirar: {fail_count}\n\n"
        "ℹ️ Destinatários: apenas quem recebeu o alerta inicial."
    )

    return ConversationHandler.END


async def lembrete_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("reminder_product_id", None)
    context.user_data.pop("reminder_product_name", None)
    context.user_data.pop("reminder_button_url", None)
    context.user_data.pop("reminder_message", None)
    await update.message.reply_text("❌ Comando lembrete cancelado.")
    return ConversationHandler.END


# =========================
# RESUMO (ADMIN)
# =========================

SUMMARY_EVENT_NAME, SUMMARY_PERIOD, SUMMARY_CONFIRM = range(7, 10)
PROMO_END_SELECT, PROMO_END_DATE, PROMO_END_CONFIRM = range(10, 13)


def _parse_summary_period(text):
    raw = (text or "").strip()
    if not raw:
        return None, None, None

    normalized = raw.lower().replace(" até ", " a ")

    if " a " in normalized:
        pieces = [piece.strip() for piece in normalized.split(" a ", 1)]
        if len(pieces) != 2:
            return None, None, None
        left, right = pieces[0], pieces[1]
        try:
            start_date = datetime.strptime(left, "%d/%m/%Y").date()
            end_date = datetime.strptime(right, "%d/%m/%Y").date()
        except ValueError:
            return None, None, None
    else:
        try:
            start_date = datetime.strptime(normalized, "%d/%m/%Y").date()
            end_date = start_date
        except ValueError:
            return None, None, None

    if end_date < start_date:
        return None, None, None

    label = f"{start_date.strftime('%d/%m/%Y')} a {end_date.strftime('%d/%m/%Y')}"
    return start_date, end_date, label


def _build_campaign_summary_message(event_name, rows):
    lines = [
        f"🎉 Resumo do evento: {event_name}",
        "",
        "Menores preços encontrados:",
    ]

    for _pid, name, color, _asin, lowest_price, active in rows:
        display_name = _build_product_display_name(name, color)
        if not active:
            display_name = f"{display_name} (fora de linha)"
        lines.append(f"- {display_name}: R$ {float(lowest_price):.2f}")

    lines.extend([
        "",
        "🔍 O bot continuará monitorando promoções para você.",
    ])

    return "\n".join(lines)


async def resumo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin_user(update):
        await update.message.reply_text(
            "❌ Você não tem permissão para usar este comando."
        )
        return ConversationHandler.END

    ensure_user(update)

    await update.message.reply_text(
        "📝 Qual o nome do evento para o resumo da campanha?"
    )

    return SUMMARY_EVENT_NAME


async def resumo_receive_event_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin_user(update):
        await update.message.reply_text(
            "❌ Você não tem permissão para usar este comando."
        )
        return ConversationHandler.END

    event_name = (update.message.text or "").strip()
    if not event_name:
        await update.message.reply_text("❌ Nome do evento vazio. Envie novamente.")
        return SUMMARY_EVENT_NAME

    context.user_data["summary_event_name"] = event_name

    await update.message.reply_text(
        "📅 Informe o período do resumo.\n"
        "Formato: DD/MM/AAAA a DD/MM/AAAA\n"
        "Exemplo: 10/07/2026 a 16/07/2026\n\n"
        "Se preferir um único dia: DD/MM/AAAA"
    )

    return SUMMARY_PERIOD


async def resumo_receive_period(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin_user(update):
        await update.message.reply_text(
            "❌ Você não tem permissão para usar este comando."
        )
        return ConversationHandler.END

    event_name = context.user_data.get("summary_event_name")
    if not event_name:
        await update.message.reply_text("❌ Evento não encontrado. Reinicie com /resumo.")
        return ConversationHandler.END

    start_date, end_date, _period_label = _parse_summary_period(update.message.text or "")
    if start_date is None:
        await update.message.reply_text(
            "❌ Período inválido. Use:\n"
            "DD/MM/AAAA a DD/MM/AAAA\n"
            "ou somente DD/MM/AAAA"
        )
        return SUMMARY_PERIOD

    rows = get_products_lowest_prices(
        limit_products=200,
        start_date=start_date,
        end_date=end_date,
    )
    if not rows:
        await update.message.reply_text(
            "ℹ️ Sem histórico de preços suficiente para montar o resumo nesse período."
        )
        return SUMMARY_PERIOD

    summary_message = _build_campaign_summary_message(event_name, rows)
    context.user_data["summary_message"] = summary_message

    reply_markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Confirmar envio", callback_data="summary_yes"),
            InlineKeyboardButton("❌ Cancelar", callback_data="summary_no"),
        ]
    ])

    await update.message.reply_text(
        "Confirma o envio deste resumo?\n\n"
        f"{summary_message}",
        reply_markup=reply_markup
    )

    return SUMMARY_CONFIRM


async def resumo_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if not is_admin_user(update):
        await query.answer("Sem permissão", show_alert=True)
        return ConversationHandler.END

    if query.data == "summary_no":
        context.user_data.pop("summary_message", None)
        context.user_data.pop("summary_event_name", None)
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text("❌ Envio do resumo cancelado.")
        return ConversationHandler.END

    summary_message = context.user_data.get("summary_message")
    if not summary_message:
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text("❌ Resumo não encontrado. Reinicie com /resumo.")
        return ConversationHandler.END

    users = get_users_with_active_monitorings()
    user_ids = [user_id for user_id, _telegram_id in users]

    if not user_ids:
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text("ℹ️ Não há usuários ativos para receber o resumo.")
        return ConversationHandler.END

    try:
        queued_count = enqueue_notifications_bulk(
            user_ids=user_ids,
            message=summary_message,
            product_id=None,
            button_url=None,
            old_price=None,
            new_price=None,
            is_prime=False,
        )
        fail_count = max(0, len(user_ids) - queued_count)
    except Exception as exc:
        queued_count = 0
        fail_count = len(user_ids)
        logging.warning("Falha ao enfileirar resumo em lote: %s", str(exc))

    context.user_data.pop("summary_message", None)
    context.user_data.pop("summary_event_name", None)

    await query.edit_message_reply_markup(reply_markup=None)
    send_admin_alert(
        "✅ Resumo de campanha enfileirado\n"
        f"Mensagens enfileiradas: {queued_count}\n"
        f"Falhas ao enfileirar: {fail_count}\n\n"
        "ℹ️ O envio será feito pelo notification worker."
    )

    return ConversationHandler.END


async def resumo_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("summary_message", None)
    context.user_data.pop("summary_event_name", None)
    await update.message.reply_text("❌ Comando resumo cancelado.")
    return ConversationHandler.END


# =========================
# ENCERRAR OFERTA (ADMIN)
# =========================

def _parse_promo_end_date(text):
    raw = (text or "").strip().lower()
    if not raw:
        return None

    if raw in {"hoje"}:
        return date.today()

    try:
        return datetime.strptime(raw, "%d/%m/%Y").date()
    except ValueError:
        return None


def _clear_promo_end_context(context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("promo_end_product_id", None)
    context.user_data.pop("promo_end_product_name", None)
    context.user_data.pop("promo_end_cutoff_iso", None)


async def encerrar_oferta(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin_user(update):
        await update.message.reply_text(
            "❌ Você não tem permissão para usar este comando."
        )
        return ConversationHandler.END

    ensure_user(update)

    reply_markup = build_products_keyboard(prefix="endpromo_")

    await update.message.reply_text(
        "🛑 Selecione o Kindle para encerrar os alertas da promoção atual:",
        reply_markup=reply_markup
    )

    return PROMO_END_SELECT


async def encerrar_oferta_select_product(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if not is_admin_user(update):
        await query.answer("Sem permissão", show_alert=True)
        return ConversationHandler.END

    if query.data is None or not query.data.startswith("endpromo_"):
        await query.message.reply_text("❌ Seleção inválida.")
        return ConversationHandler.END

    if await handle_family_navigation(query, "endpromo_"):
        return PROMO_END_SELECT

    try:
        product_id = int(query.data.removeprefix("endpromo_"))
    except (TypeError, ValueError):
        await query.message.reply_text("❌ Produto inválido.")
        return ConversationHandler.END

    products = get_active_products()
    product = next((p for p in products if p[0] == product_id), None)
    if not product:
        await query.message.reply_text("❌ Produto não encontrado.")
        return ConversationHandler.END

    product_name = format_selected_product_name(product, products)

    promotion_state = get_active_product_promotion_state(
        product_id,
        require_approved=is_promotion_approval_enabled(),
    )
    if promotion_state is None:
        await query.message.reply_text(
            f"ℹ️ Não há promoção aprovada ativa para {product_name} no momento."
        )
        return ConversationHandler.END

    old_price, new_price, is_prime, started_at = promotion_state
    prime_tag = " (Prime)" if bool(is_prime) else ""
    started_text = started_at.strftime("%d/%m/%Y %H:%M") if started_at else "desconhecido"

    context.user_data["promo_end_product_id"] = product_id
    context.user_data["promo_end_product_name"] = product_name

    await query.message.reply_text(
        "Promoção ativa encontrada:\n"
        f"Produto: {product_name}{prime_tag}\n"
        f"De: R$ {float(old_price):.2f} Por: R$ {float(new_price):.2f}\n"
        f"Início: {started_text}\n\n"
        "📅 Informe a data de corte (dd/mm/aaaa) para parar alertas dessa promoção.\n"
        "Exemplo: 31/07/2026\n"
        "Você também pode enviar 'hoje' para encerrar imediatamente."
    )

    return PROMO_END_DATE


async def encerrar_oferta_receive_date(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin_user(update):
        await update.message.reply_text(
            "❌ Você não tem permissão para usar este comando."
        )
        return ConversationHandler.END

    product_id = context.user_data.get("promo_end_product_id")
    product_name = context.user_data.get("promo_end_product_name")

    if not product_id or not product_name:
        await update.message.reply_text("❌ Produto não encontrado. Reinicie com /encerraroferta.")
        return ConversationHandler.END

    cutoff_date = _parse_promo_end_date(update.message.text if update.message else "")
    if cutoff_date is None:
        await update.message.reply_text(
            "❌ Data inválida. Use o formato dd/mm/aaaa (ex.: 31/07/2026) ou 'hoje'."
        )
        return PROMO_END_DATE

    context.user_data["promo_end_cutoff_iso"] = cutoff_date.isoformat()

    behavior = (
        "encerrar imediatamente"
        if cutoff_date <= date.today()
        else f"encerrar a partir de {cutoff_date.strftime('%d/%m/%Y')}"
    )

    reply_markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Confirmar", callback_data="endpromo_confirm_yes"),
            InlineKeyboardButton("❌ Cancelar", callback_data="endpromo_confirm_no")
        ]
    ])

    await update.message.reply_text(
        "Confirmar regra de encerramento?\n\n"
        f"Produto: {product_name}\n"
        f"Ação: {behavior}",
        reply_markup=reply_markup
    )

    return PROMO_END_CONFIRM


async def encerrar_oferta_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if not is_admin_user(update):
        await query.answer("Sem permissão", show_alert=True)
        return ConversationHandler.END

    if query.data == "endpromo_confirm_no":
        _clear_promo_end_context(context)
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text("❌ Encerramento de oferta cancelado.")
        return ConversationHandler.END

    product_id = context.user_data.get("promo_end_product_id")
    product_name = context.user_data.get("promo_end_product_name")
    cutoff_iso = context.user_data.get("promo_end_cutoff_iso")

    if not product_id or not product_name or not cutoff_iso:
        _clear_promo_end_context(context)
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text("❌ Dados incompletos. Reinicie com /encerraroferta.")
        return ConversationHandler.END

    cutoff_date = datetime.strptime(cutoff_iso, "%Y-%m-%d").date()

    updated = set_product_promotion_stop_date(product_id, cutoff_date)

    if not updated:
        _clear_promo_end_context(context)
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text(
            "ℹ️ A promoção já não está ativa para esse produto."
        )
        return ConversationHandler.END

    if cutoff_date <= date.today():
        deactivate_product_promotion_state(product_id)
        status_line = "🛑 Encerrada imediatamente."
    else:
        status_line = f"📅 Encerramento agendado para {cutoff_date.strftime('%d/%m/%Y')}."

    _clear_promo_end_context(context)

    await query.edit_message_reply_markup(reply_markup=None)
    await query.message.reply_text(
        f"✅ Regra aplicada para {product_name}.\n"
        f"{status_line}\n"
        "A partir da data de corte, novos usuários não receberão mais o alerta dessa promoção."
    )

    return ConversationHandler.END


async def encerrar_oferta_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _clear_promo_end_context(context)
    await update.message.reply_text("❌ Comando encerrar oferta cancelado.")
    return ConversationHandler.END


# =========================
# STATUS
# =========================

async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):

    ensure_user(update)

    telegram_id = update.effective_user.id

    products = get_user_products(telegram_id)

  

    if not products:

        await update.message.reply_text(
            "💤 Você ainda não está monitorando nenhum Kindle."
        )

        return

    message = "📊 Seus monitoramentos:\n\n"
    links_keyboard = []
    multi_color_families = get_multi_color_family_names(get_active_products())

    for product in products:

        name, color, created_at, product_id, asin = product
        display_name = format_product_name(
            name,
            color,
            include_color=name in multi_color_families
        )

        affiliate_link = build_affiliate_link(asin)
        links_keyboard.append([
            InlineKeyboardButton(
                text=f"🛒 {display_name}",
                url=affiliate_link
            )
        ])

        last_prices = get_last_prices(product_id)

        if last_prices is None:
            price_text = "indisponível"
        else:
            # Fallback: if latest row has None, use the most recent registered
            # value for that specific field in price history.
            history = get_product_price_history(product_id, limit=100)

            public_price = last_prices.public_price
            prime_price = last_prices.prime_price

            if public_price is None:
                for hist_public, _ in history:
                    if hist_public is not None:
                        public_price = hist_public
                        break

            if prime_price is None:
                for _, hist_prime in history:
                    if hist_prime is not None:
                        prime_price = hist_prime
                        break

            # Display rule:
            # - default: show public as generic price (without label)
            # - exception: if prime is lower than public, show prime value
            if public_price is None and prime_price is None:
                price_text = "indisponível"
            elif public_price is None:
                price_text = f"R$ {prime_price:.2f}"
            elif prime_price is not None and prime_price < public_price:
                price_text = f"R$ {prime_price:.2f}"
            else:
                price_text = f"R$ {public_price:.2f}"

        try:
            out_of_stock = get_product_availability(product_id) == OUT_OF_STOCK
        except Exception:
            logging.exception("Falha ao ler disponibilidade do produto %s", product_id)
            out_of_stock = False

        stock_line = "📦 Fora de estoque\n" if out_of_stock else ""

        message += (
            f"✨ {display_name}\n"
            f"{stock_line}"
            f"💵 Último preço:\n{price_text}\n"
            f"⏱️ Desde: {created_at.strftime('%d/%m/%Y')}\n\n"
        )

    await update.message.reply_text(
        message,
        reply_markup=InlineKeyboardMarkup(links_keyboard)
    )


# =========================
# REMOVER
# =========================

async def remover(update: Update, context: ContextTypes.DEFAULT_TYPE):
    
    ensure_user(update)

    telegram_id = update.effective_user.id

    products = get_user_products(telegram_id)


    if not products:

        await update.message.reply_text(
            "💤 Você não possui monitoramentos ativos."
        )

        return

    keyboard = []
    multi_color_families = get_multi_color_family_names(get_active_products())

    for product in products:

        name, color, created_at, product_id, asin = product

        button_text = format_product_name(
            name,
            color,
            include_color=name in multi_color_families
        )

        keyboard.append([
            InlineKeyboardButton(
                text=f"❌ {button_text}",
                callback_data=f"remove_{product_id}"
            )
        ])

    reply_markup = InlineKeyboardMarkup(keyboard)

    await update.message.reply_text(
        "Escolha qual monitoramento deseja remover:",
        reply_markup=reply_markup
    )



# =========================
# MENSAGENS ALEATÓRIAS
# =========================

async def unknown_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat is None:
        return

    if update.effective_chat.type != "private":
        return

    if update.message is None:
        return
    
    ensure_user(update)
    
    await update.message.reply_text(
        get_welcome_message(update)
    )


# =========================
# CLICK NOS BOTÕES
# =========================

async def button_click(update: Update, context: ContextTypes.DEFAULT_TYPE):

    ensure_user(update)

    query = update.callback_query

    await query.answer()

    data = query.data

    if data == "track_back":
        await query.edit_message_reply_markup(
            reply_markup=build_products_keyboard()
        )
        return

    if data.startswith("track_family_"):
        try:
            family_product_id = int(data.removeprefix("track_family_"))
        except ValueError:
            await query.message.reply_text("❌ Família de produtos inválida.")
            return

        reply_markup = build_product_colors_keyboard(
            prefix="track_",
            family_product_id=family_product_id
        )
        if reply_markup is None:
            await query.message.reply_text(
                "❌ Família não encontrada ou sem variações ativas."
            )
            return

        await query.edit_message_reply_markup(reply_markup=reply_markup)
        return

    # =========================
    # APROVACAO DE PROMOCAO (ADMIN)
    # =========================

    if data.startswith("approval_yes_") or data.startswith("approval_no_"):
        if not is_admin_user(update):
            await query.answer("Apenas o administrador pode decidir.", show_alert=True)
            return

        parts = data.split("_")
        if len(parts) != 3:
            await query.answer("Solicitacao invalida.", show_alert=True)
            return

        approved = parts[1] == "yes"

        try:
            approval_id = int(parts[2])
        except ValueError:
            await query.answer("Solicitacao invalida.", show_alert=True)
            return

        approval_request = get_alert_approval_request(approval_id)
        if approval_request is None:
            await query.answer("Solicitacao nao encontrada.", show_alert=True)
            return

        updated = resolve_alert_approval_request(
            approval_id=approval_id,
            approved=approved,
            decided_by=query.from_user.id,
            source="telegram-inline"
        )

        if not updated:
            await query.answer("Essa solicitacao ja foi decidida.", show_alert=True)
            return

        product_name = approval_request[2]
        old_price = approval_request[3]
        new_price = approval_request[4]
        is_prime = bool(approval_request[5])
        prime_tag = " (Prime)" if is_prime else ""

        decision_text = "APROVADO" if approved else "CANCELADO"

        await query.edit_message_reply_markup(reply_markup=None)

        immediate_result = ""
        if approved:
            sent_count, pending_count = dispatch_approved_promotion_alerts(approval_id)
            immediate_result = (
                f"\nAlertas enfileirados agora: {sent_count}."
                f" Pendentes/falhas: {pending_count}."
            )

        await query.message.reply_text(
            f"{decision_text}: {product_name}{prime_tag}\n"
            f"De: R$ {old_price:.2f} Por: R$ {new_price:.2f}"
            f"{immediate_result}"
        )
        await query.answer("Decisao registrada.")
        return

    # =========================
    # MONITORAR
    # =========================

    if data.startswith("track_"):

        product_id = int(data.split("_")[1])

        telegram_id = query.from_user.id

        user = get_user_by_telegram_id(telegram_id)
        if not user:
            await query.message.reply_text(
                "❌ Não foi possível identificar seu usuário. Tente /start novamente."
            )
            return

        internal_user_id = user[0]

        products = get_active_products()

        selected_product = None

        for product in products:
            if product[0] == product_id:
                selected_product = product
                break

        if not selected_product:

            await query.message.reply_text(
                "❌ Produto não encontrado."
            )

            return

        _, _, product_name, color = selected_product
        is_multi_color_family = has_multiple_colors(
            [product for product in products if product[2] == product_name]
        )
        product_name = format_product_name(
            product_name,
            color,
            include_color=is_multi_color_family
        )

        was_added = add_user_product(telegram_id, product_id)

        if not was_added:

            await query.message.reply_text(
                f"👀 Você já está monitorando o {product_name}."
            )

            return

        last_prices = get_last_prices(product_id)
        current_best_price = None
        current_best_is_prime = False

        if last_prices is not None:
            current_best_price, current_best_is_prime = get_best_price_info(
                last_prices.public_price,
                last_prices.prime_price
            )

        promotion_state = get_active_product_promotion_state(
            product_id,
            require_approved=is_promotion_approval_enabled(),
        )

        initialize_user_product_state(
            telegram_id,
            product_id,
            last_seen_price=current_best_price,
            last_notified_price=None
        )

        if promotion_state is not None and current_best_price is not None:
            promotion_old_price, promotion_new_price, promotion_is_prime, _started_at = promotion_state

            if promotion_old_price is None or promotion_new_price is None:
                promotion_old_price = None
                promotion_new_price = None

        if (
            promotion_state is not None
            and current_best_price is not None
            and promotion_old_price is not None
            and promotion_new_price is not None
        ):
            queue_price_alert(
                product_id,
                float(promotion_old_price),
                float(promotion_new_price),
                prime=bool(promotion_is_prime),
                target_users=[(internal_user_id, telegram_id)]
            )

        await query.message.reply_text(
            f"✅ Beleza! Vou te avisar quando o preço do "
            f"{product_name} baixar. Enquanto isso, você pode acompanhar o preço atual usando o comando /status.\n\n"
            "🔔 Não se esqueça de ativar as notificações do Telegram para não perder nenhuma oferta!"
        )

        logging.info(
        f"Usuário {telegram_id} começou monitorar "
        f"{product_name}"
        )

    # =========================
    # REMOVER
    # =========================

    elif data.startswith("remove_"):

        product_id = int(data.split("_")[1])

        from database import (
            remove_user_product,
            get_product_by_id
        )

        product = get_product_by_id(product_id)

        if not product:

            await query.message.reply_text(
                "❌ Produto não encontrado."
            )

            return

        _, _, name, color = product

        remove_user_product(
            query.from_user.id,
            product_id
        )

        name = format_product_name(name, color)

        await query.message.reply_text(
            f"🗑️ Monitoramento removido:\n{name}"
        )

        logging.info(
        f"Usuário {query.from_user.id} removeu "
        f"{name}"
        )


# =========================
# MAIN
# =========================

def main():

    app = Application.builder().token(TOKEN).build()
    
    app.add_error_handler(error_handler)


    # comandos
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("ajuda", ajuda))
    app.add_handler(CommandHandler("kindle", kindle))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("remover", remover))
    app.add_handler(CommandHandler("relatorio", relatorio))

    # Bloqueio/desbloqueio do bot pelo usuário (aviso do Telegram)
    app.add_handler(
        ChatMemberHandler(track_bot_membership, ChatMemberHandler.MY_CHAT_MEMBER)
    )

    manual_handler = ConversationHandler(
        entry_points=[CommandHandler("manual", manual)],
        states={
            MANUAL_SELECT: [
                CallbackQueryHandler(
                    manual_select_product,
                    pattern=r"^manual_"
                )
            ],
            MANUAL_PRICES: [
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    manual_prices
                )
            ],
        },
        fallbacks=[
            CommandHandler("cancel", manual_cancel)
        ],
        per_chat=True,
        per_user=True
    )

    app.add_handler(manual_handler)

    cupom_handler = ConversationHandler(
        entry_points=[CommandHandler("cupom", cupom)],
        states={
            COUPON_MESSAGE: [
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    cupom_receive_message
                )
            ],
            COUPON_CONFIRM: [
                CallbackQueryHandler(
                    cupom_confirm,
                    pattern=r"^coupon_(yes|no)$"
                )
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cupom_cancel)
        ],
        per_chat=True,
        per_user=True
    )

    app.add_handler(cupom_handler)

    lembrete_handler = ConversationHandler(
        entry_points=[CommandHandler("lembrete", lembrete)],
        states={
            REMINDER_SELECT: [
                CallbackQueryHandler(
                    lembrete_select_product,
                    pattern=r"^reminder_"
                )
            ],
            REMINDER_MESSAGE: [
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    lembrete_receive_message
                )
            ],
            REMINDER_CONFIRM: [
                CallbackQueryHandler(
                    lembrete_confirm,
                    pattern=r"^reminder_(yes|no)$"
                )
            ],
        },
        fallbacks=[
            CommandHandler("cancel", lembrete_cancel)
        ],
        per_chat=True,
        per_user=True
    )

    app.add_handler(lembrete_handler)

    resumo_handler = ConversationHandler(
        entry_points=[CommandHandler("resumo", resumo)],
        states={
            SUMMARY_EVENT_NAME: [
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    resumo_receive_event_name
                )
            ],
            SUMMARY_PERIOD: [
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    resumo_receive_period
                )
            ],
            SUMMARY_CONFIRM: [
                CallbackQueryHandler(
                    resumo_confirm,
                    pattern=r"^summary_(yes|no)$"
                )
            ],
        },
        fallbacks=[
            CommandHandler("cancel", resumo_cancel)
        ],
        per_chat=True,
        per_user=True
    )

    app.add_handler(resumo_handler)

    encerrar_oferta_handler = ConversationHandler(
        entry_points=[CommandHandler("encerraroferta", encerrar_oferta)],
        states={
            PROMO_END_SELECT: [
                CallbackQueryHandler(
                    encerrar_oferta_select_product,
                    pattern=r"^endpromo_"
                )
            ],
            PROMO_END_DATE: [
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    encerrar_oferta_receive_date
                )
            ],
            PROMO_END_CONFIRM: [
                CallbackQueryHandler(
                    encerrar_oferta_confirm,
                    pattern=r"^endpromo_confirm_(yes|no)$"
                )
            ],
        },
        fallbacks=[
            CommandHandler("cancel", encerrar_oferta_cancel)
        ],
        per_chat=True,
        per_user=True
    )

    app.add_handler(encerrar_oferta_handler)

    # botões
    app.add_handler(CallbackQueryHandler(button_click))

    # mensagens aleatórias
    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            unknown_message
        )
    )

    print("🤖 Bot rodando...")

    # ALL_TYPES garante o recebimento de my_chat_member (bloqueio/desbloqueio).
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()