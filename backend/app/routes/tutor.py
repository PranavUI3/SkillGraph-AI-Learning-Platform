import json
import uuid
from datetime import datetime
from typing import List, Optional
from fastapi import APIRouter, HTTPException, status, Depends
from fastapi.responses import StreamingResponse
from app.database.connection import get_database
from app.core.security import get_current_user_id
from app.services.groq_service import groq_service
from app.models.tutor import (
    ChatRequest, ChatResponse, ChatMessage, ConversationSummary, ConversationDetail
)

router = APIRouter(prefix="/api/tutor", tags=["AI Tutor"])


def _prepare_conversation(user_id: str, payload: ChatRequest):
    """Load or initialize a tutor conversation and prepare LLM context."""
    db = get_database()
    conv_col = db["tutor_conversations"]
    now = datetime.utcnow()

    conversation_id = payload.conversation_id
    if not conversation_id:
        conversation_id = str(uuid.uuid4())
        conv_doc = None
    else:
        conv_doc = conv_col.find_one({"conversation_id": conversation_id, "user_id": user_id})

    messages_history = []
    if conv_doc and "messages" in conv_doc:
        messages_history = list(conv_doc["messages"])

    user_msg = {
        "id": str(uuid.uuid4()),
        "role": "user",
        "content": payload.message.strip(),
        "timestamp": now,
    }
    messages_history.append(user_msg)

    # Send last 12 messages for rich context without overloading tokens
    llm_history = [
        {"role": m["role"], "content": m["content"]}
        for m in messages_history[-12:]
    ]

    title = conv_doc.get("title") if conv_doc else None
    if not title:
        clean_prompt = payload.message.strip().replace("\n", " ")
        title = clean_prompt[:35] + ("..." if len(clean_prompt) > 35 else "")

    return conv_col, conversation_id, messages_history, llm_history, title, now


def _save_conversation(
    conv_col,
    user_id: str,
    conversation_id: str,
    title: str,
    proficiency_level: str,
    messages_history: list,
    reply_text: str,
    created_at: datetime,
    assistant_now: datetime,
    assistant_msg_id: str,
):
    """Append assistant message and upsert conversation thread in MongoDB."""
    assistant_msg = {
        "id": assistant_msg_id,
        "role": "assistant",
        "content": reply_text,
        "timestamp": assistant_now,
    }
    updated_messages = messages_history + [assistant_msg]

    conv_col.update_one(
        {"conversation_id": conversation_id, "user_id": user_id},
        {
            "$set": {
                "user_id": user_id,
                "conversation_id": conversation_id,
                "title": title,
                "proficiency_level": proficiency_level,
                "messages": updated_messages,
                "last_message": reply_text[:120],
                "updated_at": assistant_now,
            },
            "$setOnInsert": {
                "created_at": created_at,
            },
        },
        upsert=True,
    )
    return assistant_msg


@router.post("/chat", response_model=ChatResponse)
def chat_with_tutor(payload: ChatRequest, user_id: str = Depends(get_current_user_id)):
    """Send message to SkillGraph AI Assistant with multi-turn memory."""
    conv_col, conversation_id, messages_history, llm_history, title, now = _prepare_conversation(
        user_id, payload
    )

    try:
        reply_text = groq_service.generate_chat_reply(
            history=llm_history,
            student_proficiency=payload.proficiency_level or "Beginner",
            topic_context=payload.topic_context,
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"SkillGraph AI Assistant failed to generate response: {str(e)}",
        )

    assistant_msg_id = str(uuid.uuid4())
    assistant_now = datetime.utcnow()
    _save_conversation(
        conv_col=conv_col,
        user_id=user_id,
        conversation_id=conversation_id,
        title=title,
        proficiency_level=payload.proficiency_level or "Beginner",
        messages_history=messages_history,
        reply_text=reply_text,
        created_at=now,
        assistant_now=assistant_now,
        assistant_msg_id=assistant_msg_id,
    )

    return ChatResponse(
        conversation_id=conversation_id,
        title=title,
        message=ChatMessage(
            id=assistant_msg_id,
            role="assistant",
            content=reply_text,
            timestamp=assistant_now,
        ),
    )


