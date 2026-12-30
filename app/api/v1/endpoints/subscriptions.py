from __future__ import annotations
from typing import List
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_user
from app.db.dependencies import get_db
from app.schemas.subscription import (
    CheckoutRequest,
    CheckoutResponse,
    SubscriptionPlanResponse,
    UserSubscriptionResponse,
)
from app.services.auth import StoredUser
from app.services.subscriptions.subscription_service import SubscriptionService
from starlette.concurrency import run_in_threadpool

router = APIRouter(prefix="/subscriptions", tags=["subscriptions"])


def get_subscription_service(request: Request, db: Session = Depends(get_db)) -> SubscriptionService:
    return SubscriptionService(db, request.app.state.settings)


@router.get("/access")
def access(current_user: StoredUser = Depends(get_current_user),
           service: SubscriptionService = Depends(get_subscription_service)):
    return service.access(current_user)


def require_chat_access(current_user: StoredUser = Depends(get_current_user),
                        service: SubscriptionService = Depends(get_subscription_service)):
    if current_user.is_anonymous:
        state = service.access(current_user)
        if not state["paid"] and not state["remaining"]:
            raise HTTPException(402, "Anonymous trial expired. Link a free account or subscribe.")
    return current_user


@router.get("/plans", response_model=List[SubscriptionPlanResponse])
def get_plans(service: SubscriptionService = Depends(get_subscription_service)):
    """List available subscription plans."""
    return service.list_plans()


@router.get("/me", response_model=UserSubscriptionResponse)
def get_my_subscription(
    current_user: StoredUser = Depends(get_current_user),
    service: SubscriptionService = Depends(get_subscription_service),
):
    """Get the current user's subscription."""
    sub = service.get_user_subscription(current_user.id)
    if not sub:
        raise HTTPException(status_code=404, detail="No active subscription found")
    return sub


@router.post("/checkout", response_model=CheckoutResponse)
def create_checkout(
    request: CheckoutRequest,
    current_user: StoredUser = Depends(get_current_user),
    service: SubscriptionService = Depends(get_subscription_service),
):
    """Create a checkout session for a plan."""
    return service.create_checkout(current_user, request.plan_id)


@router.post("/cancel", response_model=UserSubscriptionResponse)
def cancel_subscription(
    current_user: StoredUser = Depends(get_current_user),
    service: SubscriptionService = Depends(get_subscription_service),
):
    """Cancel the current subscription."""
    return service.cancel_subscription(current_user.id)


@router.post("/webhook")
async def webhook_handler(
    request: Request,
    service: SubscriptionService = Depends(get_subscription_service),
):
    """Handle incoming webhooks from the payment provider."""
    await run_in_threadpool(service.handle_webhook, await request.body(),
                            request.headers.get("stripe-signature", ""))
    return {"status": "success"}
