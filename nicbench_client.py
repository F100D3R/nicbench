#!/usr/bin/env python3
"""Сравнение сетевых карт и драйверов под коротким UDP-потоком.

Мерит пинг, джиттер, потери, опоздания и долю CPU в DPC до nicbench_server.
Адрес сервера берётся из аргумента или из nicbench.local.json.

Повторный замер после смены драйвера:
    python nicbench_client.py
Сравнить сохранённые прогоны:
    python nicbench_client.py --compare
Подпись, если сменилась настройка, а не версия драйвера:
    python nicbench_client.py --note "interrupt moderation off"
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import socket
import statistics
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from cpu_sampler import CpuSampler, format_cpu
from live_ui import LiveHub, finish_ui, start_ui
from score import present_run, rate_connection
from snapshot import collect_snapshot

MAGIC = b"CS2P"
HEADER = struct.Struct("!4s8sIQB")
LATE_BUDGET_64_MS = 15.625
LATE_BUDGET_128_MS = 7.8125
GRACE_S = 1.0
LIVE_WINDOW_S = 1.0
LIVE_SETTLE_S = 0.15
LIVE_UI_NS = 250_000_000

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def load_token(path: Path) -> bytes:
    try:
        raw = path.read_text(encoding="ascii").strip()
    except OSError as exc:
        sys.exit(f"не удалось прочитать токен {path}: {exc}")
    try:
        token = bytes.fromhex(raw)
    except ValueError:
        sys.exit(f"токен в {path} должен быть hex-строкой")
    if len(token) != 8:
        sys.exit("токен должен быть 8 байт (16 hex-символов)")
    return token


def build_packet(token: bytes, seq: int, client_ns: int, phase: int, size: int) -> bytes:
    packet = HEADER.pack(MAGIC, token, seq & 0xFFFFFFFF, client_ns & 0xFFFFFFFFFFFFFFFF, phase & 0xFF)
    if size > len(packet):
        packet += bytes(size - len(packet))
    return packet


def self_check() -> None:
    token = b"12345678"
    packet = build_packet(token, 7, 99, 3, 160)
    if len(packet) != 160 or packet[:12] != MAGIC + token:
        sys.exit("внутренняя проверка пакета не прошла")
    seq, ts, phase = struct.unpack_from("!IQB", packet, 12)
    if (seq, ts, phase) != (7, 99, 3):
        sys.exit("внутренняя проверка заголовка не прошла")


def precise_wait_until(deadline_ns: int) -> None:
    while True:
        remain = deadline_ns - time.perf_counter_ns()
        if remain <= 1_500_000:
            while time.perf_counter_ns() < deadline_ns:
                pass
            return
        time.sleep((remain - 1_000_000) / 1e9)


class WindowsLatencyMode:
    """Таймер Windows ~1 мс и повышенный приоритет на время замера."""

    def __enter__(self):
        self.winmm = None
        self.kernel32 = None
        self.handle = None
        self.previous = None
        if sys.platform != "win32":
            return self
        import ctypes

        try:
            self.winmm = ctypes.WinDLL("winmm")
            self.winmm.timeBeginPeriod(1)
        except OSError:
            self.winmm = None
        try:
            self.kernel32 = ctypes.WinDLL("kernel32")
            self.handle = self.kernel32.GetCurrentProcess()
            self.previous = self.kernel32.GetPriorityClass(self.handle)
            if not self.kernel32.SetPriorityClass(self.handle, 0x00000080):  # HIGH_PRIORITY_CLASS
                self.previous = None
        except OSError:
            self.kernel32 = None
            self.previous = None
        return self

    def __exit__(self, *exc):
        try:
            if self.kernel32 is not None and self.previous:
                self.kernel32.SetPriorityClass(self.handle, self.previous)
            if self.winmm is not None:
                self.winmm.timeEndPeriod(1)
        except OSError:
            pass
        return False


def percentile(sorted_vals: list[float], p: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = (len(sorted_vals) - 1) * (p / 100.0)
    lo = int(math.floor(k))
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = k - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def rfc3550_jitter(values_ms: list[float]) -> float | None:
    if len(values_ms) < 2:
        return None
    jitter = 0.0
    previous = values_ms[0]
    for value in values_ms[1:]:
        jitter += (abs(value - previous) - jitter) / 16.0
        previous = value
    return jitter


def summarize(sent: list[int], arrivals: dict[int, int], late_budget_ms: float, elapsed_s: float, pps_target: int) -> dict:
    received_ms: list[float] = []
    missing = 0
    streak = 0
    longest = 0
    for seq in sent:
        rtt_ns = arrivals.get(seq)
        if rtt_ns is None:
            missing += 1
            streak += 1
            if streak > longest:
                longest = streak
        else:
            streak = 0
            received_ms.append(rtt_ns / 1e6)

    ordered = sorted(received_ms)
    median = percentile(ordered, 50)
    p95 = percentile(ordered, 95)
    p99 = percentile(ordered, 99)
    jitter = rfc3550_jitter(received_ms)
    late = 0
    if median is not None:
        limit = median + late_budget_ms
        late = sum(1 for value in received_ms if value > limit)
    sent_n = len(sent)
    recv_n = len(received_ms)
    return {
        "seconds": round(elapsed_s, 3),
        "pps_target": pps_target,
        "pps_actual": round(sent_n / elapsed_s, 2) if elapsed_s else 0,
        "sent": sent_n,
        "received": recv_n,
        "loss_pct": round(100.0 * missing / sent_n, 4) if sent_n else 0,
        "loss_count": missing,
        "loss_streak": longest,
        "late_pct": round(100.0 * late / recv_n, 3) if recv_n else None,
        "late_budget_ms": late_budget_ms,
        "jitter_ms": None if jitter is None else round(jitter, 3),
        "rtt_ms": {
            "min": None if not ordered else round(ordered[0], 3),
            "median": None if median is None else round(median, 3),
            "p95": None if p95 is None else round(p95, 3),
            "p99": None if p99 is None else round(p99, 3),
            "max": None if not ordered else round(ordered[-1], 3),
            "mean": None if not received_ms else round(statistics.fmean(received_ms), 3),
            "stdev": None if len(received_ms) < 2 else round(statistics.stdev(received_ms), 3),
        },
    }


def fmt_ms(value) -> str:
    if value is None:
        return "—"
    return f"{value:.2f} мс"


def print_phase(title: str, stats: dict) -> None:
    rtt = stats["rtt_ms"]
    if rtt["median"] is None:
        print(f"  {title}: нет ответов, потери {stats['loss_pct']:.1f}% ({stats['loss_count']})")
        return
    loss = "0" if stats["loss_count"] == 0 else f"{stats['loss_pct']:.3f}% ({stats['loss_count']}, серия {stats['loss_streak']})"
    late = "—" if stats["late_pct"] is None else f"{stats['late_pct']:.2f}%"
    print(
        f"  {title}: пинг {fmt_ms(rtt['median'])} "
        f"(p95 {fmt_ms(rtt['p95'])}, p99 {fmt_ms(rtt['p99'])}, мин {fmt_ms(rtt['min'])}, макс {fmt_ms(rtt['max'])})"
    )
    print(
        f"    джиттер {fmt_ms(stats['jitter_ms'])}, σ {fmt_ms(rtt['stdev'])}, "
        f"потери {loss}, опоздания {late} (медиана+{stats['late_budget_ms']:.1f} мс), "
        f"факт {stats['pps_actual']:.0f}/{stats['pps_target']} pps"
    )
    if stats["pps_actual"] < stats["pps_target"] * 0.9:
        print("    отправка не выдержала заданную частоту. На всех драйверах гоняй тот же профиль.")


class Probe:
    def __init__(
        self,
        dest: tuple[str, int],
        token: bytes,
        send_size: int,
        reply_size: int,
        hub: LiveHub | None = None,
    ):
        self.dest = dest
        self.token = token
        self.send_size = send_size
        self.reply_size = reply_size
        self.hub = hub
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("0.0.0.0", 0))
        self.sock.settimeout(0.5)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)
        self.arrivals: dict[int, int] = {}
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.send_errors = 0
        self.size_mismatch = 0
        self.seq = 1
        self.recv_error_reported = False
        self._chart_samples: deque[dict[str, float]] = deque(maxlen=48)
        self._rtt_window: deque[tuple[float, float]] = deque(maxlen=512)
        self._sent_window: deque[tuple[float, int]] = deque()
        self._recv_count = 0
        self._phase_recv_start = 0
        self._phase_start_wall = 0.0
        self.thread = threading.Thread(target=self.recv_loop, name="nicbench-recv", daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.stop.set()
        self.thread.join(timeout=2)
        self.sock.close()

    def recv_loop(self) -> None:
        while not self.stop.is_set():
            try:
                data, _addr = self.sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError as exc:
                winerr = getattr(exc, "winerror", None)
                if winerr not in (None, 10054) and not self.recv_error_reported:
                    print(f"  ошибка приёма: {exc}", file=sys.stderr)
                    self.recv_error_reported = True
                continue
            now = time.perf_counter_ns()
            if len(data) < HEADER.size or data[:12] != MAGIC + self.token:
                continue
            if len(data) != self.reply_size:
                self.size_mismatch += 1
            seq, client_ns, _phase = struct.unpack_from("!IQB", data, 12)
            rtt = now - client_ns
            if rtt < 0 or rtt > 2_000_000_000:
                continue
            with self.lock:
                if seq not in self.arrivals:
                    self.arrivals[seq] = rtt
                    self._recv_count += 1
                    ms = rtt / 1e6
                    wall = time.time()
                    self._rtt_window.append((wall, ms))
                    self._chart_samples.append({"t": wall, "rtt_ms": ms})

    def take(self, seqs: list[int]) -> dict[int, int]:
        time.sleep(GRACE_S)
        with self.lock:
            got = {seq: self.arrivals[seq] for seq in seqs if seq in self.arrivals}
            for seq in seqs:
                self.arrivals.pop(seq, None)
            return got

    def _live_window_stats(self, pps: int, late_budget: float) -> dict | None:
        now_mono = time.monotonic()
        cutoff = now_mono - LIVE_WINDOW_S
        while self._sent_window and self._sent_window[0][0] < cutoff:
            self._sent_window.popleft()
        settle_before = now_mono - LIVE_SETTLE_S
        pending = [seq for ts, seq in self._sent_window if ts <= settle_before]
        now_wall = time.time()
        rtt_cut = now_wall - LIVE_WINDOW_S
        with self.lock:
            samples = list(self._chart_samples)
            self._chart_samples.clear()
            rtts = [ms for ts, ms in self._rtt_window if ts >= rtt_cut]
            arrived = sum(1 for seq in pending if seq in self.arrivals)
            recv_in_phase = self._recv_count - self._phase_recv_start
        sent_n = len(pending)
        missing = max(0, sent_n - arrived)
        ordered = sorted(rtts)
        median = percentile(ordered, 50)
        p99 = percentile(ordered, 99)
        jitter = rfc3550_jitter(rtts)
        late = 0
        if median is not None:
            limit = median + late_budget
            late = sum(1 for value in rtts if value > limit)
        recv_n = len(rtts)
        elapsed = max(time.time() - self._phase_start_wall, 0.001)
        return {
            "samples": samples,
            "median_ms": None if median is None else round(median, 3),
            "p99_ms": None if p99 is None else round(p99, 3),
            "jitter_ms": None if jitter is None else round(jitter, 3),
            "loss_pct": round(100.0 * missing / sent_n, 4) if sent_n else 0,
            "loss_count": missing,
            "late_pct": round(100.0 * late / recv_n, 3) if recv_n else None,
            "pps_actual": round(recv_in_phase / elapsed, 2),
            "pps_target": pps,
        }

    def _push_live(self, seconds: float, pps: int, late_budget: float) -> None:
        if not self.hub:
            return
        progress = 0.0
        if seconds > 0 and self._phase_start_wall:
            progress = min(100.0, 100.0 * (time.time() - self._phase_start_wall) / seconds)
        stats = self._live_window_stats(pps, late_budget)
        fields = {
            "samples": stats["samples"],
            "progress_pct": progress,
            "pps_target": pps,
            "median_ms": stats["median_ms"],
            "p99_ms": stats["p99_ms"],
            "jitter_ms": stats["jitter_ms"],
            "loss_pct": stats["loss_pct"],
            "loss_count": stats["loss_count"],
            "late_pct": stats["late_pct"],
            "pps_actual": stats["pps_actual"],
        }
        self.hub.update(**fields)

    def send_for(
        self,
        seconds: float,
        pps: int,
        phase: int,
        record: bool,
        late_budget: float = LATE_BUDGET_128_MS,
        phase_name: str | None = None,
    ) -> tuple[list[int], float]:
        interval = int(1_000_000_000 / pps)
        start = time.perf_counter_ns()
        deadline = start + int(seconds * 1_000_000_000)
        next_send = start
        sent: list[int] = []
        first_ts = 0
        last_ts = 0
        last_report = start
        last_ui = start
        self._phase_start_wall = time.time()
        self._sent_window.clear()
        with self.lock:
            self._phase_recv_start = self._recv_count
            self._chart_samples.clear()
            self._rtt_window.clear()
        if self.hub and phase_name:
            self.hub.update(
                running=True,
                phase=phase_name,
                progress_pct=0,
                pps_target=pps,
                event=f"{phase_name} · {seconds:g} с @ {pps} pps",
                event_class="ok",
            )
        while next_send < deadline:
            now = time.perf_counter_ns()
            if now < next_send:
                precise_wait_until(next_send)
            seq = self.seq
            self.seq = (self.seq + 1) & 0xFFFFFFFF
            ts = time.perf_counter_ns()
            packet = build_packet(self.token, seq, ts, phase, self.send_size)
            try:
                self.sock.sendto(packet, self.dest)
            except OSError:
                self.send_errors += 1
            else:
                if record:
                    sent.append(seq)
                    self._sent_window.append((time.monotonic(), seq))
                    if not first_ts:
                        first_ts = ts
                    last_ts = ts
            next_send += interval
            if time.perf_counter_ns() - next_send > interval:
                next_send = time.perf_counter_ns()
            if record and time.perf_counter_ns() - last_report > 15_000_000_000:
                last_report = time.perf_counter_ns()
                with self.lock:
                    got = self._recv_count - self._phase_recv_start
                print(f"    {len(sent)} отправлено, ответов {got}", flush=True)
            if self.hub and time.perf_counter_ns() - last_ui > LIVE_UI_NS:
                last_ui = time.perf_counter_ns()
                self._push_live(seconds, pps, late_budget)
        if self.hub:
            self._push_live(seconds, pps, late_budget)
        if len(sent) >= 2 and last_ts > first_ts:
            # Один интервал добавляется, потому что N пакетов занимают N интервалов.
            elapsed = (last_ts - first_ts + interval) / 1e9
        else:
            elapsed = max((time.perf_counter_ns() - start) / 1e9, 0.001)
        return sent, elapsed


def driver_label(nic: dict, note: str) -> str:
    version = nic.get("driver_version") or "unknown"
    device = nic.get("name") or ""
    label = f"{version} ({device})" if device else version
    if note:
        return f"{label} [{note}]"
    return label


def save_run(out_dir: Path, payload: dict, nic: dict, run: int, note: str) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    version = nic.get("driver_version") or "unknown"
    safe = "".join(ch if ch.isalnum() or ch in ".-" else "_" for ch in version)
    if note:
        safe_note = "".join(ch if ch.isalnum() or ch in ".-" else "_" for ch in note)[:40]
        safe = f"{safe}_{safe_note}"
    path = out_dir / f"{stamp}-{safe}-run{run}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def load_runs(out_dir: Path) -> list[dict]:
    runs = []
    if not out_dir.exists():
        return runs
    for path in sorted(out_dir.glob("*.json")):
        try:
            runs.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            continue
    return runs


def average(values: list[float]) -> float | None:
    nums = []
    for value in values:
        if isinstance(value, bool) or value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isnan(number) or math.isinf(number):
            continue
        nums.append(number)
    if not nums:
        return None
    return sum(nums) / len(nums)


def _num(item, *keys):
    cur = item
    for key in keys:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
    if isinstance(cur, bool) or not isinstance(cur, (int, float)):
        return None
    if isinstance(cur, float) and (math.isnan(cur) or math.isinf(cur)):
        return None
    return float(cur)


def _loads(items: list[dict]) -> list[dict]:
    return [item["load"] for item in items if isinstance(item.get("load"), dict)]


def compare_rows(runs: list[dict]) -> list[dict]:
    groups: dict[str, list[dict]] = {}
    for run in runs:
        if not isinstance(run, dict):
            continue
        groups.setdefault(run.get("label") or "unknown", []).append(run)
    rows = []
    for label, items in groups.items():
        loads = _loads(items)
        rows.append(
            {
                "label": label,
                "n": len(loads),
                "median": average([_num(item, "rtt_ms", "median") for item in loads]),
                "p99": average([_num(item, "rtt_ms", "p99") for item in loads]),
                "loss": average([_num(item, "loss_pct") for item in loads]),
                "late": average([_num(item, "late_pct") for item in loads]),
            }
        )
    return rows


def print_compare(runs: list[dict]) -> None:
    if not runs:
        print("Сохранённых прогонов нет.")
        return
    groups: dict[str, list[dict]] = {}
    for run in runs:
        if not isinstance(run, dict):
            continue
        groups.setdefault(run.get("label") or "unknown", []).append(run)

    print()
    print("Сравнение по драйверам, нагрузка")
    print(f"{'драйвер':<42} {'N':>3} {'медиана':>10} {'p99':>10} {'джиттер':>10} {'потери':>10} {'опозд.':>8}")
    for label, items in groups.items():
        loads = _loads(items)
        med = average([_num(item, "rtt_ms", "median") for item in loads])
        p99 = average([_num(item, "rtt_ms", "p99") for item in loads])
        jit = average([_num(item, "jitter_ms") for item in loads])
        loss = average([_num(item, "loss_pct") for item in loads])
        late = average([_num(item, "late_pct") for item in loads])
        med_s = "—" if med is None else f"{med:.2f}"
        p99_s = "—" if p99 is None else f"{p99:.2f}"
        jit_s = "—" if jit is None else f"{jit:.2f}"
        loss_s = "—" if loss is None else f"{loss:.3f}%"
        late_s = "—" if late is None else f"{late:.2f}%"
        print(f"{label[:42]:<42} {len(loads):>3} {med_s:>10} {p99_s:>10} {jit_s:>10} {loss_s:>10} {late_s:>8}")
        dpc = average([_num(item, "load_cpu", "dpc_pct", "avg") for item in items])
        if dpc is not None:
            print(f"{'':<42} {'':>3} {'DPC':>10} {dpc:>9.2f}%")

    print()
    print("Редкий поток, медиана / p99 / потери")
    for label, items in groups.items():
        bases = [item["baseline"] for item in items if isinstance(item.get("baseline"), dict)]
        med = average([_num(item, "rtt_ms", "median") for item in bases])
        p99 = average([_num(item, "rtt_ms", "p99") for item in bases])
        loss = average([_num(item, "loss_pct") for item in bases])
        med_s = "—" if med is None else f"{med:.2f} мс"
        p99_s = "—" if p99 is None else f"{p99:.2f} мс"
        loss_s = "—" if loss is None else f"{loss:.3f}%"
        print(f"  {label}: {med_s} / {p99_s}, потери {loss_s}, прогонов {len(bases)}")


def fmt_num(value, digits: int, suffix: str = "") -> str:
    if value is None:
        return "—"
    return f"{value:.{digits}f}{suffix}"


def print_run_spread(label: str, key: str, runs: list[dict]) -> None:
    phase = [item[key] for item in runs if isinstance(item.get(key), dict)]
    medians = [value for value in (_num(item, "rtt_ms", "median") for item in phase) if value is not None]
    p99s = [value for value in (_num(item, "rtt_ms", "p99") for item in phase) if value is not None]
    jitters = [value for value in (_num(item, "jitter_ms") for item in phase) if value is not None]
    losses = [value for value in (_num(item, "loss_pct") for item in phase) if value is not None]
    lates = [value for value in (_num(item, "late_pct") for item in phase) if value is not None]
    if not medians:
        print(f"  {label}: ответов не было")
        return
    print(
        f"  {label}: медиана {min(medians):.2f}–{max(medians):.2f} мс (среднее {average(medians):.2f}), "
        f"p99 среднее {fmt_num(average(p99s), 2)} мс, джиттер среднее {fmt_num(average(jitters), 2)} мс, "
        f"потери среднее {fmt_num(average(losses), 3)}%, опоздания среднее {fmt_num(average(lates), 2)}%"
    )


def connect_preflight(probe: Probe) -> None:
    sent, _elapsed = probe.send_for(1.0, 20, 255, record=True)
    got = probe.take(sent)
    if not got:
        host, port = probe.dest
        sys.exit(
            f"Нет ответа от {host}:{port}.\n"
            "На той стороне должен работать nicbench_server, токен должен совпадать, "
            "а UDP-порт должен быть открыт."
        )
    print(f"Связь есть: {len(got)}/{len(sent)} пакетов за проверку.")


_HOP_RE = re.compile(
    r"^\s*(\d+)\s+"
    r"(<\d+\s*ms|\d+\s*ms|\*)\s+"
    r"(<\d+\s*ms|\d+\s*ms|\*)\s+"
    r"(<\d+\s*ms|\d+\s*ms|\*)\s+"
    r"(.+?)\s*$",
    re.IGNORECASE,
)
_IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


def _parse_rtt_token(token: str) -> float | None:
    token = token.strip().lower().replace(" ", "")
    if token == "*":
        return None
    if token.startswith("<"):
        return 0.5
    if token.endswith("ms"):
        try:
            return float(token[:-2])
        except ValueError:
            return None
    return None


def capture_route(host: str, max_hops: int = 30, timeout_ms: int = 800) -> dict:
    """Снимает ICMP-tracert до host. Часть hop'ов может быть '*" — это нормально."""
    cmd = ["tracert", "-d", "-h", str(max_hops), "-w", str(timeout_ms), host]
    started = datetime.now().astimezone().isoformat(timespec="seconds")
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            timeout=max(90, max_hops * ((timeout_ms / 1000.0) * 3 + 0.5) + 15),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "tool": "tracert",
            "host": host,
            "started": started,
            "ok": False,
            "error": str(exc),
            "hops": [],
            "path": [],
            "fingerprint": "",
        }

    raw = completed.stdout.decode("cp866", errors="replace")
    if not raw.strip():
        raw = completed.stdout.decode("utf-8", errors="replace")
    hops = []
    for line in raw.splitlines():
        match = _HOP_RE.match(line.rstrip())
        if not match:
            continue
        hop_n = int(match.group(1))
        samples = [_parse_rtt_token(match.group(i)) for i in (2, 3, 4)]
        rest = match.group(5).strip()
        ip_match = _IP_RE.search(rest)
        ip = ip_match.group(0) if ip_match else None
        timed_out = ip is None and all(value is None for value in samples)
        hops.append(
            {
                "hop": hop_n,
                "ip": ip,
                "rtt_ms": samples,
                "timed_out": timed_out,
            }
        )
    path = [hop["ip"] for hop in hops if hop["ip"]]
    return {
        "tool": "tracert",
        "host": host,
        "started": started,
        "ok": completed.returncode == 0 or bool(path),
        "returncode": completed.returncode,
        "hops": hops,
        "path": path,
        "fingerprint": " > ".join(path),
        "raw": raw.strip(),
    }


