"""Оценка стабильности соединения по уже посчитанным цифрам прогона.

Далёкий сервер сам по себе балл не снижает: 40 мс до другого города — это
расстояние. Штраф дают потери, джиттер, длинный хвост p99, опоздания и
высокий DPC. Любое отсутствующее поле просто не участвует в оценке.
"""

from __future__ import annotations

import math


def _num(value) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def _dig(item, *keys) -> float | None:
    cur = item
    for key in keys:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
    return _num(cur)


def _label(score: int | None) -> str:
    if score is None:
        return "нет данных"
    if score >= 90:
        return "отлично"
    if score >= 75:
        return "хорошо"
    if score >= 60:
        return "нормально"
    if score >= 40:
        return "так себе"
    return "плохо"


def rate_connection(phase, cpu=None) -> dict:
    if not isinstance(phase, dict):
        return {"score": None, "label": "нет данных", "notes": ["фаза прогона не записана"]}
    median = _dig(phase, "rtt_ms", "median")
    if median is None:
        return {"score": None, "label": "нет данных", "notes": ["ответов не было"]}

    score = 100.0
    notes: list[str] = []

    loss = _dig(phase, "loss_pct")
    if loss is None:
        notes.append("процент потерь не посчитан")
    elif loss <= 0:
        notes.append("потерь нет")
    else:
        hit = min(45.0, loss * 80.0)
        score -= hit
        notes.append(f"потери {loss:.3f}%")

    late = _dig(phase, "late_pct")
    if late is not None and late > 1:
        score -= min(20.0, (late - 1.0) * 1.2)
        notes.append(f"опоздания {late:.2f}%")

    jitter = _dig(phase, "jitter_ms")
    if jitter is not None and jitter > 5:
        score -= min(15.0, (jitter - 5.0) * 2.0)
        notes.append(f"джиттер {jitter:.2f} мс")

    p99 = _dig(phase, "rtt_ms", "p99")
    if p99 is not None:
        tail = p99 - median
        if tail > 15:
            score -= min(20.0, (tail - 15.0) / 2.0)
            notes.append(f"хвост p99 +{tail:.0f} мс к медиане")
        elif tail >= 0:
            notes.append("хвост короткий")

    target = _dig(phase, "pps_target")
    actual = _dig(phase, "pps_actual")
    if target and actual is not None and target > 0 and actual < target * 0.9:
        score -= 10
        notes.append("отправка не выдержала частоту")

    if isinstance(cpu, dict) and cpu.get("available"):
        dpc = _dig(cpu, "dpc_pct", "avg")
        if dpc is not None and dpc > 1:
            score -= min(15.0, (dpc - 1.0) * 4.0)
            notes.append(f"DPC {dpc:.2f}%")
        elif dpc is not None:
            notes.append(f"DPC {dpc:.2f}%")
    elif isinstance(cpu, dict) and cpu.get("error"):
        notes.append("счётчик DPC недоступен")

    final = max(0, min(100, int(round(score))))
    if not notes:
        notes.append("цифр для комментария нет")
    return {"score": final, "label": _label(final), "notes": notes}


def _cpu_line(stats) -> str:
    if not isinstance(stats, dict) or not stats.get("available"):
        reason = stats.get("error") if isinstance(stats, dict) else None
        return f"недоступны ({reason})" if reason else "недоступны"
    dpc = _dig(stats, "dpc_pct", "avg")
    dpc_max = _dig(stats, "dpc_pct", "max")
    irq = _dig(stats, "interrupt_pct", "avg")
    proc = _dig(stats, "process_cpu_pct", "avg")
    core = stats.get("busiest_core") if isinstance(stats.get("busiest_core"), dict) else {}
    core_name = core.get("name") or "?"
    core_max = _dig(core, "dpc_pct", "max")

    def fmt(value) -> str:
        return "—" if value is None else f"{value:.2f}"

    return (
        f"DPC среднее {fmt(dpc)}% (макс {fmt(dpc_max)}%), "
        f"прерывания {fmt(irq)}%, ядро {core_name} макс {fmt(core_max)}%, "
        f"процесс {fmt(proc)}%"
    )


def _phase_view(phase) -> dict:
    if not isinstance(phase, dict):
        return {}
    rtt = phase.get("rtt_ms") if isinstance(phase.get("rtt_ms"), dict) else {}
    return {
        "median": _dig(rtt, "median"),
        "p95": _dig(rtt, "p95"),
        "p99": _dig(rtt, "p99"),
        "min": _dig(rtt, "min"),
        "max": _dig(rtt, "max"),
        "stdev": _dig(rtt, "stdev"),
        "jitter": _dig(phase, "jitter_ms"),
        "loss": _dig(phase, "loss_pct"),
        "loss_count": _dig(phase, "loss_count"),
        "loss_streak": _dig(phase, "loss_streak"),
        "late": _dig(phase, "late_pct"),
        "pps_actual": _dig(phase, "pps_actual"),
        "pps_target": _dig(phase, "pps_target"),
    }


