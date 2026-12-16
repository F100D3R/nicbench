"""Доля CPU в DPC и прерываниях за время прогона.

Счётчики читаются через WMI, имена полей английские и на русской Windows.
Если класса нет или PowerShell не запустился, прогон идёт дальше, а в
результате available=false.
"""

from __future__ import annotations

import json
import math
import subprocess
import sys
import threading

_SCRIPT = r"""
$ProgressPreference = 'SilentlyContinue'
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
$OutputEncoding = [Console]::OutputEncoding
$procId = __PROC_ID__
$stdout = New-Object System.IO.StreamWriter ([Console]::OpenStandardOutput())
$stdout.AutoFlush = $true
while ($true) {
  $failed = $false
  try {
    $rows = @(Get-CimInstance -ClassName Win32_PerfFormattedData_PerfOS_Processor -ErrorAction Stop)
    if (-not $rows -or $rows.Count -eq 0) { throw 'нет счётчиков процессора' }
    $total = $rows | Where-Object { "$($_.Name)" -eq '_Total' } | Select-Object -First 1
    $cores = @($rows | Where-Object { "$($_.Name)" -ne '_Total' -and "$($_.Name)" -notlike '*,_Total' })
    $busy = $null
    if ($cores.Count -gt 0) {
      $busy = $cores | Sort-Object { [double]($_.PercentDPCTime) } -Descending | Select-Object -First 1
    }
    $procCpu = $null
    $proc = Get-CimInstance -ClassName Win32_PerfFormattedData_PerfProc_Process -Filter "IDProcess = $procId" -ErrorAction SilentlyContinue |
      Select-Object -First 1
    if ($proc -and $null -ne $proc.PercentProcessorTime) { $procCpu = $proc.PercentProcessorTime }
    $payload = [pscustomobject]@{
      dpc = $(if ($total -and $null -ne $total.PercentDPCTime) { $total.PercentDPCTime } else { $null })
      interrupt = $(if ($total -and $null -ne $total.PercentInterruptTime) { $total.PercentInterruptTime } else { $null })
      cpu = $(if ($total -and $null -ne $total.PercentProcessorTime) { $total.PercentProcessorTime } else { $null })
      privileged = $(if ($total -and $null -ne $total.PercentPrivilegedTime) { $total.PercentPrivilegedTime } else { $null })
      busiest_core = $(if ($busy) { [string]$busy.Name } else { $null })
      busiest_dpc = $(if ($busy -and $null -ne $busy.PercentDPCTime) { $busy.PercentDPCTime } else { $null })
      busiest_interrupt = $(if ($busy -and $null -ne $busy.PercentInterruptTime) { $busy.PercentInterruptTime } else { $null })
      process_cpu = $procCpu
    }
  } catch {
    $failed = $true
    $payload = [pscustomobject]@{ error = [string]$_.Exception.Message }
  }
  $stdout.WriteLine(($payload | ConvertTo-Json -Compress))
  if ($failed) { break }
  Start-Sleep -Seconds 1
}
"""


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


def _avg_max(values: list[float]) -> dict:
    if not values:
        return {"avg": None, "max": None}
    return {
        "avg": round(sum(values) / len(values), 2),
        "max": round(max(values), 2),
    }


