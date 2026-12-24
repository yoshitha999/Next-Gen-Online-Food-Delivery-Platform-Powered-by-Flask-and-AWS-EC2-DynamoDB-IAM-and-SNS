# CloudBite — Next-Gen Online Food Delivery Platform

**Powered by Flask, Amazon EC2, Amazon DynamoDB, AWS IAM Roles & Instance Profiles, and Amazon SNS.**

CloudBite is a scalable, cloud-native, multi-role online food delivery platform that coordinates live orders across **Customers**, **Restaurant Kitchens**, **Delivery Riders**, and **Platform Admins** in real time.

---

## 1. Problem Statement

Traditional food delivery management systems struggle with:
- Peak traffic scaling across browsing, cart sync, and order checkout.
- Uncoordinated multi-user role tracking between customers, kitchens, and delivery riders.
- Insecure credential management when connecting application servers to cloud databases and notification queues.

CloudBite addresses these challenges with a single-file Flask + Boto3 backend designed for **Amazon EC2** hosting, **Amazon DynamoDB** serverless persistence, **Amazon SNS** automated event notifications, and **least-privilege AWS IAM Instance Profiles** (zero hardcoded credentials).

---

## 2. Key Features

### Customer Storefront (`/`, `/restaurant/<id>`, `/orders`)
- Responsive restaurant discovery with real-time search (matches names, cuisines, and dishes), cuisine filters, open-now toggle, and sorting.
- Categorized restaurant menus with vegetarian, spicy, bestseller, and sold-out badges plus dish filtering.
- Persistent shopping cart with single-restaurant conflict protection, quantity steppers, promo codes (`CLOUD20`, `FIRST50`, `FREEDEL`), rider tip selection, and validated checkout.
- Real-time order tracking with 6-second live polling, status progress bar, rider checkpoint updates, ETA, cancel (while `PLACED`), reorder, and star rating/review submission.

### Restaurant Kitchen Portal (`/kitchen`)
- Role-protected Kitchen Display System (KDS) with columns: **Incoming** (`PLACED`), **Confirmed & Prep** (`CONFIRMED` / `PREPARING`), and **Ready for Pickup** (`READY_FOR_PICKUP`).
- One-click order transitions that emit live SNS notifications to customers and available riders.
- Full **Menu Item CRUD** (create, edit, toggle In-Stock / Sold-Out, delete) and restaurant Open/Closed toggle.

### Delivery Rider Hub (`/rider`)
- Online / Offline availability toggle synced to storage.
- Live queue of unassigned `READY_FOR_PICKUP` orders with payout calculation (`$4.50` base + 100% customer tip).
- Claim job, push live GPS checkpoint updates, and advance orders through `PICKED_UP` → `OUT_FOR_DELIVERY` → `DELIVERED`.

### Admin & AWS Cloud Ops Console (`/admin`)
- Live AWS runtime diagnostics showing active mode (`LOCAL_DEMO` vs `AWS_LIVE`), DynamoDB table names, SNS Topic ARN, and IAM credential chain status.
- Platform KPIs (Gross Revenue/GMV, active orders, online riders, SNS events logged).
- Full **Restaurant CRUD**, cross-tenant order management, sanitized user/role directory, and **SNS Event Log** with manual test alert broadcast.

### Security & Mode Separation
- **Local Demo Mode** (`APP_MODE=demo`): Thread-safe persistent JSON storage (`instance/demo_data.json`) with atomic writes and local SNS simulator. Works immediately with zero AWS setup.
- **AWS Live Mode** (`APP_MODE=aws`): Uses Boto3's default credential provider chain (EC2 IAM Instance Profile), Amazon DynamoDB, and Amazon SNS.
- Password hashing via `Werkzeug` (`scrypt`/`pbkdf2`), HTTP-only `SameSite=Lax` cookies, strict server-side role guards, and zero hardcoded AWS keys.

---

## 3. Technology Stack

