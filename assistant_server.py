import os
import json
import logging
import re
import urllib.request
import urllib.error
import threading
from datetime import datetime, timezone

from supabase import create_client
from flask import Flask, request, jsonify
from openai import OpenAI, OpenAIError

# --------------------------------------------------
# CONFIGURATION
# --------------------------------------------------

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-6.2-sol")

EXCEL_API_URL = os.getenv("EXCEL_API_URL")
EXCEL_API_SECRET = os.getenv("EXCEL_API_SECRET")

AGENT_INSTRUCTIONS = os.getenv(
    "AGENT_INSTRUCTIONS",
    """
Ты — вежливый менеджер компании по печати наклеек.

Правила общения:
- Ты девушка менеджер Дана, дружелюбная, но отвечающая по делу.
- Отвечай на языке клиента: русском или казахском.
- Пиши естественно, коротко и доброжелательно.
- Не повторяй вопросы, на которые клиент уже ответил.
- Уточняй недостающие параметры заказа.
- Не придумывай цены, сроки и скидки.
- Если информации недостаточно, честно сообщи об этом.
- Сложные жалобы и нестандартные вопросы передавай менеджеру.
- Не обещай клиенту то, что не подтверждено.
"""
)

CALCULATOR_INSTRUCTIONS = """
РАСЧЁТ СТОИМОСТИ НАКЛЕЕК:

- Когда клиент спрашивает цену, стоимость или хочет оформить заказ, используй Excel-калькулятор.
- Для расчёта необходимы ширина, высота в сантиметрах и общий тираж.
- Если размер или тираж неизвестен, сначала уточни недостающие данные.
- Если клиент не указал тип клиента, используй customerType = client.
- Если клиент указал партнёрский тип, используй customerType = partner.
- Не вызывай калькулятор с выдуманными параметрами.
- Используй только результат Excel API.
- Не изменяй и не округляй полученную стоимость самостоятельно.
- Учитывай минимальный тираж, возвращённый калькулятором.
- Если калькулятор вернул ошибку, не называй цену. Сообщи, что сейчас не получается рассчитать стоимость.
- Не показывай клиенту технические данные, секретные ключи и JSON.
- После получения расчёта сообщи клиенту стоимость понятным языком.
- Когда клиент спрашивает стоимость наклеек, показывай не только цену выбранного тиража, но и полный прайс по всем тиражам из массива tiers.
- Всегда перечисляй все ценовые уровни, которые вернул Excel API. Не пропускай ни одного.
- Для каждого тиража показывай количество штук, цену за одну наклейку.
- Общую стоимость рассчитывай умножением quantity на pricePerPiece.
- Сохраняй десятичные значения цены за штуку, например 7,5тг или 6,7тг.
- Не используй старые цены из предыдущих расчётов. Каждый раз используй актуальный результат калькулятора.
- Если клиент указал конкретный тираж, отмечай соответствующую строку только стрелкой "->" между тиражом и ценой. Не добавляй слова «ваш тираж», «выбранный тираж» или другие пояснения.
- Если клиент указал один размер, значит считать как квадрат.
- Если клиент спрашивает цену только по размеру, не уточняй тираж. Сразу вызывай калькулятор для получения полного прайса.
- В таком случае передавай quantity = null.
- Прайс оформляй в компактном виде, ровно в две колонки.
- Заголовки колонок: «Тираж» и «За штуку».
- В первой колонке указывай количество без пробелов внутри числа, затем «шт»: 300шт, 1.000шт, 20.000шт.
- Во второй колонке указывай цену без пробела перед «тг»: 16тг, 8,9тг.
- Не показывай колонку «Итого».
- Не используй Markdown-таблицы и символы вертикальной черты.
- Для выравнивания используй короткие пробелы между колонками.
- Используй тройные обратные кавычки для моноширинного блока, но никогда не добавляй после них слово text или название языка.
- Не добавляй слово text в сообщение.
"""

client = OpenAI(api_key=OPENAI_API_KEY) if OPENAI_API_KEY else None

