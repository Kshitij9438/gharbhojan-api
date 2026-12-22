import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from app.models.delivery import DeliveryOfferStatus, FaultAttribution, KitchenIncidentType, KitchenPenaltyAction


class ORMBase(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class PartnerAvailabilityUpdate(BaseModel):
    is_online: bool
    current_lat: Decimal | None = Field(default=None, ge=Decimal("-90"), le=Decimal("90"))
    current_lng: Decimal | None = Field(default=None, ge=Decimal("-180"), le=Decimal("180"))


class DeliveryOfferOut(ORMBase):
    id: uuid.UUID
    order_id: uuid.UUID
    order_code: str
    kitchen_name: str
    kitchen_area: str
    delivery_area: str
    distance_to_kitchen_km: Decimal
    payout_amount: Decimal
    cod_amount_to_collect: Decimal
    status: DeliveryOfferStatus
    expires_at: datetime


class DeliveryFailureReport(BaseModel):
    reason: str = Field(min_length=4, max_length=300)


class UndeliverableResolveRequest(BaseModel):
    fault_attribution: FaultAttribution
    reason: str = Field(min_length=5, max_length=500)


class AdminManualAssignRequest(BaseModel):
    partner_user_id: uuid.UUID
    reason: str = Field(min_length=4, max_length=300)


class KitchenIncidentOut(ORMBase):
    id: uuid.UUID
    kitchen_id: uuid.UUID
    order_id: uuid.UUID
    incident_type: KitchenIncidentType
    action_taken: KitchenPenaltyAction
    note: str
    created_at: datetime