def summarize_samples(samples: list, error: str | None = None) -> dict:
    dpc: list[float] = []
    interrupt: list[float] = []
    cpu: list[float] = []
    privileged: list[float] = []
    busiest_dpc: list[float] = []
    busiest_interrupt: list[float] = []
    process_cpu: list[float] = []
    busiest_name = None
    busiest_peak = None
    for sample in samples:
        if not isinstance(sample, dict) or sample.get("error"):
            if isinstance(sample, dict) and sample.get("error") and not error:
                error = str(sample["error"])
            continue
        for bucket, key in (
            (dpc, "dpc"),
            (interrupt, "interrupt"),
            (cpu, "cpu"),
            (privileged, "privileged"),
            (busiest_dpc, "busiest_dpc"),
            (busiest_interrupt, "busiest_interrupt"),
            (process_cpu, "process_cpu"),
        ):
            number = _num(sample.get(key))
            if number is not None:
                bucket.append(number)
        core = sample.get("busiest_core")
        peak = _num(sample.get("busiest_dpc"))
        if core is not None and peak is not None and (busiest_peak is None or peak >= busiest_peak):
            busiest_peak = peak
            busiest_name = str(core)
    used = max(len(dpc), len(interrupt), len(cpu), len(process_cpu))
    return {
        "available": used > 0,
        "samples": used,
        "dpc_pct": _avg_max(dpc),
        "interrupt_pct": _avg_max(interrupt),
        "cpu_pct": _avg_max(cpu),
        "privileged_pct": _avg_max(privileged),
        "busiest_core": {
            "name": busiest_name,
            "dpc_pct": _avg_max(busiest_dpc),
            "interrupt_pct": _avg_max(busiest_interrupt),
        },
        "process_cpu_pct": _avg_max(process_cpu),
        "error": None if used else error,
    }


def format_cpu(stats: dict | None) -> str:
    if not stats or not stats.get("available"):
        reason = (stats or {}).get("error") or "нет отсчётов"
        return f"CPU/DPC недоступны ({reason})"
    dpc = (stats.get("dpc_pct") or {}).get("avg")
    dpc_max = (stats.get("dpc_pct") or {}).get("max")
    irq = (stats.get("interrupt_pct") or {}).get("avg")
    proc = (stats.get("process_cpu_pct") or {}).get("avg")
    core = stats.get("busiest_core") or {}
    core_name = core.get("name") or "?"
    core_max = (core.get("dpc_pct") or {}).get("max")

    def fmt(value) -> str:
        return "—" if value is None else f"{value:.2f}"

    return (
        f"DPC среднее {fmt(dpc)}% (макс {fmt(dpc_max)}%), "
        f"прерывания {fmt(irq)}%, "
        f"ядро {core_name} DPC макс {fmt(core_max)}%, "
        f"процесс {fmt(proc)}%"
    )


class CpuSampler:
    def __init__(self) -> None:
        self.samples: list[dict] = []
        self.error: str | None = None
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._mark = 0
        self._skip_one = True

    def start(self) -> None:
        if sys.platform != "win32":
            self.error = "счётчики DPC снимаются на Windows"
            return
        script = _SCRIPT.replace("__PROC_ID__", str(__import__("os").getpid()))
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self._proc = subprocess.Popen(
                ["powershell", "-NoProfile", "-Command", script],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
        except OSError as exc:
            self.error = str(exc)
            return
        self._thread = threading.Thread(target=self._read, name="nicbench-cpu", daemon=True)
        self._thread.start()

    def _read(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        for raw in proc.stdout:
            line = raw.decode("utf-8", errors="replace").lstrip("\ufeff").strip()
            if not line:
                continue
            start = line.find("{")
            end = line.rfind("}")
            if start < 0 or end < start:
                continue
            try:
                item = json.loads(line[start : end + 1])
            except json.JSONDecodeError:
                continue
            if not isinstance(item, dict):
                continue
            with self._lock:
                if item.get("error") and "dpc" not in item and not self.error:
                    self.error = str(item["error"])
                self.samples.append(item)

    def take(self) -> dict:
        with self._lock:
            chunk = list(self.samples[self._mark :])
            self._mark = len(self.samples)
            error = self.error
        if self._skip_one and chunk:
            chunk = chunk[1:]
            self._skip_one = False
        try:
            return summarize_samples(chunk, error)
        except Exception as exc:  # noqa: BLE001 — снимок CPU не должен ронять прогон
            return summarize_samples([], str(exc))

    def stop(self) -> None:
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