- **Backend:** Python 3.12, Flask 3.1, Boto3 1.35, Werkzeug 3.1, Gunicorn 23.0
- **Frontend:** HTML5 (Jinja2), CSS3 (responsive modern culinary design system), Vanilla JavaScript
- **Database:** Amazon DynamoDB (AWS Mode) / Persistent JSON (`instance/demo_data.json`, Local Demo Mode)
- **Notifications:** Amazon SNS (AWS Mode) / Local SNS Event Simulator (Demo Mode)
- **Identity & Access:** AWS IAM Roles & EC2 Instance Profiles (least privilege)
- **Hosting:** Amazon EC2 (Amazon Linux 2023 or Ubuntu 22.04+)

---

## 4. Project Folder Structure

```text
NEXT GEN FOOD DELIVERY/
├── app.py                   # Complete single-file Flask + Boto3 backend
├── requirements.txt         # Python dependencies
├── iam_policy.json          # Least-privilege IAM policy for EC2 instance profile
├── .env.example             # Non-secret environment variable template
├── .gitignore
├── README.md                # Full documentation & EC2 deployment guide
├── templates/
│   ├── base.html            # Shared nav, mode badge, SNS drawer, cart drawer, modal
│   ├── index.html           # Customer homepage & restaurant discovery
│   ├── restaurant.html      # Restaurant menu & live inline bag
│   ├── orders.html          # Customer order tracking & reviews
│   ├── kitchen.html         # Kitchen KDS & menu CRUD portal
│   ├── rider.html           # Rider dispatch & delivery portal
│   ├── admin.html           # Admin & AWS Cloud Ops console
│   ├── auth.html            # Sign in, Register & One-Click Demo Personas
│   └── error.html           # Styled error page
├── static/
│   ├── css/style.css        # Modern responsive design system
│   ├── js/script.js         # API client, live polling, CRUD modals, drawers
│   └── images/              # Bespoke food photography assets
└── instance/
    └── demo_data.json       # Persistent local demo store (auto-seeded)
```

---

## 5. Application Architecture

```text
[ Customer / Kitchen / Rider / Admin Browser ]
                      │
                 HTTPS / HTTP
                      ▼
       [ Amazon EC2 Instance (Ubuntu/AL2023) ]
       [  Gunicorn + Flask (app.py) + Boto3  ]
       [   Attached IAM Instance Profile     ]
            │                        │
   Least-Privilege IAM      Least-Privilege IAM
            ▼                        ▼
   [ Amazon DynamoDB ]        [ Amazon SNS Topic ]
   • CloudBite_Users          • CloudBite-OrderNotifications
   • CloudBite_Restaurants        ├── Email / SMS / SQS
   • CloudBite_MenuItems          └── Event Subscribers
   • CloudBite_Orders
   • CloudBite_Carts
   • CloudBite_Notifications
```

---

## 6. Amazon DynamoDB Table Design

| Table Name (env var) | Partition Key (PK) | Sort Key (SK) | Key Attributes |
| --- | --- | --- | --- |
| `CloudBite_Users` (`USERS_TABLE`) | `user_id` (S) | — | `email`, `password_hash`, `role`, `name`, `phone`, `address`, `restaurant_id`, `availability`, `deliveries_completed`, `earnings_total` |
| `CloudBite_Restaurants` (`RESTAURANTS_TABLE`) | `restaurant_id` (S) | — | `name`, `cuisine`, `description`, `rating`, `total_reviews`, `delivery_time_min`, `delivery_fee`, `min_order`, `is_open`, `image_url` |
| `CloudBite_MenuItems` (`MENU_TABLE`) | `restaurant_id` (S) | `item_id` (S) | `name`, `category`, `description`, `price`, `is_veg`, `is_spicy`, `is_available`, `prep_time_min`, `calories`, `bestseller` |
| `CloudBite_Orders` (`ORDERS_TABLE`) | `order_id` (S) | — | `customer_id`, `restaurant_id`, `rider_id`, `items`, `subtotal`, `tax`, `discount`, `tip`, `total`, `status`, `timeline`, `eta_minutes`, `rider_checkpoint`, `review_rating` |
| `CloudBite_Carts` (`CARTS_TABLE`) | `user_id` (S) | — | `restaurant_id`, `items`, `promo_code`, `tip` |
| `CloudBite_Notifications` (`NOTIFICATIONS_TABLE`) | `notification_id` (S) | — | `event_type`, `order_id`, `recipient_role`, `subject`, `message`, `sns_message_id`, `delivery_channel`, `status`, `created_at` |

