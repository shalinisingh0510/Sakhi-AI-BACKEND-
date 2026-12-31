from __future__ import annotations
from app.api.v1.endpoints.subscriptions import require_chat_access

from fastapi import APIRouter, Depends, HTTPException, status

from app.api.dependencies import get_ai_service, get_current_user
from app.schemas.chat import ChatMessageRequest, ChatMessageResponse
from app.services.ai import AIService, ConversationNotFoundError
from app.services.auth import StoredUser

router = APIRouter(tags=["Chat"])


@router.post(
    "/message",
    response_model=ChatMessageResponse,
    status_code=status.HTTP_200_OK,
    summary="Send a chat message and receive an assistant response",
)
@router.post(
    "",
    response_model=ChatMessageResponse,
    status_code=status.HTTP_200_OK,
    include_in_schema=False,
)
def send_chat_message(
    payload: ChatMessageRequest,
    current_user: StoredUser = Depends(require_chat_access),
    ai_service: AIService = Depends(get_ai_service),
) -> ChatMessageResponse:
    try:
        preferred_language = payload.preferred_language or current_user.preferred_language
        
        if payload.conversation_id:
            detail = ai_service.send_message(
                user_id=current_user.id,
                conversation_id=payload.conversation_id,
                message=payload.message,
                preferred_language=preferred_language,
                mode=payload.mode,
            )
        else:
            detail = ai_service.create_conversation(
                user_id=current_user.id,
                title=None,
                initial_message=payload.message,
                preferred_language=preferred_language,
                mode=payload.mode,
            )
            
        assistant_message = detail.messages[-1] if detail.messages else None
        if assistant_message is None:
            raise RuntimeError("Assistant message was not stored.")

        from app.schemas.chat import ChatMessageContent, ChatMessageData
        return ChatMessageResponse(
            success=True,
            data=ChatMessageData(
                conversation_id=detail.conversation.id,
                message=ChatMessageContent.model_validate(assistant_message),
            ),
            conversation=detail.conversation,
            messages=detail.messages,
        )
    except ConversationNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc