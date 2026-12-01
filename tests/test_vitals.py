import pytest
from core.vitals import get_host_vitals

def test_get_host_vitals_structure():
    vitals = get_host_vitals()
    assert isinstance(vitals, dict)
    
    # Hostname check
    assert "hostname" in vitals
    assert isinstance(vitals["hostname"], str)
    assert len(vitals["hostname"]) > 0

    # CPU load check
    assert "cpu_load" in vitals
    assert isinstance(vitals["cpu_load"], dict)
    assert "1m" in vitals["cpu_load"]
    assert "5m" in vitals["cpu_load"]
    assert "15m" in vitals["cpu_load"]
    assert isinstance(vitals["cpu_load"]["1m"], float)

    # RAM check
    assert "ram" in vitals
    ram = vitals["ram"]
    assert isinstance(ram, dict)
    assert ram["total_mb"] > 0
    assert ram["used_mb"] >= 0
    assert ram["free_mb"] >= 0
    assert 0.0 <= ram["used_pct"] <= 100.0

    # Disk check
    assert "disk" in vitals
    disk = vitals["disk"]
    assert isinstance(disk, dict)
    assert disk["total_gb"] > 0
    assert disk["used_gb"] >= 0
    assert disk["free_gb"] >= 0
    assert 0.0 <= disk["used_pct"] <= 100.0


def test_linux_ext4_root_reserve_disk_matches_df(monkeypatch):
    from core import platforms

    class _FakeLinuxBackend:
        def vitals(self):
            return {
                "hostname": "linux-box",
                "os": "Linux",
                "cpu_load": {"1m": 0.1, "5m": 0.2, "15m": 0.3},
                "ram": {"total_mb": 16000.0, "used_mb": 4000.0, "free_mb": 12000.0, "used_pct": 25.0},
                # Mimics shutil.disk_usage("/") on ext4 with 5% root reserve
                "disk": {"total_gb": 970.0, "used_gb": 6.9, "free_gb": 911.8, "used_pct": 0.7},
            }

    monkeypatch.setattr(platforms, "backend", lambda: _FakeLinuxBackend())
    vitals = get_host_vitals()
    disk = vitals["disk"]
    assert disk["total_gb"] == 970.0
    assert disk["free_gb"] == 911.8
    assert disk["used_gb"] == 58.2
    assert disk["used_pct"] == 6.0
    assert round(disk["used_gb"] + disk["free_gb"], 1) == disk["total_gb"]
    assert disk["mount"] == "/"


def test_windows_disk_rounding_and_mount(monkeypatch):
    from core import platforms

    class _FakeWinBackend:
        def vitals(self):
            return {
                "hostname": "win-box",
                "os": "Windows",
                "cpu_load": {"1m": 5.0, "5m": 5.0, "15m": 5.0},
                "ram": {"total_mb": 32000.0, "used_mb": 12000.0, "free_mb": 20000.0, "used_pct": 37.5},
                "disk": {"total_gb": 476.34, "used_gb": 312.11, "free_gb": 164.23, "used_pct": 65.5},
            }

    monkeypatch.setattr(platforms, "backend", lambda: _FakeWinBackend())
    vitals = get_host_vitals()
    disk = vitals["disk"]
    assert disk["total_gb"] == 476.3
    assert disk["free_gb"] == 164.2
    assert disk["used_gb"] == 312.1
    assert disk["used_pct"] == 65.5
    assert disk["mount"] == "C:\\"
