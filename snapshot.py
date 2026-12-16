"""Снимок сетевой карты и окружения Windows.

Любой отсутствующий командлет, свойство или ключ реестра становится
полем null и строкой в warnings. Сбор не бросает исключение наружу.
MAC, локальные IP, шлюз и имя сети Wi-Fi сюда не запрашиваются.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys

_MAC_RE = re.compile(r"^([0-9a-f]{2}[:-]){5}[0-9a-f]{2}$", re.IGNORECASE)
_SKIP_KW = re.compile(r"networkaddress|macaddress|ssid", re.IGNORECASE)
_MEDIA = {
    "0": "Unspecified",
    "1": "WirelessLan",
    "9": "Native802.11",
    "10": "Bluetooth",
    "14": "802.3",
    "15": "802.5",
    "17": "WiredWAN",
    "19": "Other",
}

_SCRIPT = r"""
$ProgressPreference = 'SilentlyContinue'
$ErrorActionPreference = 'Continue'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
$OutputEncoding = [Console]::OutputEncoding
$warnings = New-Object System.Collections.Generic.List[string]
function Add-Warn([string]$Message) {
  if ($Message) { $warnings.Add($Message) | Out-Null }
}

$alias = $null
$adapter = $null
try {
  $route = Get-NetRoute -DestinationPrefix '0.0.0.0/0' -ErrorAction Stop |
    Sort-Object RouteMetric, InterfaceMetric |
    Select-Object -First 1
  if (-not $route -or -not $route.InterfaceAlias) { throw 'нет маршрута по умолчанию' }
  $alias = [string]$route.InterfaceAlias
  $adapter = Get-NetAdapter -Name $alias -ErrorAction Stop
} catch {
  Add-Warn ("карта: " + $_.Exception.Message)
}

$advanced = @()
if ($alias) {
  try {
    $raw = @(Get-NetAdapterAdvancedProperty -Name $alias -ErrorAction Stop)
    foreach ($item in $raw) {
      if (-not $item) { continue }
      $keyword = $null
      if ($item.PSObject.Properties.Name -contains 'RegistryKeyword') {
        $keyword = $item.RegistryKeyword
      }
      $keywordText = $null
      if ($null -ne $keyword -and "$keyword" -ne '') { $keywordText = [string]$keyword }
      if ($keywordText -and $keywordText -match 'NetworkAddress|MacAddress|SSID') { continue }
      $display = $null
      if ($item.PSObject.Properties.Name -contains 'DisplayName' -and $item.DisplayName) {
        $display = [string]$item.DisplayName
      }
      if ($display -match 'NetworkAddress|MacAddress|SSID') { continue }
      $value = $null
      if ($item.PSObject.Properties.Name -contains 'DisplayValue') { $value = $item.DisplayValue }
      $valueText = $null
      if ($null -ne $value) {
        if ($value -is [System.Array]) {
          $valueText = (@($value | ForEach-Object { [string]$_ }) -join ', ')
        } else {
          $valueText = [string]$value
        }
      }
      if (-not $display -and -not $keywordText) { continue }
      $advanced += [pscustomobject]@{
        name = $display
        keyword = $keywordText
        value = $valueText
      }
    }
  } catch {
    Add-Warn ("свойства карты: " + $_.Exception.Message)
  }
}

$mtu = $null
if ($alias) {
  try {
    $ipif = Get-NetIPInterface -InterfaceAlias $alias -AddressFamily IPv4 -ErrorAction Stop |
      Select-Object -First 1
    if ($ipif -and $null -ne $ipif.NlMtu) { $mtu = [int]$ipif.NlMtu }
  } catch {
    Add-Warn ("MTU: " + $_.Exception.Message)
  }
}

$media = $null
if ($adapter) {
  foreach ($prop in @('NdisPhysicalMedium', 'PhysicalMediaType', 'MediaType')) {
    if ($adapter.PSObject.Properties.Name -contains $prop -and $adapter.$prop) {
      $media = [string]$adapter.$prop
      break
    }
  }
}