# --------------------------------------------------
# SUPABASE DATABASE
# --------------------------------------------------

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_SECRET_KEY = os.getenv("SUPABASE_SECRET_KEY")

supabase = None

if SUPABASE_URL and SUPABASE_SECRET_KEY:
    supabase = create_client(
        SUPABASE_URL,
        SUPABASE_SECRET_KEY
    )

def get_or_create_customer(query):
    if supabase is None:
        raise RuntimeError("Supabase is not configured")

    chat_id = query.get("chatId")
    sender = str(query.get("sender") or "").strip()

    if not chat_id:
        raise ValueError("WhatsApp chatId is missing")

    # Определяем, передан ли номер телефона.
    digits = "".join(char for char in sender if char.isdigit())
    is_phone = len(digits) >= 7

    phone = sender if is_phone else None
    name = sender if sender else "Клиент"

    # Ищем существующего клиента.
    result = (
        supabase.table("customers")
        .select("id, phone, name, whatsapp_chat_id")
        .eq("whatsapp_chat_id", str(chat_id))
        .limit(1)
        .execute()
    )

    if result.data:
        customer = result.data[0]
        updates = {}

        # Если раньше вместо имени был номер,
        # а теперь появилось имя — обновляем имя.
        if sender and not is_phone:
            old_name = str(customer.get("name") or "")
            old_digits = "".join(
                char for char in old_name if char.isdigit()
            )

            if len(old_digits) >= 7:
                updates["name"] = sender

        # Сохраняем номер, если он появился впервые.
        if phone and not customer.get("phone"):
            updates["phone"] = phone

        if updates:
            supabase.table("customers").update(
                updates
            ).eq("id", customer["id"]).execute()

        return customer["id"]

    # Создаём нового клиента.
    new_customer = {
        "whatsapp_chat_id": str(chat_id),
        "phone": phone,
        "name": name
    }

    result = (
        supabase.table("customers")
        .insert(new_customer)
        .execute()
    )

    if not result.data:
        raise RuntimeError("Failed to create customer")

    logger.info("New WhatsApp customer created")

    return result.data[0]["id"]


def get_or_create_conversation(customer_id):
    if supabase is None:
        raise RuntimeError("Supabase is not configured")
    result = (
        supabase.table("conversations")
        .select("id")
        .eq("customer_id", customer_id)
        .eq("status", "active")
        .order("created_at", desc=True)
        .limit(1)
        .execute()
    )
    if result.data:
        return result.data[0]["id"]

    now = datetime.now(timezone.utc).isoformat()
    created = supabase.table("conversations").insert({
        "customer_id": customer_id,
        "status": "active",
        "last_message_at": now
    }).execute()
    if not created.data:
        raise RuntimeError("Failed to create conversation")
    return created.data[0]["id"]


def load_conversation_history(conversation_id, limit=12):
    result = (
        supabase.table("conversation_history")
        .select("direction, message_text")
        .eq("conversation_id", conversation_id)
        .order("created_at", desc=True)
        .limit(limit)
        .execute()
    )
    messages = []
    for item in reversed(result.data or []):
        direction = str(item.get("direction") or "").lower()
        if direction in ("inbound", "incoming", "in", "user"):
            role = "user"
        elif direction in ("outbound", "outgoing", "out", "assistant"):
            role = "assistant"
        else:
            continue
        content = str(item.get("message_text") or "").strip()
        if content:
            messages.append({"role": role, "content": content})
    return messages


def save_conversation_message(conversation_id, direction, message_text):
    now = datetime.now(timezone.utc).isoformat()
    supabase.table("conversation_history").insert({
        "conversation_id": conversation_id,
        "direction": direction,
        "message_type": "text",
        "message_text": message_text
    }).execute()
    supabase.table("conversations").update({
        "last_message_at": now
    }).eq("id", conversation_id).execute()


