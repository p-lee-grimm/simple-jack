"""Учёт расхода подписки Claude и стоп для гостей у края лимита.

Подписка одна на всех (вход владельца), поэтому:
  * каждый ход пишем в data/usage.jsonl: кто, откуда, модель, токены, cost_usd
    (стоимость по ценам API — как мера «веса», денег подписка не списывает);
  * загрузку окон лимита (5 часов, 7 дней) берём из rate_limit_event, который
    CLI шлёт в stream-json, и держим последнюю в data/ratelimit.json;
  * гостям новый ход не даём, если пятичасовое окно загружено на STOP_AT и ещё
    не сбросилось; владельца не останавливаем;
  * переход порогов NOTIFY_AT — в чат мониторинга.
"""

import json
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from config.settings import settings
from src.utils.logger import setup_logger

logger = setup_logger(__name__)

STOP_AT = 0.90       # гостям не начинать новые ответы
INTERRUPT_AT = 0.95  # …и прервать уже идущие
NOTIFY_AT = (0.75, 0.90, 0.95, 1.0)
INTERRUPT_TEXT = ("⏸ Общий лимит подписки Claude почти исчерпан — остановил ответ, чтобы не "
                  "занять весь лимит. Продолжим через {left}, когда он сбросится.")

# Остановить идущие ответы гостей: веб и бот регистрируют сюда по функции
# async hook(text) — вызываются один раз на окно при переходе INTERRUPT_AT
interrupt_hooks: list = []
WINDOW_TITLES = {"five_hour": "5 часов", "seven_day": "7 дней", "seven_day_opus": "7 дней (Opus)",
                 "seven_day_sonnet": "7 дней (Sonnet)"}

_LOG = Path(settings.data_dir) / "usage.jsonl"
_RL = Path(settings.data_dir) / "ratelimit.json"


def _load_rl() -> Dict[str, Any]:
    try:
        return json.loads(_RL.read_text())
    except Exception:
        return {"windows": {}, "notified": {}}


_rl = _load_rl()


def windows() -> Dict[str, Dict[str, Any]]:
    """{окно: {utilization, resets_at}} — без уже сброшенных."""
    now = time.time()
    return {k: v for k, v in _rl.get("windows", {}).items() if (v.get("resets_at") or 0) > now}


