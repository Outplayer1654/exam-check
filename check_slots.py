"""
Проверка свободных дат экзамена по вождению (Женева, DispoWeb) + уведомление в Telegram.

Только ЧИТАЕТ свободные даты. Ничего не бронирует и не переносит.

Переменные окружения (в GitHub — Settings → Secrets and variables → Actions):
  DISPO_NO_REGISTRE   — номер регистра (N° de registre), как при входе на сайт
  DISPO_BIRTHDAY      — дата рождения в формате ДД.ММ.ГГГГ
  DISPO_RDV_ID        — номер записи из ссылки (например 20261115161803480)
  TELEGRAM_BOT_TOKEN  — токен бота от @BotFather
  TELEGRAM_CHAT_ID    — ваш chat id
Необязательные:
  END_DATE            — до какой даты искать, ГГГГ-ММ-ДД (по умолчанию 2027-03-31)
  LIEU                — место экзамена (по умолчанию SANCAROUGE = OCV Carouge)
  STATE_FILE          — файл, где запоминается, о чём уже сообщали (по умолчанию state.json)
  DRY_RUN=1           — не отправлять в Telegram, только печатать
"""

import datetime as dt
import hashlib
import http.cookiejar
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# ===== КОГДА ВЫ МОЖЕТЕ (включительно). Бот сообщает только о датах внутри этих периодов. =====
PERIODS = [
    ("2027-01-11", "2027-01-24"),
    ("2027-01-30", "2027-02-14"),
    ("2027-02-20", "2027-03-14"),
    ("2027-03-18", "2027-03-26"),
]
# ==============================================================================================

FAIL_ALERT_AFTER = 6  # сообщать об ошибке, только если она повторилась 6 раз подряд (~1 час)
SCAN_UNTIL = dt.date.fromisoformat(os.environ.get("SCAN_UNTIL", "2027-12-31"))  # до какой даты собирать статистику
RETRY_DELAY = int(os.environ.get("RETRY_DELAY", "30"))  # пауза перед второй попыткой, секунд

BASE = "https://ge.ch/tradispoweb_public"
PAGE_URL = BASE + "/ui/app/init/conduite/prive/rendez-vous/{rdv}"
try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/Zurich")  # Женева, с учётом летнего времени
except Exception:
    TZ = dt.timezone(dt.timedelta(hours=1))


def env(name, default=None, required=False):
    v = os.environ.get(name, default)
    if required and not v:
        sys.exit(f"Не задана переменная {name}")
    return v


cookies = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookies))
HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/json",
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36",
}


def request(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=HEADERS)
    try:
        with opener.open(req, timeout=30) as r:
            text = r.read().decode("utf-8", "replace")
            return r.status, (json.loads(text) if text.lstrip().startswith(chr(123)) else None)
    except urllib.error.HTTPError as e:
        return e.code, None


def login(no_registre, birthday):
    # Открыть страницу, чтобы получить cookie сайта
    request("GET", "/ui/app/init/conduite/prive/login")
    digits = birthday.replace(".", "").replace("/", "").replace("-", "")
    # Поле на сайте с маской 99.99.9999 — пробуем без точек и с точками
    for date_value in (digits, f"{digits[:2]}.{digits[2:4]}.{digits[4:]}"):
        status, _ = request("POST", "/login/loginConduitePrive/fr",
                            {"noRegistre": no_registre, "dateNaissance": date_value, "captcha": None})
        if status == 200:
            s, who = request("GET", "/login/restoreUserSession/CONDUITE_PRIVE")
            if s == 200 and who and who.get("personneID"):
                return True
    return False


STATS = {}


def fetch_slots(rdv_id, lieu, periods):
    STATS.clear()
    STATS.update(weeks=0, all=[], last_week=None, stop="")
    # Смотрим дальше ваших периодов (до SCAN_UNTIL) только для статистики — сообщения шлём лишь о ваших датах
    end_date = max(max(b for _, b in periods), SCAN_UNTIL)
    slots = []
    base = dt.datetime.now(dt.timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    for _ in range(70):  # не больше 70 недель
        body = {
            "typeCategorieLieuDispo": {
                "dateBase": base.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "idLieuExamen": lieu,
                "idGroupeExamen": "EXAMENCONDUITE",
                "idCategorie": "B",
                "idTypeExamen": "PRATIQUEAUTO",
                "idGenreExamen": "STANDARD",
            },
            "rendezVous": rdv_id,
        }
        status, data = request("POST", "/lieu-examen/listeJourHeureLibre", body)
        if status == 401:
            raise RuntimeError("Сессия не принята (401) — вход не удался или истёк")
        if status != 200 or data is None:
            raise RuntimeError(f"Ответ сайта: HTTP {status}")
        if data.get("retCode") not in (None, "0000"):
            raise RuntimeError(f"Сайт вернул ошибку: {data.get('retCode')} {data.get('retMessage')}")
        STATS["weeks"] += 1
        for s in data.get("listeJourHeureLibreDispo") or []:
            day = dt.datetime.fromtimestamp(s["jour"] / 1000, TZ).date()
            STATS["all"].append(day)  # все свободные даты, даже вне ваших периодов (для статистики)
            if any(a <= day <= b for a, b in periods):
                slots.append((day, int(s.get("heure", 0)), int(s.get("minute", 0))))
        week_start = dt.datetime.fromtimestamp((data.get("weekDay") or base.timestamp() * 1000) / 1000, dt.timezone.utc)
        base = max(base, week_start) + dt.timedelta(days=7)
        STATS["last_week"] = base.date()
        if not data.get("nextWeek") or base.date() > end_date:
            STATS["stop"] = "сайт дальше не показывает" if not data.get("nextWeek") else "дошли до конца периодов"
            break
        time.sleep(1)  # бережно к сайту
    return sorted(set(slots))


def telegram(text):
    if env("DRY_RUN") == "1":
        print("[DRY_RUN] Telegram:\n" + text)
        return
    token = env("TELEGRAM_BOT_TOKEN", required=True)
    chat = env("TELEGRAM_CHAT_ID", required=True)
    data = urllib.parse.urlencode({"chat_id": chat, "text": text, "disable_web_page_preview": "true"}).encode()
    urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=30).read()