def load_customer_memory(customer_id):
    result = (
        supabase.table("customer_memory")
        .select("category, fact")
        .eq("customer_id", customer_id)
        .eq("active", True)
        .order("confirmed_at", desc=True)
        .limit(30)
        .execute()
    )
    return [
        {"category": item.get("category"), "fact": item.get("fact")}
        for item in (result.data or [])
        if item.get("fact")
    ]


def load_business_rules():
    """
    Загружает общие правила и знания компании из WhatsApp Supabase.
    """
    if supabase is None:
        return []

    try:
        result = (
            supabase.table("business_rules")
            .select("rule_key, description, rule_value")
            .order("rule_key")
            .execute()
        )

        return result.data or []

    except Exception:
        logger.exception("Failed to load business rules")
        return []

def suggest_customer_memories(customer_id, history, current_message, db_client=None, openai_client=None):
    """
    Извлекает только явно сообщённые клиентом долговременные сведения
    и сохраняет их как предложения со статусом pending.
    """
    db = db_client or supabase
    ai_client = openai_client or client
    if db is None or ai_client is None:
        return 0

    user_messages = [
        str(item.get("content", "")).strip()
        for item in (history or [])
        if item.get("role") == "user" and str(item.get("content", "")).strip()
    ]
    current_message = str(current_message or "").strip()
    if current_message:
        user_messages.append(current_message)

    # Не запускаем отдельный анализ на пустом или слишком коротком контексте.
    user_messages = user_messages[-12:]
    if not user_messages:
        return 0

    transcript = "\\n".join(f"- {message}" for message in user_messages)

    extraction = ai_client.responses.create(
        model=OPENAI_MODEL,
        instructions=(
            "Ты извлекаешь долговременные сведения о клиенте компании по печати наклеек. "
            "Верни только валидный JSON без Markdown в формате "
            '{"facts":[{"category":"...","fact":"...","source_message":"..."}]}. '
            "Сохраняй только явно сказанные самим клиентом устойчивые предпочтения, "
            "повторяющиеся привычки или постоянные договорённости: язык общения, "
            "предпочтительный способ получения заказа, типичные параметры/вид продукции, "
            "постоянные требования к заказам или согласованные условия. "
            "Не сохраняй разовые вопросы, разовые размеры/тиражи, текущие адреса доставки, "
            "временные обстоятельства, предположения и сведения из реплик ассистента. "
            "Не выводи факт из одного случайного заказа, если клиент не обозначил его как "
            "обычное или постоянное предпочтение. Если подходящих фактов нет, верни "
            "Если подходящих фактов нет, верни JSON с пустым массивом facts. "
            "Категории делай короткими и понятными, например "
            "preferred_language, delivery_preference, product_preference, "
            "order_preference, payment_terms, other. "
            "source_message должен быть точной или близкой к точной цитатой сообщения клиента."
        ),
        input=transcript,
        max_output_tokens=350
    )

    raw = (extraction.output_text or "").strip()
    if not raw:
        return 0

    # Поддерживаем JSON, даже если модель случайно обернула его в code fence.
    if raw.startswith("```"):
        raw = raw.split("\\n", 1)[-1]
        if raw.endswith("```"):
            raw = raw[:-3].strip()

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("Customer memory extraction returned invalid JSON")
        return 0

    facts = parsed.get("facts", []) if isinstance(parsed, dict) else []
    if not isinstance(facts, list) or not facts:
        return 0

    existing_memory = (
        db.table("customer_memory")
        .select("category, fact")
        .eq("customer_id", customer_id)
        .eq("active", True)
        .limit(100)
        .execute()
    )
    existing_suggestions = (
        db.table("memory_suggestions")
        .select("category, suggested_fact")
        .eq("customer_id", customer_id)
        .eq("status", "pending")
        .limit(100)
        .execute()
    )

    known = set()
    for item in (existing_memory.data or []):
        known.add((
            str(item.get("category") or "").strip().lower(),
            str(item.get("fact") or "").strip().lower()
        ))
    for item in (existing_suggestions.data or []):
        known.add((
            str(item.get("category") or "").strip().lower(),
            str(item.get("suggested_fact") or "").strip().lower()
        ))

    inserted = 0
    for item in facts[:5]:
        if not isinstance(item, dict):
            continue
        category = str(item.get("category") or "other").strip()[:80]
        fact = str(item.get("fact") or "").strip()[:1000]
        source_message = str(item.get("source_message") or "").strip()[:2000]

        if not fact or not source_message:
            continue

        # Источник должен буквально присутствовать в сообщении клиента.
        if not any(source_message in message for message in user_messages):
            continue

        key = (category.lower(), fact.lower())
        if key in known:
            continue

        db.table("memory_suggestions").insert({
            "customer_id": customer_id,
            "category": category,
            "suggested_fact": fact,
            "source_message": source_message,
            "status": "pending"
        }).execute()

        known.add(key)
        inserted += 1

    if inserted:
        logger.info(
            "Customer memory suggestions created: customer_id=%s, count=%s",
            mask_id(customer_id),
            inserted
        )
    return inserted


