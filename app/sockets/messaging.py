"""Authenticated Flask-SocketIO handlers for buyer-seller messaging.

Security guarantees:
- Rejects unauthenticated or deactivated users at 'connect'.
- Derives sender identity strictly from the server-side Flask session.
- Verifies conversation participant membership before join, send, or read.
- Persists every message in MongoDB before emitting to the conversation room.
"""

from flask import session
from flask_socketio import emit, join_room, leave_room

from app.services.auth_service import get_user_by_id
from app.services.message_service import (
    is_conversation_participant,
    mark_conversation_read,
    send_message,
)
from app.services.notification_service import (
    get_unread_count as get_unread_notif_count,
    mark_notification_read,
)


def _room_name(conversation_id):
    return f"conv:{conversation_id}"


def _user_room(user_id):
    return f"user:{user_id}"


def _authenticated_user():
    user_id = session.get("user_id")
    if not user_id:
        return None
    user = get_user_by_id(user_id)
    if not user or not user.get("is_active", True):
        return None
    return user


def register_messaging_handlers(socketio):
    """Attach authenticated Socket.IO messaging event handlers (idempotent)."""
    existing = socketio.server.handlers.get("/", {}) if socketio.server else {}
    if "join_conversation" in existing:
        return

    @socketio.on("connect")
    def handle_connect():
        user = _authenticated_user()
        if user is None:
            return False  # Reject unauthenticated socket connections
        # Join user's private notification room strictly using server session ID
        join_room(_user_room(user["_id"]))
        emit("connected", {"status": "ok"})

    @socketio.on("notification_read")
    def handle_notification_read(data):
        user = _authenticated_user()
        if user is None:
            emit("error_event", {"error": "Authentication required."})
            return
        notif_id = (data or {}).get("notification_id", "")
        mark_notification_read(notif_id, user["_id"])
        emit(
            "notification_count_updated",
            {"unread_count": get_unread_notif_count(user["_id"])},
            to=_user_room(user["_id"]),
        )

    @socketio.on("join_conversation")
    def handle_join_conversation(data):
        user = _authenticated_user()
        if user is None:
            emit("error_event", {"error": "Authentication required."})
            return

        conv_id = (data or {}).get("conversation_id", "")
        if not is_conversation_participant(conv_id, user["_id"]):
            emit("error_event", {"error": "You do not have access to this conversation."})
            return

        join_room(_room_name(conv_id))
        mark_conversation_read(conv_id, user["_id"])
        emit("joined_conversation", {"conversation_id": conv_id})

    @socketio.on("leave_conversation")
    def handle_leave_conversation(data):
        conv_id = (data or {}).get("conversation_id", "")
        if conv_id:
            leave_room(_room_name(conv_id))

    @socketio.on("send_message")
    def handle_send_message(data):
        user = _authenticated_user()
        if user is None:
            emit("error_event", {"error": "Authentication required."})
            return

        payload = data or {}
        conv_id = payload.get("conversation_id", "")
        raw_body = payload.get("message", "")

        # Sender identity ALWAYS comes from server-side session, never client payload
        msg, err = send_message(conv_id, user["_id"], raw_body)
        if err:
            emit("error_event", {"error": err})
            return

        emit("receive_message", msg, to=_room_name(conv_id))

    @socketio.on("mark_as_read")
    def handle_mark_as_read(data):
        user = _authenticated_user()
        if user is None:
            emit("error_event", {"error": "Authentication required."})
            return

        conv_id = (data or {}).get("conversation_id", "")
        ok, err = mark_conversation_read(conv_id, user["_id"])
        if not ok:
            emit("error_event", {"error": "Unable to mark conversation as read."})
            return

        emit(
            "messages_read",
            {"conversation_id": conv_id, "reader_id": str(user["_id"])},
            to=_room_name(conv_id),
        )