def load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(path, state):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f)


def main():
    no_registre = env("DISPO_NO_REGISTRE", required=True)
    birthday = env("DISPO_BIRTHDAY", required=True)
    rdv_id = env("DISPO_RDV_ID", required=True)
    lieu = env("LIEU", "SANCAROUGE")
    periods = [(dt.date.fromisoformat(a), dt.date.fromisoformat(b)) for a, b in PERIODS]
    end_date = max(b for _, b in periods)
    state_path = env("STATE_FILE", "state.json")
    state = load_state(state_path)
    link = PAGE_URL.format(rdv=rdv_id)

    def attempt():
        if not login(no_registre, birthday):
            raise RuntimeError("Не удалось войти: проверьте номер регистра и дату рождения "
                               "(или на сайте включили капчу)")
        return fetch_slots(rdv_id, lieu, periods)

    try:
        try:
            slots = attempt()
        except Exception as first:
            # Сразу вторая попытка: короткие сбои сайта часто проходят за полминуты
            print(f"::warning::Первая попытка не удалась ({first}), пробую ещё раз через {RETRY_DELAY} с")
            time.sleep(RETRY_DELAY)
            cookies.clear()
            slots = attempt()
    except Exception as e:
        fails = state.get("fail_count", 0) + 1
        state["fail_count"] = fails
        state["last_error"] = str(e)
        print(f"::error::Ошибка (подряд: {fails}): {e}")  # видно в Annotations на GitHub без входа
        # Короткие сбои сайта (ночные работы, HTTP 500) не сообщаем.
        # Пишем один раз, когда ошибки идут подряд ~1 час (FAIL_ALERT_AFTER запусков по 10 минут).
        if fails == FAIL_ALERT_AFTER:
            telegram(f"⚠️ Проверка экзамена не работает уже около часа ({fails} раз подряд).\n"
                     f"Последняя ошибка: {e}\n{link}")
            state["alerted"] = True
        save_state(state_path, state)
        sys.exit(1)

    if state.get("alerted"):
        telegram(f"✅ Проверка экзамена снова работает (было {state.get('fail_count', 0)} ошибок подряд).")
    for k in ("fail_count", "last_error", "alerted"):
        state.pop(k, None)
    print(f"Проверено до {end_date:%d.%m.%Y}: свободных слотов {len(slots)}")
    all_days = sorted(set(STATS.get("all", [])))
    print(f"::notice::В ваших периодах: {len(slots)}. Всего свободных слотов на любые даты: "
          f"{len(STATS.get('all', []))} (дней: {len(all_days)}"
          + (f", ближайший {all_days[0]:%d.%m.%Y}, последний {all_days[-1]:%d.%m.%Y}" if all_days else "")
          + "). По месяцам: " + (", ".join(f"{m}: {n}" for m, n in sorted(
              __import__("collections").Counter(d.strftime("%Y-%m") for d in STATS.get("all", [])).items())) or "нет")
          + f". Недель просмотрено: {STATS.get('weeks')}, до {STATS.get('last_week')}; остановка: {STATS.get('stop')}")

    if slots:
        lines = [f"• {d:%d.%m.%Y} ({['пн','вт','ср','чт','пт','сб','вс'][d.weekday()]}) {h:02d}:{m:02d}"
                 for d, h, m in slots]
        fingerprint = hashlib.sha1("\n".join(lines).encode()).hexdigest()
        if state.get("last_slots") != fingerprint:  # сообщаем только если список изменился
            text = (f"🚗 Найдены свободные даты экзамена ({lieu}):\n" + "\n".join(lines[:30]) +
                    (f"\n…и ещё {len(lines) - 30}" if len(lines) > 30 else "") +
                    f"\n\nЗаписаться: {link}")
            telegram(text)
            state["last_slots"] = fingerprint
        for line in lines:
            print(line)
    else:
        state.pop("last_slots", None)

    save_state(state_path, state)


if __name__ == "__main__":
    main()
