#!/usr/bin/env python3
"""Стаб mobile_api на :8003 — для страницы клиента (/client/).

Повторяет формат и поведение, от которых зависит страница: свой токен клиента,
подбор новых предложений отдельно от списка действующих, отказы 409/410/503,
демонстрационный вход, который может быть выключен. Каждый ответ сверяет со
схемами сервиса ``services/mobile_api/tests/unit/test_e2e_stub_contract.py``.

Ручки ``/__stub/*`` — управление из E2E: ``reset`` (начальные данные),
``set`` (переменные ``CONTROL``), ``state`` (что запрашивала страница).
"""
import base64
import json
import os
import re
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

CUSTOMER = "0b6f1a52-6a0e-4c55-9d5c-1f2f5a7c0001"
NUMBER = "demo_00000007"
CDN = "https://cdn.cashback.example.com/icons"

NEW_GROCERIES = "0b6f1a52-6a0e-4c55-9d5c-000000000001"
NEW_CAFE = "0b6f1a52-6a0e-4c55-9d5c-000000000002"
OLD_BOOKS = "0b6f1a52-6a0e-4c55-9d5c-000000000003"
TAKEN_TAXI = "0b6f1a52-6a0e-4c55-9d5c-000000000004"
TAKEN_CLOTHES = "0b6f1a52-6a0e-4c55-9d5c-000000000005"

CONTROL: dict = {}
STATE: dict = {}


def ago(**kwargs):
    return datetime.now(UTC) - timedelta(**kwargs)


