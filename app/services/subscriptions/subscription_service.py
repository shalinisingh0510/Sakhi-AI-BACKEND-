from datetime import datetime, timezone
from decimal import Decimal

import stripe
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models.subscription import SubscriptionPlan, UserSubscription
from app.core.config import Settings
from app.services.auth import StoredUser


class SubscriptionService:
    def __init__(self, db: Session, settings: Settings):
        self.db = db
        self.settings = settings

    def _key(self):
        key = self.settings.stripe_secret_key.get_secret_value()
        if not key or not self.settings.stripe_webhook_secret.get_secret_value():
            raise HTTPException(503, "Payments are currently unavailable.")
        return key

    def list_plans(self):
        if not self.settings.stripe_secret_key.get_secret_value() or not self.settings.stripe_webhook_secret.get_secret_value():
            return []
        return self.db.scalars(select(SubscriptionPlan).where(
            SubscriptionPlan.is_active.is_(True), SubscriptionPlan.price > 0,
            SubscriptionPlan.interval.in_(["month", "year"]),
            SubscriptionPlan.currency.in_(["INR", "USD"]),
        )).all()

    def get_user_subscription(self, user_id):
        return self.db.scalar(select(UserSubscription).where(
            UserSubscription.user_id == user_id, UserSubscription.provider == "stripe"
        ))

    def access(self, user: StoredUser):
        if not user.is_anonymous:
            return {"paid": False, "remaining": 0}
        now = datetime.now(timezone.utc)
        remaining = max(0, int(600 - (now - user.created_at).total_seconds()))
        sub = self.get_user_subscription(user.id)
        paid = bool(sub and sub.status == "active" and sub.current_period_end and sub.current_period_end > now)
        return {"paid": paid, "remaining": remaining}

    def create_checkout(self, user: StoredUser, plan_id: str):
        key = self._key()
        plan = next((p for p in self.list_plans() if p.id == plan_id), None)
        if not plan or not user.is_anonymous:
            raise HTTPException(400, "Invalid anonymous subscription plan.")
        if self.access(user)["paid"]:
            raise HTTPException(409, "Subscription already active.")
        base = self.settings.frontend_url.rstrip("/")
        checkout = stripe.checkout.Session.create(
            api_key=key, mode="subscription",
            success_url=base + "/chat?checkout=complete", cancel_url=base + "/chat",
            subscription_data={"metadata": {"user_id": user.id, "plan_id": plan.id}},
            line_items=[{"quantity": 1, "price_data": {
                "currency": plan.currency.lower(), "unit_amount": int(Decimal(str(plan.price)) * 100),
                "product_data": {"name": plan.name}, "recurring": {"interval": plan.interval},
            }}],
        )
        return {"checkout_url": checkout.url, "transaction_id": checkout.id}

    def handle_webhook(self, payload: bytes, signature: str):
        key = self._key()
        try:
            event = stripe.Webhook.construct_event(
                payload, signature, self.settings.stripe_webhook_secret.get_secret_value()
            )
        except (ValueError, stripe.SignatureVerificationError) as exc:
            raise HTTPException(400, "Invalid webhook.") from exc
        if event.type not in {"customer.subscription.created", "customer.subscription.updated",
                              "customer.subscription.deleted"}:
            return
        # Re-read current status so out-of-order and repeated deliveries cannot restore expired access.
        obj = stripe.Subscription.retrieve(event.data.object.id, api_key=key)
        user_id = obj.metadata.get("user_id")
        plan_id = obj.metadata.get("plan_id")
        if not user_id or not plan_id:
            return
        if not self.db.scalar(text("SELECT id FROM users WHERE id=:uid AND is_deleted=0 FOR UPDATE"), {"uid": user_id}):
            return
        plan = self.db.get(SubscriptionPlan, plan_id)
        item = obj["items"]["data"][0]
        if not plan or item.price.currency.upper() != plan.currency or item.price.unit_amount != int(Decimal(str(plan.price))*100) or item.price.recurring.interval != plan.interval:
            raise HTTPException(400, "Subscription plan mismatch.")
        sub = self.db.scalar(select(UserSubscription).where(UserSubscription.user_id == user_id))
        if not sub:
            sub = UserSubscription(user_id=user_id)
            self.db.add(sub)
        elif sub.provider == "stripe" and sub.provider_subscription_id != obj.id:
            if obj.status != "active" or sub.status == "active":
                return
        sub.provider = "stripe"
        sub.provider_subscription_id = obj.id
        sub.plan_id = plan_id
        sub.status = obj.status
        sub.current_period_end = datetime.fromtimestamp(item.current_period_end, timezone.utc)
        self.db.commit()

    def cancel_subscription(self, user_id):
        sub = self.get_user_subscription(user_id)
        if not sub or not sub.provider_subscription_id:
            raise HTTPException(404, "No subscription found.")
        stripe.Subscription.cancel(sub.provider_subscription_id, api_key=self._key())
        sub.status = "canceled"
        sub.canceled_at = datetime.now(timezone.utc)
        self.db.commit()
        return sub