$power = $null
try {
  $scheme = @(powercfg /getactivescheme 2>$null)
  $line = ($scheme | Select-Object -Last 1)
  $found = [regex]::Matches([string]$line, '\(([^)]*)\)')
  if ($found.Count -gt 0) { $power = [string]$found[$found.Count - 1].Groups[1].Value }
  elseif ($line) { Add-Warn 'схема питания: неожиданный ответ powercfg' }
} catch {
  Add-Warn ("схема питания: " + $_.Exception.Message)
}

$throttle = $null
$responsive = $null
try {
  $profile = Get-ItemProperty -Path 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Multimedia\SystemProfile' -ErrorAction Stop
  if ($profile.PSObject.Properties.Name -contains 'NetworkThrottlingIndex' -and $null -ne $profile.NetworkThrottlingIndex) {
    $throttle = [int64]$profile.NetworkThrottlingIndex
  }
  if ($profile.PSObject.Properties.Name -contains 'SystemResponsiveness' -and $null -ne $profile.SystemResponsiveness) {
    $responsive = [int64]$profile.SystemResponsiveness
  }
} catch {
  Add-Warn ("ограничители сети: " + $_.Exception.Message)
}

$others = @()
try {
  $up = @(Get-NetAdapter -ErrorAction Stop | Where-Object {
    ($_.Status -eq 'Up' -or $_.Status -eq 1) -and [string]$_.Name -ne [string]$alias
  })
  foreach ($item in ($up | Select-Object -First 12)) {
    $isVirtual = $null
    if ($item.PSObject.Properties.Name -contains 'Virtual') { $isVirtual = [bool]$item.Virtual }
    elseif ($item.PSObject.Properties.Name -contains 'HardwareInterface') { $isVirtual = -not [bool]$item.HardwareInterface }
    $others += [pscustomobject]@{
      name = [string]$item.Name
      description = $(if ($item.InterfaceDescription) { [string]$item.InterfaceDescription } else { $null })
      driver_file = $(if ($item.DriverFileName) { [string]$item.DriverFileName } else { $null })
      link_speed = $(if ($item.LinkSpeed) { [string]$item.LinkSpeed } else { $null })
      virtual = $isVirtual
    }
  }
} catch {
  Add-Warn ("другие адаптеры: " + $_.Exception.Message)
}

$textOrNull = {
  param($Value)
  if ($null -eq $Value) { return $null }
  $text = [string]$Value
  if ($text -eq '') { return $null }
  return $text
}

