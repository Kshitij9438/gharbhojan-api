import asyncio
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select

from app.core.database import AsyncSessionLocal
from app.core.security import hash_password
from app.domain.geo import ist_today
from app.models import (
    DeliveryPartnerProfile,
    FoodCategory,
    Kitchen,
    KitchenApplication,
    KitchenApplicationStatus,
    Locality,
    MenuItem,
    PlatformConfig,
    User,
    UserRole,
)


async def seed():
    async with AsyncSessionLocal() as db:
        # 0. Default PlatformConfig (Bug 1)
        cfg = (await db.execute(select(PlatformConfig).where(PlatformConfig.key == "default"))).scalar_one_or_none()
        if not cfg:
            db.add(PlatformConfig(key="default"))

        # 1. Admin account
        admin = (await db.execute(select(User).where(User.phone == "9000000001"))).scalar_one_or_none()
        if not admin:
            admin = User(
                role=UserRole.ADMIN,
                full_name="Platform Admin",
                phone="9000000001",
                email="admin@gharbhojan.local",
                password_hash=hash_password("AdminPass123!"),
            )
            db.add(admin)

        # 2. Indiranagar Locality
        loc = (
            await db.execute(
                select(Locality).where(Locality.city == "Bengaluru", Locality.name == "Indiranagar")
            )
        ).scalar_one_or_none()
        if not loc:
            loc = Locality(
                city="Bengaluru",
                name="Indiranagar",
                center_lat=Decimal("12.978400"),
                center_lng=Decimal("77.640800"),
                service_radius_km=Decimal("4.00"),
                base_delivery_fee=Decimal("25.00"),
                per_km_delivery_fee=Decimal("8.00"),
            )
            db.add(loc)
            await db.flush()

        # 3. Demo Customer
        customer = (await db.execute(select(User).where(User.phone == "9845023190"))).scalar_one_or_none()
        if not customer:
            db.add(
                User(
                    role=UserRole.CUSTOMER,
                    full_name="Ananya Deshmukh",
                    phone="9845023190",
                    email="ananya@gharbhojan.local",
                    password_hash=hash_password("Customer123!"),
                )
            )

        # 4. Approved Kitchen Owner + Kitchen + Menu Item
        owner = (await db.execute(select(User).where(User.phone == "9880144512"))).scalar_one_or_none()
        if not owner:
            owner = User(
                role=UserRole.KITCHEN,
                full_name="Meenakshi Iyer",
                phone="9880144512",
                email="meenakshi@gharbhojan.local",
                password_hash=hash_password("Kitchen123!"),
            )
            db.add(owner)
            await db.flush()

            kitchen = Kitchen(
                owner_id=owner.id,
                locality_id=loc.id,
                name="Meenakshi's Dakshin Rasoi",
                owner_bio="Traditional Tamil-Brahmin & Karnataka homestyle meals.",
                cuisines=["South Indian", "Homestyle Thali"],
                specialty="Traditional Sambar & Ghee Dosas",
                address="14, 10th Cross, HAL 2nd Stage",
                area="Indiranagar",
                city="Bengaluru",
                latitude=Decimal("12.975600"),
                longitude=Decimal("77.638200"),
                application_status=KitchenApplicationStatus.APPROVED,
                is_active=True,
                is_open=True,
                operating_days=["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
                operating_hours="08:00 AM - 10:00 PM",
                fssai_number="DEMO-FSSAI-21226009001421",
                fssai_category="Registration",
                fssai_valid_until=ist_today() + timedelta(days=365),
                rating_avg=Decimal("4.90"),
                review_count=214,
            )
            db.add(kitchen)
            await db.flush()

            db.add(KitchenApplication(kitchen_id=kitchen.id, status=KitchenApplicationStatus.APPROVED))
            db.add(
                MenuItem(
                    kitchen_id=kitchen.id,
                    name="Dakshin Homestyle South Indian Meal",
                    description="Steamed ponni rice, drumstick sambar, rasam, poriyal & curd.",
                    price=Decimal("165.00"),
                    category=FoodCategory.LUNCH,
                    cuisine="South Indian",
                    is_veg=True,
                )
            )

        # 5. Delivery Partner (Vikram Nair — online in Indiranagar)
        dp_user = (await db.execute(select(User).where(User.phone == "9741288320"))).scalar_one_or_none()
        if not dp_user:
            dp_user = User(
                role=UserRole.DELIVERY,
                full_name="Vikram Nair",
                phone="9741288320",
                email="vikram@gharbhojan.local",
                password_hash=hash_password("Delivery123!"),
            )
            db.add(dp_user)
            await db.flush()
            db.add(
                DeliveryPartnerProfile(
                    user_id=dp_user.id,
                    vehicle_type="Electric Scooter",
                    vehicle_number="KA-03-EV-4821",
                    is_online=True,
                    current_lat=Decimal("12.977000"),
                    current_lng=Decimal("77.639500"),
                )
            )

        # 6. Support Staff
        sup_user = (await db.execute(select(User).where(User.phone == "9000000002"))).scalar_one_or_none()
        if not sup_user:
            db.add(
                User(
                    role=UserRole.SUPPORT,
                    full_name="Kavitha Support",
                    phone="9000000002",
                    email="support@gharbhojan.local",
                    password_hash=hash_password("Support123!"),
                )
            )

        await db.commit()
        print("Seed completed cleanly.")


if __name__ == "__main__":
    asyncio.run(seed())