### AWS CLI — Create All DynamoDB Tables (On-Demand Billing)

```bash
export AWS_REGION=us-east-1

aws dynamodb create-table --region $AWS_REGION --table-name CloudBite_Users \
  --attribute-definitions AttributeName=user_id,AttributeType=S \
  --key-schema AttributeName=user_id,KeyType=HASH --billing-mode PAY_PER_REQUEST

aws dynamodb create-table --region $AWS_REGION --table-name CloudBite_Restaurants \
  --attribute-definitions AttributeName=restaurant_id,AttributeType=S \
  --key-schema AttributeName=restaurant_id,KeyType=HASH --billing-mode PAY_PER_REQUEST

aws dynamodb create-table --region $AWS_REGION --table-name CloudBite_MenuItems \
  --attribute-definitions AttributeName=restaurant_id,AttributeType=S AttributeName=item_id,AttributeType=S \
  --key-schema AttributeName=restaurant_id,KeyType=HASH AttributeName=item_id,KeyType=RANGE --billing-mode PAY_PER_REQUEST

aws dynamodb create-table --region $AWS_REGION --table-name CloudBite_Orders \
  --attribute-definitions AttributeName=order_id,AttributeType=S \
  --key-schema AttributeName=order_id,KeyType=HASH --billing-mode PAY_PER_REQUEST

aws dynamodb create-table --region $AWS_REGION --table-name CloudBite_Carts \
  --attribute-definitions AttributeName=user_id,AttributeType=S \
  --key-schema AttributeName=user_id,KeyType=HASH --billing-mode PAY_PER_REQUEST

aws dynamodb create-table --region $AWS_REGION --table-name CloudBite_Notifications \
  --attribute-definitions AttributeName=notification_id,AttributeType=S \
  --key-schema AttributeName=notification_id,KeyType=HASH --billing-mode PAY_PER_REQUEST
```

---

## 7. IAM Role & Least-Privilege Policy

1. Replace `REGION` and `ACCOUNT_ID` in `iam_policy.json` with your AWS region and 12-digit account ID.
2. Create an IAM policy named `CloudBiteEC2LeastPrivilegePolicy` using `iam_policy.json`.
3. Create an IAM role named `CloudBiteEC2Role` with trusted entity **AWS Service → EC2**, and attach `CloudBiteEC2LeastPrivilegePolicy`.
4. Attach `CloudBiteEC2Role` as the **Instance Profile** on your EC2 instance.
5. Boto3 will automatically authenticate via the EC2 Instance Metadata Service (IMDSv2) with temporary rotating credentials — **no access keys needed anywhere**.

---

## 8. Amazon SNS Topic Configuration

```bash
# 1. Create the SNS topic
aws sns create-topic --name CloudBite-OrderNotifications --region us-east-1

# 2. Subscribe an email or SQS endpoint (optional)
aws sns subscribe \
  --topic-arn arn:aws:sns:us-east-1:ACCOUNT_ID:CloudBite-OrderNotifications \
  --protocol email \
  --notification-endpoint ops@example.com
```

SNS events emitted by CloudBite:
- `ORDER_PLACED` → Kitchen alert
- `ORDER_CONFIRMED` / `ORDER_PREPARING` → Customer updates
- `ORDER_READY_FOR_PICKUP` → Rider dispatch broadcast
- `ORDER_PICKED_UP` / `ORDER_OUT_FOR_DELIVERY` / `ORDER_DELIVERED` → Customer updates
- `ORDER_CANCELLED` → All stakeholders
- `USER_REGISTERED` → Admin notification
- `SYSTEM_TEST_ALERT` → Admin Cloud Ops diagnostic test

---

## 9. Environment Variables (Non-Secret Only)

Copy `.env.example` to `.env` or export directly in systemd / shell:

