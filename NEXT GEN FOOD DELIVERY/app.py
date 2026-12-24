"""
CloudBite — Next-Gen Online Food Delivery Platform
Single-file Flask backend integrated with AWS DynamoDB, Amazon SNS, IAM Instance Profiles, and EC2 readiness.

Security Note:
- Never hardcodes AWS access keys or secret keys.
- Uses Boto3's default credential provider chain (EC2 IAM Role / Instance Profile in AWS).
- Environment variables are strictly for non-secret configuration (region, table names, SNS Topic ARN, mode).
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import secrets
import threading
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import wraps
from pathlib import Path
from typing import Any

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError
from flask import (
    Flask,
    abort,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

# Optional .env loader (for non-secret config only)
try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass


# ---------------------------------------------------------------------------
# Logging & Paths
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("cloudbite")

BASE_DIR = Path(__file__).resolve().parent
INSTANCE_DIR = BASE_DIR / "instance"
INSTANCE_DIR.mkdir(parents=True, exist_ok=True)
DEMO_DATA_PATH = INSTANCE_DIR / "demo_data.json"
LOCAL_SECRET_PATH = INSTANCE_DIR / ".secret_key"


def _load_flask_secret_key() -> str:
    env_key = os.environ.get("FLASK_SECRET_KEY", "").strip()
    if env_key and env_key != "replace-with-a-long-random-string-in-production":
        return env_key
    if LOCAL_SECRET_PATH.exists():
        stored = LOCAL_SECRET_PATH.read_text(encoding="utf-8").strip()
        if stored:
            return stored
    generated = secrets.token_hex(32)
    try:
        LOCAL_SECRET_PATH.write_text(generated, encoding="utf-8")
    except OSError:
        pass
    return generated


# ---------------------------------------------------------------------------
# Configuration (non-secret environment variables only)
# ---------------------------------------------------------------------------
APP_CONFIG = {
    "APP_MODE": os.environ.get("APP_MODE", "auto").strip().lower(),
    "USE_AWS": os.environ.get("USE_AWS", "false").strip().lower() in {"1", "true", "yes"},
    "AWS_REGION": os.environ.get("AWS_REGION", "us-east-1").strip(),
    "USERS_TABLE": os.environ.get("USERS_TABLE", "CloudBite_Users").strip(),
    "RESTAURANTS_TABLE": os.environ.get("RESTAURANTS_TABLE", "CloudBite_Restaurants").strip(),
    "MENU_TABLE": os.environ.get("MENU_TABLE", "CloudBite_MenuItems").strip(),
    "ORDERS_TABLE": os.environ.get("ORDERS_TABLE", "CloudBite_Orders").strip(),
    "CARTS_TABLE": os.environ.get("CARTS_TABLE", "CloudBite_Carts").strip(),
    "NOTIFICATIONS_TABLE": os.environ.get(
        "NOTIFICATIONS_TABLE", "CloudBite_Notifications"
    ).strip(),
    "SNS_TOPIC_ARN": os.environ.get("SNS_TOPIC_ARN", "").strip(),
    "HOST": os.environ.get("HOST", "127.0.0.1").strip(),
    "PORT": int(os.environ.get("PORT", "5000")),
}

TAX_RATE = 0.08
VALID_ROLES = {"customer", "kitchen", "rider", "admin"}
ORDER_STATUSES = [
    "PLACED",
    "CONFIRMED",
    "PREPARING",
    "READY_FOR_PICKUP",
    "PICKED_UP",
    "OUT_FOR_DELIVERY",
    "DELIVERED",
    "CANCELLED",
]
ALLOWED_TRANSITIONS = {
    "PLACED": {"CONFIRMED", "CANCELLED"},
    "CONFIRMED": {"PREPARING", "CANCELLED"},
    "PREPARING": {"READY_FOR_PICKUP", "CANCELLED"},
    "READY_FOR_PICKUP": {"PICKED_UP", "CANCELLED"},
    "PICKED_UP": {"OUT_FOR_DELIVERY"},
    "OUT_FOR_DELIVERY": {"DELIVERED"},
    "DELIVERED": set(),
    "CANCELLED": set(),
}
STATUS_LABELS = {
    "PLACED": "Order Placed",
    "CONFIRMED": "Kitchen Confirmed",
    "PREPARING": "Preparing in Kitchen",
    "READY_FOR_PICKUP": "Ready for Pickup",
    "PICKED_UP": "Picked Up by Rider",
    "OUT_FOR_DELIVERY": "Out for Delivery",
    "DELIVERED": "Delivered",
    "CANCELLED": "Cancelled",
}
PROMO_CODES = {
    "CLOUD20": {
        "code": "CLOUD20",
        "type": "percent",
        "value": 20.0,
        "max_discount": 12.0,
        "min_order": 15.0,
        "label": "20% off orders $15+ (max $12)",
    },
    "FIRST50": {
        "code": "FIRST50",
        "type": "flat",
        "value": 8.0,
        "max_discount": 8.0,
        "min_order": 20.0,
        "label": "$8 off orders $20+",
    },
    "FREEDEL": {
        "code": "FREEDEL",
        "type": "freedel",
        "value": 0.0,
        "max_discount": 10.0,
        "min_order": 10.0,
        "label": "Free delivery on orders $10+",
    },
}

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def iso_minutes_ago(minutes: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat().replace(
        "+00:00", "Z"
    )


def round_money(value: Any) -> float:
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return 0.0


def to_dynamo_safe(obj: Any) -> Any:
    """Recursively convert floats to Decimal for Amazon DynamoDB storage."""
    if isinstance(obj, bool):
        return obj
    if isinstance(obj, float):
        return Decimal(str(round(obj, 4)))
    if isinstance(obj, list):
        return [to_dynamo_safe(v) for v in obj]
    if isinstance(obj, dict):
        return {k: to_dynamo_safe(v) for k, v in obj.items()}
    return obj


def from_dynamo_safe(obj: Any) -> Any:
    """Recursively convert DynamoDB Decimal values back to float/int for JSON responses."""
    if isinstance(obj, Decimal):
        return int(obj) if obj % 1 == 0 else float(obj)
    if isinstance(obj, list):
        return [from_dynamo_safe(v) for v in obj]
    if isinstance(obj, dict):
        return {k: from_dynamo_safe(v) for k, v in obj.items()}
    return obj


def sanitize_user(user: dict[str, Any] | None) -> dict[str, Any] | None:
    if not user:
        return None
    clean = copy.deepcopy(user)
    clean.pop("password_hash", None)
    return clean


def compute_cart_totals(
    items: list[dict[str, Any]],
    delivery_fee: float,
    promo_code: str = "",
    tip: float = 0.0,
) -> dict[str, Any]:
    subtotal = round_money(sum(float(i["price"]) * int(i["quantity"]) for i in items))
    effective_delivery = round_money(delivery_fee) if items else 0.0
    discount = 0.0
    applied_promo = None
    promo_error = None

    code = (promo_code or "").strip().upper()
    if code and items:
        rule = PROMO_CODES.get(code)
        if not rule:
            promo_error = f"Promo code '{code}' is not valid."
        elif subtotal < rule["min_order"]:
            promo_error = f"Code {code} requires a minimum subtotal of ${rule['min_order']:.2f}."
        else:
            if rule["type"] == "percent":
                discount = min(subtotal * (rule["value"] / 100.0), rule["max_discount"])
            elif rule["type"] == "flat":
                discount = min(rule["value"], subtotal)
            elif rule["type"] == "freedel":
                discount = effective_delivery
            discount = round_money(discount)
            applied_promo = {**rule, "discount": discount}

    taxable = max(0.0, subtotal - (0.0 if (applied_promo and applied_promo["type"] == "freedel") else discount))
    tax = round_money(taxable * TAX_RATE) if items else 0.0
    safe_tip = round_money(max(0.0, min(float(tip or 0.0), 200.0))) if items else 0.0
    total = round_money(max(0.0, subtotal + effective_delivery + tax + safe_tip - discount))
    item_count = sum(int(i["quantity"]) for i in items)

    return {
        "item_count": item_count,
        "subtotal": subtotal,
        "delivery_fee": effective_delivery,
        "tax": tax,
        "discount": discount,
        "tip": safe_tip,
        "total": total,
        "promo_code": applied_promo["code"] if applied_promo else "",
        "promo_label": applied_promo["label"] if applied_promo else "",
        "promo_error": promo_error,
    }


def make_order_id() -> str:
    return f"ORD-{secrets.randbelow(9000) + 1000}-{uuid.uuid4().hex[:4].upper()}"


# ---------------------------------------------------------------------------
# Realistic Domain Seed Data (for Local Demo Mode)
# ---------------------------------------------------------------------------
def build_seed_data() -> dict[str, Any]:
    users = [
        {
            "user_id": "usr-cust-1",
            "name": "Maya Patel",
            "email": "customer@cloudbite.demo",
            "password_hash": generate_password_hash("demo123"),
            "role": "customer",
            "phone": "+1 (415) 555-0142",
            "address": "742 Evergreen Terrace, Apt 4B, San Francisco, CA",
            "restaurant_id": "",
            "availability": "active",
            "rating": 4.9,
            "created_at": iso_minutes_ago(4320),
        },
        {
            "user_id": "usr-cust-2",
            "name": "Liam Chen",
            "email": "liam@cloudbite.demo",
            "password_hash": generate_password_hash("demo123"),
            "role": "customer",
            "phone": "+1 (415) 555-0188",
            "address": "210 Mission St, Suite 900, San Francisco, CA",
            "restaurant_id": "",
            "availability": "active",
            "rating": 4.8,
            "created_at": iso_minutes_ago(3800),
        },
        {
            "user_id": "usr-kitchen-1",
            "name": "Chef Rohan Kapoor",
            "email": "kitchen@cloudbite.demo",
            "password_hash": generate_password_hash("demo123"),
            "role": "kitchen",
            "phone": "+1 (415) 555-0119",
            "address": "485 Valencia St, San Francisco, CA",
            "restaurant_id": "rest-spice-route",
            "availability": "online",
            "rating": 4.9,
            "created_at": iso_minutes_ago(5100),
        },
        {
            "user_id": "usr-rider-1",
            "name": "Elena Rostova",
            "email": "rider@cloudbite.demo",
            "password_hash": generate_password_hash("demo123"),
            "role": "rider",
            "phone": "+1 (415) 555-0164",
            "address": "SoMa Hub #2, San Francisco, CA",
            "restaurant_id": "",
            "vehicle": "E-Bike · VoltX 400",
            "availability": "online",
            "rating": 4.95,
            "deliveries_completed": 148,
            "earnings_total": 1842.50,
            "created_at": iso_minutes_ago(6000),
        },
        {
            "user_id": "usr-rider-2",
            "name": "Marcus Vance",
            "email": "marcus.rider@cloudbite.demo",
            "password_hash": generate_password_hash("demo123"),
            "role": "rider",
            "phone": "+1 (415) 555-0177",
            "address": "Mission Hub #1, San Francisco, CA",
            "restaurant_id": "",
            "vehicle": "Scooter · Vespa EV",
            "availability": "online",
            "rating": 4.86,
            "deliveries_completed": 92,
            "earnings_total": 1126.00,
            "created_at": iso_minutes_ago(5200),
        },
        {
            "user_id": "usr-admin-1",
            "name": "Avery Brooks",
            "email": "admin@cloudbite.demo",
            "password_hash": generate_password_hash("demo123"),
            "role": "admin",
            "phone": "+1 (415) 555-0100",
            "address": "CloudBite Ops HQ, San Francisco, CA",
            "restaurant_id": "",
            "availability": "online",
            "rating": 5.0,
            "created_at": iso_minutes_ago(7200),
        },
    ]

    restaurants = [
        {
            "restaurant_id": "rest-spice-route",
            "name": "Spice Route Kitchen",
            "cuisine": "Indian",
            "description": "Slow-simmered heirloom curries, tandoor-charred breads, and saffron dum biryanis crafted fresh to order.",
            "rating": 4.9,
            "total_reviews": 412,
            "delivery_time_min": 25,
            "delivery_fee": 2.99,
            "min_order": 12.0,
            "price_tier": "$$",
            "is_open": True,
            "address": "485 Valencia St, Mission District",
            "owner_id": "usr-kitchen-1",
            "image_url": "/static/images/rest-spice-route.jpg",
            "badge": "Top Rated",
            "created_at": iso_minutes_ago(8000),
        },
        {
            "restaurant_id": "rest-bella-forno",
            "name": "Bella Forno Pizzeria",
            "cuisine": "Italian",
            "description": "72-hour fermented Neapolitan dough blistered at 900°F with San Marzano tomatoes and imported buffalo mozzarella.",
            "rating": 4.8,
            "total_reviews": 356,
            "delivery_time_min": 22,
            "delivery_fee": 2.49,
            "min_order": 14.0,
            "price_tier": "$$",
            "is_open": True,
            "address": "1120 Columbus Ave, North Beach",
            "owner_id": "usr-admin-1",
            "image_url": "/static/images/rest-bella-forno.jpg",
            "badge": "Wood-Fired",
            "created_at": iso_minutes_ago(7900),
        },
        {
            "restaurant_id": "rest-tokyo-ember",
            "name": "Tokyo Ember Ramen",
            "cuisine": "Japanese",
            "description": "18-hour collagen-rich broths, springy handmade noodles, torched chashu, and midnight izakaya small plates.",
            "rating": 4.9,
            "total_reviews": 289,
            "delivery_time_min": 28,
            "delivery_fee": 3.49,
            "min_order": 15.0,
            "price_tier": "$$$",
            "is_open": True,
            "address": "1640 Post St, Japantown",
            "owner_id": "usr-admin-1",
            "image_url": "/static/images/rest-tokyo-ember.jpg",
            "badge": "Chef's Pick",
            "created_at": iso_minutes_ago(7800),
        },
        {
            "restaurant_id": "rest-taco-sol",
            "name": "Taco Sol Taqueria",
            "cuisine": "Mexican",
            "description": "Crispy quesabirria with rich bone consommé, wood-grilled al pastor, and fresh pressed heirloom corn tortillas.",
            "rating": 4.7,
            "total_reviews": 518,
            "delivery_time_min": 18,
            "delivery_fee": 1.99,
            "min_order": 10.0,
            "price_tier": "$",
            "is_open": True,
            "address": "2910 24th St, Mission",
            "owner_id": "usr-admin-1",
            "image_url": "/static/images/rest-taco-sol.jpg",
            "badge": "Fastest",
            "created_at": iso_minutes_ago(7700),
        },
        {
            "restaurant_id": "rest-green-bowl",
            "name": "GreenBowl Mediterranean",
            "cuisine": "Healthy",
            "description": "Cold-pressed olive oil bowls, crispy herb falafel, whipped tahini hummus, and farm-direct roasted vegetables.",
            "rating": 4.8,
            "total_reviews": 204,
            "delivery_time_min": 20,
            "delivery_fee": 2.49,
            "min_order": 11.0,
            "price_tier": "$$",
            "is_open": True,
            "address": "532 Hayes St, Hayes Valley",
            "owner_id": "usr-admin-1",
            "image_url": "/static/images/rest-green-bowl.jpg",
            "badge": "100% Fresh",
            "created_at": iso_minutes_ago(7600),
        },
        {
            "restaurant_id": "rest-hearth-burger",
            "name": "Hearth & Smash Co.",
            "cuisine": "Burgers",
            "description": "Dry-aged double smash patties with lacy edges, toasted potato brioche, house pickles, and black truffle fries.",
            "rating": 4.6,
            "total_reviews": 623,
            "delivery_time_min": 24,
            "delivery_fee": 2.99,
            "min_order": 12.0,
            "price_tier": "$$",
            "is_open": True,
            "address": "890 Divisadero St, NOPA",
            "owner_id": "usr-admin-1",
            "image_url": "/static/images/rest-hearth-burger.jpg",
            "badge": "Crowd Favorite",
            "created_at": iso_minutes_ago(7500),
        },
    ]

    menu_items = [
        # Spice Route Kitchen
        {"restaurant_id": "rest-spice-route", "item_id": "sr-1", "name": "Old Delhi Butter Chicken", "category": "Signature Curries", "description": "Tandoor-roasted chicken thighs simmered in velvety tomato-cashew butter gravy with kasuri methi.", "price": 17.99, "is_veg": False, "is_spicy": False, "is_available": True, "prep_time_min": 16, "calories": 640, "bestseller": True},
        {"restaurant_id": "rest-spice-route", "item_id": "sr-2", "name": "Paneer Tikka Masala", "category": "Signature Curries", "description": "Char-grilled artisan cottage cheese cubes tossed with bell peppers in spiced onion-tomato cream.", "price": 15.99, "is_veg": True, "is_spicy": True, "is_available": True, "prep_time_min": 14, "calories": 580, "bestseller": True},
        {"restaurant_id": "rest-spice-route", "item_id": "sr-3", "name": "Saffron Hyderabadi Biryani", "category": "Rice & Biryani", "description": "Aged basmati layered with caramelized shallots, mint, saffron milk, and fragrant whole spices. Served with raita.", "price": 18.49, "is_veg": False, "is_spicy": True, "is_available": True, "prep_time_min": 18, "calories": 720, "bestseller": True},
        {"restaurant_id": "rest-spice-route", "item_id": "sr-4", "name": "Smoked Garlic Butter Naan", "category": "Tandoor Breads", "description": "Blistered clay-oven flatbread brushed with roasted garlic ghee and flaky sea salt.", "price": 4.49, "is_veg": True, "is_spicy": False, "is_available": True, "prep_time_min": 6, "calories": 290, "bestseller": False},
        {"restaurant_id": "rest-spice-route", "item_id": "sr-5", "name": "Crispy Punjabi Samosa Duo", "category": "Starters", "description": "Golden flaky pastry stuffed with spiced Yukon potatoes and sweet peas. Tamarind & mint chutneys.", "price": 7.99, "is_veg": True, "is_spicy": False, "is_available": True, "prep_time_min": 8, "calories": 380, "bestseller": False},
        {"restaurant_id": "rest-spice-route", "item_id": "sr-6", "name": "Alphonso Mango Lassi", "category": "Beverages", "description": "Chilled house-cultured yogurt blended with ripe Alphonso mango pulp and crushed cardamom.", "price": 5.49, "is_veg": True, "is_spicy": False, "is_available": True, "prep_time_min": 3, "calories": 240, "bestseller": True},

        # Bella Forno Pizzeria
        {"restaurant_id": "rest-bella-forno", "item_id": "bf-1", "name": "Margherita DOP", "category": "Wood-Fired Pizzas", "description": "Crushed San Marzano DOP tomatoes, buffalo mozzarella, sweet basil, and extra-virgin olive oil.", "price": 16.50, "is_veg": True, "is_spicy": False, "is_available": True, "prep_time_min": 10, "calories": 780, "bestseller": True},
        {"restaurant_id": "rest-bella-forno", "item_id": "bf-2", "name": "Diavola Hot Honey", "category": "Wood-Fired Pizzas", "description": "Spicy Calabrian salami, fior di latte, pickled chilies, oregano, finished with wildflower hot honey.", "price": 19.99, "is_veg": False, "is_spicy": True, "is_available": True, "prep_time_min": 12, "calories": 920, "bestseller": True},
        {"restaurant_id": "rest-bella-forno", "item_id": "bf-3", "name": "Truffle Funghi Bianca", "category": "Wood-Fired Pizzas", "description": "Roasted cremini and shiitake mushrooms, thyme, aged parmesan, garlic cream, and white truffle oil.", "price": 19.50, "is_veg": True, "is_spicy": False, "is_available": True, "prep_time_min": 12, "calories": 830, "bestseller": False},
        {"restaurant_id": "rest-bella-forno", "item_id": "bf-4", "name": "Burrata & Heirloom Salad", "category": "Antipasti", "description": "Creamy Pugliese burrata over marinated heirloom tomatoes, aged balsamic glaze, and toasted sourdough.", "price": 13.50, "is_veg": True, "is_spicy": False, "is_available": True, "prep_time_min": 7, "calories": 410, "bestseller": False},
        {"restaurant_id": "rest-bella-forno", "item_id": "bf-5", "name": "Espresso Tiramisu", "category": "Dolci", "description": "House-baked savoiardi soaked in single-origin espresso with whipped mascarpone and dark cocoa.", "price": 8.99, "is_veg": True, "is_spicy": False, "is_available": True, "prep_time_min": 3, "calories": 460, "bestseller": True},
        {"restaurant_id": "rest-bella-forno", "item_id": "bf-6", "name": "Blood Orange Soda", "category": "Beverages", "description": "Sparkling Sicilian blood orange soda with fresh rosemary sprig.", "price": 4.25, "is_veg": True, "is_spicy": False, "is_available": True, "prep_time_min": 2, "calories": 140, "bestseller": False},

        # Tokyo Ember Ramen
        {"restaurant_id": "rest-tokyo-ember", "item_id": "te-1", "name": "Kuro Tonkotsu Ramen", "category": "Ramen Bowls", "description": "Rich 18-hour pork bone broth, black garlic mayu, seared chashu, soft ajitama egg, bamboo shoots, nori.", "price": 18.99, "is_veg": False, "is_spicy": False, "is_available": True, "prep_time_min": 14, "calories": 810, "bestseller": True},
        {"restaurant_id": "rest-tokyo-ember", "item_id": "te-2", "name": "Spicy Red Miso Ramen", "category": "Ramen Bowls", "description": "Fire-toasted Hokkaido miso broth, chili crisp oil, ground chicken soboro, charred corn, and scallions.", "price": 18.49, "is_veg": False, "is_spicy": True, "is_available": True, "prep_time_min": 14, "calories": 760, "bestseller": True},
        {"restaurant_id": "rest-tokyo-ember", "item_id": "te-3", "name": "Golden Shoyu Vegan Ramen", "category": "Ramen Bowls", "description": "Shiitake-kombu dashi, crispy tofu steak, roasted baby bok choy, sesame oil, and marinated menma.", "price": 16.99, "is_veg": True, "is_spicy": False, "is_available": True, "prep_time_min": 12, "calories": 620, "bestseller": False},
        {"restaurant_id": "rest-tokyo-ember", "item_id": "te-4", "name": "Crispy Pork Gyoza (6 pc)", "category": "Izakaya Plates", "description": "Pan-seared lace-skirt dumplings served with citrus ponzu and house chili oil.", "price": 9.49, "is_veg": False, "is_spicy": False, "is_available": True, "prep_time_min": 9, "calories": 420, "bestseller": True},
        {"restaurant_id": "rest-tokyo-ember", "item_id": "te-5", "name": "Takoyaki Bonito Bites", "category": "Izakaya Plates", "description": "Crisp-outside octopus fritters drizzled with sweet glaze, kewpie mayo, and dancing bonito flakes.", "price": 10.49, "is_veg": False, "is_spicy": False, "is_available": True, "prep_time_min": 10, "calories": 480, "bestseller": False},
        {"restaurant_id": "rest-tokyo-ember", "item_id": "te-6", "name": "Yuzu Matcha Sparkler", "category": "Beverages", "description": "Ceremonial iced matcha layered over sparkling Japanese yuzu citrus.", "price": 5.99, "is_veg": True, "is_spicy": False, "is_available": True, "prep_time_min": 3, "calories": 110, "bestseller": False},

        # Taco Sol Taqueria
        {"restaurant_id": "rest-taco-sol", "item_id": "ts-1", "name": "Quesabirria Taco Trio", "category": "Signature Tacos", "description": "3 crisp dipped corn tortillas filled with braised beef, Oaxaca cheese, cilantro, onion, and rich consommé.", "price": 15.99, "is_veg": False, "is_spicy": True, "is_available": True, "prep_time_min": 10, "calories": 690, "bestseller": True},
        {"restaurant_id": "rest-taco-sol", "item_id": "ts-2", "name": "Al Pastor Street Tacos (3)", "category": "Signature Tacos", "description": "Achiote-marinated pork off the spit with charred pineapple, salsa verde, and fresh lime.", "price": 13.49, "is_veg": False, "is_spicy": False, "is_available": True, "prep_time_min": 8, "calories": 560, "bestseller": True},
        {"restaurant_id": "rest-taco-sol", "item_id": "ts-3", "name": "Charred Cauliflower Tacos (3)", "category": "Signature Tacos", "description": "Smoky chipotle cauliflower, avocado crema, pickled red onion, and toasted pepitas.", "price": 12.99, "is_veg": True, "is_spicy": True, "is_available": True, "prep_time_min": 9, "calories": 490, "bestseller": False},
        {"restaurant_id": "rest-taco-sol", "item_id": "ts-4", "name": "Loaded Guacamole & Totopos", "category": "Sides & Salsas", "description": "Hass avocado smashed tableside with serrano chili, pomegranate, lime, and warm tortilla chips.", "price": 9.99, "is_veg": True, "is_spicy": False, "is_available": True, "prep_time_min": 5, "calories": 430, "bestseller": True},
        {"restaurant_id": "rest-taco-sol", "item_id": "ts-5", "name": "Cinnamon Sugar Churros", "category": "Desserts", "description": "Crisp fried churros dusted in Ceylon cinnamon sugar with warm dulce de leche.", "price": 7.49, "is_veg": True, "is_spicy": False, "is_available": True, "prep_time_min": 6, "calories": 410, "bestseller": False},
        {"restaurant_id": "rest-taco-sol", "item_id": "ts-6", "name": "Chilled Horchata", "category": "Beverages", "description": "Creamy toasted rice milk steeped with vanilla bean and Mexican cinnamon.", "price": 4.49, "is_veg": True, "is_spicy": False, "is_available": True, "prep_time_min": 2, "calories": 210, "bestseller": False},

        # GreenBowl Mediterranean
        {"restaurant_id": "rest-green-bowl", "item_id": "gb-1", "name": "Crispy Falafel Harvest Bowl", "category": "Power Bowls", "description": "Herb falafel, saffron quinoa, whipped hummus, avocado, roasted sweet potato, pickles, tahini drizzle.", "price": 14.99, "is_veg": True, "is_spicy": False, "is_available": True, "prep_time_min": 9, "calories": 610, "bestseller": True},
        {"restaurant_id": "rest-green-bowl", "item_id": "gb-2", "name": "Lemon-Oregano Chicken Bowl", "category": "Power Bowls", "description": "Char-grilled chicken breast, cucumber-tomato salad, feta, farro, Kalamata olives, tzatziki.", "price": 16.49, "is_veg": False, "is_spicy": False, "is_available": True, "prep_time_min": 10, "calories": 650, "bestseller": True},
        {"restaurant_id": "rest-green-bowl", "item_id": "gb-3", "name": "Harissa Salmon Mezze Plate", "category": "Power Bowls", "description": "Seared wild salmon brushed with rose harissa, tabbouleh, baba ghanoush, and warm pita.", "price": 19.49, "is_veg": False, "is_spicy": True, "is_available": True, "prep_time_min": 13, "calories": 680, "bestseller": False},
        {"restaurant_id": "rest-green-bowl", "item_id": "gb-4", "name": "Trio Dip & Warm Pita", "category": "Starters", "description": "Silky hummus, smoky baba ghanoush, and spicy muhammara served with fluffy wood-baked pita.", "price": 10.99, "is_veg": True, "is_spicy": False, "is_available": True, "prep_time_min": 5, "calories": 470, "bestseller": False},
        {"restaurant_id": "rest-green-bowl", "item_id": "gb-5", "name": "Pistachio Rose Baklava", "category": "Sweets", "description": "Crisp layers of phyllo dough filled with roasted Antep pistachios and light orange blossom syrup.", "price": 6.99, "is_veg": True, "is_spicy": False, "is_available": True, "prep_time_min": 2, "calories": 350, "bestseller": False},
        {"restaurant_id": "rest-green-bowl", "item_id": "gb-6", "name": "Mint Cucumber Lemonade", "category": "Beverages", "description": "Fresh-pressed Meyer lemon juice muddled with garden mint and crisp Persian cucumber.", "price": 4.99, "is_veg": True, "is_spicy": False, "is_available": True, "prep_time_min": 3, "calories": 95, "bestseller": True},

        # Hearth & Smash Co.
        {"restaurant_id": "rest-hearth-burger", "item_id": "hb-1", "name": "The Double Cloud Smash", "category": "Smash Burgers", "description": "Two dry-aged seared beef patties, melted aged cheddar, caramelized onions, pickles, house sauce on brioche.", "price": 14.99, "is_veg": False, "is_spicy": False, "is_available": True, "prep_time_min": 10, "calories": 790, "bestseller": True},
        {"restaurant_id": "rest-hearth-burger", "item_id": "hb-2", "name": "Inferno Jalapeño Burger", "category": "Smash Burgers", "description": "Double smash beef, pepper jack, crispy shallots, charred jalapeños, and smoky chipotle aioli.", "price": 15.99, "is_veg": False, "is_spicy": True, "is_available": True, "prep_time_min": 11, "calories": 840, "bestseller": True},
        {"restaurant_id": "rest-hearth-burger", "item_id": "hb-3", "name": "Crispy Truffle Mushroom Stack", "category": "Smash Burgers", "description": "Golden panko portobello, gruyère melt, arugula, and roasted garlic truffle mayo.", "price": 14.49, "is_veg": True, "is_spicy": False, "is_available": True, "prep_time_min": 10, "calories": 710, "bestseller": False},
        {"restaurant_id": "rest-hearth-burger", "item_id": "hb-4", "name": "Parmesan Truffle Fries", "category": "Sides", "description": "Twice-cooked hand-cut shoestring fries tossed in white truffle oil, shaved parm, and chives.", "price": 7.49, "is_veg": True, "is_spicy": False, "is_available": True, "prep_time_min": 6, "calories": 440, "bestseller": True},
        {"restaurant_id": "rest-hearth-burger", "item_id": "hb-5", "name": "Nashville Hot Chicken Tenders", "category": "Sides", "description": "4 buttermilk-brined tenders dusted in cayenne spice with dill ranch and house slaw.", "price": 11.99, "is_veg": False, "is_spicy": True, "is_available": True, "prep_time_min": 9, "calories": 620, "bestseller": False},
        {"restaurant_id": "rest-hearth-burger", "item_id": "hb-6", "name": "Salted Caramel Milkshake", "category": "Shakes", "description": "Hand-spun Straus vanilla bean custard blended with sea-salted caramel ribbon.", "price": 6.99, "is_veg": True, "is_spicy": False, "is_available": True, "prep_time_min": 4, "calories": 520, "bestseller": False},
    ]

    orders = [
        {
            "order_id": "ORD-8421-A1B2",
            "customer_id": "usr-cust-1",
            "customer_name": "Maya Patel",
            "restaurant_id": "rest-spice-route",
            "restaurant_name": "Spice Route Kitchen",
            "rider_id": "usr-rider-1",
            "rider_name": "Elena Rostova",
            "items": [
                {"item_id": "sr-1", "name": "Old Delhi Butter Chicken", "price": 17.99, "quantity": 1},
                {"item_id": "sr-4", "name": "Smoked Garlic Butter Naan", "price": 4.49, "quantity": 2},
                {"item_id": "sr-6", "name": "Alphonso Mango Lassi", "price": 5.49, "quantity": 1},
            ],
            "subtotal": 32.46,
            "delivery_fee": 2.99,
            "tax": 2.60,
            "discount": 0.0,
            "tip": 4.00,
            "total": 42.05,
            "promo_code": "",
            "status": "OUT_FOR_DELIVERY",
            "delivery_address": "742 Evergreen Terrace, Apt 4B, San Francisco, CA",
            "notes": "Please leave at concierge desk and ring buzzer #4B.",
            "eta_minutes": 7,
            "rider_checkpoint": "Passing Mission St & 16th St (0.6 mi away)",
            "review_rating": None,
            "review_comment": "",
            "timeline": [
                {"status": "PLACED", "timestamp": iso_minutes_ago(24), "actor": "Maya Patel (customer)", "note": "Order received via CloudBite API"},
                {"status": "CONFIRMED", "timestamp": iso_minutes_ago(22), "actor": "Chef Rohan Kapoor (kitchen)", "note": "Estimated prep 16 mins"},
                {"status": "PREPARING", "timestamp": iso_minutes_ago(19), "actor": "Chef Rohan Kapoor (kitchen)", "note": "Tandoor & simmering started"},
                {"status": "READY_FOR_PICKUP", "timestamp": iso_minutes_ago(10), "actor": "Chef Rohan Kapoor (kitchen)", "note": "Bagged hot & sealed at counter 2"},
                {"status": "PICKED_UP", "timestamp": iso_minutes_ago(7), "actor": "Elena Rostova (rider)", "note": "Order loaded into thermal bag"},
                {"status": "OUT_FOR_DELIVERY", "timestamp": iso_minutes_ago(4), "actor": "Elena Rostova (rider)", "note": "En route via Valencia corridor"},
            ],
            "created_at": iso_minutes_ago(24),
            "updated_at": iso_minutes_ago(4),
        },
        {
            "order_id": "ORD-8419-C3D4",
            "customer_id": "usr-cust-2",
            "customer_name": "Liam Chen",
            "restaurant_id": "rest-spice-route",
            "restaurant_name": "Spice Route Kitchen",
            "rider_id": "",
            "rider_name": "",
            "items": [
                {"item_id": "sr-3", "name": "Saffron Hyderabadi Biryani", "price": 18.49, "quantity": 1},
                {"item_id": "sr-5", "name": "Crispy Punjabi Samosa Duo", "price": 7.99, "quantity": 1},
            ],
            "subtotal": 26.48,
            "delivery_fee": 2.99,
            "tax": 2.12,
            "discount": 0.0,
            "tip": 3.00,
            "total": 34.59,
            "promo_code": "",
            "status": "READY_FOR_PICKUP",
            "delivery_address": "210 Mission St, Suite 900, San Francisco, CA",
            "notes": "Extra mint chutney please!",
            "eta_minutes": 18,
            "rider_checkpoint": "Awaiting rider dispatch",
            "review_rating": None,
            "review_comment": "",
            "timeline": [
                {"status": "PLACED", "timestamp": iso_minutes_ago(16), "actor": "Liam Chen (customer)", "note": "Order placed"},
                {"status": "CONFIRMED", "timestamp": iso_minutes_ago(14), "actor": "Chef Rohan Kapoor (kitchen)", "note": "Accepted in kitchen"},
                {"status": "PREPARING", "timestamp": iso_minutes_ago(11), "actor": "Chef Rohan Kapoor (kitchen)", "note": "Cooking on line"},
                {"status": "READY_FOR_PICKUP", "timestamp": iso_minutes_ago(2), "actor": "Chef Rohan Kapoor (kitchen)", "note": "Waiting on rider rack"},
            ],
            "created_at": iso_minutes_ago(16),
            "updated_at": iso_minutes_ago(2),
        },
        {
            "order_id": "ORD-8424-E5F6",
            "customer_id": "usr-cust-1",
            "customer_name": "Maya Patel",
            "restaurant_id": "rest-spice-route",
            "restaurant_name": "Spice Route Kitchen",
            "rider_id": "",
            "rider_name": "",
            "items": [
                {"item_id": "sr-2", "name": "Paneer Tikka Masala", "price": 15.99, "quantity": 2},
                {"item_id": "sr-4", "name": "Smoked Garlic Butter Naan", "price": 4.49, "quantity": 2},
            ],
            "subtotal": 40.96,
            "delivery_fee": 2.99,
            "tax": 2.62,
            "discount": 8.19,
            "tip": 5.00,
            "total": 43.38,
            "promo_code": "CLOUD20",
            "status": "PLACED",
            "delivery_address": "742 Evergreen Terrace, Apt 4B, San Francisco, CA",
            "notes": "Medium spice level.",
            "eta_minutes": 28,
            "rider_checkpoint": "Awaiting kitchen confirmation",
            "review_rating": None,
            "review_comment": "",
            "timeline": [
                {"status": "PLACED", "timestamp": iso_minutes_ago(3), "actor": "Maya Patel (customer)", "note": "Promo CLOUD20 applied"},
            ],
            "created_at": iso_minutes_ago(3),
            "updated_at": iso_minutes_ago(3),
        },
        {
            "order_id": "ORD-8390-G7H8",
            "customer_id": "usr-cust-1",
            "customer_name": "Maya Patel",
            "restaurant_id": "rest-bella-forno",
            "restaurant_name": "Bella Forno Pizzeria",
            "rider_id": "usr-rider-1",
            "rider_name": "Elena Rostova",
            "items": [
                {"item_id": "bf-1", "name": "Margherita DOP", "price": 16.50, "quantity": 1},
                {"item_id": "bf-2", "name": "Diavola Hot Honey", "price": 19.99, "quantity": 1},
                {"item_id": "bf-5", "name": "Espresso Tiramisu", "price": 8.99, "quantity": 1},
            ],
            "subtotal": 45.48,
            "delivery_fee": 2.49,
            "tax": 3.00,
            "discount": 8.00,
            "tip": 6.00,
            "total": 48.97,
            "promo_code": "FIRST50",
            "status": "DELIVERED",
            "delivery_address": "742 Evergreen Terrace, Apt 4B, San Francisco, CA",
            "notes": "No cutlery needed.",
            "eta_minutes": 0,
            "rider_checkpoint": "Delivered at front door",
            "review_rating": 5,
            "review_comment": "Crust arrived blistered and piping hot! Tiramisu was unreal.",
            "timeline": [
                {"status": "PLACED", "timestamp": iso_minutes_ago(160), "actor": "Maya Patel (customer)", "note": "Order placed"},
                {"status": "CONFIRMED", "timestamp": iso_minutes_ago(158), "actor": "Kitchen Ops", "note": "Accepted"},
                {"status": "PREPARING", "timestamp": iso_minutes_ago(154), "actor": "Kitchen Ops", "note": "Into 900°F wood oven"},
                {"status": "READY_FOR_PICKUP", "timestamp": iso_minutes_ago(144), "actor": "Kitchen Ops", "note": "Boxed fresh"},
                {"status": "PICKED_UP", "timestamp": iso_minutes_ago(141), "actor": "Elena Rostova (rider)", "note": "Picked up"},
                {"status": "OUT_FOR_DELIVERY", "timestamp": iso_minutes_ago(136), "actor": "Elena Rostova (rider)", "note": "5 mins away"},
                {"status": "DELIVERED", "timestamp": iso_minutes_ago(129), "actor": "Elena Rostova (rider)", "note": "Handed to customer"},
            ],
            "created_at": iso_minutes_ago(160),
            "updated_at": iso_minutes_ago(129),
        },
        {
            "order_id": "ORD-8375-J9K0",
            "customer_id": "usr-cust-2",
            "customer_name": "Liam Chen",
            "restaurant_id": "rest-tokyo-ember",
            "restaurant_name": "Tokyo Ember Ramen",
            "rider_id": "usr-rider-2",
            "rider_name": "Marcus Vance",
            "items": [
                {"item_id": "te-1", "name": "Kuro Tonkotsu Ramen", "price": 18.99, "quantity": 1},
                {"item_id": "te-4", "name": "Crispy Pork Gyoza (6 pc)", "price": 9.49, "quantity": 1},
            ],
            "subtotal": 28.48,
            "delivery_fee": 3.49,
            "tax": 2.28,
            "discount": 0.0,
            "tip": 4.00,
            "total": 38.25,
            "promo_code": "",
            "status": "DELIVERED",
            "delivery_address": "210 Mission St, Suite 900, San Francisco, CA",
            "notes": "Keep broth packed separately.",
            "eta_minutes": 0,
            "rider_checkpoint": "Delivered at reception",
            "review_rating": 5,
            "review_comment": "Broth was still steaming! Seamless tracking updates.",
            "timeline": [
                {"status": "PLACED", "timestamp": iso_minutes_ago(240), "actor": "Liam Chen (customer)", "note": "Order placed"},
                {"status": "CONFIRMED", "timestamp": iso_minutes_ago(238), "actor": "Kitchen Ops", "note": "Confirmed"},
                {"status": "PREPARING", "timestamp": iso_minutes_ago(235), "actor": "Kitchen Ops", "note": "Simmering broth"},
                {"status": "READY_FOR_PICKUP", "timestamp": iso_minutes_ago(223), "actor": "Kitchen Ops", "note": "Double-sealed"},
                {"status": "PICKED_UP", "timestamp": iso_minutes_ago(220), "actor": "Marcus Vance (rider)", "note": "Picked up"},
                {"status": "OUT_FOR_DELIVERY", "timestamp": iso_minutes_ago(215), "actor": "Marcus Vance (rider)", "note": "Nearby"},
                {"status": "DELIVERED", "timestamp": iso_minutes_ago(208), "actor": "Marcus Vance (rider)", "note": "Left with lobby"},
            ],
            "created_at": iso_minutes_ago(240),
            "updated_at": iso_minutes_ago(208),
        },
    ]

    notifications = [
        {
            "notification_id": "ntf-seed-1",
            "event_type": "ORDER_PLACED",
            "order_id": "ORD-8424-E5F6",
            "recipient_role": "kitchen",
            "subject": "[CloudBite] New Order ORD-8424-E5F6",
            "message": "New order from Maya Patel at Spice Route Kitchen ($43.38). Please confirm prep ETA.",
            "payload": {"order_id": "ORD-8424-E5F6", "status": "PLACED", "total": 43.38},
            "delivery_channel": "LOCAL_SNS_SIMULATOR",
            "sns_message_id": "sim-sns-91a4f2c8-01",
            "aws_mode": "demo",
            "status": "SIMULATED",
            "created_at": iso_minutes_ago(3),
        },
        {
            "notification_id": "ntf-seed-2",
            "event_type": "ORDER_READY_FOR_PICKUP",
            "order_id": "ORD-8419-C3D4",
            "recipient_role": "rider",
            "subject": "[CloudBite] Pickup Ready — ORD-8419-C3D4",
            "message": "Spice Route Kitchen marked ORD-8419-C3D4 ready for rider dispatch (Est. payout $6.25).",
            "payload": {"order_id": "ORD-8419-C3D4", "status": "READY_FOR_PICKUP", "restaurant": "Spice Route Kitchen"},
            "delivery_channel": "LOCAL_SNS_SIMULATOR",
            "sns_message_id": "sim-sns-91a4f2c8-02",
            "aws_mode": "demo",
            "status": "SIMULATED",
            "created_at": iso_minutes_ago(2),
        },
        {
            "notification_id": "ntf-seed-3",
            "event_type": "ORDER_OUT_FOR_DELIVERY",
            "order_id": "ORD-8421-A1B2",
            "recipient_role": "customer",
            "subject": "[CloudBite] Rider Nearby — ORD-8421-A1B2",
            "message": "Elena Rostova is out for delivery with your Spice Route Kitchen order. ETA ~7 min.",
            "payload": {"order_id": "ORD-8421-A1B2", "status": "OUT_FOR_DELIVERY", "rider": "Elena Rostova"},
            "delivery_channel": "LOCAL_SNS_SIMULATOR",
            "sns_message_id": "sim-sns-91a4f2c8-03",
            "aws_mode": "demo",
            "status": "SIMULATED",
            "created_at": iso_minutes_ago(4),
        },
        {
            "notification_id": "ntf-seed-4",
            "event_type": "ORDER_DELIVERED",
            "order_id": "ORD-8390-G7H8",
            "recipient_role": "customer",
            "subject": "[CloudBite] Delivered — ORD-8390-G7H8",
            "message": "Your Bella Forno Pizzeria order has been delivered by Elena Rostova. Enjoy your meal!",
            "payload": {"order_id": "ORD-8390-G7H8", "status": "DELIVERED", "total": 48.97},
            "delivery_channel": "LOCAL_SNS_SIMULATOR",
            "sns_message_id": "sim-sns-91a4f2c8-04",
            "aws_mode": "demo",
            "status": "SIMULATED",
            "created_at": iso_minutes_ago(129),
        },
    ]

    return {
        "meta": {
            "platform": "CloudBite",
            "schema_version": "1.0.0",
            "seeded_at": utc_now_iso(),
        },
        "users": users,
        "restaurants": restaurants,
        "menu_items": menu_items,
        "orders": orders,
        "carts": {},
        "notifications": notifications,
    }


# ---------------------------------------------------------------------------
# Data Layer: Local JSON Demo Store (Persistent across restarts)
# ---------------------------------------------------------------------------
class LocalDemoStore:
    mode = "demo"

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._ensure_initialized()

    def _ensure_initialized(self) -> None:
        with self._lock:
            if not self.path.exists():
                self._write_unsafe(build_seed_data())
                return
            try:
                data = self._read_unsafe()
                if not isinstance(data, dict) or "restaurants" not in data:
                    self._write_unsafe(build_seed_data())
            except (json.JSONDecodeError, OSError):
                logger.warning("Corrupt demo_data.json detected; reseeding cleanly.")
                self._write_unsafe(build_seed_data())

    def _read_unsafe(self) -> dict[str, Any]:
        with self.path.open("r", encoding="utf-8") as fh:
            return json.load(fh)

    def _write_unsafe(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
        os.replace(tmp, self.path)

    # ---- Users ----
    def list_users(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._read_unsafe().get("users", []))

    def get_user_by_id(self, user_id: str) -> dict[str, Any] | None:
        with self._lock:
            for u in self._read_unsafe().get("users", []):
                if u["user_id"] == user_id:
                    return copy.deepcopy(u)
            return None

    def get_user_by_email(self, email: str) -> dict[str, Any] | None:
        target = email.strip().lower()
        with self._lock:
            for u in self._read_unsafe().get("users", []):
                if u["email"].strip().lower() == target:
                    return copy.deepcopy(u)
            return None

    def save_user(self, user: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            data = self._read_unsafe()
            users = data.setdefault("users", [])
            for idx, existing in enumerate(users):
                if existing["user_id"] == user["user_id"]:
                    users[idx] = copy.deepcopy(user)
                    self._write_unsafe(data)
                    return copy.deepcopy(user)
            users.append(copy.deepcopy(user))
            self._write_unsafe(data)
            return copy.deepcopy(user)

    # ---- Restaurants ----
    def list_restaurants(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._read_unsafe().get("restaurants", []))

    def get_restaurant(self, restaurant_id: str) -> dict[str, Any] | None:
        with self._lock:
            for r in self._read_unsafe().get("restaurants", []):
                if r["restaurant_id"] == restaurant_id:
                    return copy.deepcopy(r)
            return None

    def save_restaurant(self, restaurant: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            data = self._read_unsafe()
            items = data.setdefault("restaurants", [])
            for idx, existing in enumerate(items):
                if existing["restaurant_id"] == restaurant["restaurant_id"]:
                    items[idx] = copy.deepcopy(restaurant)
                    self._write_unsafe(data)
                    return copy.deepcopy(restaurant)
            items.append(copy.deepcopy(restaurant))
            self._write_unsafe(data)
            return copy.deepcopy(restaurant)

    def delete_restaurant(self, restaurant_id: str) -> bool:
        with self._lock:
            data = self._read_unsafe()
            before = len(data.get("restaurants", []))
            data["restaurants"] = [
                r for r in data.get("restaurants", []) if r["restaurant_id"] != restaurant_id
            ]
            data["menu_items"] = [
                m for m in data.get("menu_items", []) if m["restaurant_id"] != restaurant_id
            ]
            changed = len(data["restaurants"]) < before
            if changed:
                self._write_unsafe(data)
            return changed

    # ---- Menu Items ----
    def list_menu_items(self, restaurant_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [
                copy.deepcopy(m)
                for m in self._read_unsafe().get("menu_items", [])
                if m["restaurant_id"] == restaurant_id
            ]

    def get_menu_item(self, restaurant_id: str, item_id: str) -> dict[str, Any] | None:
        with self._lock:
            for m in self._read_unsafe().get("menu_items", []):
                if m["restaurant_id"] == restaurant_id and m["item_id"] == item_id:
                    return copy.deepcopy(m)
            return None

    def save_menu_item(self, item: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            data = self._read_unsafe()
            menu = data.setdefault("menu_items", [])
            for idx, existing in enumerate(menu):
                if (
                    existing["restaurant_id"] == item["restaurant_id"]
                    and existing["item_id"] == item["item_id"]
                ):
                    menu[idx] = copy.deepcopy(item)
                    self._write_unsafe(data)
                    return copy.deepcopy(item)
            menu.append(copy.deepcopy(item))
            self._write_unsafe(data)
            return copy.deepcopy(item)

    def delete_menu_item(self, restaurant_id: str, item_id: str) -> bool:
        with self._lock:
            data = self._read_unsafe()
            before = len(data.get("menu_items", []))
            data["menu_items"] = [
                m
                for m in data.get("menu_items", [])
                if not (m["restaurant_id"] == restaurant_id and m["item_id"] == item_id)
            ]
            changed = len(data["menu_items"]) < before
            if changed:
                self._write_unsafe(data)
            return changed

    # ---- Carts ----
    def get_cart(self, user_id: str) -> dict[str, Any]:
        with self._lock:
            cart = self._read_unsafe().get("carts", {}).get(user_id)
            if cart:
                return copy.deepcopy(cart)
            return {"user_id": user_id, "restaurant_id": "", "items": [], "promo_code": ""}

    def save_cart(self, cart: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            data = self._read_unsafe()
            data.setdefault("carts", {})[cart["user_id"]] = copy.deepcopy(cart)
            self._write_unsafe(data)
            return copy.deepcopy(cart)

    def clear_cart(self, user_id: str) -> None:
        with self._lock:
            data = self._read_unsafe()
            if "carts" in data and user_id in data["carts"]:
                del data["carts"][user_id]
                self._write_unsafe(data)

    # ---- Orders ----
    def list_orders(self) -> list[dict[str, Any]]:
        with self._lock:
            orders = copy.deepcopy(self._read_unsafe().get("orders", []))
            orders.sort(key=lambda o: o.get("created_at", ""), reverse=True)
            return orders

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        with self._lock:
            for o in self._read_unsafe().get("orders", []):
                if o["order_id"] == order_id:
                    return copy.deepcopy(o)
            return None

    def save_order(self, order: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            data = self._read_unsafe()
            orders = data.setdefault("orders", [])
            for idx, existing in enumerate(orders):
                if existing["order_id"] == order["order_id"]:
                    orders[idx] = copy.deepcopy(order)
                    self._write_unsafe(data)
                    return copy.deepcopy(order)
            orders.append(copy.deepcopy(order))
            self._write_unsafe(data)
            return copy.deepcopy(order)

    def delete_order(self, order_id: str) -> bool:
        with self._lock:
            data = self._read_unsafe()
            before = len(data.get("orders", []))
            data["orders"] = [o for o in data.get("orders", []) if o["order_id"] != order_id]
            changed = len(data["orders"]) < before
            if changed:
                self._write_unsafe(data)
            return changed

    # ---- Notifications ----
    def list_notifications(self, limit: int = 60) -> list[dict[str, Any]]:
        with self._lock:
            notes = copy.deepcopy(self._read_unsafe().get("notifications", []))
            notes.sort(key=lambda n: n.get("created_at", ""), reverse=True)
            return notes[:limit]

    def save_notification(self, notification: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            data = self._read_unsafe()
            notes = data.setdefault("notifications", [])
            notes.append(copy.deepcopy(notification))
            # Keep last 250 notifications in local JSON to stay tidy
            if len(notes) > 250:
                notes.sort(key=lambda n: n.get("created_at", ""), reverse=True)
                data["notifications"] = notes[:250]
            self._write_unsafe(data)
            return copy.deepcopy(notification)


# ---------------------------------------------------------------------------
# Data Layer: Amazon DynamoDB Store (IAM Role / Default Credential Chain)
# ---------------------------------------------------------------------------
class DynamoDBStore:
    mode = "aws"

    def __init__(self, config: dict[str, Any]) -> None:
        self.region = config["AWS_REGION"]
        # Default credential provider chain: EC2 IAM Instance Profile in AWS
        self.dynamodb = boto3.resource("dynamodb", region_name=self.region)
        self.users_table = self.dynamodb.Table(config["USERS_TABLE"])
        self.restaurants_table = self.dynamodb.Table(config["RESTAURANTS_TABLE"])
        self.menu_table = self.dynamodb.Table(config["MENU_TABLE"])
        self.orders_table = self.dynamodb.Table(config["ORDERS_TABLE"])
        self.carts_table = self.dynamodb.Table(config["CARTS_TABLE"])
        self.notifications_table = self.dynamodb.Table(config["NOTIFICATIONS_TABLE"])

    @staticmethod
    def _scan_all(table: Any) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        kwargs: dict[str, Any] = {}
        while True:
            resp = table.scan(**kwargs)
            items.extend(from_dynamo_safe(resp.get("Items", [])))
            last_key = resp.get("LastEvaluatedKey")
            if not last_key:
                break
            kwargs["ExclusiveStartKey"] = last_key
        return items

    def probe_connection(self) -> None:
        # Lightweight IAM-authenticated health probe on core tables
        self.orders_table.load()
        self.restaurants_table.load()

    # ---- Users ----
    def list_users(self) -> list[dict[str, Any]]:
        return self._scan_all(self.users_table)

    def get_user_by_id(self, user_id: str) -> dict[str, Any] | None:
        resp = self.users_table.get_item(Key={"user_id": user_id})
        item = resp.get("Item")
        return from_dynamo_safe(item) if item else None

    def get_user_by_email(self, email: str) -> dict[str, Any] | None:
        target = email.strip().lower()
        for u in self.list_users():
            if u.get("email", "").strip().lower() == target:
                return u
        return None

    def save_user(self, user: dict[str, Any]) -> dict[str, Any]:
        self.users_table.put_item(Item=to_dynamo_safe(user))
        return copy.deepcopy(user)

    # ---- Restaurants ----
    def list_restaurants(self) -> list[dict[str, Any]]:
        return self._scan_all(self.restaurants_table)

    def get_restaurant(self, restaurant_id: str) -> dict[str, Any] | None:
        resp = self.restaurants_table.get_item(Key={"restaurant_id": restaurant_id})
        item = resp.get("Item")
        return from_dynamo_safe(item) if item else None

    def save_restaurant(self, restaurant: dict[str, Any]) -> dict[str, Any]:
        self.restaurants_table.put_item(Item=to_dynamo_safe(restaurant))
        return copy.deepcopy(restaurant)

    def delete_restaurant(self, restaurant_id: str) -> bool:
        existing = self.get_restaurant(restaurant_id)
        if not existing:
            return False
        for item in self.list_menu_items(restaurant_id):
            self.menu_table.delete_item(
                Key={"restaurant_id": restaurant_id, "item_id": item["item_id"]}
            )
        self.restaurants_table.delete_item(Key={"restaurant_id": restaurant_id})
        return True

    # ---- Menu Items ----
    def list_menu_items(self, restaurant_id: str) -> list[dict[str, Any]]:
        resp = self.menu_table.query(
            KeyConditionExpression=Key("restaurant_id").eq(restaurant_id)
        )
        return from_dynamo_safe(resp.get("Items", []))

    def get_menu_item(self, restaurant_id: str, item_id: str) -> dict[str, Any] | None:
        resp = self.menu_table.get_item(
            Key={"restaurant_id": restaurant_id, "item_id": item_id}
        )
        item = resp.get("Item")
        return from_dynamo_safe(item) if item else None

    def save_menu_item(self, item: dict[str, Any]) -> dict[str, Any]:
        self.menu_table.put_item(Item=to_dynamo_safe(item))
        return copy.deepcopy(item)

    def delete_menu_item(self, restaurant_id: str, item_id: str) -> bool:
        existing = self.get_menu_item(restaurant_id, item_id)
        if not existing:
            return False
        self.menu_table.delete_item(
            Key={"restaurant_id": restaurant_id, "item_id": item_id}
        )
        return True

    # ---- Carts ----
    def get_cart(self, user_id: str) -> dict[str, Any]:
        resp = self.carts_table.get_item(Key={"user_id": user_id})
        item = resp.get("Item")
        if item:
            return from_dynamo_safe(item)
        return {"user_id": user_id, "restaurant_id": "", "items": [], "promo_code": ""}

    def save_cart(self, cart: dict[str, Any]) -> dict[str, Any]:
        self.carts_table.put_item(Item=to_dynamo_safe(cart))
        return copy.deepcopy(cart)

    def clear_cart(self, user_id: str) -> None:
        self.carts_table.delete_item(Key={"user_id": user_id})

    # ---- Orders ----
    def list_orders(self) -> list[dict[str, Any]]:
        orders = self._scan_all(self.orders_table)
        orders.sort(key=lambda o: o.get("created_at", ""), reverse=True)
        return orders

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        resp = self.orders_table.get_item(Key={"order_id": order_id})
        item = resp.get("Item")
        return from_dynamo_safe(item) if item else None

    def save_order(self, order: dict[str, Any]) -> dict[str, Any]:
        self.orders_table.put_item(Item=to_dynamo_safe(order))
        return copy.deepcopy(order)

    def delete_order(self, order_id: str) -> bool:
        existing = self.get_order(order_id)
        if not existing:
            return False
        self.orders_table.delete_item(Key={"order_id": order_id})
        return True

    # ---- Notifications ----
    def list_notifications(self, limit: int = 60) -> list[dict[str, Any]]:
        notes = self._scan_all(self.notifications_table)
        notes.sort(key=lambda n: n.get("created_at", ""), reverse=True)
        return notes[:limit]

    def save_notification(self, notification: dict[str, Any]) -> dict[str, Any]:
        self.notifications_table.put_item(Item=to_dynamo_safe(notification))
        return copy.deepcopy(notification)


# ---------------------------------------------------------------------------
# Amazon SNS Notification Service (Live AWS or Local Simulation)
# ---------------------------------------------------------------------------
class NotificationService:
    def __init__(self, store: Any, config: dict[str, Any]) -> None:
        self.store = store
        self.mode = store.mode
        self.region = config["AWS_REGION"]
        self.topic_arn = config["SNS_TOPIC_ARN"]
        self.sns_client = None
        if self.mode == "aws" and self.topic_arn:
            self.sns_client = boto3.client("sns", region_name=self.region)

    def publish(
        self,
        event_type: str,
        subject: str,
        message: str,
        recipient_role: str = "customer",
        order_id: str = "",
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body_payload = {
            "event_type": event_type,
            "order_id": order_id,
            "recipient_role": recipient_role,
            "subject": subject,
            "message": message,
            "data": payload or {},
            "timestamp": utc_now_iso(),
        }

        record = {
            "notification_id": f"ntf-{uuid.uuid4().hex[:10]}",
            "event_type": event_type,
            "order_id": order_id,
            "recipient_role": recipient_role,
            "subject": subject[:100],
            "message": message,
            "payload": payload or {},
            "aws_mode": self.mode,
            "created_at": utc_now_iso(),
        }

        if self.mode == "aws" and self.sns_client and self.topic_arn:
            try:
                resp = self.sns_client.publish(
                    TopicArn=self.topic_arn,
                    Subject=subject[:100],
                    Message=json.dumps(body_payload, default=str),
                    MessageAttributes={
                        "event_type": {"DataType": "String", "StringValue": event_type},
                        "recipient_role": {
                            "DataType": "String",
                            "StringValue": recipient_role,
                        },
                    },
                )
                record["delivery_channel"] = "AMAZON_SNS"
                record["sns_message_id"] = resp.get("MessageId", "")
                record["status"] = "PUBLISHED"
                logger.info(
                    "SNS Published [%s] order=%s message_id=%s",
                    event_type,
                    order_id,
                    record["sns_message_id"],
                )
            except (ClientError, NoCredentialsError, BotoCoreError) as exc:
                record["delivery_channel"] = "AMAZON_SNS"
                record["sns_message_id"] = ""
                record["status"] = "FAILED"
                record["error"] = str(exc)
                logger.error("SNS Publish failed [%s]: %s", event_type, exc)
        else:
            sim_id = f"sim-sns-{uuid.uuid4().hex[:12]}"
            record["delivery_channel"] = "LOCAL_SNS_SIMULATOR"
            record["sns_message_id"] = sim_id
            record["status"] = "SIMULATED"
            logger.info(
                "SNS SIMULATED [%s -> %s] %s | %s (id=%s)",
                event_type,
                recipient_role,
                subject,
                message,
                sim_id,
            )

        try:
            self.store.save_notification(record)
        except Exception as exc:
            logger.warning("Failed to persist notification audit record: %s", exc)
        return record


# ---------------------------------------------------------------------------
# Initialize Backend Store (Explicit separation: AWS mode vs Local Demo mode)
# ---------------------------------------------------------------------------
def initialize_backend() -> tuple[Any, NotificationService, str]:
    requested = APP_CONFIG["APP_MODE"]
    aws_hint = APP_CONFIG["USE_AWS"] or bool(os.environ.get("AWS_EXECUTION_ENV"))

    if requested == "demo":
        demo = LocalDemoStore(DEMO_DATA_PATH)
        logger.info("Running in LOCAL DEMO MODE (store=%s)", DEMO_DATA_PATH)
        return demo, NotificationService(demo, APP_CONFIG), "Forced via APP_MODE=demo"

    if requested == "aws" or (requested == "auto" and aws_hint):
        try:
            dynamo = DynamoDBStore(APP_CONFIG)
            dynamo.probe_connection()
            logger.info(
                "Connected to AMAZON DYNAMODB in region %s (IAM default credential chain).",
                APP_CONFIG["AWS_REGION"],
            )
            return (
                dynamo,
                NotificationService(dynamo, APP_CONFIG),
                "Connected to Amazon DynamoDB & SNS via Boto3 default credential chain",
            )
        except Exception as exc:
            if requested == "aws":
                logger.error("AWS mode requested but connection failed: %s", exc)
                raise RuntimeError(
                    f"AWS mode failed to initialize DynamoDB in {APP_CONFIG['AWS_REGION']}: {exc}. "
                    "Verify EC2 IAM Instance Profile permissions and table existence."
                ) from exc
            logger.warning(
                "AWS probe unavailable (%s); falling back cleanly to Local Demo Mode.", exc
            )
            demo = LocalDemoStore(DEMO_DATA_PATH)
            return (
                demo,
                NotificationService(demo, APP_CONFIG),
                f"Fallback to Local Demo Mode (AWS unavailable: {type(exc).__name__})",
            )

    demo = LocalDemoStore(DEMO_DATA_PATH)
    logger.info(
        "Running in LOCAL DEMO MODE (persistent JSON store at %s). Set APP_MODE=aws on EC2.",
        DEMO_DATA_PATH,
    )
    return (
        demo,
        NotificationService(demo, APP_CONFIG),
        "Local Demo Mode active (set APP_MODE=aws with IAM Instance Profile on EC2)",
    )


store, notifier, mode_reason = initialize_backend()

# ---------------------------------------------------------------------------
# Flask App Setup
# ---------------------------------------------------------------------------
app = Flask(__name__, template_folder="templates", static_folder="static")
app.secret_key = _load_flask_secret_key()
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE", "false").lower() == "true",
    MAX_CONTENT_LENGTH=2 * 1024 * 1024,
)


def get_current_user() -> dict[str, Any] | None:
    uid = session.get("user_id")
    if not uid:
        return None
    try:
        user = store.get_user_by_id(uid)
        return sanitize_user(user)
    except Exception:
        return None


def get_cart_owner_key() -> str:
    uid = session.get("user_id")
    if uid:
        return uid
    guest_id = session.get("guest_cart_id")
    if not guest_id:
        guest_id = f"guest-{uuid.uuid4().hex[:10]}"
        session["guest_cart_id"] = guest_id
    return guest_id


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = get_current_user()
        if not user:
            return jsonify({"error": "Authentication required. Please sign in."}), 401
        return fn(*args, **kwargs)

    return wrapper


def roles_required(*allowed_roles: str):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            user = get_current_user()
            if not user:
                return jsonify({"error": "Authentication required. Please sign in."}), 401
            if user["role"] not in allowed_roles:
                return (
                    jsonify(
                        {
                            "error": f"Forbidden: requires role {', '.join(allowed_roles)}. "
                            f"Current role is '{user['role']}'."
                        }
                    ),
                    403,
                )
            return fn(*args, **kwargs)

        return wrapper

    return decorator


def enrich_cart(cart: dict[str, Any]) -> dict[str, Any]:
    rest_id = cart.get("restaurant_id", "")
    restaurant = store.get_restaurant(rest_id) if rest_id else None
    items = cart.get("items", [])
    delivery_fee = float(restaurant["delivery_fee"]) if restaurant else 0.0
    totals = compute_cart_totals(
        items=items,
        delivery_fee=delivery_fee,
        promo_code=cart.get("promo_code", ""),
        tip=cart.get("tip", 0.0),
    )
    return {
        "restaurant_id": rest_id,
        "restaurant_name": restaurant["name"] if restaurant else "",
        "restaurant_image": restaurant["image_url"] if restaurant else "",
        "min_order": float(restaurant["min_order"]) if restaurant else 0.0,
        "delivery_time_min": int(restaurant["delivery_time_min"]) if restaurant else 0,
        "items": items,
        **totals,
    }


@app.context_processor
def inject_globals() -> dict[str, Any]:
    user = get_current_user()
    return {
        "current_user": user,
        "app_mode": store.mode,
        "aws_region": APP_CONFIG["AWS_REGION"],
        "status_labels": STATUS_LABELS,
    }


# ---------------------------------------------------------------------------
# Error Handlers
# ---------------------------------------------------------------------------
@app.errorhandler(400)
def bad_request(err):
    if request.path.startswith("/api/"):
        return jsonify({"error": getattr(err, "description", "Bad request")}), 400
    return render_template("error.html", code=400, message="Bad Request"), 400


@app.errorhandler(404)
def not_found(err):
    if request.path.startswith("/api/"):
        return jsonify({"error": "Resource not found."}), 404
    return render_template("error.html", code=404, message="We couldn't find that page."), 404


@app.errorhandler(500)
def server_error(err):
    logger.exception("Unhandled server error: %s", err)
    if request.path.startswith("/api/"):
        return jsonify({"error": "An internal server error occurred."}), 500
    return render_template("error.html", code=500, message="Internal Server Error"), 500


@app.errorhandler(ClientError)
def handle_aws_client_error(err):
    code = err.response.get("Error", {}).get("Code", "AWSClientError")
    logger.error("AWS ClientError [%s]: %s", code, err)
    return jsonify({"error": f"AWS service error ({code}). Check IAM role permissions and table configuration."}), 502


@app.errorhandler(NoCredentialsError)
def handle_aws_creds_error(err):
    logger.error("AWS NoCredentialsError: %s", err)
    return jsonify({"error": "AWS credentials unavailable. Attach the IAM Instance Profile on EC2."}), 502


# ---------------------------------------------------------------------------
# Page Routes (HTML Templates)
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    restaurants = store.list_restaurants()
    cuisines = sorted({r.get("cuisine", "Other") for r in restaurants})
    return render_template(
        "index.html",
        restaurants=restaurants,
        cuisines=cuisines,
        promo_codes=list(PROMO_CODES.values()),
    )


@app.route("/restaurant/<restaurant_id>")
def restaurant_page(restaurant_id: str):
    restaurant = store.get_restaurant(restaurant_id)
    if not restaurant:
        abort(404)
    menu_items = store.list_menu_items(restaurant_id)
    categories = []
    for item in menu_items:
        cat = item.get("category", "Mains")
        if cat not in categories:
            categories.append(cat)
    return render_template(
        "restaurant.html",
        restaurant=restaurant,
        menu_items=menu_items,
        categories=categories,
    )


@app.route("/orders")
def orders_page():
    return render_template("orders.html")


@app.route("/kitchen")
def kitchen_page():
    restaurants = store.list_restaurants()
    return render_template("kitchen.html", restaurants=restaurants)


@app.route("/rider")
def rider_page():
    return render_template("rider.html")


@app.route("/admin")
def admin_page():
    return render_template("admin.html")


@app.route("/auth")
def auth_page():
    restaurants = store.list_restaurants()
    return render_template("auth.html", restaurants=restaurants)


@app.route("/health")
def health_check():
    return jsonify(
        {
            "status": "ok",
            "service": "CloudBite",
            "mode": store.mode,
            "region": APP_CONFIG["AWS_REGION"],
            "timestamp": utc_now_iso(),
        }
    )


# ---------------------------------------------------------------------------
# Auth API
# ---------------------------------------------------------------------------
@app.route("/api/auth/me", methods=["GET"])
def api_auth_me():
    user = get_current_user()
    return jsonify({"authenticated": bool(user), "user": user, "mode": store.mode})


@app.route("/api/auth/register", methods=["POST"])
def api_auth_register():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    role = (data.get("role") or "customer").strip().lower()
    phone = (data.get("phone") or "").strip()
    address = (data.get("address") or "").strip()
    restaurant_id = (data.get("restaurant_id") or "").strip()

    if len(name) < 2:
        return jsonify({"error": "Please enter your full name (at least 2 characters)."}), 400
    if not EMAIL_RE.match(email):
        return jsonify({"error": "Please provide a valid email address."}), 400
    if len(password) < 6:
        return jsonify({"error": "Password must be at least 6 characters."}), 400
    if role not in {"customer", "kitchen", "rider"}:
        return jsonify({"error": "Role must be customer, kitchen, or rider."}), 400
    if role == "kitchen" and not restaurant_id:
        restaurants = store.list_restaurants()
        if restaurants:
            restaurant_id = restaurants[0]["restaurant_id"]
    if store.get_user_by_email(email):
        return jsonify({"error": "An account with this email already exists."}), 409

    user = {
        "user_id": f"usr-{role[:4]}-{uuid.uuid4().hex[:6]}",
        "name": name,
        "email": email,
        "password_hash": generate_password_hash(password),
        "role": role,
        "phone": phone or "+1 (415) 555-0199",
        "address": address or "San Francisco, CA",
        "restaurant_id": restaurant_id if role == "kitchen" else "",
        "availability": "online" if role in {"kitchen", "rider"} else "active",
        "rating": 5.0,
        "deliveries_completed": 0,
        "earnings_total": 0.0,
        "created_at": utc_now_iso(),
    }
    store.save_user(user)
    _merge_guest_cart_to_user(user["user_id"])
    session["user_id"] = user["user_id"]

    notifier.publish(
        event_type="USER_REGISTERED",
        subject=f"[CloudBite] Welcome {name}",
        message=f"New {role} account registered: {name} ({email}).",
        recipient_role="admin",
        payload={"user_id": user["user_id"], "role": role},
    )
    return jsonify({"user": sanitize_user(user), "message": "Account created successfully."}), 201


@app.route("/api/auth/login", methods=["POST"])
def api_auth_login():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    if not email or not password:
        return jsonify({"error": "Email and password are required."}), 400
    user = store.get_user_by_email(email)
    if not user or not check_password_hash(user.get("password_hash", ""), password):
        return jsonify({"error": "Invalid email or password."}), 401
    _merge_guest_cart_to_user(user["user_id"])
    session["user_id"] = user["user_id"]
    return jsonify({"user": sanitize_user(user), "message": f"Welcome back, {user['name']}!"})


@app.route("/api/auth/demo-login", methods=["POST"])
def api_auth_demo_login():
    if store.mode != "demo":
        return jsonify({"error": "One-click demo sign-in is only enabled in Local Demo Mode."}), 403
    data = request.get_json(silent=True) or {}
    role = (data.get("role") or "customer").strip().lower()
    demo_emails = {
        "customer": "customer@cloudbite.demo",
        "kitchen": "kitchen@cloudbite.demo",
        "rider": "rider@cloudbite.demo",
        "admin": "admin@cloudbite.demo",
    }
    target_email = demo_emails.get(role)
    if not target_email:
        return jsonify({"error": "Invalid demo role."}), 400
    user = store.get_user_by_email(target_email)
    if not user:
        return jsonify({"error": f"Demo account for {role} not found."}), 404
    _merge_guest_cart_to_user(user["user_id"])
    session["user_id"] = user["user_id"]
    return jsonify(
        {
            "user": sanitize_user(user),
            "message": f"Signed in as {user['name']} ({role.title()})",
        }
    )


@app.route("/api/auth/logout", methods=["POST"])
def api_auth_logout():
    session.pop("user_id", None)
    return jsonify({"message": "Signed out successfully."})


def _merge_guest_cart_to_user(user_id: str) -> None:
    guest_id = session.pop("guest_cart_id", None)
    if not guest_id:
        return
    try:
        guest_cart = store.get_cart(guest_id)
        if guest_cart.get("items"):
            user_cart = store.get_cart(user_id)
            if not user_cart.get("items"):
                guest_cart["user_id"] = user_id
                store.save_cart(guest_cart)
            store.clear_cart(guest_id)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Restaurants API
# ---------------------------------------------------------------------------
@app.route("/api/restaurants", methods=["GET"])
def api_list_restaurants():
    q = (request.args.get("q") or "").strip().lower()
    cuisine = (request.args.get("cuisine") or "").strip().lower()
    open_only = request.args.get("open_only", "").lower() in {"1", "true", "yes"}
    sort = (request.args.get("sort") or "rating").strip().lower()

    restaurants = store.list_restaurants()
    if cuisine and cuisine != "all":
        restaurants = [r for r in restaurants if r.get("cuisine", "").lower() == cuisine]
    if open_only:
        restaurants = [r for r in restaurants if r.get("is_open", True)]
    if q:
        filtered = []
        for r in restaurants:
            haystack = f"{r.get('name','')} {r.get('cuisine','')} {r.get('description','')} {r.get('badge','')}".lower()
            if q in haystack:
                filtered.append(r)
                continue
            menu_hits = [
                m
                for m in store.list_menu_items(r["restaurant_id"])
                if q in m.get("name", "").lower() or q in m.get("description", "").lower()
            ]
            if menu_hits:
                filtered.append(r)
        restaurants = filtered

    if sort == "time":
        restaurants.sort(key=lambda r: int(r.get("delivery_time_min", 30)))
    elif sort == "fee":
        restaurants.sort(key=lambda r: float(r.get("delivery_fee", 9.99)))
    elif sort == "name":
        restaurants.sort(key=lambda r: r.get("name", ""))
    else:
        restaurants.sort(key=lambda r: float(r.get("rating", 0)), reverse=True)

    return jsonify({"restaurants": restaurants, "count": len(restaurants)})


@app.route("/api/restaurants/<restaurant_id>", methods=["GET"])
def api_get_restaurant(restaurant_id: str):
    restaurant = store.get_restaurant(restaurant_id)
    if not restaurant:
        return jsonify({"error": "Restaurant not found."}), 404
    menu = store.list_menu_items(restaurant_id)
    return jsonify({"restaurant": restaurant, "menu": menu})


@app.route("/api/restaurants", methods=["POST"])
@roles_required("admin")
def api_create_restaurant():
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    cuisine = (data.get("cuisine") or "Fusion").strip()
    if len(name) < 2:
        return jsonify({"error": "Restaurant name is required."}), 400

    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:24]
    rest_id = f"rest-{slug}-{uuid.uuid4().hex[:4]}"
    restaurant = {
        "restaurant_id": rest_id,
        "name": name,
        "cuisine": cuisine,
        "description": (data.get("description") or "Fresh dishes crafted to order.").strip(),
        "rating": 4.8,
        "total_reviews": 1,
        "delivery_time_min": max(10, min(int(data.get("delivery_time_min", 25)), 120)),
        "delivery_fee": round_money(max(0.0, float(data.get("delivery_fee", 2.99)))),
        "min_order": round_money(max(0.0, float(data.get("min_order", 10.0)))),
        "price_tier": data.get("price_tier") if data.get("price_tier") in {"$", "$$", "$$$"} else "$$",
        "is_open": bool(data.get("is_open", True)),
        "address": (data.get("address") or "San Francisco, CA").strip(),
        "owner_id": get_current_user()["user_id"],
        "image_url": (data.get("image_url") or "/static/images/rest-green-bowl.jpg").strip(),
        "badge": (data.get("badge") or "New").strip(),
        "created_at": utc_now_iso(),
    }
    store.save_restaurant(restaurant)
    return jsonify({"restaurant": restaurant, "message": "Restaurant created."}), 201


@app.route("/api/restaurants/<restaurant_id>", methods=["PUT"])
@roles_required("admin", "kitchen")
def api_update_restaurant(restaurant_id: str):
    user = get_current_user()
    restaurant = store.get_restaurant(restaurant_id)
    if not restaurant:
        return jsonify({"error": "Restaurant not found."}), 404
    if user["role"] == "kitchen" and user.get("restaurant_id") != restaurant_id:
        return jsonify({"error": "You can only update your assigned restaurant."}), 403

    data = request.get_json(silent=True) or {}
    for field in ("name", "cuisine", "description", "address", "badge", "image_url"):
        if field in data and str(data[field]).strip():
            restaurant[field] = str(data[field]).strip()
    if "is_open" in data:
        restaurant["is_open"] = bool(data["is_open"])
    if "delivery_time_min" in data:
        restaurant["delivery_time_min"] = max(10, min(int(data["delivery_time_min"]), 120))
    if "delivery_fee" in data:
        restaurant["delivery_fee"] = round_money(max(0.0, float(data["delivery_fee"])))
    if "min_order" in data:
        restaurant["min_order"] = round_money(max(0.0, float(data["min_order"])))
    if "price_tier" in data and data["price_tier"] in {"$", "$$", "$$$"}:
        restaurant["price_tier"] = data["price_tier"]

    store.save_restaurant(restaurant)
    return jsonify({"restaurant": restaurant, "message": "Restaurant updated."})


@app.route("/api/restaurants/<restaurant_id>", methods=["DELETE"])
@roles_required("admin")
def api_delete_restaurant(restaurant_id: str):
    if not store.delete_restaurant(restaurant_id):
        return jsonify({"error": "Restaurant not found."}), 404
    return jsonify({"message": "Restaurant and its menu deleted."})


# ---------------------------------------------------------------------------
# Menu Items CRUD API
# ---------------------------------------------------------------------------
@app.route("/api/restaurants/<restaurant_id>/menu", methods=["GET"])
def api_list_menu(restaurant_id: str):
    if not store.get_restaurant(restaurant_id):
        return jsonify({"error": "Restaurant not found."}), 404
    items = store.list_menu_items(restaurant_id)
    return jsonify({"items": items, "count": len(items)})


@app.route("/api/restaurants/<restaurant_id>/menu", methods=["POST"])
@roles_required("admin", "kitchen")
def api_create_menu_item(restaurant_id: str):
    user = get_current_user()
    if not store.get_restaurant(restaurant_id):
        return jsonify({"error": "Restaurant not found."}), 404
    if user["role"] == "kitchen" and user.get("restaurant_id") != restaurant_id:
        return jsonify({"error": "You can only manage menu items for your restaurant."}), 403

    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if len(name) < 2:
        return jsonify({"error": "Dish name is required."}), 400
    try:
        price = round_money(float(data.get("price", 0)))
    except (TypeError, ValueError):
        return jsonify({"error": "Valid numeric price is required."}), 400
    if price <= 0 or price > 500:
        return jsonify({"error": "Price must be between $0.01 and $500.00."}), 400

    item = {
        "restaurant_id": restaurant_id,
        "item_id": f"itm-{uuid.uuid4().hex[:6]}",
        "name": name,
        "category": (data.get("category") or "Mains").strip(),
        "description": (data.get("description") or "Freshly prepared house specialty.").strip(),
        "price": price,
        "is_veg": bool(data.get("is_veg", False)),
        "is_spicy": bool(data.get("is_spicy", False)),
        "is_available": bool(data.get("is_available", True)),
        "prep_time_min": max(1, min(int(data.get("prep_time_min", 12)), 90)),
        "calories": max(50, min(int(data.get("calories", 500)), 3000)),
        "bestseller": bool(data.get("bestseller", False)),
    }
    store.save_menu_item(item)
    return jsonify({"item": item, "message": f"Added '{name}' to menu."}), 201


@app.route("/api/restaurants/<restaurant_id>/menu/<item_id>", methods=["PUT"])
@roles_required("admin", "kitchen")
def api_update_menu_item(restaurant_id: str, item_id: str):
    user = get_current_user()
    if user["role"] == "kitchen" and user.get("restaurant_id") != restaurant_id:
        return jsonify({"error": "You can only manage menu items for your restaurant."}), 403
    item = store.get_menu_item(restaurant_id, item_id)
    if not item:
        return jsonify({"error": "Menu item not found."}), 404

    data = request.get_json(silent=True) or {}
    for field in ("name", "category", "description"):
        if field in data and str(data[field]).strip():
            item[field] = str(data[field]).strip()
    if "price" in data:
        price = round_money(float(data["price"]))
        if price <= 0 or price > 500:
            return jsonify({"error": "Price must be between $0.01 and $500.00."}), 400
        item["price"] = price
    for bool_field in ("is_veg", "is_spicy", "is_available", "bestseller"):
        if bool_field in data:
            item[bool_field] = bool(data[bool_field])
    if "prep_time_min" in data:
        item["prep_time_min"] = max(1, min(int(data["prep_time_min"]), 90))
    if "calories" in data:
        item["calories"] = max(50, min(int(data["calories"]), 3000))

    store.save_menu_item(item)
    return jsonify({"item": item, "message": f"Updated '{item['name']}'."})


@app.route("/api/restaurants/<restaurant_id>/menu/<item_id>", methods=["DELETE"])
@roles_required("admin", "kitchen")
def api_delete_menu_item(restaurant_id: str, item_id: str):
    user = get_current_user()
    if user["role"] == "kitchen" and user.get("restaurant_id") != restaurant_id:
        return jsonify({"error": "You can only manage menu items for your restaurant."}), 403
    if not store.delete_menu_item(restaurant_id, item_id):
        return jsonify({"error": "Menu item not found."}), 404
    return jsonify({"message": "Menu item deleted."})


# ---------------------------------------------------------------------------
# Cart API (Persistent per user / guest session)
# ---------------------------------------------------------------------------
@app.route("/api/cart", methods=["GET"])
def api_get_cart():
    cart = store.get_cart(get_cart_owner_key())
    return jsonify({"cart": enrich_cart(cart)})


@app.route("/api/cart/items", methods=["POST"])
def api_add_cart_item():
    data = request.get_json(silent=True) or {}
    restaurant_id = (data.get("restaurant_id") or "").strip()
    item_id = (data.get("item_id") or "").strip()
    quantity = max(1, min(int(data.get("quantity", 1)), 25))
    replace_cart = bool(data.get("replace_cart", False))

    restaurant = store.get_restaurant(restaurant_id)
    if not restaurant:
        return jsonify({"error": "Restaurant not found."}), 404
    if not restaurant.get("is_open", True):
        return jsonify({"error": f"{restaurant['name']} is currently closed."}), 400
    menu_item = store.get_menu_item(restaurant_id, item_id)
    if not menu_item:
        return jsonify({"error": "Menu item not found."}), 404
    if not menu_item.get("is_available", True):
        return jsonify({"error": f"{menu_item['name']} is currently sold out."}), 400

    owner = get_cart_owner_key()
    cart = store.get_cart(owner)

    if cart.get("restaurant_id") and cart["restaurant_id"] != restaurant_id and cart.get("items"):
        if not replace_cart:
            current_rest = store.get_restaurant(cart["restaurant_id"])
            return (
                jsonify(
                    {
                        "error": "Your cart has items from another restaurant.",
                        "conflict": True,
                        "existing_restaurant": current_rest["name"] if current_rest else "another restaurant",
                        "new_restaurant": restaurant["name"],
                    }
                ),
                409,
            )
        cart = {"user_id": owner, "restaurant_id": restaurant_id, "items": [], "promo_code": "", "tip": 0.0}

    cart["user_id"] = owner
    cart["restaurant_id"] = restaurant_id
    items = cart.setdefault("items", [])

    found = False
    for entry in items:
        if entry["item_id"] == item_id:
            entry["quantity"] = min(25, int(entry["quantity"]) + quantity)
            entry["price"] = float(menu_item["price"])
            entry["name"] = menu_item["name"]
            found = True
            break
    if not found:
        items.append(
            {
                "item_id": item_id,
                "name": menu_item["name"],
                "price": float(menu_item["price"]),
                "quantity": quantity,
                "is_veg": bool(menu_item.get("is_veg", False)),
            }
        )

    store.save_cart(cart)
    return jsonify({"cart": enrich_cart(cart), "message": f"Added {menu_item['name']} to cart."})


@app.route("/api/cart/items/<item_id>", methods=["PUT"])
def api_update_cart_item(item_id: str):
    data = request.get_json(silent=True) or {}
    quantity = int(data.get("quantity", 1))
    owner = get_cart_owner_key()
    cart = store.get_cart(owner)

    items = cart.get("items", [])
    if quantity <= 0:
        items = [i for i in items if i["item_id"] != item_id]
    else:
        for i in items:
            if i["item_id"] == item_id:
                i["quantity"] = min(25, quantity)
                break
    cart["items"] = items
    if not items:
        cart["restaurant_id"] = ""
        cart["promo_code"] = ""
        cart["tip"] = 0.0
    store.save_cart(cart)
    return jsonify({"cart": enrich_cart(cart)})


@app.route("/api/cart/items/<item_id>", methods=["DELETE"])
def api_delete_cart_item(item_id: str):
    owner = get_cart_owner_key()
    cart = store.get_cart(owner)
    cart["items"] = [i for i in cart.get("items", []) if i["item_id"] != item_id]
    if not cart["items"]:
        cart["restaurant_id"] = ""
        cart["promo_code"] = ""
        cart["tip"] = 0.0
    store.save_cart(cart)
    return jsonify({"cart": enrich_cart(cart)})


@app.route("/api/cart", methods=["DELETE"])
def api_clear_cart():
    store.clear_cart(get_cart_owner_key())
    return jsonify({"cart": enrich_cart({"user_id": get_cart_owner_key(), "items": []}), "message": "Cart cleared."})


@app.route("/api/cart/promo", methods=["POST"])
def api_apply_promo():
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip().upper()
    tip = data.get("tip")
    owner = get_cart_owner_key()
    cart = store.get_cart(owner)
    if code is not None and "code" in data:
        cart["promo_code"] = code
    if tip is not None:
        try:
            cart["tip"] = round_money(max(0.0, min(float(tip), 200.0)))
        except (TypeError, ValueError):
            pass
    store.save_cart(cart)
    enriched = enrich_cart(cart)
    if code and enriched.get("promo_error"):
        return jsonify({"cart": enriched, "error": enriched["promo_error"]}), 400
    return jsonify({"cart": enriched, "message": "Cart updated."})


# ---------------------------------------------------------------------------
# Orders & Real-Time Multi-Role Lifecycle API
# ---------------------------------------------------------------------------
@app.route("/api/orders", methods=["GET"])
@login_required
def api_list_orders():
    user = get_current_user()
    role = user["role"]
    scope = (request.args.get("scope") or "").strip().lower()
    status_filter = (request.args.get("status") or "").strip().upper()

    orders = store.list_orders()

    if role == "customer":
        orders = [o for o in orders if o.get("customer_id") == user["user_id"]]
    elif role == "kitchen":
        rest_id = request.args.get("restaurant_id") or user.get("restaurant_id")
        if rest_id:
            orders = [o for o in orders if o.get("restaurant_id") == rest_id]
    elif role == "rider":
        if scope == "available":
            orders = [
                o
                for o in orders
                if o.get("status") == "READY_FOR_PICKUP" and not o.get("rider_id")
            ]
        elif scope == "active":
            orders = [
                o
                for o in orders
                if o.get("rider_id") == user["user_id"]
                and o.get("status") in {"READY_FOR_PICKUP", "PICKED_UP", "OUT_FOR_DELIVERY"}
            ]
        elif scope == "completed":
            orders = [
                o
                for o in orders
                if o.get("rider_id") == user["user_id"] and o.get("status") == "DELIVERED"
            ]
        else:
            orders = [
                o
                for o in orders
                if o.get("rider_id") == user["user_id"]
                or (o.get("status") == "READY_FOR_PICKUP" and not o.get("rider_id"))
            ]
    # Admin sees all orders

    if status_filter and status_filter in ORDER_STATUSES:
        orders = [o for o in orders if o.get("status") == status_filter]

    return jsonify({"orders": orders, "count": len(orders)})


@app.route("/api/orders/<order_id>", methods=["GET"])
@login_required
def api_get_order(order_id: str):
    user = get_current_user()
    order = store.get_order(order_id)
    if not order:
        return jsonify({"error": "Order not found."}), 404
    if user["role"] == "customer" and order["customer_id"] != user["user_id"]:
        return jsonify({"error": "Forbidden."}), 403
    if user["role"] == "kitchen" and user.get("restaurant_id") and order["restaurant_id"] != user["restaurant_id"]:
        return jsonify({"error": "Forbidden."}), 403
    return jsonify({"order": order})


@app.route("/api/orders", methods=["POST"])
@login_required
def api_place_order():
    user = get_current_user()
    data = request.get_json(silent=True) or {}
    delivery_address = (data.get("delivery_address") or user.get("address") or "").strip()
    notes = (data.get("notes") or "").strip()[:300]
    tip = data.get("tip")

    if len(delivery_address) < 6:
        return jsonify({"error": "Please enter a valid delivery address."}), 400

    cart = store.get_cart(user["user_id"])
    if not cart.get("items"):
        return jsonify({"error": "Your cart is empty."}), 400

    restaurant = store.get_restaurant(cart["restaurant_id"])
    if not restaurant:
        return jsonify({"error": "Selected restaurant is no longer available."}), 400
    if not restaurant.get("is_open", True):
        return jsonify({"error": f"{restaurant['name']} is currently closed."}), 400

    if tip is not None:
        cart["tip"] = round_money(max(0.0, min(float(tip), 200.0)))
    totals = compute_cart_totals(
        items=cart["items"],
        delivery_fee=float(restaurant["delivery_fee"]),
        promo_code=cart.get("promo_code", ""),
        tip=cart.get("tip", 0.0),
    )

    if totals["subtotal"] < float(restaurant.get("min_order", 0)):
        return (
            jsonify(
                {
                    "error": f"Minimum order for {restaurant['name']} is "
                    f"${float(restaurant['min_order']):.2f}."
                }
            ),
            400,
        )

    order_id = make_order_id()
    now = utc_now_iso()
    order = {
        "order_id": order_id,
        "customer_id": user["user_id"],
        "customer_name": user["name"],
        "restaurant_id": restaurant["restaurant_id"],
        "restaurant_name": restaurant["name"],
        "rider_id": "",
        "rider_name": "",
        "items": copy.deepcopy(cart["items"]),
        "subtotal": totals["subtotal"],
        "delivery_fee": totals["delivery_fee"],
        "tax": totals["tax"],
        "discount": totals["discount"],
        "tip": totals["tip"],
        "total": totals["total"],
        "promo_code": totals["promo_code"],
        "status": "PLACED",
        "delivery_address": delivery_address,
        "notes": notes,
        "eta_minutes": int(restaurant.get("delivery_time_min", 25)),
        "rider_checkpoint": "Awaiting kitchen confirmation",
        "review_rating": None,
        "review_comment": "",
        "timeline": [
            {
                "status": "PLACED",
                "timestamp": now,
                "actor": f"{user['name']} ({user['role']})",
                "note": f"Order submitted (${totals['total']:.2f})"
                + (f" · Promo {totals['promo_code']}" if totals["promo_code"] else ""),
            }
        ],
        "created_at": now,
        "updated_at": now,
    }

    store.save_order(order)
    store.clear_cart(user["user_id"])

    sns_note = notifier.publish(
        event_type="ORDER_PLACED",
        subject=f"[CloudBite] New Order {order_id}",
        message=(
            f"Order {order_id} placed by {user['name']} at {restaurant['name']} "
            f"({totals['item_count']} items, ${totals['total']:.2f})."
        ),
        recipient_role="kitchen",
        order_id=order_id,
        payload={
            "order_id": order_id,
            "restaurant_id": restaurant["restaurant_id"],
            "total": totals["total"],
            "status": "PLACED",
        },
    )

    return (
        jsonify(
            {
                "order": order,
                "notification": sns_note,
                "message": f"Order {order_id} placed! Kitchen has been notified via SNS.",
            }
        ),
        201,
    )


@app.route("/api/orders/<order_id>/claim", methods=["POST"])
@roles_required("rider", "admin")
def api_claim_order(order_id: str):
    user = get_current_user()
    order = store.get_order(order_id)
    if not order:
        return jsonify({"error": "Order not found."}), 404
    if order["status"] != "READY_FOR_PICKUP":
        return jsonify({"error": "Only READY_FOR_PICKUP orders can be claimed."}), 400
    if order.get("rider_id") and order["rider_id"] != user["user_id"]:
        return jsonify({"error": "This order has already been claimed by another rider."}), 409

    order["rider_id"] = user["user_id"]
    order["rider_name"] = user["name"]
    order["status"] = "PICKED_UP"
    order["eta_minutes"] = max(8, int(order.get("eta_minutes", 14)) - 4)
    order["rider_checkpoint"] = f"Picked up from {order['restaurant_name']}"
    order["updated_at"] = utc_now_iso()
    order.setdefault("timeline", []).append(
        {
            "status": "PICKED_UP",
            "timestamp": order["updated_at"],
            "actor": f"{user['name']} ({user['role']})",
            "note": "Delivery job claimed & picked up from kitchen",
        }
    )
    store.save_order(order)

    sns_note = notifier.publish(
        event_type="ORDER_PICKED_UP",
        subject=f"[CloudBite] Picked Up — {order_id}",
        message=f"Rider {user['name']} picked up your {order['restaurant_name']} order.",
        recipient_role="customer",
        order_id=order_id,
        payload={"order_id": order_id, "rider": user["name"], "status": "PICKED_UP"},
    )
    return jsonify({"order": order, "notification": sns_note, "message": "Order claimed and marked picked up."})


@app.route("/api/orders/<order_id>/status", methods=["POST"])
@login_required
def api_update_order_status(order_id: str):
    user = get_current_user()
    data = request.get_json(silent=True) or {}
    new_status = (data.get("status") or "").strip().upper()
    note = (data.get("note") or "").strip()[:240]

    order = store.get_order(order_id)
    if not order:
        return jsonify({"error": "Order not found."}), 404
    current_status = order["status"]

    if new_status not in ORDER_STATUSES:
        return jsonify({"error": f"Invalid status '{new_status}'."}), 400
    if new_status not in ALLOWED_TRANSITIONS.get(current_status, set()):
        return (
            jsonify(
                {
                    "error": f"Cannot transition order from {current_status} to {new_status}."
                }
            ),
            400,
        )

    role = user["role"]
    if role == "customer":
        if order["customer_id"] != user["user_id"] or new_status != "CANCELLED" or current_status != "PLACED":
            return jsonify({"error": "Customers may only cancel their own PLACED orders."}), 403
    elif role == "kitchen":
        if user.get("restaurant_id") and order["restaurant_id"] != user["restaurant_id"]:
            return jsonify({"error": "Forbidden: order belongs to another restaurant."}), 403
        if new_status not in {"CONFIRMED", "PREPARING", "READY_FOR_PICKUP", "CANCELLED"}:
            return jsonify({"error": f"Kitchen cannot set status to {new_status}."}), 403
    elif role == "rider":
        if order.get("rider_id") != user["user_id"]:
            return jsonify({"error": "Forbidden: order is not assigned to you."}), 403
        if new_status not in {"OUT_FOR_DELIVERY", "DELIVERED"}:
            return jsonify({"error": f"Rider cannot set status to {new_status}."}), 403

    now = utc_now_iso()
    order["status"] = new_status
    order["updated_at"] = now

    eta_map = {
        "CONFIRMED": max(15, int(order.get("eta_minutes", 25)) - 2),
        "PREPARING": max(12, int(order.get("eta_minutes", 20)) - 3),
        "READY_FOR_PICKUP": 12,
        "PICKED_UP": 10,
        "OUT_FOR_DELIVERY": 5,
        "DELIVERED": 0,
        "CANCELLED": 0,
    }
    checkpoint_map = {
        "CONFIRMED": "Kitchen accepted order",
        "PREPARING": "Chef is preparing your dishes",
        "READY_FOR_PICKUP": "Packed hot & awaiting rider dispatch",
        "PICKED_UP": f"In thermal bag with {order.get('rider_name') or 'rider'}",
        "OUT_FOR_DELIVERY": "Approaching your delivery neighborhood",
        "DELIVERED": "Delivered successfully",
        "CANCELLED": note or "Order cancelled",
    }
    order["eta_minutes"] = eta_map.get(new_status, order.get("eta_minutes", 10))
    order["rider_checkpoint"] = note or checkpoint_map.get(new_status, "")
    order.setdefault("timeline", []).append(
        {
            "status": new_status,
            "timestamp": now,
            "actor": f"{user['name']} ({role})",
            "note": note or STATUS_LABELS.get(new_status, new_status),
        }
    )
    store.save_order(order)

    # Update rider earnings when delivered
    if new_status == "DELIVERED" and order.get("rider_id"):
        rider_rec = store.get_user_by_id(order["rider_id"])
        if rider_rec:
            payout = round_money(4.50 + float(order.get("tip", 0.0)))
            rider_rec["deliveries_completed"] = int(rider_rec.get("deliveries_completed", 0)) + 1
            rider_rec["earnings_total"] = round_money(
                float(rider_rec.get("earnings_total", 0.0)) + payout
            )
            store.save_user(rider_rec)

    recipient_role = "rider" if new_status == "READY_FOR_PICKUP" else "customer"
    if new_status == "CANCELLED":
        recipient_role = "all"
    msg_map = {
        "CONFIRMED": f"{order['restaurant_name']} confirmed order {order_id}. Est. {order['eta_minutes']} min.",
        "PREPARING": f"Your food at {order['restaurant_name']} is now being prepared!",
        "READY_FOR_PICKUP": f"Dispatch alert: {order_id} is ready for pickup at {order['restaurant_name']}.",
        "OUT_FOR_DELIVERY": f"{order.get('rider_name') or 'Your rider'} is nearby with order {order_id}. ETA ~{order['eta_minutes']} min.",
        "DELIVERED": f"Order {order_id} delivered! Enjoy your meal from {order['restaurant_name']}.",
        "CANCELLED": f"Order {order_id} was cancelled. {note}",
    }

    sns_note = notifier.publish(
        event_type=f"ORDER_{new_status}",
        subject=f"[CloudBite] {STATUS_LABELS.get(new_status, new_status)} — {order_id}",
        message=msg_map.get(new_status, f"Order {order_id} updated to {new_status}."),
        recipient_role=recipient_role,
        order_id=order_id,
        payload={
            "order_id": order_id,
            "status": new_status,
            "eta_minutes": order["eta_minutes"],
            "restaurant": order["restaurant_name"],
        },
    )

    return jsonify(
        {
            "order": order,
            "notification": sns_note,
            "message": f"Order {order_id} updated to {STATUS_LABELS.get(new_status, new_status)}.",
        }
    )


@app.route("/api/orders/<order_id>/checkpoint", methods=["POST"])
@roles_required("rider", "admin")
def api_update_checkpoint(order_id: str):
    user = get_current_user()
    data = request.get_json(silent=True) or {}
    checkpoint = (data.get("checkpoint") or "").strip()[:160]
    eta = data.get("eta_minutes")
    if not checkpoint:
        return jsonify({"error": "Checkpoint note is required."}), 400
    order = store.get_order(order_id)
    if not order:
        return jsonify({"error": "Order not found."}), 404
    if user["role"] == "rider" and order.get("rider_id") != user["user_id"]:
        return jsonify({"error": "Forbidden."}), 403
    order["rider_checkpoint"] = checkpoint
    if eta is not None:
        order["eta_minutes"] = max(1, min(int(eta), 90))
    order["updated_at"] = utc_now_iso()
    store.save_order(order)
    return jsonify({"order": order, "message": "Live tracking checkpoint updated."})


@app.route("/api/orders/<order_id>/review", methods=["POST"])
@login_required
def api_review_order(order_id: str):
    user = get_current_user()
    order = store.get_order(order_id)
    if not order:
        return jsonify({"error": "Order not found."}), 404
    if order["customer_id"] != user["user_id"] and user["role"] != "admin":
        return jsonify({"error": "Forbidden."}), 403
    if order["status"] != "DELIVERED":
        return jsonify({"error": "Only delivered orders can be reviewed."}), 400

    data = request.get_json(silent=True) or {}
    try:
        rating = int(data.get("rating", 5))
    except (TypeError, ValueError):
        return jsonify({"error": "Rating must be 1 to 5."}), 400
    if rating < 1 or rating > 5:
        return jsonify({"error": "Rating must be between 1 and 5."}), 400
    comment = (data.get("comment") or "").strip()[:400]

    order["review_rating"] = rating
    order["review_comment"] = comment
    order["updated_at"] = utc_now_iso()
    store.save_order(order)

    # Update restaurant average rating cleanly
    rest = store.get_restaurant(order["restaurant_id"])
    if rest:
        prev_count = int(rest.get("total_reviews", 1))
        prev_rating = float(rest.get("rating", 4.8))
        new_count = prev_count + 1
        rest["rating"] = round(((prev_rating * prev_count) + rating) / new_count, 2)
        rest["total_reviews"] = new_count
        store.save_restaurant(rest)

    return jsonify({"order": order, "message": "Thank you for your review!"})


@app.route("/api/orders/<order_id>/reorder", methods=["POST"])
@login_required
def api_reorder(order_id: str):
    user = get_current_user()
    order = store.get_order(order_id)
    if not order:
        return jsonify({"error": "Order not found."}), 404
    if order["customer_id"] != user["user_id"] and user["role"] != "admin":
        return jsonify({"error": "Forbidden."}), 403
    cart = {
        "user_id": user["user_id"],
        "restaurant_id": order["restaurant_id"],
        "items": copy.deepcopy(order["items"]),
        "promo_code": "",
        "tip": 0.0,
    }
    store.save_cart(cart)
    return jsonify({"cart": enrich_cart(cart), "message": f"Loaded {order['restaurant_name']} items into your cart."})


@app.route("/api/orders/<order_id>", methods=["DELETE"])
@roles_required("admin")
def api_delete_order(order_id: str):
    if not store.delete_order(order_id):
        return jsonify({"error": "Order not found."}), 404
    return jsonify({"message": f"Order {order_id} deleted."})


# ---------------------------------------------------------------------------
# Rider Profile API
# ---------------------------------------------------------------------------
@app.route("/api/rider/availability", methods=["POST"])
@roles_required("rider", "admin")
def api_rider_availability():
    user_id = get_current_user()["user_id"]
    data = request.get_json(silent=True) or {}
    status = "online" if data.get("online", True) else "offline"
    user_rec = store.get_user_by_id(user_id)
    if not user_rec:
        return jsonify({"error": "User not found."}), 404
    user_rec["availability"] = status
    store.save_user(user_rec)
    return jsonify({"user": sanitize_user(user_rec), "message": f"Rider status set to {status.upper()}."})


# ---------------------------------------------------------------------------
# SNS Notifications API
# ---------------------------------------------------------------------------
@app.route("/api/notifications", methods=["GET"])
def api_list_notifications():
    limit = max(1, min(int(request.args.get("limit", 40)), 150))
    role_filter = (request.args.get("role") or "").strip().lower()
    event_filter = (request.args.get("event_type") or "").strip().upper()
    notes = store.list_notifications(limit=limit)
    if role_filter and role_filter != "all":
        notes = [n for n in notes if n.get("recipient_role") in {role_filter, "all"}]
    if event_filter and event_filter != "ALL":
        notes = [n for n in notes if n.get("event_type") == event_filter]
    return jsonify({"notifications": notes, "count": len(notes), "mode": store.mode})


@app.route("/api/notifications/test", methods=["POST"])
@roles_required("admin")
def api_test_notification():
    data = request.get_json(silent=True) or {}
    msg = (data.get("message") or "CloudBite EC2 + SNS pipeline heartbeat check.").strip()[:300]
    note = notifier.publish(
        event_type="SYSTEM_TEST_ALERT",
        subject="[CloudBite] AWS SNS Test Broadcast",
        message=msg,
        recipient_role="all",
        order_id="",
        payload={"triggered_by": get_current_user()["email"], "region": APP_CONFIG["AWS_REGION"]},
    )
    return jsonify({"notification": note, "message": "Test notification dispatched."}), 201


# ---------------------------------------------------------------------------
# Admin Analytics & AWS System Diagnostics API
# ---------------------------------------------------------------------------
@app.route("/api/admin/overview", methods=["GET"])
@roles_required("admin")
def api_admin_overview():
    orders = store.list_orders()
    restaurants = store.list_restaurants()
    users = store.list_users()
    notifications = store.list_notifications(limit=250)

    status_counts = {s: 0 for s in ORDER_STATUSES}
    revenue = 0.0
    for o in orders:
        st = o.get("status", "PLACED")
        status_counts[st] = status_counts.get(st, 0) + 1
        if st != "CANCELLED":
            revenue += float(o.get("total", 0.0))

    active_orders = sum(
        status_counts.get(s, 0)
        for s in ("PLACED", "CONFIRMED", "PREPARING", "READY_FOR_PICKUP", "PICKED_UP", "OUT_FOR_DELIVERY")
    )
    riders = [u for u in users if u.get("role") == "rider"]
    online_riders = sum(1 for r in riders if r.get("availability") == "online")
    avg_order = round_money(revenue / max(1, len(orders) - status_counts.get("CANCELLED", 0)))

    return jsonify(
        {
            "kpis": {
                "total_orders": len(orders),
                "active_orders": active_orders,
                "delivered_orders": status_counts.get("DELIVERED", 0),
                "cancelled_orders": status_counts.get("CANCELLED", 0),
                "gross_revenue": round_money(revenue),
                "avg_order_value": avg_order,
                "total_restaurants": len(restaurants),
                "open_restaurants": sum(1 for r in restaurants if r.get("is_open", True)),
                "total_users": len(users),
                "total_riders": len(riders),
                "online_riders": online_riders,
                "sns_events_count": len(notifications),
            },
            "status_breakdown": status_counts,
            "mode": store.mode,
        }
    )


@app.route("/api/admin/users", methods=["GET"])
@roles_required("admin")
def api_admin_users():
    users = [sanitize_user(u) for u in store.list_users()]
    return jsonify({"users": users, "count": len(users)})


@app.route("/api/system/status", methods=["GET"])
def api_system_status():
    return jsonify(
        {
            "platform": "CloudBite",
            "mode": store.mode,
            "mode_detail": mode_reason,
            "aws_region": APP_CONFIG["AWS_REGION"],
            "dynamodb_tables": {
                "users": APP_CONFIG["USERS_TABLE"],
                "restaurants": APP_CONFIG["RESTAURANTS_TABLE"],
                "menu_items": APP_CONFIG["MENU_TABLE"],
                "orders": APP_CONFIG["ORDERS_TABLE"],
                "carts": APP_CONFIG["CARTS_TABLE"],
                "notifications": APP_CONFIG["NOTIFICATIONS_TABLE"],
            },
            "sns_topic_configured": bool(APP_CONFIG["SNS_TOPIC_ARN"]),
            "sns_topic_arn": APP_CONFIG["SNS_TOPIC_ARN"] or "(Simulated locally — configure SNS_TOPIC_ARN in AWS)",
            "credential_chain": "Boto3 default credential provider chain (EC2 IAM Instance Profile)",
            "local_store_path": str(DEMO_DATA_PATH.name) if store.mode == "demo" else None,
            "hardcoded_keys": False,
        }
    )


# ---------------------------------------------------------------------------
# Main Entrypoint
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    logger.info(
        "Starting CloudBite on http://%s:%s (mode=%s)",
        APP_CONFIG["HOST"],
        APP_CONFIG["PORT"],
        store.mode.upper(),
    )
    app.run(
        host=APP_CONFIG["HOST"],
        port=APP_CONFIG["PORT"],
        debug=os.environ.get("FLASK_DEBUG", "false").lower() == "true",
        threaded=True,
    )