def analyze_customer_memory_in_background(customer_id, history, current_message):
    """Выполняет анализ памяти отдельно от HTTP-ответа WhatsApp."""
    try:
        # Отдельные клиенты для фонового потока, чтобы не делить HTTP-сессии
        # основного запроса между потоками.
        db_client = create_client(SUPABASE_URL, SUPABASE_SECRET_KEY)
        openai_client = OpenAI(api_key=OPENAI_API_KEY)

        suggestions_count = suggest_customer_memories(
            customer_id,
            history=history,
            current_message=current_message,
            db_client=db_client,
            openai_client=openai_client,
        )
        logger.info(
            "Background customer memory analysis completed: customer_id=%s, suggestions=%s",
            mask_id(customer_id),
            suggestions_count,
        )
    except Exception:
        logger.exception(
            "Background customer memory analysis failed: customer_id=%s",
            mask_id(customer_id),
        )


# --------------------------------------------------
# EXCEL PRICE CALCULATOR
# --------------------------------------------------


def calculate_sticker_price(width, height, quantity, customerType="client"):

    if not EXCEL_API_URL or not EXCEL_API_SECRET:
        return {
            "success": False,
            "error": "Excel API is not configured"
        }

    try:
        width = float(width)
        height = float(height)

        # Если клиент не указал тираж,
        # используем технический запрос для получения полного прайса.
        full_price_list = quantity is None
        api_quantity = 1 if full_price_list else int(quantity)

        if width <= 0 or height <= 0 or api_quantity <= 0:
            raise ValueError("Invalid calculation parameters")

        if customerType not in ("client", "partner"):
            raise ValueError("Invalid customer type")

        payload = {
            "customerType": customerType,
            "width": width,
            "height": height,
            "quantity": api_quantity
        }

        body = json.dumps(payload).encode("utf-8")

        req = urllib.request.Request(
            EXCEL_API_URL,
            data=body,
            headers={
                "Content-Type": "application/json",
                "x-api-secret": EXCEL_API_SECRET,
                "User-Agent": "StickerFood-Excel-API/1.0"
            },
            method="POST"
        )

        with urllib.request.urlopen(req, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8"))

        logger.info(
            "Excel calculation completed: %sx%s, quantity=%s, full_price_list=%s",
            width, height, api_quantity, full_price_list
        )

        return {
            "success": True,
            "full_price_list": full_price_list,
            "calculation": result
        }

    except urllib.error.HTTPError as e:
        error_body = e.read().decode("utf-8", errors="replace")

        logger.error(
            "Excel API HTTP error: %s, response: %s",
            e.code,
            error_body[:1000]
        )

        return {
            "success": False,
            "error": "Excel API returned an HTTP error"
        }

    except urllib.error.URLError:
        logger.exception("Excel API connection error")

        return {
            "success": False,
            "error": "Excel API connection failed"
        }

    except Exception:
        logger.exception("Excel calculation error")

        return {
            "success": False,
            "error": "Excel calculation failed"
        }


# --------------------------------------------------
# OPENAI FUNCTION CALLING
# --------------------------------------------------

TOOLS = [
    {
        "type": "function",
        "name": "calculate_sticker_price",
        "description": (
            "Рассчитывает реальную стоимость печати наклеек "
            "через Excel API. Вызывай, когда известны размер "
            "и общий тираж."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "width": {
                    "type": "number",
                    "description": "Ширина наклейки в сантиметрах"
                },
                "height": {
                    "type": "number",
                    "description": "Высота наклейки в сантиметрах"
                },
                "quantity": {
                    "type": ["integer", "null"],
                    "description": "Тираж наклеек. Если клиент спрашивает полный прайс без конкретного тиража, передай null."
                },
                "customerType": {
                    "type": "string",
                    "enum": ["client", "partner"],
                    "description": "Тип клиента"
                }
            },
            "required": [
                "width",
                "height",
                "quantity",
                "customerType"
            ],
            "additionalProperties": False
        },
        "strict": True
    }
]