[pscustomobject]@{
  name = $(if ($adapter) { & $textOrNull $adapter.Name } else { $null })
  description = $(if ($adapter) { & $textOrNull $adapter.InterfaceDescription } else { $null })
  link_speed = $(if ($adapter) { & $textOrNull $adapter.LinkSpeed } else { $null })
  status = $(if ($adapter) { & $textOrNull $adapter.Status } else { $null })
  media = $media
  mtu = $mtu
  driver_version = $(if ($adapter) { & $textOrNull $adapter.DriverVersion } else { $null })
  driver_info = $(if ($adapter) { & $textOrNull $adapter.DriverInformation } else { $null })
  driver_file = $(if ($adapter) { & $textOrNull $adapter.DriverFileName } else { $null })
  driver_provider = $(if ($adapter) { & $textOrNull $adapter.DriverProvider } else { $null })
  advanced = $advanced
  system = [pscustomobject]@{
    power_plan = $power
    network_throttling_index = $throttle
    system_responsiveness = $responsive
    other_up_adapters = $others
  }
  warnings = @($warnings)
} | ConvertTo-Json -Compress -Depth 6
"""


def _empty(warning: str) -> dict:
    return {
        "name": None,
        "description": None,
        "link_speed": None,
        "status": None,
        "media": None,
        "mtu": None,
        "driver_version": "unknown",
        "driver_info": None,
        "driver_file": None,
        "driver_provider": None,
        "advanced": [],
        "system": {
            "power_plan": None,
            "network_throttling_index": None,
            "system_responsiveness": None,
            "other_up_adapters": [],
        },
        "warnings": [warning],
    }


def _text(value) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def _whole(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        stripped = value.strip()
        if re.fullmatch(r"-?\d+", stripped):
            return int(stripped)
    return None


def _clean_advanced(items) -> list[dict]:
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list):
        return []
    cleaned = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = _text(item.get("name") if "name" in item else item.get("DisplayName"))
        keyword = _text(item.get("keyword") if "keyword" in item else item.get("RegistryKeyword"))
        if "value" in item:
            raw_value = item.get("value")
        else:
            raw_value = item.get("DisplayValue")
        if isinstance(raw_value, list):
            raw_value = ", ".join(str(part) for part in raw_value if part is not None)
        value = None if raw_value is None else _text(raw_value)
        if keyword and _SKIP_KW.search(keyword):
            continue
        if name and _SKIP_KW.search(name):
            continue
        if value and _MAC_RE.match(value):
            continue
        if not name and not keyword:
            continue
        cleaned.append({"name": name, "keyword": keyword, "value": value})
    return cleaned


def _clean_adapters(items) -> list[dict]:
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list):
        return []
    cleaned = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = _text(item.get("name"))
        if not name:
            continue
        virtual = item.get("virtual")
        cleaned.append(
            {
                "name": name,
                "description": _text(item.get("description")),
                "driver_file": _text(item.get("driver_file")),
                "link_speed": _text(item.get("link_speed")),
                "virtual": virtual if isinstance(virtual, bool) else None,
            }
        )
    return cleaned


def sanitize_snapshot(raw) -> dict:
    """Приводит произвольный JSON снимка к фиксированной форме."""
    if not isinstance(raw, dict):
        return _empty("снимок карты пришёл в неожиданном виде")
    system = raw.get("system") if isinstance(raw.get("system"), dict) else {}
    raw_warnings = raw.get("warnings")
    if isinstance(raw_warnings, str):
        warnings = [raw_warnings]
    elif isinstance(raw_warnings, list):
        warnings = raw_warnings
    else:
        warnings = []
    warning_text = [text for text in (_text(item) for item in warnings) if text]
    version = _text(raw.get("driver_version")) or "unknown"
    return {
        "name": _text(raw.get("name")),
        "description": _text(raw.get("description")),
        "link_speed": _text(raw.get("link_speed")),
        "status": _text(raw.get("status")),
        "media": _MEDIA.get(_text(raw.get("media")) or "", _text(raw.get("media"))),
        "mtu": _whole(raw.get("mtu")),
        "driver_version": version,
        "driver_info": _text(raw.get("driver_info")),
        "driver_file": _text(raw.get("driver_file")),
        "driver_provider": _text(raw.get("driver_provider")),
        "advanced": _clean_advanced(raw.get("advanced")),
        "system": {
            "power_plan": _text(system.get("power_plan")),
            "network_throttling_index": _whole(system.get("network_throttling_index")),
            "system_responsiveness": _whole(system.get("system_responsiveness")),
            "other_up_adapters": _clean_adapters(system.get("other_up_adapters")),
        },
        "warnings": warning_text,
    }


def collect_snapshot() -> dict:
    if sys.platform != "win32":
        return _empty("снимок карты доступен на Windows")
    try:
        completed = subprocess.run(
            ["powershell", "-NoProfile", "-Command", _SCRIPT],
            capture_output=True,
            timeout=45,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _empty(f"снимок карты: {exc}")
    text = completed.stdout.decode("utf-8", errors="replace").lstrip("\ufeff").strip()
    if not text:
        err = completed.stderr.decode("utf-8", errors="replace").strip()
        return _empty(err or "powershell не вернул снимок карты")
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end < start:
        return _empty("снимок карты не JSON")
    try:
        parsed = json.loads(text[start : end + 1])
    except json.JSONDecodeError as exc:
        return _empty(f"снимок карты: {exc}")
    snapshot = sanitize_snapshot(parsed)
    if completed.returncode != 0 and not snapshot["warnings"]:
        err = completed.stderr.decode("utf-8", errors="replace").strip()
        if err:
            snapshot["warnings"].append(err)
    return snapshot