def print_route(route: dict, previous: dict | None = None) -> None:
    if not route.get("ok") and not route.get("hops"):
        print(f"  маршрут: не удалось снять ({route.get('error') or 'ошибка tracert'})")
        return
    print(f"  маршрут: {route.get('fingerprint') or '(только таймауты ICMP)'}")
    for hop in route.get("hops") or []:
        samples = hop.get("rtt_ms") or []
        shown = []
        for value in samples:
            shown.append("*" if value is None else f"{value:.0f}")
        ip = hop.get("ip") or "*"
        print(f"    {hop['hop']:>2}: {ip:<15}  {'/'.join(shown)} мс")
    if previous and previous.get("fingerprint") and route.get("fingerprint"):
        if previous["fingerprint"] != route["fingerprint"]:
            print("  маршрут изменился с прошлого прогона")
        else:
            print("  маршрут тот же, что в прошлом прогоне")


def context_line(nic: dict) -> str:
    system = nic.get("system") if isinstance(nic.get("system"), dict) else {}
    bits = []
    if system.get("power_plan"):
        bits.append(f"питание {system['power_plan']}")
    if nic.get("mtu"):
        bits.append(f"MTU {nic['mtu']}")
    if nic.get("media"):
        bits.append(str(nic["media"]))
    throttle = system.get("network_throttling_index")
    if throttle is not None:
        shown = "выкл" if throttle >= 0xFFFFFFFF else str(throttle)
        bits.append(f"throttle {shown}")
    return ", ".join(bits)