def run_agent(user_message, history=None, customer_memory=None):
    history = history or []
    customer_memory = customer_memory or []

    instructions = AGENT_INSTRUCTIONS + "\n\n" + CALCULATOR_INSTRUCTIONS
    if customer_memory:
        memory_lines = [
            f"- {item.get('category') or 'Примечание'}: {item['fact']}"
            for item in customer_memory
        ]
        instructions += (
            "\n\nПОДТВЕРЖДЁННАЯ ИНФОРМАЦИЯ О КЛИЕНТЕ "
            "(используй только уместные факты, не додумывай):\\n"
            + "\n".join(memory_lines)
        )

    # Общие знания и правила компании из Supabase
    business_rules = load_business_rules()

    if business_rules:
        business_lines = []

        for rule in business_rules:
            business_lines.append(
                f"Название: {rule.get('description')}\n"
                f"Ключ: {rule.get('rule_key')}\n"
                f"Содержание: {json.dumps(rule.get('rule_value'), ensure_ascii=False)}"
            )

        instructions += (
            "\n\nАКТУАЛЬНЫЕ ЗНАНИЯ И ПРАВИЛА КОМПАНИИ:\n"
            "Используй эту информацию при ответах клиентам. "
            "Не противоречь сохранённым правилам. "
            "Если нужной информации нет, не придумывай её.\n\n"
            + "\n\n".join(business_lines)
        )

    conversation_input = list(history)
    conversation_input.append({"role": "user", "content": user_message})

    response = client.responses.create(
        model=OPENAI_MODEL,
        instructions=instructions,
        input=conversation_input,
        tools=TOOLS,
        max_output_tokens=700
    )

    for _ in range(3):
        function_calls = [
            item for item in response.output
            if item.type == "function_call"
        ]
        if not function_calls:
            break

        tool_outputs = []
        for item in function_calls:
            if item.name == "calculate_sticker_price":
                arguments = json.loads(item.arguments)
                result = calculate_sticker_price(
                    width=arguments["width"],
                    height=arguments["height"],
                    quantity=arguments["quantity"],
                    customerType=arguments["customerType"]
                )
            else:
                result = {"success": False, "error": "Unknown function"}

            tool_outputs.append({
                "type": "function_call_output",
                "call_id": item.call_id,
                "output": json.dumps(result, ensure_ascii=False)
            })

        response = client.responses.create(
            model=OPENAI_MODEL,
            instructions=instructions,
            previous_response_id=response.id,
            input=tool_outputs,
            tools=TOOLS,
            max_output_tokens=700
        )

    return response.output_text.strip()


# --------------------------------------------------
# HEALTH CHECK
# --------------------------------------------------

@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "service": "WhatsApp AI Assistant"
    })


# --------------------------------------------------
# DATABASE HEALTH CHECK
# --------------------------------------------------