def month_start(shift=0):
    """1-е число текущего месяца, ``shift`` — на сколько месяцев дальше."""
    today = datetime.now(UTC).date()
    months = today.year * 12 + today.month - 1 + shift
    return today.replace(year=months // 12, month=months % 12 + 1, day=1)


def offer(rid, mcc, name, rate, campaign, *, status, minimum=None, purchase=None, month=None,
          problem=None):
    return {
        "status": status,
        "recommendation_id": rid,
        "mcc_code": mcc,
        "category_name": name,
        "category_icon_url": f"{CDN}/default.png",
        "cashback_rate": rate,
        "min_purchase_amount": minimum,
        "max_cashback_per_purchase": purchase,
        "max_cashback_per_month": month,
        "terms_summary": f"Покупки в категории «{name}».",
        "campaign_id": str(uuid.uuid5(uuid.NAMESPACE_OID, campaign)),
        "campaign_name": campaign,
        "expires_at": (datetime.now(UTC) + timedelta(days=5)).isoformat(),
        "accepted_at": ago(days=1).isoformat() if status == "ACCEPTED" else None,
        "problem": problem,
    }


def reset():
    CONTROL.clear()
    CONTROL.update(
        demo_login=True,       # DEMO_LOGIN сервиса
        token_ttl=3600,
        recommendations=200,   # код ответа подбора новых
        respond=200,           # код ответа на отклик
        respond_detail="",
        broken=[],             # маршруты, которые отвечают 500 (часть пути)
    )
    STATE.clear()
    STATE.update(
        requests=[],
        excluded=set(),
        # NEW — его ещё не показывали: в списке появится после подбора.
        offers=[
            offer(NEW_CAFE, "5812", "Рестораны", "7%", "Осень в кафе", status="NEW",
                  minimum="500.00", purchase="300.00", month="1500.00"),
            offer(NEW_GROCERIES, "5411", "Продукты", "3.5%", "Продукты рядом", status="NEW"),
            offer(OLD_BOOKS, "5942", "Книги", "10%", "Книжный декабрь", status="PENDING",
                  month="2000.00"),
            offer(TAKEN_TAXI, "4121", "Такси", "5%", "Поездки по городу", status="ACCEPTED",
                  purchase="100.00"),
            offer(TAKEN_CLOTHES, "5651", "Одежда", "6%", "Осенний гардероб", status="ACCEPTED",
                  problem="budget_spent"),
        ],
    )


reset()


# ── Ответы ────────────────────────────────────────────────────────────────────
def token(ttl=None):
    """Страница читает из токена только ``sub``; подписи у стаба нет."""
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    ttl = CONTROL["token_ttl"] if ttl is None else ttl
    return f"{part({'alg': 'none'})}.{part({'sub': CUSTOMER, 'exp': int(time.time()) + ttl})}.stub"


def demo_customers():
    return {"customers": [
        {"external_id": NUMBER, "pending_amount": "1234.50", "paid_amount": "820.00"},
        {"external_id": "demo_00000011", "pending_amount": "96.00", "paid_amount": "0"},
    ]}


def demo_login():
    return {"access_token": token(), "expires_in": 3600}


def _listed(*statuses):
    hidden = STATE["excluded"]
    return [{k: v for k, v in o.items() if k != "status"} for o in STATE["offers"]
            if o["status"] in statuses and (o["status"] == "ACCEPTED" or o["mcc_code"] not in hidden)]


def recommendations():
    fresh = [o for o in STATE["offers"]
             if o["status"] == "NEW" and o["mcc_code"] not in STATE["excluded"]]
    for o in fresh:
        o["status"] = "PENDING"
    keys = ("recommendation_id", "mcc_code", "category_name", "category_icon_url", "cashback_rate",
            "expires_at", "terms_summary", "campaign_id", "campaign_name",
            "max_cashback_per_purchase", "max_cashback_per_month")
    return {
        "user_id": CUSTOMER,
        "recommendations": [
            {**{k: o[k] for k in keys}, "resurfaced": False,
             "deeplink": f"cashback://offer/{o['recommendation_id']}"} for o in fresh],
        "model_version": "7",
    }


def offers():
    # Сервис отдаёт недавние первыми; порядок подбора знает только страница.
    return {"user_id": CUSTOMER, "accepted": _listed("ACCEPTED"),
            "open": _listed("PENDING")[::-1]}


def balance():
    return {
        "user_id": CUSTOMER,
        "pending_amount": "1324.50",
        "refund_debt": "90.00",
        "upcoming_payouts": [
            {"payout_date": month_start(1).isoformat(), "amount": "1234.50"}],
        "available_amount": "820.00",
        "paid_amount": "820.00",
        "currency": "RUB",
    }


def history():
    def item(mcc, name, bought, cashback, status, days, payout=None, refunded="0"):
        return {
            "accrual_id": str(uuid.uuid5(uuid.NAMESPACE_OID, f"{mcc}{days}")),
            "transaction_id": f"tx-{mcc}-{days}",
            "mcc_code": mcc,
            "category_name": name,
            "transaction_amount": bought,
            "cashback_amount": cashback,
            "status": status,
            "accrued_at": ago(days=days).isoformat(),
            "payout_date": payout and payout.isoformat(),
            "refunded_amount": refunded,
        }

    def refusal(mcc, name, bought, days, reason, minimum=None):
        return {
            "transaction_id": f"tx-{mcc}-{days}",
            "mcc_code": mcc,
            "category_name": name,
            "transaction_amount": bought,
            "purchased_at": ago(days=days).isoformat(),
            "campaign_name": "Декабрь со скидкой",
            "reason": reason,
            "min_purchase_amount": minimum,
        }

    return {
        "user_id": CUSTOMER,
        "period_from": ago(days=90).isoformat(),
        "period_to": ago().isoformat(),
        "items": [
            item("5812", "Рестораны", "4200.00", "294.00", "PENDING", 0, month_start(1)),
            item("5411", "Продукты", "1000.00", "21.00", "PENDING", 1, month_start(1), "400.00"),
            item("5732", "Электроника", "12990.00", "0.00", "CANCELLED", 2, None, "12990.00"),
            item("4121", "Такси", "640.00", "32.00", "PAID", 40, month_start()),
        ],
        "refusals": [
            refusal("5812", "Рестораны", "250.00", 3, "amount_too_small", "500.00"),
            refusal("5411", "Продукты", "1800.00", 4, "budget_spent"),
        ],
    }


def notifications():
    taxi = next(o for o in STATE["offers"] if o["recommendation_id"] == TAKEN_TAXI)
    return {
        "user_id": CUSTOMER,
        "notifications": [
            # Предложения среди сообщений страница не показывает: у них своя вкладка.
            {"type": "offer", "recommendation_id": OLD_BOOKS, "mcc_code": "5942",
             "category_name": "Книги", "category_icon_url": f"{CDN}/book.png",
             "cashback_rate": "10%", "campaign_id": taxi["campaign_id"],
             "campaign_name": "Книжный декабрь", "max_cashback_per_purchase": None,
             "max_cashback_per_month": "2000.00", "expires_at": taxi["expires_at"],
             "delivered_at": ago(hours=1).isoformat(),
             "deeplink": f"cashback://offer/{OLD_BOOKS}"},
            {"type": "cashback_refund", "transaction_id": "tx-5712", "mcc_code": "5712",
             "category_name": "Мебель", "transaction_amount": "3000.00",
             "refunded_amount": "1800.00", "cancelled_cashback": "90.00",
             "cashback_amount": "60.00", "to_withhold": "90.00", "currency": "RUB",
             "delivered_at": ago(days=2).isoformat()},
            {"type": "cashback_paid", "payout_month": f"{month_start():%Y-%m}", "amount": "820.00",
             "currency": "RUB", "purchases": 3, "delivered_at": ago(days=5).isoformat()},
        ],
    }


CATEGORIES = [("5411", "Продукты"), ("5812", "Рестораны"), ("4121", "Такси"), ("5942", "Книги"),
              ("5732", "Электроника"), ("5712", "Мебель")]


def categories():
    return {"user_id": CUSTOMER, "categories": [
        {"mcc_code": mcc, "category_name": name, "category_icon_url": f"{CDN}/default.png",
         "excluded": mcc in STATE["excluded"]} for mcc, name in CATEGORIES]}


def respond(rid, action):
    """(код, тело) — как у сервиса: отвечают один раз и на своё."""
    if CONTROL["respond"] != 200:
        return CONTROL["respond"], {"detail": CONTROL["respond_detail"]}
    found = next((o for o in STATE["offers"] if o["recommendation_id"] == rid), None)
    if found is None:
        return 404, {"detail": "recommendation not found"}
    if found["status"] != "PENDING":
        return 409, {"detail": f"recommendation already responded (status={found['status']})"}
    found["status"] = action
    if action == "ACCEPTED":
        found["accepted_at"] = ago().isoformat()
    return 200, {
        "recommendation_id": rid,
        "action": action,
        "accepted_offer_key": f"accepted_offers:{CUSTOMER}:{found['mcc_code']}"
                              if action == "ACCEPTED" else None,
        "snooze_until": ago(days=-3).isoformat() if action == "SNOOZE" else None,
    }


# ── HTTP ──────────────────────────────────────────────────────────────────────
OWN = {
    "/v1/mobile/recommendations/": recommendations,
    "/v1/mobile/offers/": offers,
    "/v1/mobile/cashback/balance/": balance,
    "/v1/mobile/cashback/history/": history,
    "/v1/mobile/notifications/": notifications,
    "/v1/mobile/categories/": categories,
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, payload=None):
        body = b"" if payload is None else json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _customer(self):
        """Предъявлен живой токен этого клиента."""
        header = self.headers.get("Authorization") or ""
        try:
            claims = json.loads(base64.urlsafe_b64decode(header.split(".")[1] + "=="))
        except (IndexError, ValueError):
            return False
        return claims.get("sub") == CUSTOMER and claims.get("exp", 0) > time.time()

    def _route(self, method):
        path = urlparse(self.path).path
        size = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(size) or b"{}") if size else {}

        if path == "/health/live":
            return self._send(200, {"status": "ok"})
        if path == "/__stub/reset":
            reset()
            return self._send(204)
        if path == "/__stub/set":
            CONTROL.update(body)
            return self._send(204)
        if path == "/__stub/state":
            return self._send(200, {"requests": STATE["requests"],
                                    "excluded": sorted(STATE["excluded"])})

        STATE["requests"].append(f"{method} {path}")
        if any(part in path for part in CONTROL["broken"]):
            return self._send(500, {"detail": "Internal Server Error"})
        if path.startswith("/v1/demo/"):
            if not CONTROL["demo_login"]:
                return self._send(404, {"detail": "Not Found"})
            if path == "/v1/demo/customers":
                return self._send(200, demo_customers())
            if body.get("external_id") != NUMBER:
                return self._send(404, {"detail": "demo customer not found"})
            return self._send(200, demo_login())

        if not self._customer():
            return self._send(401, {"detail": "invalid or expired token"})
        m = re.fullmatch(r"/v1/mobile/recommendations/([^/]+)/respond", path)
        if method == "POST" and m:
            return self._send(*respond(m.group(1), body.get("action")))
        m = re.fullmatch(rf"/v1/mobile/categories/{CUSTOMER}/excluded/(\d{{4}})", path)
        if m and method in ("PUT", "DELETE"):
            (STATE["excluded"].add if method == "PUT" else STATE["excluded"].discard)(m.group(1))
            return self._send(204)
        for prefix, payload in OWN.items():
            if method == "GET" and path.startswith(prefix):
                if path != prefix + CUSTOMER:
                    return self._send(403, {"detail": "forbidden"})
                if payload is recommendations and CONTROL["recommendations"] != 200:
                    return self._send(CONTROL["recommendations"],
                                      {"detail": "recommendation service unavailable"})
                return self._send(200, payload())
        return self._send(404, {"detail": "Not Found"})

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_PUT(self):
        self._route("PUT")

    def do_DELETE(self):
        self._route("DELETE")


if __name__ == "__main__":
    port = int(os.environ.get("STUB_MOBILE_PORT", "8003"))
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"stub mobile_api on :{port}", flush=True)
    threading.Event().wait()
