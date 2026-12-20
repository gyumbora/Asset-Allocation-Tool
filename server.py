#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
포트폴리오 리밸런싱 도구 - 로컬 서버

이 스크립트를 실행하면:
1. 이 파일과 같은 폴더의 accounts/ 안에 계좌별 json 파일을 읽고 씁니다.
2. tool.html을 브라우저로 자동으로 엽니다.
3. 외부 네트워크에는 노출되지 않고, 127.0.0.1(이 PC 안)에서만 동작합니다.

종료하려면 이 창을 닫거나 Ctrl+C 를 누르세요.
"""

import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode, urlsplit

PORT = 8765
BASE_DIR = Path(__file__).resolve().parent
ACCOUNTS_DIR = BASE_DIR / "accounts"
INDEX_FILE = ACCOUNTS_DIR / "_index.json"
TOOL_HTML = BASE_DIR / "tool.html"
README_MD = BASE_DIR / "README.md"

ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
CODE_PATTERN = re.compile(r"^[0-9]{6}$")

# 다음 금융(finance.daum.net)의 종목 시세 JSON API를 사용합니다.
# tradePrice: 현재가(장 마감 후에는 종가), name: 종목명
# 다음이 API를 바꾸면 이 부분만 고치면 됩니다. 실패 시 현재가 칸에 직접 입력해 주세요.
DAUM_QUOTE_URL = "https://finance.daum.net/api/quotes/A%s"
DAUM_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": "https://finance.daum.net/",
}


# 한국투자증권 KIS Developers Open API (선택 사항)
# kis_config.json 이 있으면 KIS로 먼저 조회하고, 실패하면 다음 금융으로 넘어갑니다.
KIS_CONFIG_FILE = BASE_DIR / "kis_config.json"
KIS_TOKEN_FILE = BASE_DIR / "kis_token.json"
KIS_DOMAINS = {
    "real": "https://openapi.koreainvestment.com:9443",
    "mock": "https://openapivts.koreainvestment.com:29443",
}
KIS_TOKEN_MARGIN = 600  # 만료 10분 전이면 새로 발급
_kis_token_lock = threading.Lock()


class KisTokenError(Exception):
    pass


def load_kis_config():
    if not KIS_CONFIG_FILE.exists():
        return None
    try:
        cfg = json.loads(KIS_CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        sys.stderr.write("[시세] kis_config.json을 읽을 수 없습니다: %s\n" % e)
        return None
    appkey = (cfg.get("appkey") or "").strip()
    appsecret = (cfg.get("appsecret") or "").strip()
    if not appkey or not appsecret or appkey.startswith("여기에"):
        return None
    env = cfg.get("env") or "real"
    if env not in KIS_DOMAINS:
        env = "real"
    return {"appkey": appkey, "appsecret": appsecret, "env": env, "base": KIS_DOMAINS[env]}


def _read_cached_token(cfg):
    try:
        data = json.loads(KIS_TOKEN_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None
    # 다른 앱키/환경으로 받은 토큰은 쓰지 않음
    if data.get("appkey") != cfg["appkey"] or data.get("env") != cfg["env"]:
        return None
    if float(data.get("expires_at") or 0) - time.time() < KIS_TOKEN_MARGIN:
        return None
    return data.get("access_token") or None


def clear_kis_token():
    try:
        KIS_TOKEN_FILE.unlink()
    except OSError:
        pass


def get_kis_token(cfg):
    with _kis_token_lock:
        token = _read_cached_token(cfg)
        if token:
            return token

        body = json.dumps({
            "grant_type": "client_credentials",
            "appkey": cfg["appkey"],
            "appsecret": cfg["appsecret"],
        }).encode("utf-8")
        req = urllib.request.Request(
            cfg["base"] + "/oauth2/tokenP",
            data=body,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = json.loads(e.read().decode("utf-8")).get("error_description") or ""
            except Exception:
                pass
            raise KisTokenError("한국투자증권 토큰 발급 실패 (HTTP %d) %s" % (e.code, detail))

        token = data.get("access_token")
        if not token:
            raise KisTokenError("한국투자증권 토큰 발급 실패: %s" % (data.get("error_description") or data))
        expires_in = float(data.get("expires_in") or 86400)
        KIS_TOKEN_FILE.write_text(
            json.dumps({
                "appkey": cfg["appkey"],
                "env": cfg["env"],
                "access_token": token,
                "expires_at": time.time() + expires_in,
            }, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return token


def fetch_quote_kis(code, cfg, _retried=False):
    token = get_kis_token(cfg)
    query = urlencode({"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code})
    req = urllib.request.Request(
        cfg["base"] + "/uapi/domestic-stock/v1/quotations/inquire-price?" + query,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "authorization": "Bearer " + token,
            "appkey": cfg["appkey"],
            "appsecret": cfg["appsecret"],
            "tr_id": "FHKST01010100",
            "custtype": "P",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        msg_cd, msg = "", ""
        try:
            err = json.loads(e.read().decode("utf-8"))
            msg_cd, msg = err.get("msg_cd") or "", err.get("msg1") or ""
        except Exception:
            pass
        # 토큰 만료/무효 → 캐시를 지우고 한 번만 다시 시도
        if not _retried and (e.code == 401 or msg_cd in ("EGW00121", "EGW00123")):
            clear_kis_token()
            return fetch_quote_kis(code, cfg, _retried=True)
        raise ValueError("한국투자증권 응답 오류 (HTTP %d) %s %s" % (e.code, msg_cd, msg))

    if data.get("rt_cd") != "0":
        msg_cd = data.get("msg_cd") or ""
        if not _retried and msg_cd in ("EGW00121", "EGW00123"):
            clear_kis_token()
            return fetch_quote_kis(code, cfg, _retried=True)
        raise ValueError("한국투자증권 오류 %s %s" % (msg_cd, data.get("msg1") or ""))

    price = (data.get("output") or {}).get("stck_prpr")
    if not price or int(price) <= 0:
        raise ValueError("한국투자증권: 현재가 정보가 없습니다 (종목코드를 확인해 주세요).")
    # 현재가 응답에는 종목명이 없음 → 화면에서 기존 이름을 유지
    return {"code": code, "name": None, "price": int(price), "source": "kis"}


def fetch_quote(code, source="kis"):
    """source="kis": 한국투자증권 우선, 실패 시 다음 금융. source="daum": 다음 금융만."""
    code = (code or "").strip()
    if not CODE_PATTERN.match(code):
        raise ValueError("종목코드는 숫자 6자리여야 합니다: %r" % code)

    cfg = load_kis_config() if source != "daum" else None
    kis_error = None
    if cfg:
        try:
            return fetch_quote_kis(code, cfg)
        except Exception as e:
            kis_error = str(e)
            sys.stderr.write("[시세] %s → 다음 금융으로 재시도\n" % kis_error)

    try:
        return fetch_quote_daum(code)
    except Exception as e:
        if kis_error:
            raise ValueError("%s / 다음 금융: %s" % (kis_error, e))
        raise


def fetch_quote_daum(code, max_retries=3, retry_delay=0.4):
    url = DAUM_QUOTE_URL % code
    last_error = "알 수 없는 오류"

    for attempt in range(max_retries):
        try:
            req = urllib.request.Request(url, headers=DAUM_HEADERS)
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))

            price = data.get("tradePrice")
            if price is None:
                raise ValueError("현재가 정보가 없습니다 (종목코드를 확인해 주세요).")
            name = (data.get("name") or "").strip() or None

            return {"code": code, "name": name, "price": int(round(float(price))), "source": "daum"}
        except urllib.error.HTTPError as e:
            last_error = "다음 금융 응답 오류 (HTTP %d)" % e.code
        except urllib.error.URLError as e:
            last_error = "다음 금융에 접속할 수 없습니다: %s" % e
        except Exception as e:
            last_error = str(e)

        if attempt < max_retries - 1:
            time.sleep(retry_delay)  # 재시도 전 짧게 대기

    raise ValueError(last_error)


def account_path(account_id):
    return ACCOUNTS_DIR / (account_id + ".json")


def default_seed_account():
    return {
        "id": "acc-default",
        "name": "계좌 1",
        "cash": 1000000,
        "additionalDeposit": 0,
        "etfs": [
            {"id": "etf-1", "name": "KIWOOM 국고채10년", "code": "148070", "avgPrice": 100000, "currentPrice": 117250, "qty": 10, "targetRatio": 10, "orderExecuted": False},
            {"id": "etf-2", "name": "PLUS 신흥국 MSCI(합성H)", "code": "195980", "avgPrice": 11000, "currentPrice": 11865, "qty": 100, "targetRatio": 25, "orderExecuted": False},
            {"id": "etf-3", "name": "TIGER 단기채권액티브", "code": "272580", "avgPrice": 55000, "currentPrice": 56180, "qty": 20, "targetRatio": 10, "orderExecuted": False},
            {"id": "etf-4", "name": "TIGER 미국채10년선물", "code": "305080", "avgPrice": 10000, "currentPrice": 12715, "qty": 80, "targetRatio": 10, "orderExecuted": False},
            {"id": "etf-5", "name": "TIGER 미국S&P500", "code": "360750", "avgPrice": 20000, "currentPrice": 23200, "qty": 50, "targetRatio": 25, "orderExecuted": False},
            {"id": "etf-6", "name": "ACE KRX금현물", "code": "411060", "avgPrice": 20000, "currentPrice": 24445, "qty": 50, "targetRatio": 20, "orderExecuted": False},
        ],
    }


def ensure_seed():
    ACCOUNTS_DIR.mkdir(parents=True, exist_ok=True)
    existing = [p for p in ACCOUNTS_DIR.glob("*.json") if p.name != "_index.json"]
    if existing:
        return
    seed = default_seed_account()
    account_path(seed["id"]).write_text(
        json.dumps(seed, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    INDEX_FILE.write_text(
        json.dumps({"order": [seed["id"]], "activeAccountId": seed["id"]}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def read_state():
    ensure_seed()
    try:
        index = json.loads(INDEX_FILE.read_text(encoding="utf-8"))
    except Exception:
        index = {"order": [], "activeAccountId": None}

    order = index.get("order") or []
    accounts = []
    valid_order = []
    for acc_id in order:
        if not ID_PATTERN.match(acc_id):
            continue
        path = account_path(acc_id)
        if not path.exists():
            continue
        try:
            accounts.append(json.loads(path.read_text(encoding="utf-8")))
            valid_order.append(acc_id)
        except Exception:
            continue

    # 인덱스에 없지만 폴더에 남아있는 파일도 복구 (수동으로 파일을 추가한 경우 등)
    known_ids = set(valid_order)
    for path in sorted(ACCOUNTS_DIR.glob("*.json")):
        if path.name == "_index.json":
            continue
        acc_id = path.stem
        if acc_id in known_ids or not ID_PATTERN.match(acc_id):
            continue
        try:
            accounts.append(json.loads(path.read_text(encoding="utf-8")))
            valid_order.append(acc_id)
        except Exception:
            continue

    if not accounts:
        ensure_seed()
        return read_state()

    active = index.get("activeAccountId")
    if active not in valid_order:
        active = valid_order[0]

    return {"accounts": accounts, "activeAccountId": active}


def write_state(payload):
    accounts = payload.get("accounts")
    if not isinstance(accounts, list) or not accounts:
        raise ValueError("accounts가 비어있습니다.")

    keep_ids = []
    for acc in accounts:
        acc_id = acc.get("id")
        if not acc_id or not ID_PATTERN.match(acc_id):
            raise ValueError("잘못된 계좌 id 입니다: %r" % acc_id)
        keep_ids.append(acc_id)

    ACCOUNTS_DIR.mkdir(parents=True, exist_ok=True)

    # 더 이상 존재하지 않는 계좌 파일 삭제 (탭에서 삭제된 계좌)
    for path in ACCOUNTS_DIR.glob("*.json"):
        if path.name == "_index.json":
            continue
        if path.stem not in keep_ids:
            try:
                path.unlink()
            except OSError:
                pass

    # 계좌별 파일에 그대로 덮어쓰기 (백업파일을 새로 만들지 않음)
    for acc in accounts:
        clean = {k: v for k, v in acc.items() if not k.startswith("_")}
        account_path(acc["id"]).write_text(
            json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    active = payload.get("activeAccountId")
    if active not in keep_ids:
        active = keep_ids[0]
    INDEX_FILE.write_text(
        json.dumps({"order": keep_ids, "activeAccountId": active}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


class Handler(BaseHTTPRequestHandler):
    def _send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, text, status=200):
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        sys.stderr.write("[서버] " + (format % args) + "\n")

    def do_GET(self):
        parsed = urlsplit(self.path)
        if parsed.path in ("/", "/tool.html"):
            if not TOOL_HTML.exists():
                self._send_html("<h1>tool.html을 찾을 수 없습니다.</h1>", status=500)
                return
            self._send_html(TOOL_HTML.read_text(encoding="utf-8"))
            return
        if parsed.path in ("/readme", "/README.md"):
            if not README_MD.exists():
                self._send_html("<h1>README.md를 찾을 수 없습니다.</h1>", status=404)
                return
            body = README_MD.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/api/price-sources":
            kis_cfg = load_kis_config()
            self._send_json({
                "kis": bool(kis_cfg),
                "kisEnv": kis_cfg["env"] if kis_cfg else None,
            })
            return
        if parsed.path == "/api/state":
            try:
                self._send_json(read_state())
            except Exception as e:
                self._send_json({"error": str(e)}, status=500)
            return
        self._send_json({"error": "not found"}, status=404)

    def do_POST(self):
        if self.path == "/api/state":
            try:
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length).decode("utf-8")
                payload = json.loads(raw)
                write_state(payload)
                self._send_json({"ok": True})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return
        if self.path == "/api/refresh-prices":
            try:
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length).decode("utf-8")
                payload = json.loads(raw)
                codes = payload.get("codes") or []
                source = "daum" if payload.get("source") == "daum" else "kis"
                results = {}
                seen = set()
                for code in codes:
                    code = (code or "").strip()
                    if not code or code in seen:
                        continue
                    seen.add(code)
                    try:
                        results[code] = dict(ok=True, **fetch_quote(code, source))
                    except Exception as e:
                        results[code] = {"ok": False, "error": str(e)}
                self._send_json({"ok": True, "results": results})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return
        self._send_json({"error": "not found"}, status=404)


def main():
    ensure_seed()
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        print("이미 %d 포트에서 서버가 실행 중인 것 같습니다. 브라우저를 열어볼게요." % PORT)
        webbrowser.open("http://127.0.0.1:%d/tool.html" % PORT)
        return

    url = "http://127.0.0.1:%d/tool.html" % PORT
    print("포트폴리오 리밸런싱 도구 서버가 실행되었습니다: %s" % url)
    kis_cfg = load_kis_config()
    if kis_cfg:
        print("[시세] 한국투자증권 API 사용 (%s), 실패 시 다음 금융으로 대체" % ("실전" if kis_cfg["env"] == "real" else "모의투자"))
    else:
        print("[시세] 다음 금융 사용 (kis_config.json이 없거나 비어 있음)")
    print("이 창을 닫거나 Ctrl+C 를 누르면 서버가 종료됩니다.")
    threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("서버를 종료합니다.")


if __name__ == "__main__":
    main()
