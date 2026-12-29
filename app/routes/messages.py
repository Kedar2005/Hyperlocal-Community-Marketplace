"""Messages Blueprint: inbox, start conversation, thread view, history API, HTTP send fallback."""

from flask import Blueprint, flash, g, jsonify, redirect, render_template, request, url_for

from app.services.message_service import (
    MESSAGES_PER_PAGE,
    get_conversation_for_user,
    get_or_create_conversation,
    list_messages,
    list_user_conversations,
    mark_conversation_read,
    send_message,
)
from app.utils.decorators import login_required
from app.utils.security import parse_object_id

messages_bp = Blueprint("messages", __name__)


@messages_bp.route("/messages")
@login_required
def inbox():
    search = request.args.get("search", "").strip()
    conversations = list_user_conversations(g.current_user["_id"], search=search)
    return render_template(
        "messages.html",
        conversations=conversations,
        active_conversation=None,
        message_page=None,
        search=search,
    )


@messages_bp.route("/messages/start/<product_id>", methods=["POST"])
@login_required
def start(product_id):
    if parse_object_id(product_id) is None:
        return render_template("404.html"), 404

    conv_id, err = get_or_create_conversation(product_id, g.current_user["_id"])
    if err:
        flash(err, "warn" if "yourself" in err else "error")
        return redirect(url_for("products.details", product_id=product_id))

    return redirect(url_for("messages.conversation", conversation_id=conv_id))


@messages_bp.route("/messages/<conversation_id>")
@login_required
def conversation(conversation_id):
    if parse_object_id(conversation_id) is None:
        return render_template("404.html"), 404

    active, err = get_conversation_for_user(conversation_id, g.current_user["_id"])
    if err == "Forbidden":
        return render_template("403.html"), 403
    if err == "NotFound" or not active:
        return render_template("404.html"), 404

    mark_conversation_read(conversation_id, g.current_user["_id"])
    active["unread_count"] = 0

    page = request.args.get("page", 1, type=int) or 1
    message_page, msg_err = list_messages(
        conversation_id, g.current_user["_id"], page=page, per_page=MESSAGES_PER_PAGE
    )
    if msg_err == "Forbidden":
        return render_template("403.html"), 403

    search = request.args.get("search", "").strip()
    conversations = list_user_conversations(g.current_user["_id"], search=search)

    return render_template(
        "messages.html",
        conversations=conversations,
        active_conversation=active,
        message_page=message_page,
        search=search,
    )


@messages_bp.route("/messages/<conversation_id>/history")
@login_required
def history_api(conversation_id):
    if parse_object_id(conversation_id) is None:
        return jsonify({"error": "Conversation not found."}), 404

    page = request.args.get("page", 1, type=int) or 1
    data, err = list_messages(
        conversation_id, g.current_user["_id"], page=page, per_page=MESSAGES_PER_PAGE
    )
    if err == "Forbidden":
        return jsonify({"error": "Forbidden."}), 403
    if err == "NotFound" or data is None:
        return jsonify({"error": "Conversation not found."}), 404

    return jsonify(data), 200


@messages_bp.route("/messages/<conversation_id>/send", methods=["POST"])
@login_required
def send_http(conversation_id):
    if parse_object_id(conversation_id) is None:
        return (jsonify({"error": "Conversation not found."}), 404) if request.is_json else (render_template("404.html"), 404)

    if request.is_json:
        raw_body = (request.get_json(silent=True) or {}).get("message", "")
    else:
        raw_body = request.form.get("message", "")

    msg, err = send_message(conversation_id, g.current_user["_id"], raw_body)
    if err == "Forbidden":
        return (jsonify({"error": "Forbidden."}), 403) if request.is_json else (render_template("403.html"), 403)
    if err == "Conversation not found.":
        return (jsonify({"error": err}), 404) if request.is_json else (render_template("404.html"), 404)
    if err:
        status = 429 if "too quickly" in err else 400
        if request.is_json:
            return jsonify({"error": err}), status
        flash(err, "error")
        return redirect(url_for("messages.conversation", conversation_id=conversation_id))

    if request.is_json:
        return jsonify({"message": msg}), 201
    return redirect(url_for("messages.conversation", conversation_id=conversation_id))


@messages_bp.route("/messages/<conversation_id>/read", methods=["POST"])
@login_required
def mark_read_http(conversation_id):
    if parse_object_id(conversation_id) is None:
        return jsonify({"error": "Conversation not found."}), 404

    ok, err = mark_conversation_read(conversation_id, g.current_user["_id"])
    if err == "Forbidden":
        return jsonify({"error": "Forbidden."}), 403
    if not ok:
        return jsonify({"error": "Conversation not found."}), 404
    return jsonify({"status": "ok"}), 200
