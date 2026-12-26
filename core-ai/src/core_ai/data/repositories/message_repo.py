"""Message repository for PostgreSQL/Supabase chat persistence with client IP tracking and 48-hour TTL auto-deletion."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, List, Optional

from core_ai.data.postgres import get_db_connection

logger = logging.getLogger("core_ai.data.repositories.message_repo")

DEFAULT_MESSAGE_TTL_HOURS = 48


class MessageRepository:
    """Handles chat message persistence in public.messages by client IP/session and auto-deletes expired records."""

    def __init__(self, ttl_hours: int = DEFAULT_MESSAGE_TTL_HOURS) -> None:
        self.ttl_hours = ttl_hours
        self._last_cleanup_time = 0.0

    async def record_chat_turn(
        self,
        conversation_id: Optional[int | str],
        client_ip: str,
        user_message: str,
        bot_message: str,
        status: str = "answered",
        confidence_score: float = 0.90,
        retrieved_chunk_ids: Optional[List[int]] = None,
        account_id: Optional[int] = None,
        session_id: Optional[str] = None,
    ) -> Optional[int]:
        """Saves a user-bot conversation turn to public.messages linked to client_ip and conversation_id.

        If conversation_id is missing, invalid, or expired (>48h), automatically finds or creates
        an active conversation for this client_ip / session within the 48-hour window.
        """
        valid_conv_id: Optional[int] = None
        if conversation_id:
            try:
                valid_conv_id = int(conversation_id)
            except (ValueError, TypeError):
                valid_conv_id = None

        raw_session_id = session_id or (str(conversation_id) if valid_conv_id is None and conversation_id else None)

        # Map status to allowed enum in check constraint: answered, not_found, auto_generated, out_of_topic
        db_status = "answered"
        if status in ("not_found", "out_of_topic", "auto_generated"):
            db_status = status
        elif status in ("degraded", "fallback", "clarified"):
            db_status = "not_found"

        try:
            async with get_db_connection("vnua") as conn:
                # 1. Check if provided numeric conversation_id is valid and active within 48h
                if valid_conv_id:
                    exists = await conn.fetchval(
                        """
                        SELECT id FROM public.conversations
                        WHERE id = $1 AND started_at >= NOW() - INTERVAL '48 hours';
                        """,
                        valid_conv_id,
                    )
                    if not exists:
                        valid_conv_id = None

                # 2. Check if active conversation exists for this session_id within 48h
                if valid_conv_id is None and raw_session_id:
                    valid_conv_id = await conn.fetchval(
                        """
                        SELECT id FROM public.conversations
                        WHERE session_id = $1 AND started_at >= NOW() - INTERVAL '48 hours'
                        ORDER BY started_at DESC LIMIT 1;
                        """,
                        raw_session_id,
                    )

                # 3. Check if active conversation exists for this client_ip within 48h.
                # Only without a session id: browsers behind one NAT/Docker IP would otherwise
                # be merged into another chat, and feedback lookups by session id would miss.
                if valid_conv_id is None and not raw_session_id and client_ip and client_ip != "127.0.0.1":
                    valid_conv_id = await conn.fetchval(
                        """
                        SELECT id FROM public.conversations
                        WHERE client_ip = $1 AND started_at >= NOW() - INTERVAL '48 hours'
                        ORDER BY started_at DESC LIMIT 1;
                        """,
                        client_ip,
                    )

                # 4. Create new conversation if none active
                if valid_conv_id is None:
                    valid_conv_id = await conn.fetchval(
                        """
                        INSERT INTO public.conversations (account_id, client_ip, session_id, started_at)
                        VALUES ($1, $2, $3, NOW())
                        RETURNING id;
                        """,
                        account_id,
                        client_ip,
                        raw_session_id,
                    )

                # 5. Insert User Message with client_ip
                await conn.execute(
                    """
                    INSERT INTO public.messages (conversation_id, client_ip, sender, content, status, created_at)
                    VALUES ($1, $2, 'user', $3, 'answered', NOW());
                    """,
                    valid_conv_id,
                    client_ip,
                    user_message,
                )

                # 6. Insert Bot Message with client_ip, status, confidence, citations
                await conn.execute(
                    """
                    INSERT INTO public.messages (
                        conversation_id, client_ip, sender, content, status, confidence_score, retrieved_chunk_ids, created_at
                    )
                    VALUES ($1, $2, 'bot', $3, $4, $5, $6, NOW());
                    """,
                    valid_conv_id,
                    client_ip,
                    bot_message,
                    db_status,
                    confidence_score,
                    retrieved_chunk_ids or [],
                )

            # Trigger non-blocking opportunistic cleanup if > 15 minutes since last cleanup
            now = time.monotonic()
            if now - self._last_cleanup_time > 900:
                self._last_cleanup_time = now
                asyncio.create_task(self.cleanup_expired_messages())

            return valid_conv_id

        except Exception as exc:
            # Persistence failure must NEVER fail the user request
            logger.warning("Failed to persist chat messages to public.messages: %s", exc)
            return valid_conv_id

    async def get_recent_history_by_session(
        self, session_id: str, limit: int = 6
    ) -> List[Dict[str, str]]:
        """Retrieves recent turns of one conversation session within the 48-hour window."""
        if not session_id:
            return []
        try:
            async with get_db_connection("vnua") as conn:
                rows = await conn.fetch(
                    f"""
                    SELECT m.sender, m.content
                    FROM public.messages m
                    JOIN public.conversations c ON c.id = m.conversation_id
                    WHERE c.session_id = $1
                      AND m.created_at >= NOW() - INTERVAL '{self.ttl_hours} hours'
                    ORDER BY m.id DESC
                    LIMIT $2;
                    """,
                    session_id,
                    limit,
                )
                history = []
                for row in reversed(rows):
                    role = "assistant" if row["sender"] == "bot" else "user"
                    history.append({"role": role, "content": row["content"]})
                return history
        except Exception as exc:
            logger.warning("Failed to fetch session history from DB: %s", exc)
            return []

    async def cleanup_expired_messages(self) -> int:
        """Deletes messages older than the configured TTL (default 48 hours).

        Also cleans up empty conversations whose messages have expired.
        """
        try:
            async with get_db_connection("vnua") as conn:
                # 1. Delete messages older than 48 hours
                del_result = await conn.execute(
                    f"DELETE FROM public.messages WHERE created_at < NOW() - INTERVAL '{self.ttl_hours} hours';"
                )
                deleted_count = 0
                if del_result and "DELETE" in del_result:
                    try:
                        deleted_count = int(del_result.split()[-1])
                    except (IndexError, ValueError):
                        deleted_count = 0

                # 2. Delete conversations older than 48h that have no messages left
                await conn.execute(
                    f"""
                    DELETE FROM public.conversations
                    WHERE started_at < NOW() - INTERVAL '{self.ttl_hours} hours'
                      AND NOT EXISTS (
                          SELECT 1 FROM public.messages WHERE conversation_id = conversations.id
                      );
                    """
                )

                if deleted_count > 0:
                    logger.info("48-Hour TTL Cleanup: Purged %d expired messages from DB", deleted_count)
                return deleted_count
        except Exception as exc:
            logger.warning("48-Hour TTL message cleanup encountered an error: %s", exc)
            return 0

    async def get_messages_by_conversation(
        self, conversation_id: int | str, limit: int = 50
    ) -> List[Dict[str, Any]]:
        """Retrieves messages for a conversation ordered chronologically."""
        if not conversation_id:
            return []

        valid_conv_id: Optional[int] = None
        try:
            valid_conv_id = int(str(conversation_id).replace("conv_", ""))
        except ValueError:
            valid_conv_id = None

        str_conv = str(conversation_id)
        try:
            async with get_db_connection("vnua") as conn:
                # If non-numeric, resolve conversation_id via session_id
                if valid_conv_id is None:
                    valid_conv_id = await conn.fetchval(
                        "SELECT id FROM public.conversations WHERE session_id = $1 ORDER BY started_at DESC LIMIT 1;",
                        str_conv,
                    )

                if valid_conv_id is None:
                    return []

                rows = await conn.fetch(
                    """
                    SELECT id, sender, content, status, confidence_score, retrieved_chunk_ids, created_at
                    FROM public.messages
                    WHERE conversation_id = $1
                    ORDER BY id ASC
                    LIMIT $2;
                    """,
                    valid_conv_id,
                    limit,
                )
                messages = []
                for r in rows:
                    messages.append({
                        "id": r["id"],
                        "role": "assistant" if r["sender"] == "bot" else "user",
                        "content": r["content"],
                        "status": r["status"],
                        "confidence_score": float(r["confidence_score"]) if r["confidence_score"] is not None else None,
                        "retrieved_chunk_ids": r["retrieved_chunk_ids"],
                        "created_at": r["created_at"].isoformat() if r["created_at"] else None,
                    })
                return messages
        except Exception as exc:
            logger.warning("Failed to fetch messages for conversation %s: %s", conversation_id, exc)
            return []

    async def delete_conversation(self, conversation_id: int | str) -> bool:
        """Deletes messages and conversation row for this conversation."""
        if not conversation_id:
            return False

        valid_conv_id: Optional[int] = None
        try:
            valid_conv_id = int(str(conversation_id).replace("conv_", ""))
        except ValueError:
            valid_conv_id = None

        str_conv = str(conversation_id)
        # Clear RAM session memory if present
        try:
            from core_ai.data.memory_store import get_session_memory_store
            get_session_memory_store().delete_session(str_conv)
        except Exception as mem_exc:
            logger.debug("Could not clear session memory store: %s", mem_exc)

        try:
            async with get_db_connection("vnua") as conn:
                if valid_conv_id is None:
                    valid_conv_id = await conn.fetchval(
                        "SELECT id FROM public.conversations WHERE session_id = $1;",
                        str_conv,
                    )
                if valid_conv_id is not None:
                    await conn.execute("DELETE FROM public.messages WHERE conversation_id = $1;", valid_conv_id)
                    await conn.execute("DELETE FROM public.conversations WHERE id = $1;", valid_conv_id)
                    return True
                return False
        except Exception as exc:
            logger.warning("Failed to delete conversation %s: %s", conversation_id, exc)
            return False


_global_message_repo: Optional[MessageRepository] = None


def get_message_repository() -> MessageRepository:
    """Returns singleton MessageRepository instance."""
    global _global_message_repo
    if _global_message_repo is None:
        _global_message_repo = MessageRepository()
    return _global_message_repo