def measure(args: argparse.Namespace, token: bytes, nic: dict, hub: LiveHub | None = None) -> list[dict]:
    dest = (args.host, args.port)
    label = driver_label(nic, args.note)
    desc = nic.get("description") or ""
    speed = nic.get("link_speed") or ""
    context = context_line(nic)
    print(f"Сервер: {args.host}:{args.port}")
    print(f"Карта: {nic.get('name') or '?'} {desc} {speed}".rstrip())
    print(f"Драйвер: {label}  {nic.get('driver_file') or ''}".rstrip())
    if context:
        print(f"Окружение: {context}")
    for warning in nic.get("warnings") or []:
        print(f"  снимок неполный: {warning}")
    print(
        f"Профиль: {args.baseline_seconds:g} с @ {args.baseline_pps} pps, "
        f"затем {args.load_seconds:g} с @ {args.load_pps} pps, "
        f"{args.send_size} байт вверх / {args.reply_size} байт вниз, прогонов {args.runs}"
    )
    print()

    if hub:
        hub.update(
            running=True,
            phase="starting",
            label=label,
            nic=f"{nic.get('name', '')} {desc}".strip(),
            link=speed,
            context=context,
            host=args.host,
            port=args.port,
            send_size=args.send_size,
            reply_size=args.reply_size,
            runs=args.runs,
            run=0,
            compare=compare_rows(load_runs(args.out)),
            event=f"старт · {label}",
            event_class="ok",
        )

    probe = Probe(dest, token, args.send_size, args.reply_size, hub=hub)
    sampler = CpuSampler()
    sampler.start()
    saved: list[dict] = []
    try:
        with WindowsLatencyMode():
            print("Проверка связи...")
            if hub:
                hub.update(phase="preflight", event="проверка связи", event_class="ok")
            connect_preflight(probe)
            if args.preflight_only:
                return saved
            previous_route: dict | None = None
            for run in range(1, args.runs + 1):
                print()
                print(f"Прогон {run}/{args.runs}")
                if hub:
                    hub.update(run=run, runs=args.runs, event=f"прогон {run}/{args.runs}", event_class="ok")
                route = None
                if args.route:
                    if hub:
                        hub.update(phase="route", event="снимаю tracert", event_class="ok")
                    print("  снимаю маршрут (tracert)...")
                    route = capture_route(args.host, max_hops=args.route_hops, timeout_ms=args.route_timeout)
                    print_route(route, previous_route)
                    previous_route = route
                    if hub and route.get("fingerprint"):
                        hub.update(event=f"маршрут · {route['fingerprint']}", event_class="ok")
                errors_before = probe.send_errors
                mismatch_before = probe.size_mismatch
                probe.send_for(
                    args.warmup,
                    args.baseline_pps,
                    0,
                    record=False,
                    late_budget=LATE_BUDGET_64_MS,
                    phase_name="warmup",
                )
                sampler.take()
                baseline_sent, baseline_elapsed = probe.send_for(
                    args.baseline_seconds,
                    args.baseline_pps,
                    1,
                    record=True,
                    late_budget=LATE_BUDGET_64_MS,
                    phase_name=f"baseline {args.baseline_pps} pps",
                )
                baseline = summarize(
                    baseline_sent,
                    probe.take(baseline_sent),
                    LATE_BUDGET_64_MS,
                    baseline_elapsed,
                    args.baseline_pps,
                )
                baseline_cpu = sampler.take()
                baseline_score = rate_connection(baseline, baseline_cpu)
                print_phase(f"редкий {args.baseline_pps} pps", baseline)
                print(f"    {format_cpu(baseline_cpu)}")
                print(f"    {score_line(baseline_score)}")
                if hub:
                    hub.update(
                        median_ms=baseline["rtt_ms"]["median"],
                        p99_ms=baseline["rtt_ms"]["p99"],
                        jitter_ms=baseline["jitter_ms"],
                        loss_pct=baseline["loss_pct"],
                        loss_count=baseline["loss_count"],
                        late_pct=baseline["late_pct"],
                        score=baseline_score["score"],
                        score_label=baseline_score["label"],
                        score_notes=baseline_score["notes"],
                        event=(
                            f"baseline готов · медиана {baseline['rtt_ms']['median']} мс · "
                            f"потери {baseline['loss_pct']}% · {baseline_score['label']}"
                        ),
                        event_class="ok",
                    )
                probe.send_for(
                    args.warmup,
                    args.load_pps,
                    2,
                    record=False,
                    late_budget=LATE_BUDGET_128_MS,
                    phase_name="прогрев нагрузки",
                )
                sampler.take()
                print(f"  нагрузка, {args.load_seconds:g} с")
                load_sent, load_elapsed = probe.send_for(
                    args.load_seconds,
                    args.load_pps,
                    3,
                    record=True,
                    late_budget=LATE_BUDGET_128_MS,
                    phase_name=f"нагрузка {args.load_pps} pps",
                )
                load = summarize(
                    load_sent,
                    probe.take(load_sent),
                    LATE_BUDGET_128_MS,
                    load_elapsed,
                    args.load_pps,
                )
                load_cpu = sampler.take()
                load_score = rate_connection(load, load_cpu)
                payload = {
                    "tool": "nicbench",
                    "version": 3,
                    "started": datetime.now().astimezone().isoformat(timespec="seconds"),
                    "host": args.host,
                    "port": args.port,
                    "run": run,
                    "label": label,
                    "note": args.note,
                    "nic": nic,
                    "send_errors": probe.send_errors - errors_before,
                    "size_mismatch": probe.size_mismatch - mismatch_before,
                    "profile": {
                        "send_size": args.send_size,
                        "reply_size": args.reply_size,
                        "baseline_pps": args.baseline_pps,
                        "load_pps": args.load_pps,
                        "warmup_s": args.warmup,
                    },
                    "baseline": baseline,
                    "baseline_cpu": baseline_cpu,
                    "baseline_score": baseline_score,
                    "load": load,
                    "load_cpu": load_cpu,
                    "score": load_score,
                    "route": route,
                }
                path = save_run(args.out, payload, nic, run, args.note)
                saved.append(payload)
                print_phase(f"нагрузка {args.load_pps} pps", load)
                print(f"    {format_cpu(load_cpu)}")
                print(f"    {score_line(load_score)}")
                for note in load_score["notes"]:
                    print(f"      · {note}")
                if payload["size_mismatch"]:
                    print(f"  ответов другого размера: {payload['size_mismatch']}")
                print(f"  сохранено {path}")
                if hub:
                    hub.update(
                        median_ms=load["rtt_ms"]["median"],
                        p99_ms=load["rtt_ms"]["p99"],
                        jitter_ms=load["jitter_ms"],
                        loss_pct=load["loss_pct"],
                        loss_count=load["loss_count"],
                        late_pct=load["late_pct"],
                        dpc_text=format_cpu(load_cpu),
                        score=load_score["score"],
                        score_label=load_score["label"],
                        score_notes=load_score["notes"],
                        compare=compare_rows(load_runs(args.out)),
                        run_list=run_cards(load_runs(args.out)),
                        progress_pct=100,
                        event=(
                            f"прогон {run} сохранён · медиана {load['rtt_ms']['median']} мс · "
                            f"p99 {load['rtt_ms']['p99']} мс"
                        ),
                        event_class="ok",
                    )
    finally:
        probe.close()
        sampler.stop()
        if hub:
            hub.update(running=False, phase="done", progress_pct=100, event="готово", event_class="ok")
    return saved