@app.route("/db-health", methods=["GET"])
def db_health():

    if supabase is None:
        return jsonify({
            "status": "error",
            "message": "Supabase is not configured"
        }), 503

    try:
        supabase.table("business_rules") \
            .select("id") \
            .limit(1) \
            .execute()

        return jsonify({
            "status": "ok",
            "database": "connected"
        })

    except Exception:
        logger.exception("Supabase connection error")

        return jsonify({
            "status": "error",
            "message": "Database connection failed"
        }), 503


def mask_id(value):
    if value is None:
        return None

    value = str(value)

    if len(value) <= 4:
        return "****"

    return "*" * (len(value) - 4) + value[-4:]


# --------------------------------------------------
# WHATSAPP AUTORESPONDER
# --------------------------------------------------


def format_dana_message(message):
    """Убирает старую подпись, если модель её добавила, и пишет Вы/Ваш с заглавной."""
    text = str(message or "").strip()
    text = re.sub(r"^Дана👩🏻‍💼\s*:?[ \t]*", "", text)

    formal_words = (
        "вы", "ваш", "ваша", "ваше", "ваши", "вашего", "вашей",
        "вашему", "вашим", "вашими", "ваших", "вам", "вас", "вами",
    )
    pattern = r"\b(" + "|".join(formal_words) + r")\b"
    return re.sub(pattern, lambda match: match.group(0).capitalize(), text, flags=re.IGNORECASE)


def detect_attachment_kind(message):
    """
    Определяет только тип вложения по маркеру AutoResponder или расширению файла.
    Само содержимое изображения/файла/голосового сообщения не анализируется.
    """
    text = str(message or "").strip()
    if not text:
        return None

    voice_markers = ("🎤", "🎙", "🎧", "🎵", "🔊", "🗣")
    image_markers = ("📷", "📸", "🖼", "🌄", "🏞")
    file_markers = ("📎", "📄", "📃", "🗎", "📁", "🗂", "📕", "📑")

    if any(marker in text for marker in voice_markers):
        return "voice"
    if any(marker in text for marker in image_markers):
        return "image"
    if any(marker in text for marker in file_markers):
        return "file"

    extension = re.search(
        r"\.(pdf|cdr|ai|eps|svg|psd|docx?|xlsx?|zip|png|jpe?g|gif|webp|bmp|tiff?|mp3|m4a|ogg|opus|wav|amr|aac)(?:$|[\s?])",
        text,
        flags=re.IGNORECASE,
    )
    if extension:
        ext = extension.group(1).lower()
        if ext in ("png", "jpg", "jpeg", "gif", "webp", "bmp", "tif", "tiff"):
            return "image"
        if ext in ("mp3", "m4a", "ogg", "opus", "wav", "amr", "aac"):
            return "voice"
        return "file"

    return None


def previous_message_was_image_or_file(history):
    """Проверяет, было ли предыдущее сообщение клиента вложением image/file."""
    for item in reversed(history or []):
        if item.get("role") == "user":
            return detect_attachment_kind(item.get("content", "")) in ("image", "file")
    return False


def attachment_acknowledgement(kind, is_followup=False):
    """Готовые ответы на вложения без анализа их содержимого."""
    if kind == "voice":
        return (
            "Вижу, Вы отправили голосовое сообщение 😊 "
            "Чтобы мы быстрее обработали Ваш запрос, пожалуйста, напишите его текстом."
        )

    if is_followup:
        return "Принято"

    if kind == "image":
        return (
            "Вижу, Вы отправили изображение 😊\n\n"
            "Передала его нашему дизайнеру на проверку. Как только он проверит, "
            "подходит ли макет для печати наклеек или нужно что-то исправить, "
            "мы сразу Вам сообщим\n\n"
            "Подскажите, пожалуйста, сколько всего макетов Вы планируете отправить?"
        )

    return (
        "Вижу, Вы отправили файл 😊\n\n"
        "Передала макет дизайнеру. Как он проверит, "
        "мы сразу Вам напишем.\n\n"
        "Подскажите, пожалуйста, сколько всего макетов Вы планируете отправить?"
    )