def _fmt_left(ts: float) -> str:
    left = max(0, int(ts - time.time()))
    h, m = divmod(left // 60, 60)
    if h >= 48:
        return f"{h // 24} д {h % 24} ч"
    return f"{h} ч {m} мин" if h else f"{m} мин"


async def record_rate_limit(info: Dict[str, Any]) -> None:
    """Из rate_limit_event.rate_limit_info."""
    if not isinstance(info, dict):
        return
    wins = info.get("unifiedWindows") or {}
    if not wins and info.get("rateLimitType"):
        wins = {info["rateLimitType"]: {"utilization": info.get("utilization"), "resetsAt": info.get("resetsAt")}}
    changed = False
    for name, w in wins.items():
        if not isinstance(w, dict) or w.get("utilization") is None:
            continue
        util, resets = float(w["utilization"]), w.get("resetsAt")
        _rl.setdefault("windows", {})[name] = {"utilization": util, "resets_at": resets, "updated": time.time()}
        changed = True
        # пороги — один раз на окно (до его сброса)
        notified = _rl.setdefault("notified", {})
        key = f"{name}:{resets}"
        done = notified.get(key, 0)
        hit = [t for t in NOTIFY_AT if util >= t and t > done]
        if hit:
            notified[key] = max(hit)
            for k in [k for k in notified if k.split(":", 1)[0] == name and k != key]:
                del notified[k]
            from src.ops import monitor
            extra = (" Идущие ответы гостей прерваны." if name == "five_hour" and util >= INTERRUPT_AT else
                     " Гости остановлены до сброса." if name == "five_hour" and util >= STOP_AT else "")
            await monitor.notify(f"📊 Лимит подписки «{WINDOW_TITLES.get(name, name)}»: {util:.0%}, "
                                 f"сброс через {_fmt_left(resets or 0)}.{extra}")
        if name == "five_hour" and util >= INTERRUPT_AT:
            done_int = _rl.setdefault("interrupted", {})
            if not done_int.get(str(resets)):
                done_int.clear()
                done_int[str(resets)] = True
                text = INTERRUPT_TEXT.format(left=_fmt_left(resets or 0))
                for hook in list(interrupt_hooks):
                    try:
                        await hook(text)
                    except Exception as e:
                        logger.warning(f"Interrupt hook failed: {e}")
    if info.get("status") == "rejected":
        from src.ops import monitor
        await monitor.notify("⛔ Подписка Claude упёрлась в лимит — ответы не идут до сброса.",
                             key="rl-rejected", cooldown=1800)
    if changed:
        _RL.write_text(json.dumps(_rl))


def guard(profile) -> Optional[str]:
    """Текст отказа, если гостю сейчас нельзя начинать ход; None — можно."""
    if profile.is_owner:
        return None
    w = windows().get("five_hour")
    if w and w["utilization"] >= STOP_AT:
        return (f"⏸ Общий лимит подписки Claude почти исчерпан ({w['utilization']:.0%}). "
                f"Продолжим через {_fmt_left(w['resets_at'])}, когда он сбросится.")
    return None


# total_cost_usd в событии result — накопительная сумма за всю сессию CLI (и через
# --resume, и в живом процессе веба), а не цена хода. В строку пишем разницу с прошлой
# суммой этой сессии ("cost"), саму сумму — в "cost_total". Ключ — session_id; у старых
# строк его нет, для них ключ (кто, откуда, модель).
def _cost_key(row: Dict[str, Any]) -> str:
    return row.get("sid") or f"{row.get('user')}|{row.get('source')}|{row.get('model')}"


def _apply_total(last: Dict[str, float], row: Dict[str, Any], total: float) -> None:
    key = _cost_key(row)
    prev = last.get(key)
    if prev is None:  # первая строка с session_id у сессии, начатой до перехода
        prev = last.get(f"{row.get('user')}|{row.get('source')}|{row.get('model')}", 0.0)
    # сумма меньше прошлой — сессия началась заново (новый процесс без истории)
    row["cost"] = round(total - prev if total >= prev else total, 5)
    row["cost_total"] = round(total, 5)
    if total > 0:  # пустой прерванный ход (всё по нулям) не сбивает отсчёт
        last[key] = total


def _load_cost_state() -> Dict[str, float]:
    """Последние суммы по сессиям из лога; заодно чинит строки старого формата
    (без cost_total: в cost лежит накопительная сумма) — и при первом запуске
    нового кода, и если старый процесс успел дописать такие строки."""
    last: Dict[str, float] = {}
    try:
        lines = _LOG.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return last
    rows, fixed = [], 0
    for line in lines:
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            rows.append(line)
            continue
        if "cost_total" in r:
            if r["cost_total"] > 0:
                last[_cost_key(r)] = r["cost_total"]
        else:
            _apply_total(last, r, float(r.get("cost") or 0))
            fixed += 1
        rows.append(json.dumps(r, ensure_ascii=False) if isinstance(r, dict) else r)
    if fixed:
        backup = _LOG.with_name(f"usage.jsonl.bak-{int(time.time())}")
        backup.write_text("\n".join(lines) + "\n", encoding="utf-8")
        tmp = _LOG.with_suffix(".tmp")
        tmp.write_text("\n".join(rows) + "\n", encoding="utf-8")
        tmp.replace(_LOG)
        logger.info(f"usage.jsonl: {fixed} строк переведены с накопительной стоимости на стоимость хода "
                    f"(копия — {backup.name})")
    return last


try:
    _last_cost = _load_cost_state()
except Exception as e:
    logger.warning(f"Usage cost state load failed: {e}")
    _last_cost = {}


def record_turn(user_id: int, username: str, source: str, result: Dict[str, Any],
                model: Optional[str]) -> None:
    """Из события result одного хода CLI."""
    u = result.get("usage") or {}
    models = list((result.get("modelUsage") or {}).keys())
    row = {
        "ts": time.time(), "user_id": user_id, "user": username, "source": source,
        "model": models[0] if models else (model or "default"),
        "in": u.get("input_tokens", 0), "out": u.get("output_tokens", 0),
        "cache_w": u.get("cache_creation_input_tokens", 0), "cache_r": u.get("cache_read_input_tokens", 0),
        "ms": result.get("duration_ms"),
    }
    if result.get("session_id"):
        row["sid"] = result["session_id"]
    _apply_total(_last_cost, row, float(result.get("total_cost_usd") or 0))
    try:
        with open(_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception as e:
        logger.warning(f"Usage log write failed: {e}")


async def record_events(events: List[Dict[str, Any]], user_id: int, username: str, source: str,
                        model: Optional[str]) -> None:
    """Для бота: разобрать события одного прогона `claude -p`."""
    for ev in events:
        if ev.get("type") == "rate_limit_event":
            await record_rate_limit(ev.get("rate_limit_info"))
        elif ev.get("type") == "result":
            record_turn(user_id, username, source, ev, model)


def _rows(days: int) -> List[Dict[str, Any]]:
    since = time.time() - days * 86400
    out = []
    try:
        with open(_LOG, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if r.get("ts", 0) >= since:
                    out.append(r)
    except FileNotFoundError:
        pass
    return out


def report(days: int = 30) -> Dict[str, Any]:
    """Сводка для владельца: по дням × людям, итоги, текущие окна."""
    rows = _rows(days)
    today = datetime.now().date()
    dates = [(today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    users = sorted({r["user"] for r in rows})
    daily = {d: {u: {"tokens": 0, "cost": 0.0, "turns": 0} for u in users} for d in dates}
    totals: Dict[str, Dict[str, Any]] = {}
    models: Dict[str, float] = {}
    for r in rows:
        d = datetime.fromtimestamp(r["ts"]).date().isoformat()
        tokens = r["in"] + r["out"] + r["cache_w"]
        if d in daily:
            cell = daily[d][r["user"]]
            cell["tokens"] += tokens
            cell["cost"] += r["cost"]
            cell["turns"] += 1
        t = totals.setdefault(r["user"], {"tokens": 0, "cache_r": 0, "cost": 0.0, "turns": 0})
        t["tokens"] += tokens
        t["cache_r"] += r["cache_r"]
        t["cost"] += r["cost"]
        t["turns"] += 1
        models[r["model"]] = models.get(r["model"], 0) + r["cost"]
    from src.bot.users import get_profile
    labels = {}
    for u in users:
        p = get_profile(None, int(u[3:])) if u.startswith("id:") else get_profile(u)
        labels[u] = p.display if p else (u if u.startswith("id:") else "@" + u)
    return {"days": dates, "users": users, "labels": labels, "daily": daily, "totals": totals, "models": models,
            "windows": windows(), "stop_at": STOP_AT}