def score_line(score: dict) -> str:
    value = score.get("score") if isinstance(score, dict) else None
    label = (score or {}).get("label") or "нет данных"
    if value is None:
        return f"оценка: {label}"
    return f"оценка {value} / 100 · {label}"


def run_cards(runs: list[dict]) -> list[dict]:
    cards = []
    for item in runs:
        try:
            card = present_run(item)
        except Exception:
            continue
        if card:
            cards.append(card)
    return cards


def build_parser() -> argparse.ArgumentParser:
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description="Сравнение сетевой карты и драйвера по пингу, потерям и DPC")
    parser.add_argument("--config", type=Path, default=here / "nicbench.local.json")
    parser.add_argument("--host", default=None, help="адрес ответчика; иначе host из локального конфига")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--token-file", type=Path, default=None)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--warmup", type=float, default=5)
    parser.add_argument("--baseline-seconds", type=float, default=15)
    parser.add_argument("--load-seconds", type=float, default=120)
    parser.add_argument("--baseline-pps", type=int, default=20)
    parser.add_argument("--load-pps", type=int, default=128)
    parser.add_argument("--send-size", type=int, default=160)
    parser.add_argument("--reply-size", type=int, default=480)
    parser.add_argument("--out", type=Path, default=here / "runs")
    parser.add_argument("--note", default="", help="подпись прогона, если менялась настройка карты")
    parser.add_argument("--compare", action="store_true", help="только таблица уже сохранённых прогонов")
    parser.add_argument("--preflight-only", action="store_true", help="только проверка, что сервер отвечает")
    parser.add_argument("--ui", dest="ui", action="store_true", default=True, help="открыть live-дашборд в браузере")
    parser.add_argument("--no-ui", dest="ui", action="store_false", help="без браузера, только консоль")
    parser.add_argument("--ui-port", type=int, default=8765, help="порт локального дашборда")
    parser.add_argument("--route", dest="route", action="store_true", default=None, help="снимать tracert перед каждым прогоном")
    parser.add_argument("--no-route", dest="route", action="store_false", help="не снимать маршрут")
    parser.add_argument("--route-only", action="store_true", help="только tracert, без UDP-замера")
    parser.add_argument("--route-hops", type=int, default=30, help="максимум hop'ов для tracert")
    parser.add_argument("--route-timeout", type=int, default=800, help="таймаут hop'а tracert, мс")
    return parser


