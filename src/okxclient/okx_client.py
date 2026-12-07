from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import datetime, timezone
from urllib.parse import urlencode

import requests

class OKXError(RuntimeError):
    def __init__(self, code: str, msg: str, data=None):
        super().__init__(f"OKX error {code}: {msg}" + (f" | {data}" if data else ""))
        self.code = code
        self.msg = msg
        self.data = data

class OKXClient:
    def __init__(self):
        from configure.config import settings

        self.api_key = settings.OKX_API_KEY
        self.secret_key = settings.OKX_SECRET_KEY
        self.passphrase = settings.OKX_PASSPHRASE
        self.flag = settings.OKX_FLAG
        self.base_url = settings.OKX_BASE_URL.rstrip("/")
        self.timeout = getattr(settings, "OKX_TIMEOUT", 15)
        self.session = requests.Session()
        
    @property
    def is_demo(self) -> bool:
        return self.flag == "1"

    def _sign(self, ts: str, method: str, path: str, body: str) -> str:
        msg = f"{ts}{method}{path}{body}".encode()
        mac = hmac.new(self.secret_key.encode(), msg, hashlib.sha256)
        return base64.b64encode(mac.digest()).decode()

    def request(self, method: str, path: str, params: dict | None = None,
                body: dict | None = None, auth: bool = True) -> list:
        method = method.upper()
        if params:
            path = f"{path}?{urlencode({k: v for k, v in params.items() if v is not None})}"
        body_str = json.dumps(body) if body else ""

        headers = {"Content-Type": "application/json"}
        if self.is_demo:
            headers["x-simulated-trading"] = "1"
        if auth:
            if not (self.api_key and self.secret_key and self.passphrase):
                raise OKXError("local", "API key, secret or passphrase missing in 31_Cryptos.env")
            ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
            headers.update({
                "OK-ACCESS-KEY": self.api_key,
                "OK-ACCESS-SIGN": self._sign(ts, method, path, body_str),
                "OK-ACCESS-TIMESTAMP": ts,
                "OK-ACCESS-PASSPHRASE": self.passphrase,
            })

        resp = self.session.request(method, self.base_url + path, headers=headers,
                                    data=body_str or None, timeout=self.timeout)
        try:
            result = resp.json()
        except ValueError:
            resp.raise_for_status()
            raise OKXError(str(resp.status_code), resp.text[:200])

        if str(result.get("code")) != "0":
            raise OKXError(str(result.get("code")), result.get("msg", ""), result.get("data"))
        return result.get("data", [])

    # ---------------------------------------------------------- shortcuts

    def server_time(self) -> datetime:
        data = self.request("GET", "/api/v5/public/time", auth=False)
        return datetime.fromtimestamp(int(data[0]["ts"]) / 1000, tz=timezone.utc)

    def account_config(self) -> dict:
        return self.request("GET", "/api/v5/account/config")[0]

    def instrument(self, inst_id: str) -> dict | None:
        """Instrument as seen by this account (falls back to public list)."""
        try:
            data = self.request("GET", "/api/v5/account/instruments",
                                {"instType": "SPOT", "instId": inst_id})
        except OKXError:
            data = self.request("GET", "/api/v5/public/instruments",
                                {"instType": "SPOT", "instId": inst_id}, auth=False)
        return data[0] if data else None

    def balances(self, *ccys: str) -> dict[str, float]:
        """Available balance per currency (missing currency = 0)."""
        data = self.request("GET", "/api/v5/account/balance", {"ccy": ",".join(ccys)})
        out = {c: 0.0 for c in ccys}
        for d in data[0].get("details", []) if data else []:
            out[d["ccy"]] = float(d.get("availBal") or d.get("cashBal") or 0)
        return out

    def ticker(self, inst_id: str) -> float:
        data = self.request("GET", "/api/v5/market/ticker", {"instId": inst_id}, auth=False)
        return float(data[0]["last"])

    def market_order(self, inst_id: str, side: str, sz: str, cl_ord_id: str,
                     tgt_ccy: str | None = None) -> dict:
        body = {"instId": inst_id, "tdMode": "cash", "side": side,
                "ordType": "market", "sz": sz, "clOrdId": cl_ord_id}
        if tgt_ccy:
            body["tgtCcy"] = tgt_ccy
        return self.request("POST", "/api/v5/trade/order", body=body)[0]

    def get_order(self, inst_id: str, ord_id: str | None = None,
                  cl_ord_id: str | None = None) -> dict | None:
        try:
            data = self.request("GET", "/api/v5/trade/order",
                                {"instId": inst_id, "ordId": ord_id, "clOrdId": cl_ord_id})
        except OKXError as e:
            if e.code in ("51603",):  # order does not exist
                return None
            raise
        return data[0] if data else None

    def pending_orders(self, inst_id: str) -> list[dict]:
        return self.request("GET", "/api/v5/trade/orders-pending",
                            {"instType": "SPOT", "instId": inst_id})