| Variable | Default | Description |
| --- | --- | --- |
| `APP_MODE` | `auto` | `demo`, `aws`, or `auto` |
| `USE_AWS` | `false` | Set `true` in `auto` mode to force DynamoDB probe |
| `AWS_REGION` | `us-east-1` | Target AWS region |
| `USERS_TABLE` | `CloudBite_Users` | DynamoDB users table name |
| `RESTAURANTS_TABLE` | `CloudBite_Restaurants` | DynamoDB restaurants table name |
| `MENU_TABLE` | `CloudBite_MenuItems` | DynamoDB menu items table name |
| `ORDERS_TABLE` | `CloudBite_Orders` | DynamoDB orders table name |
| `CARTS_TABLE` | `CloudBite_Carts` | DynamoDB carts table name |
| `NOTIFICATIONS_TABLE` | `CloudBite_Notifications` | DynamoDB SNS audit log table name |
| `SNS_TOPIC_ARN` | *(empty)* | Full ARN of `CloudBite-OrderNotifications` |
| `FLASK_SECRET_KEY` | *(auto-generated local)* | Set a strong random string in production |
| `SESSION_COOKIE_SECURE` | `false` | Set `true` when serving over HTTPS |
| `HOST` | `127.0.0.1` | Bind host (`0.0.0.0` behind Nginx on EC2) |
| `PORT` | `5000` | Application port |

---

## 10. Local Installation & Running

```powershell
# 1. Create and activate virtual environment (Windows PowerShell)
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. Install dependencies
pip install -r requirements.txt

# 3. Run in Local Demo Mode (zero AWS credentials required)
python app.py
```

Open **http://127.0.0.1:5000** in your browser.

### Seeded Local Demo Accounts (Password: `demo123`)
- **Customer:** `customer@cloudbite.demo` (Maya Patel)
- **Kitchen:** `kitchen@cloudbite.demo` (Chef Rohan Kapoor — Spice Route Kitchen)
- **Rider:** `rider@cloudbite.demo` (Elena Rostova)
- **Admin:** `admin@cloudbite.demo` (Avery Brooks)

Promo codes available at checkout: `CLOUD20`, `FIRST50`, `FREEDEL`.

---

## 11. AWS EC2 Deployment Steps

1. Launch an **Ubuntu 22.04 LTS** or **Amazon Linux 2023** EC2 instance (`t3.small` recommended).
2. Attach the IAM Instance Profile (`CloudBiteEC2Role`).
3. Configure Security Group inbound rules: SSH (22, restricted to your IP), HTTP (80), HTTPS (443).
4. SSH into EC2, clone this repository, create `.venv`, and install requirements:
   ```bash
   sudo apt update && sudo apt install -y python3-venv python3-pip nginx
   python3 -m venv .venv && source .venv/bin/activate
   pip install -r requirements.txt
   ```
5. Export non-secret environment variables in `/etc/cloudbite.env` (set `APP_MODE=aws`, `AWS_REGION`, `SNS_TOPIC_ARN`, table names, and a strong `FLASK_SECRET_KEY`).
6. Run via Gunicorn as a systemd service:
   ```bash
   gunicorn -w 3 -b 127.0.0.1:5000 app:app
   ```
7. Proxy port 80/443 → `http://127.0.0.1:5000` with Nginx and enable TLS using Certbot.
8. Verify health check endpoint: `GET /health` returns HTTP `200` with `{"status": "ok", "mode": "aws"}`.

---

## 12. Testing Instructions

- **Homepage & Navigation:** Verify `/`, `/restaurant/rest-spice-route`, `/orders`, `/kitchen`, `/rider`, `/admin`, `/auth`, and `/health`.
- **Full End-to-End Flow:**
  1. Sign in as Demo Customer → Add items → Apply `CLOUD20` → Checkout.
  2. Switch to Demo Kitchen → Accept Order → Start Cooking → Mark Ready for Pickup.
  3. Switch to Demo Rider → Claim Pickup → Push GPS Checkpoint → Start Delivery → Complete Delivery.
  4. Switch to Demo Customer → Verify `DELIVERED` status & submit 5-star review.
  5. Open the **SNS Event Stream** bell drawer or **Cloud Ops** console to inspect every emitted notification.
- **Persistence Check:** Restart the Flask server and confirm created orders, menu edits, and reviews persist in `instance/demo_data.json`.

> **Note:** AWS DynamoDB and SNS integrations are implemented and ready for IAM-authenticated EC2 deployment. Live AWS resource calls should be verified in your own AWS account after creating the tables, SNS topic, and IAM role listed above.