@router.post("/chat/stream")
def chat_with_tutor_stream(payload: ChatRequest, user_id: str = Depends(get_current_user_id)):
    """Stream AI Assistant response incrementally as Server-Sent Events (SSE)."""
    conv_col, conversation_id, messages_history, llm_history, title, now = _prepare_conversation(
        user_id, payload
    )
    assistant_msg_id = str(uuid.uuid4())
    proficiency = payload.proficiency_level or "Beginner"

    def sse_event(data: dict) -> str:
        return f"data: {json.dumps(data)}\n\n"

    def event_generator():
        chunks = []
        completed = False
        try:
            yield sse_event({
                "type": "meta",
                "conversation_id": conversation_id,
                "title": title,
                "assistant_message_id": assistant_msg_id,
            })

            for token in groq_service.stream_chat_reply(
                history=llm_history,
                student_proficiency=proficiency,
                topic_context=payload.topic_context,
            ):
                chunks.append(token)
                yield sse_event({"type": "token", "content": token})

            reply_text = "".join(chunks)
            if not reply_text:
                yield sse_event({"type": "error", "detail": "AI returned an empty response."})
                return

            assistant_now = datetime.utcnow()
            _save_conversation(
                conv_col=conv_col,
                user_id=user_id,
                conversation_id=conversation_id,
                title=title,
                proficiency_level=proficiency,
                messages_history=messages_history,
                reply_text=reply_text,
                created_at=now,
                assistant_now=assistant_now,
                assistant_msg_id=assistant_msg_id,
            )
            completed = True

            yield sse_event({
                "type": "done",
                "conversation_id": conversation_id,
                "title": title,
                "message": {
                    "id": assistant_msg_id,
                    "role": "assistant",
                    "content": reply_text,
                    "timestamp": assistant_now.isoformat(),
                },
            })
        except GeneratorExit:
            # Persist partial reply if client aborted mid-stream
            if not completed and chunks:
                _save_conversation(
                    conv_col=conv_col,
                    user_id=user_id,
                    conversation_id=conversation_id,
                    title=title,
                    proficiency_level=proficiency,
                    messages_history=messages_history,
                    reply_text="".join(chunks),
                    created_at=now,
                    assistant_now=datetime.utcnow(),
                    assistant_msg_id=assistant_msg_id,
                )
            raise
        except Exception as e:
            yield sse_event({
                "type": "error",
                "detail": f"SkillGraph AI Assistant failed to generate response: {str(e)}",
            })

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )

@router.get("/history", response_model=List[ConversationSummary])
def get_conversations(user_id: str = Depends(get_current_user_id)):
    """Fetch all conversation threads for student."""
    db = get_database()
    cursor = db["tutor_conversations"].find({"user_id": user_id}).sort("updated_at", -1)
    
    summaries = []
    for doc in cursor:
        summaries.append(ConversationSummary(
            conversation_id=doc["conversation_id"],
            title=doc.get("title", "New Conversation"),
            last_message=doc.get("last_message", ""),
            updated_at=doc.get("updated_at", doc.get("created_at")),
            created_at=doc.get("created_at"),
            message_count=len(doc.get("messages", []))
        ))
    return summaries

@router.get("/history/{conversation_id}", response_model=ConversationDetail)
def get_conversation_by_id(conversation_id: str, user_id: str = Depends(get_current_user_id)):
    """Fetch full message thread for a specific conversation."""
    db = get_database()
    doc = db["tutor_conversations"].find_one({"conversation_id": conversation_id, "user_id": user_id})
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found.")

    messages = [
        ChatMessage(
            id=m.get("id"),
            role=m.get("role"),
            content=m.get("content"),
            timestamp=m.get("timestamp")
        )
        for m in doc.get("messages", [])
    ]

    return ConversationDetail(
        conversation_id=doc["conversation_id"],
        user_id=doc["user_id"],
        title=doc.get("title", "Conversation"),
        proficiency_level=doc.get("proficiency_level", "Beginner"),
        messages=messages,
        created_at=doc.get("created_at"),
        updated_at=doc.get("updated_at")
    )

@router.delete("/history/{conversation_id}")
def delete_conversation(conversation_id: str, user_id: str = Depends(get_current_user_id)):
    """Delete a conversation thread."""
    db = get_database()
    result = db["tutor_conversations"].delete_one({"conversation_id": conversation_id, "user_id": user_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found.")
    return {"message": "Conversation successfully deleted."}