def load_local_config(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        sys.exit(f"не читается {path}: {exc}")
    if not isinstance(data, dict):
        sys.exit(f"{path} должен быть JSON-объектом")
    return data


def _config_port(value, source: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        sys.exit(f"{source} должен быть портом от 1 до 65535")
    return value


def apply_config(args: argparse.Namespace) -> None:
    cfg = load_local_config(args.config)
    if not args.host:
        host = cfg.get("host", os.environ.get("NICBENCH_HOST"))
        if host is None:
            args.host = None
        elif isinstance(host, str) and host.strip():
            args.host = host.strip()
        else:
            sys.exit("host в конфиге должен быть непустой строкой")
    if args.port is None:
        if "port" in cfg:
            args.port = _config_port(cfg.get("port"), "port в конфиге")
        else:
            args.port = 39450
    elif not 1 <= args.port <= 65535:
        sys.exit("--port должен быть от 1 до 65535")
    if args.token_file is None:
        raw = cfg.get("token_file", "token")
        if not isinstance(raw, str) or not raw.strip():
            sys.exit("token_file в конфиге должен быть путём")
        token_path = Path(raw.strip())
        if not token_path.is_absolute():
            token_path = args.config.parent / token_path
        args.token_file = token_path
    if args.route is None:
        route = cfg.get("route", False)
        if not isinstance(route, bool):
            sys.exit("route в конфиге должен быть true или false")
        args.route = route


def require_host(args: argparse.Namespace) -> None:
    if not args.host:
        sys.exit(
            "Не задан адрес ответчика. Укажите --host или host в nicbench.local.json "
            "(образец: nicbench.local.example.json)."
        )


def main() -> None:
    self_check()
    args = build_parser().parse_args()
    apply_config(args)
    if args.compare:
        print_compare(load_runs(args.out))
        return
    if args.baseline_pps < 1 or args.baseline_pps > 5000 or args.load_pps < 1 or args.load_pps > 5000:
        sys.exit("pps должен быть от 1 до 5000")
    if args.runs < 1:
        sys.exit("runs должен быть больше нуля")
    if args.route_only:
        require_host(args)
        print(f"Маршрут до {args.host}:")
        route = capture_route(args.host, max_hops=args.route_hops, timeout_ms=args.route_timeout)
        print_route(route)
        out = args.out
        out.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        safe_host = "".join(ch if ch.isalnum() or ch in ".-" else "_" for ch in args.host)
        path = out / f"{stamp}-route-{safe_host}.json"
        path.write_text(json.dumps(route, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"сохранено {path}")
        return
    if not 25 <= args.send_size <= 1200 or not 25 <= args.reply_size <= 1200:
        sys.exit("размеры пакетов должны быть от 25 до 1200 байт")
    require_host(args)
    if not args.token_file.exists():
        sys.exit(
            f"нет файла токена: {args.token_file}\n"
            'Создайте его так: python -c "import secrets; print(secrets.token_hex(8))" > token'
        )

    nic = collect_snapshot()
    token = load_token(args.token_file)
    hub = None
    server = None
    browser = None
    ui_url = None
    saved: list[dict] = []
    ui_closed = False

    def close_ui() -> None:
        nonlocal ui_closed
        if ui_closed:
            return
        ui_closed = True
        finish_ui(server, browser, hub)

    if args.ui and not args.preflight_only:
        hub = LiveHub()
        html = Path(__file__).resolve().parent / "dashboard.html"
        try:
            server, ui_url, browser = start_ui(hub, html, port=args.ui_port, open_browser=True)
            print(f"Дашборд: {ui_url}")
        except OSError as exc:
            print(f"Дашборд не запустился ({exc}). Продолжаю без него.")
            hub = None
            server = None
            browser = None
    try:
        saved = measure(args, token, nic, hub=hub)
    except BaseException:
        close_ui()
        raise
    if not saved:
        close_ui()
        return
    print()
    print(f"Итог по {len(saved)} прогонам, драйвер {saved[0].get('label') or '?'}")
    print_run_spread("редкий поток", "baseline", saved)
    print_run_spread("нагрузка", "load", saved)
    print_compare(load_runs(args.out))
    if server is not None and ui_url:
        print()
        print(f"Дашборд ещё открыт: {ui_url}")
        print("Enter — закрыть окно дашборда и выйти.")
        if sys.stdin and sys.stdin.isatty():
            try:
                input()
            except EOFError:
                pass
        else:
            time.sleep(2)
    close_ui()


if __name__ == "__main__":
    main()
