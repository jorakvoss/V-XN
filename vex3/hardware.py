"""Read-only local hardware detection and live telemetry collector for Linux / Raspberry Pi 5.

Designed for Raspberry Pi 5 (4GB RAM, Debian 13) while gracefully auto-detecting
hardware specifications and accurately reporting unavailable sensors on any Linux host.

Strictly read-only:
- Does NOT modify host OS settings, GPIO, or system files.
- Does NOT open serial ports (ESP32 motion is owned solely by vex2/vex2.py).
- Does NOT connect to Home Assistant or external network services.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any


_THROTTLE_BITS = {
    0x1: "undervoltage_now",
    0x2: "arm_freq_capped_now",
    0x4: "throttled_now",
    0x8: "soft_temp_limit_now",
    0x10000: "undervoltage_occurred",
    0x20000: "arm_freq_capped_occurred",
    0x40000: "throttled_occurred",
    0x80000: "soft_temp_limit_occurred",
}


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="ignore").replace("\x00", "").strip()
    except OSError:
        return None


def _parse_meminfo() -> dict[str, int]:
    """Return /proc/meminfo values in KiB."""
    values: dict[str, int] = {}
    text = _read_text(Path("/proc/meminfo"))
    if not text:
        return values
    for line in text.splitlines():
        parts = line.split(":")
        if len(parts) != 2:
            continue
        key = parts[0].strip()
        num_parts = parts[1].strip().split()
        if not num_parts:
            continue
        try:
            values[key] = int(num_parts[0])
        except ValueError:
            continue
    return values


def _detect_os_name() -> str:
    text = _read_text(Path("/etc/os-release"))
    if text:
        for line in text.splitlines():
            if line.startswith("PRETTY_NAME="):
                return line.split("=", 1)[1].strip().strip('"')
    return f"{platform.system()} {platform.release()}"


def _detect_device_model() -> str:
    dt_model = _read_text(Path("/proc/device-tree/model"))
    if dt_model:
        return dt_model

    dmi_name = _read_text(Path("/sys/devices/virtual/dmi/id/product_name"))
    if dmi_name and dmi_name.lower() not in ("default string", "to be filled by o.e.m.", "none"):
        return dmi_name

    cpuinfo = _read_text(Path("/proc/cpuinfo"))
    if cpuinfo:
        for prefix in ("Model", "Hardware", "model name"):
            for line in cpuinfo.splitlines():
                if line.startswith(prefix) and ":" in line:
                    val = line.split(":", 1)[1].strip()
                    if val:
                        return val

    return f"{platform.system()} ({platform.machine()})"


def _detect_max_freq_ghz() -> float | None:
    raw = _read_text(Path("/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq"))
    if raw:
        try:
            return round(int(raw) / 1_000_000.0, 2)
        except ValueError:
            pass
    return None


def detect_hardware_specs() -> dict[str, Any]:
    """Auto-detect static host hardware specifications (read-only)."""
    model = _detect_device_model()
    os_name = _detect_os_name()
    arch = platform.machine() or "unknown"
    cpu_count = os.cpu_count() or 1
    max_freq_ghz = _detect_max_freq_ghz()

    meminfo = _parse_meminfo()
    ram_total_gb = (
        round(meminfo["MemTotal"] / (1024 * 1024), 2)
        if "MemTotal" in meminfo and meminfo["MemTotal"] > 0
        else None
    )

    storage_total_gb: float | None = None
    try:
        usage = shutil.disk_usage("/")
        storage_total_gb = round(usage.total / (1024 ** 3), 1)
    except OSError:
        storage_total_gb = None

    is_raspberry_pi = "raspberry pi" in model.lower()
    ram_tag = f"{ram_total_gb:.0f}GB" if ram_total_gb is not None else "?GB"
    if is_raspberry_pi:
        short_model = "RPI5" if "pi 5" in model.lower() else "RPI"
        short_tag = f"{short_model}-{ram_tag} // {cpu_count}C"
    else:
        short_tag = f"{arch.upper()}-{ram_tag} // {cpu_count}C"

    return {
        "model": model,
        "os": os_name,
        "arch": arch,
        "cpu_cores": cpu_count,
        "cpu_max_freq_ghz": max_freq_ghz,
        "ram_total_gb": ram_total_gb,
        "storage_total_gb": storage_total_gb,
        "is_raspberry_pi": is_raspberry_pi,
        "short_tag": short_tag,
    }


class LiveHardwareReader:
    """Stateful read-only live telemetry sampler for Linux / Raspberry Pi 5."""

    def __init__(self) -> None:
        self.specs = detect_hardware_specs()
        self._prev_cpu_totals: dict[str, tuple[int, int]] = {}
        self._prev_disk_rw: tuple[int, int] | None = None
        self._vcgencmd_path: str | None = shutil.which("vcgencmd")
        self._last_vcgencmd_check = 0.0
        self._cached_undervoltage: dict[str, Any] | None = None

        self._read_proc_stat()
        self._read_disk_sectors()

    def _read_proc_stat(self) -> dict[str, tuple[int, int]]:
        result: dict[str, tuple[int, int]] = {}
        text = _read_text(Path("/proc/stat"))
        if not text:
            return result
        for line in text.splitlines():
            if not line.startswith("cpu"):
                continue
            parts = line.split()
            name = parts[0]
            if name != "cpu" and not name[3:].isdigit():
                continue
            try:
                nums = [int(x) for x in parts[1:]]
            except ValueError:
                continue
            if len(nums) < 4:
                continue
            idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
            total = sum(nums)
            result[name] = (idle, total)
        return result

    def read_cpu(self) -> dict[str, Any]:
        current = self._read_proc_stat()
        if not current or "cpu" not in current:
            freq_ghz = self._read_cpu_freq_ghz()
            return {
                "available": False,
                "data_state": "UNAVAILABLE",
                "percent": None,
                "cores": [],
                "core_count": self.specs["cpu_cores"],
                "freq_ghz": freq_ghz,
                "freq_available": freq_ghz is not None,
            }

        def calc_pct(key: str) -> float:
            cur_idle, cur_total = current[key]
            prev = self._prev_cpu_totals.get(key)
            if not prev:
                return 0.0
            d_idle = cur_idle - prev[0]
            d_total = cur_total - prev[1]
            if d_total <= 0:
                return 0.0
            busy = max(0.0, min(100.0, ((d_total - d_idle) / d_total) * 100.0))
            return round(busy, 1)

        overall = calc_pct("cpu")
        core_keys = sorted(
            (k for k in current if k != "cpu"),
            key=lambda k: int(k[3:]),
        )
        cores = [calc_pct(k) for k in core_keys]
        self._prev_cpu_totals = current

        freq_ghz = self._read_cpu_freq_ghz()
        return {
            "available": True,
            "data_state": "LIVE",
            "percent": overall,
            "cores": cores,
            "core_count": len(cores) or self.specs["cpu_cores"],
            "freq_ghz": freq_ghz,
            "freq_available": freq_ghz is not None,
        }

    def _read_cpu_freq_ghz(self) -> float | None:
        for rel in (
            "/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq",
            "/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_cur_freq",
        ):
            raw = _read_text(Path(rel))
            if raw:
                try:
                    khz = int(raw)
                    if khz > 0:
                        return round(khz / 1_000_000.0, 2)
                except ValueError:
                    pass

        cpuinfo = _read_text(Path("/proc/cpuinfo"))
        if cpuinfo:
            mhz_vals = []
            for line in cpuinfo.splitlines():
                if line.lower().startswith("cpu mhz") and ":" in line:
                    try:
                        mhz_vals.append(float(line.split(":", 1)[1].strip()))
                    except ValueError:
                        pass
            if mhz_vals:
                return round((sum(mhz_vals) / len(mhz_vals)) / 1000.0, 2)
        return None

    def read_ram(self) -> dict[str, Any]:
        mem = _parse_meminfo()
        total_kib = mem.get("MemTotal")
        if not total_kib or total_kib <= 0:
            return {
                "available": False,
                "data_state": "UNAVAILABLE",
                "percent": None,
                "used_gb": None,
                "total_gb": None,
            }

        if "MemAvailable" in mem:
            avail_kib = mem["MemAvailable"]
        else:
            avail_kib = mem.get("MemFree", 0) + mem.get("Buffers", 0) + mem.get("Cached", 0)

        used_kib = max(0, total_kib - avail_kib)
        total_gb = round(total_kib / (1024 * 1024), 2)
        used_gb = round(used_kib / (1024 * 1024), 2)
        pct = round((used_kib / total_kib) * 100.0, 1)
        return {
            "available": True,
            "data_state": "LIVE",
            "percent": pct,
            "used_gb": used_gb,
            "total_gb": total_gb,
        }

    def _read_disk_sectors(self) -> tuple[int, int] | None:
        text = _read_text(Path("/proc/diskstats"))
        if not text:
            return None
        reads = 0
        writes = 0
        found = False
        for line in text.splitlines():
            parts = line.split()
            if len(parts) < 10:
                continue
            dev = parts[2]
            if dev.startswith(("loop", "ram", "dm-")):
                continue
            try:
                reads += int(parts[5])
                writes += int(parts[9])
                found = True
            except ValueError:
                continue
        return (reads, writes) if found else None

    def read_storage(self) -> dict[str, Any]:
        io_state = "N/A"
        cur_rw = self._read_disk_sectors()
        if cur_rw is not None:
            if self._prev_disk_rw is not None:
                d_read = cur_rw[0] - self._prev_disk_rw[0]
                d_write = cur_rw[1] - self._prev_disk_rw[1]
                if d_write > 0 and d_read > 0:
                    io_state = "R/W"
                elif d_write > 0:
                    io_state = "WRITE"
                elif d_read > 0:
                    io_state = "READ"
                else:
                    io_state = "IDLE"
            else:
                io_state = "IDLE"
            self._prev_disk_rw = cur_rw

        try:
            usage = shutil.disk_usage("/")
            total_gb = round(usage.total / (1024 ** 3), 1)
            used_gb = round(usage.used / (1024 ** 3), 1)
            pct = round((usage.used / usage.total) * 100.0, 1) if usage.total > 0 else 0.0
            return {
                "available": True,
                "data_state": "LIVE",
                "percent": pct,
                "used_gb": used_gb,
                "total_gb": total_gb,
                "io_activity": io_state,
            }
        except OSError:
            return {
                "available": False,
                "data_state": "UNAVAILABLE",
                "percent": None,
                "used_gb": None,
                "total_gb": None,
                "io_activity": "UNAVAILABLE",
            }

    def read_temperature(self) -> dict[str, Any]:
        celsius: float | None = None
        source = "none"

        thermal_root = Path("/sys/class/thermal")
        candidates: list[tuple[int, float, str]] = []
        if thermal_root.is_dir():
            for zone in sorted(thermal_root.glob("thermal_zone*")):
                raw_temp = _read_text(zone / "temp")
                if not raw_temp:
                    continue
                try:
                    val_c = int(raw_temp) / 1000.0
                except ValueError:
                    continue
                if not (-20.0 <= val_c <= 130.0):
                    continue
                ztype = (_read_text(zone / "type") or zone.name).lower()
                priority = 10
                if "cpu" in ztype or "soc" in ztype:
                    priority = 0
                elif "x86_pkg" in ztype or "coretemp" in ztype or "k10temp" in ztype:
                    priority = 1
                elif "acpitz" in ztype:
                    priority = 5
                candidates.append((priority, val_c, ztype))

        if not candidates:
            hwmon_root = Path("/sys/class/hwmon")
            if hwmon_root.is_dir():
                for hw in sorted(hwmon_root.glob("hwmon*")):
                    name = (_read_text(hw / "name") or hw.name).lower()
                    for tfile in sorted(hw.glob("temp*_input")):
                        raw = _read_text(tfile)
                        if not raw:
                            continue
                        try:
                            val_c = int(raw) / 1000.0
                        except ValueError:
                            continue
                        if not (-20.0 <= val_c <= 130.0):
                            continue
                        priority = 0 if any(k in name for k in ("cpu", "coretemp", "k10temp", "rp1")) else 5
                        candidates.append((priority, val_c, name))

        if candidates:
            candidates.sort(key=lambda item: item[0])
            _, best_c, source = candidates[0]
            celsius = round(best_c, 1)

        if celsius is None:
            return {
                "available": False,
                "data_state": "UNAVAILABLE",
                "celsius": None,
                "throttle_c": 80.0,
                "status": "UNAVAILABLE",
                "source": "none",
            }

        if celsius >= 75.0:
            status = "CRITICAL"
        elif celsius >= 62.0:
            status = "WARM"
        else:
            status = "NOMINAL"

        return {
            "available": True,
            "data_state": "LIVE",
            "celsius": celsius,
            "throttle_c": 80.0,
            "status": status,
            "source": source,
        }

    def read_cooling(self) -> dict[str, Any]:
        rpm: int | None = None
        duty_pct: int | None = None
        source = "none"

        hwmon_root = Path("/sys/class/hwmon")
        if hwmon_root.is_dir():
            for hw in sorted(hwmon_root.glob("hwmon*")):
                name = (_read_text(hw / "name") or hw.name).lower()
                fan_files = sorted(hw.glob("fan*_input"))
                for ff in fan_files:
                    raw = _read_text(ff)
                    if raw is None:
                        continue
                    try:
                        val = int(raw)
                        if val >= 0:
                            rpm = val
                            source = name
                            break
                    except ValueError:
                        continue

                if duty_pct is None and ("fan" in name or "cool" in name or fan_files):
                    pwm_raw = _read_text(hw / "pwm1")
                    if pwm_raw is not None:
                        try:
                            pwm_val = int(pwm_raw)
                            if 0 <= pwm_val <= 255:
                                duty_pct = int(round((pwm_val / 255.0) * 100.0))
                                if source == "none":
                                    source = name
                        except ValueError:
                            pass

                if rpm is not None:
                    break

        thermal_root = Path("/sys/class/thermal")
        if thermal_root.is_dir():
            for cdev in sorted(thermal_root.glob("cooling_device*")):
                ctype = (_read_text(cdev / "type") or "").lower()
                if "fan" not in ctype:
                    continue
                cur_raw = _read_text(cdev / "cur_state")
                max_raw = _read_text(cdev / "max_state")
                if cur_raw is not None and max_raw is not None:
                    try:
                        cur_s = int(cur_raw)
                        max_s = int(max_raw)
                        if max_s > 0 and duty_pct is None:
                            duty_pct = int(round((cur_s / max_s) * 100.0))
                            if source == "none":
                                source = ctype
                    except ValueError:
                        pass

        available = (rpm is not None) or (duty_pct is not None)
        if not available:
            return {
                "available": False,
                "data_state": "UNAVAILABLE",
                "rpm": None,
                "rpm_available": False,
                "duty_percent": None,
                "status": "UNAVAILABLE",
                "source": "none",
            }

        if (rpm is not None and rpm == 0) or (rpm is None and duty_pct == 0):
            status = "IDLE"
        elif duty_pct is not None and duty_pct >= 85:
            status = "MAX"
        else:
            status = "ACTIVE"

        return {
            "available": True,
            "data_state": "LIVE",
            "rpm": rpm,
            "rpm_available": rpm is not None,
            "duty_percent": duty_pct,
            "status": status,
            "source": source,
        }

    def _parse_throttled_mask(self, mask: int, source: str) -> dict[str, Any]:
        flags = {name: bool(mask & bit) for bit, name in _THROTTLE_BITS.items()}
        if flags["undervoltage_now"]:
            status = "UNDERVOLTAGE"
            detail = "5V rail undervoltage detected now"
        elif flags["throttled_now"] or flags["arm_freq_capped_now"] or flags["soft_temp_limit_now"]:
            status = "THROTTLED"
            detail = "CPU frequency or thermal throttling active"
        elif flags["undervoltage_occurred"] or flags["throttled_occurred"]:
            status = "HISTORY"
            detail = "Past undervoltage/throttle event since boot"
        else:
            status = "OK"
            detail = "5V rail nominal; no throttling"

        return {
            "available": True,
            "data_state": "LIVE",
            "status": status,
            "undervoltage_now": flags["undervoltage_now"],
            "undervoltage_occurred": flags["undervoltage_occurred"],
            "throttled_now": flags["throttled_now"],
            "throttled_occurred": flags["throttled_occurred"],
            "raw_hex": hex(mask),
            "detail": detail,
            "source": source,
        }

    def read_undervoltage(self) -> dict[str, Any]:
        for sysfs_path in (
            Path("/sys/devices/platform/soc/soc:firmware/get_throttled"),
            Path("/sys/firmware/devicetree/base/soc/firmware/get_throttled"),
        ):
            raw = _read_text(sysfs_path)
            if raw:
                try:
                    return self._parse_throttled_mask(int(raw, 16), "sysfs-firmware")
                except ValueError:
                    pass

        now = time.monotonic()
        if self._vcgencmd_path:
            if self._cached_undervoltage is not None and (now - self._last_vcgencmd_check) < 2.5:
                return self._cached_undervoltage
            self._last_vcgencmd_check = now
            try:
                proc = subprocess.run(
                    [self._vcgencmd_path, "get_throttled"],
                    capture_output=True,
                    text=True,
                    timeout=0.5,
                    check=False,
                )
                if proc.returncode == 0 and "throttled=" in proc.stdout:
                    hex_str = proc.stdout.strip().split("throttled=", 1)[1].strip()
                    result = self._parse_throttled_mask(int(hex_str, 16), "vcgencmd")
                    self._cached_undervoltage = result
                    return result
            except (OSError, subprocess.SubprocessError, ValueError):
                pass

        hwmon_root = Path("/sys/class/hwmon")
        if hwmon_root.is_dir():
            for hw in sorted(hwmon_root.glob("hwmon*")):
                name = (_read_text(hw / "name") or "").lower()
                if "rpi_volt" not in name:
                    continue
                alarm = _read_text(hw / "in0_lcrit_alarm")
                if alarm in ("0", "1"):
                    uv_now = alarm == "1"
                    return {
                        "available": True,
                        "data_state": "LIVE",
                        "status": "UNDERVOLTAGE" if uv_now else "OK",
                        "undervoltage_now": uv_now,
                        "undervoltage_occurred": None,
                        "throttled_now": None,
                        "throttled_occurred": None,
                        "raw_hex": None,
                        "detail": "5V rail undervoltage alarm active" if uv_now else "rpi_volt sensor nominal",
                        "source": "rpi_volt",
                    }

        return {
            "available": False,
            "data_state": "UNAVAILABLE",
            "status": "UNAVAILABLE",
            "undervoltage_now": None,
            "undervoltage_occurred": None,
            "throttled_now": None,
            "throttled_occurred": None,
            "raw_hex": None,
            "detail": "Undervoltage sensor unavailable on host",
            "source": "none",
        }

    def read_uptime(self) -> dict[str, Any]:
        raw = _read_text(Path("/proc/uptime"))
        if not raw:
            return {
                "available": False,
                "data_state": "UNAVAILABLE",
                "total_seconds": None,
                "formatted": "UNAVAILABLE",
                "compact": "N/A",
            }
        try:
            total_seconds = int(float(raw.split()[0]))
        except (ValueError, IndexError):
            return {
                "available": False,
                "data_state": "UNAVAILABLE",
                "total_seconds": None,
                "formatted": "UNAVAILABLE",
                "compact": "N/A",
            }
        days, rem = divmod(total_seconds, 86400)
        hours, rem = divmod(rem, 3600)
        minutes, seconds = divmod(rem, 60)
        return {
            "available": True,
            "data_state": "LIVE",
            "total_seconds": total_seconds,
            "formatted": f"{days:02d}d {hours:02d}h {minutes:02d}m {seconds:02d}s",
            "compact": f"{days}d {hours:02d}:{minutes:02d}:{seconds:02d}",
        }

    def sample(self) -> dict[str, Any]:
        return {
            "specs": self.specs,
            "cpu": self.read_cpu(),
            "ram": self.read_ram(),
            "storage": self.read_storage(),
            "temperature": self.read_temperature(),
            "cooling": self.read_cooling(),
            "undervoltage": self.read_undervoltage(),
            "uptime": self.read_uptime(),
        }
