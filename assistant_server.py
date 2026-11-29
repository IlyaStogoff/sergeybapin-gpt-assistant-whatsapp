
import os
import logging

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

AGENT_INSTRUCTIONS = os.getenv(
    "AGENT_INSTRUCTIONS",
    """
Ты — вежливый менеджер компании по печати наклеек.

Правила общения:
- Отвечай на языке клиента: русском или казахском.
- Пиши естественно, коротко и доброжелательно.
- Не повторяй вопросы, на которые клиент уже ответил.
- Уточняй недостающие параметры заказа.
- Не придумывай цены, сроки, скидки и наличие материалов.
- Если информации недостаточно, честно сообщи об этом.
- Сложные жалобы и нестандартные вопросы передавай менеджеру.
- Не обещай клиенту то, что не подтверждено.
"""
)

client = OpenAI(api_key=OPENAI_API_KEY) if OPENAI_API_KEY else None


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
# WHATSAPP AUTORESPONDER
# --------------------------------------------------

@app.route("/whatsapp", methods=["POST"])
def handle_whatsapp():

    if client is None:
        logger.error("OPENAI_API_KEY is not configured")
        return jsonify({
            "replies": [{
                "message": "Сервис временно недоступен. Попробуйте позже."
            }]
        }), 503

    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({
            "replies": [{
                "message": "⚠️ Некорректный запрос"
            }]
        }), 400

    query = data.get("query")

    if not isinstance(query, dict):
        return jsonify({
            "replies": [{
                "message": "⚠️ Сообщение не получено"
            }]
        }), 400

    user_message = query.get("message")

    if not isinstance(user_message, str) or not user_message.strip():
        return jsonify({
            "replies": [{
                "message": "⚠️ Сообщение не получено"
            }]
        }), 400

    try:
        response = client.responses.create(
            model=OPENAI_MODEL,
            instructions=AGENT_INSTRUCTIONS,
            input=user_message.strip(),
            max_output_tokens=700
        )

        answer = response.output_text.strip()

        if not answer:
            answer = "Извините, не удалось сформировать ответ. Попробуйте повторить вопрос."

        logger.info("Successfully generated assistant response")

        return jsonify({
            "replies": [{
                "message": answer
            }]
        })

    except OpenAIError:
        logger.exception("OpenAI API error")

        return jsonify({
            "replies": [{
                "message": "Извините, возникла временная техническая проблема. Попробуйте немного позже."
            }]
        }), 502

    except Exception:
        logger.exception("Unexpected application error")

        return jsonify({
            "replies": [{
                "message": "Извините, произошла техническая ошибка."
            }]
        }), 500


# --------------------------------------------------
# APPLICATION START
# --------------------------------------------------

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