def _text(value) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def present_run(payload) -> dict | None:
    """Карточка прогона для дашборда. Битый JSON пропускается."""
    if not isinstance(payload, dict):
        return None
    if "load" not in payload and "baseline" not in payload:
        return None
    load = payload.get("load") if isinstance(payload.get("load"), dict) else {}
    baseline = payload.get("baseline") if isinstance(payload.get("baseline"), dict) else {}
    load_cpu = payload.get("load_cpu") if isinstance(payload.get("load_cpu"), dict) else None
    baseline_cpu = payload.get("baseline_cpu") if isinstance(payload.get("baseline_cpu"), dict) else None
    score = payload.get("score") if isinstance(payload.get("score"), dict) else None
    if not score or "score" not in score:
        score = rate_connection(load or None, load_cpu)
    baseline_score = payload.get("baseline_score") if isinstance(payload.get("baseline_score"), dict) else None
    if not baseline_score:
        baseline_score = rate_connection(baseline or None, baseline_cpu)
    nic = payload.get("nic") if isinstance(payload.get("nic"), dict) else {}
    system = nic.get("system") if isinstance(nic.get("system"), dict) else {}
    advanced = nic.get("advanced") if isinstance(nic.get("advanced"), list) else []
    clean_adv = []
    for item in advanced:
        if not isinstance(item, dict):
            continue
        clean_adv.append(
            {
                "name": _text(item.get("name")),
                "keyword": _text(item.get("keyword")),
                "value": None if item.get("value") is None else str(item.get("value")),
            }
        )
    others = system.get("other_up_adapters") if isinstance(system.get("other_up_adapters"), list) else []
    route = payload.get("route") if isinstance(payload.get("route"), dict) else None
    hops = []
    if route:
        for hop in route.get("hops") or []:
            if isinstance(hop, dict):
                hops.append(
                    {
                        "hop": hop.get("hop"),
                        "ip": _text(hop.get("ip")),
                        "rtt_ms": hop.get("rtt_ms") if isinstance(hop.get("rtt_ms"), list) else [],
                    }
                )
    load_view = _phase_view(load)
    return {
        "started": _text(payload.get("started")) or "",
        "label": _text(payload.get("label")) or "unknown",
        "median": load_view.get("median"),
        "p99": load_view.get("p99"),
        "loss": load_view.get("loss"),
        "score": score.get("score"),
        "score_label": score.get("label") or _label(score.get("score") if isinstance(score.get("score"), int) else None),
        "detail": {
            "notes": [str(item) for item in (score.get("notes") or []) if item is not None],
            "baseline_notes": [str(item) for item in (baseline_score.get("notes") or []) if item is not None],
            "baseline_score": baseline_score.get("score"),
            "baseline_label": baseline_score.get("label"),
            "host": _text(payload.get("host")),
            "port": payload.get("port"),
            "note": _text(payload.get("note")) or "",
            "profile": payload.get("profile") if isinstance(payload.get("profile"), dict) else {},
            "baseline": _phase_view(baseline),
            "load": load_view,
            "baseline_cpu": _cpu_line(baseline_cpu),
            "load_cpu": _cpu_line(load_cpu),
            "nic": {
                "name": _text(nic.get("name")),
                "description": _text(nic.get("description")),
                "link_speed": _text(nic.get("link_speed")),
                "status": _text(nic.get("status")),
                "media": _text(nic.get("media")),
                "mtu": nic.get("mtu") if isinstance(nic.get("mtu"), int) else None,
                "driver_version": _text(nic.get("driver_version")),
                "driver_file": _text(nic.get("driver_file")),
                "driver_provider": _text(nic.get("driver_provider")),
                "power_plan": _text(system.get("power_plan")),
                "network_throttling_index": system.get("network_throttling_index"),
                "system_responsiveness": system.get("system_responsiveness"),
                "warnings": [str(item) for item in nic.get("warnings") or [] if item],
                "advanced": clean_adv,
                "other_up_adapters": [
                    {
                        "name": _text(item.get("name")),
                        "description": _text(item.get("description")),
                        "driver_file": _text(item.get("driver_file")),
                    }
                    for item in others
                    if isinstance(item, dict) and _text(item.get("name"))
                ],
            },
            "route": None
            if route is None
            else {
                "fingerprint": _text(route.get("fingerprint")) or "",
                "hops": hops,
                "ok": bool(route.get("ok")),
            },
            "send_errors": payload.get("send_errors"),
            "size_mismatch": payload.get("size_mismatch"),
        },
    }