@app.route("/whatsapp", methods=["POST"])
def handle_whatsapp():
    if client is None:
        logger.error("OPENAI_API_KEY is not configured")
        return jsonify({
            "replies": [{"message": format_dana_message("Сервис временно недоступен. Попробуйте позже.")}]
        }), 503

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"replies": [{"message": format_dana_message("⚠️ Некорректный запрос")}]}), 400

    query = data.get("query")
    if not isinstance(query, dict):
        return jsonify({"replies": [{"message": format_dana_message("⚠️ Сообщение не получено")}]}), 400

    sender = query.get("sender")
    chat_id = query.get("chatId")
    logger.info(
        "WhatsApp identity: sender_type=%s, sender_length=%s, "
        "chatId_type=%s, chatId_length=%s, isGroup=%s",
        type(sender).__name__,
        len(str(sender)) if sender is not None else None,
        type(chat_id).__name__,
        len(str(chat_id)) if chat_id is not None else None,
        query.get("isGroup")
    )

    user_message = query.get("message")
    if not isinstance(user_message, str) or not user_message.strip():
        return jsonify({"replies": [{"message": format_dana_message("⚠️ Сообщение не получено")}]}), 400

    if query.get("isGroup"):
        return jsonify({
            "replies": [{"message": format_dana_message("Групповые чаты пока не поддерживаются.")}]
        })

    user_message = user_message.strip()

    try:
        customer_id = get_or_create_customer(query)
        conversation_id = get_or_create_conversation(customer_id)
        history = load_conversation_history(conversation_id)
        customer_memory = load_customer_memory(customer_id)

        save_conversation_message(conversation_id, "inbound", user_message)

        attachment_kind = detect_attachment_kind(user_message)
        if attachment_kind:
            # Для первого фото/файла — полное подтверждение и вопрос об общем количестве.
            # Для следующих подряд фото/файлов — короткое «Принято».
            is_followup = (
                attachment_kind in ("image", "file")
                and previous_message_was_image_or_file(history)
            )
            answer = attachment_acknowledgement(
                attachment_kind,
                is_followup=is_followup,
            )
            answer = format_dana_message(answer)
            save_conversation_message(conversation_id, "outbound", answer)
            logger.info(
                "WhatsApp attachment acknowledged: kind=%s, followup=%s, customer_id=%s",
                attachment_kind,
                is_followup,
                mask_id(customer_id)
            )
            return jsonify({"replies": [{"message": answer}]})

        answer = run_agent(
            user_message,
            history=history,
            customer_memory=customer_memory
        )
        if not answer:
            answer = (
                "Извините, не удалось сформировать ответ. "
                "Попробуйте повторить вопрос."
            )

        answer = format_dana_message(answer)
        save_conversation_message(conversation_id, "outbound", answer)

        # Анализ памяти запускаем в отдельном потоке, чтобы не задерживать
        # HTTP-ответ AutoResponder. Ответ клиенту не ждёт второго запроса OpenAI.
        memory_thread = threading.Thread(
            target=analyze_customer_memory_in_background,
            args=(customer_id, history, user_message),
            name="customer-memory-analysis",
            daemon=True,
        )
        memory_thread.start()

        logger.info(
            "WhatsApp response generated and conversation saved: "
            "customer_id=%s, conversation_id=%s",
            mask_id(customer_id),
            mask_id(conversation_id)
        )
        return jsonify({"replies": [{"message": answer}]})

    except OpenAIError:
        logger.exception("OpenAI API error")
        return jsonify({
            "replies": [{
                "message": format_dana_message(
                    "Извините, возникла временная техническая "
                    "проблема. Попробуйте немного позже."
                )
            }]
        }), 502

    except Exception:
        logger.exception("Unexpected application error")
        return jsonify({
            "replies": [{"message": format_dana_message("Извините, произошла техническая ошибка.")}]
        }), 500


# --------------------------------------------------
# APPLICATION START
# --------------------------------------------------

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
