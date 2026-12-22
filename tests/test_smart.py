"""The agent's drive reader (agent/smart.py), against a stand-in smartctl."""

import subprocess
import sys

import pytest

import smart

NOW = 1_800_000_000.0


def attribute(id, raw, name="x", value=100):
    return {"id": id, "name": name, "value": value, "raw": {"value": raw}}


def sata(*attributes, passed=True):
    return {"device": {"protocol": "ATA", "type": "sat"}, "model_name": "HGST HUS724040ALA640", "serial_number": "PN1",
            "wwn": {"naa": 5, "oui": 3274, "id": 59312345678}, "user_capacity": {"bytes": 4000787030016},
            "temperature": {"current": 52}, "power_on_time": {"hours": 25687}, "smart_status": {"passed": passed},
            "ata_smart_attributes": {"table": list(attributes)}}


NVME = {"device": {"protocol": "NVMe", "type": "nvme"}, "model_name": "SAMSUNG MZVLB1T0HBLR", "serial_number": "S1",
        "nvme_total_capacity": 1024209543168, "smart_status": {"passed": True}, "temperature": {"current": 37},
        "power_on_time": {"hours": 15572},
        "nvme_smart_health_information_log": {"critical_warning": 0, "available_spare": 100,
                                              "available_spare_threshold": 10, "percentage_used": 2, "media_errors": 0}}


def test_a_sata_drive():
    d = smart.parse(sata(attribute(5, 17), attribute(197, 9), attribute(198, 0), attribute(199, 3),
                         attribute(194, 52)), "sdf", NOW)
    assert d["counts"] == {"reallocated": 17, "pending": 9, "uncorrectable": 0, "crc": 3}
    assert (d["name"], d["passed"], d["temp"], d["power_on_hours"]) == ("sdf", True, 52, 25687)
    assert d["wwn"] == "0x5000ccadcf4a924e" and d["capacity"] == 4000787030016


def test_an_nvme_drive():
    d = smart.parse(NVME, "nvme0", NOW)
    assert d["counts"] == {"media_errors": 0, "critical_warning": 0, "spare": 100, "spare_min": 10, "wear": 2}
    assert d["capacity"] == 1024209543168 and d["wwn"] == ""


def test_wear_comes_from_named_attributes_only():
    assert smart.parse(sata(attribute(231, 0, "SSD_Life_Left", 94)), "sda", NOW)["counts"] == {"wear": 6}
    assert smart.parse(sata(attribute(231, 40, "Temperature_Celsius", 60)), "sda", NOW)["counts"] == {}


def test_packed_raw_values_are_not_counts():
    assert smart.parse(sata(attribute(5, 4295032833)), "sda", NOW)["counts"] == {}


def test_no_smart_data_is_no_drive():
    assert smart.parse({"device": {"protocol": "SCSI"}, "model_name": "USB Stick"}, "sdc", NOW) is None
    assert smart.parse({}, "sdc", NOW) is None


@pytest.fixture
def tool(monkeypatch):
    """smartctl, answering from `answers`: path -> (exit status, JSON) or an exception."""
    answers, calls = {}, []

    def run(command, timeout):
        calls.append(command)
        if "--scan" in command:
            return 0, {"devices": [{"name": p, "type": "nvme" if "nvme" in p else "scsi"} for p in answers]}
        result = answers[command[-1]]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(smart, "_run", run)
    monkeypatch.setattr(smart, "_type_hint", lambda path: "sat")
    monkeypatch.setattr(smart.shutil, "which", lambda *a, **k: "/usr/sbin/smartctl")
    monkeypatch.setattr(smart.platform, "system", lambda: "Linux")
    monkeypatch.setattr(smart.os, "geteuid", lambda: 0, raising=False)
    tool.answers, tool.calls = answers, calls
    return tool


def test_a_sleeping_drive_is_not_woken_and_keeps_its_last_result(tool):
    tool.answers["/dev/sda"] = (0, sata(attribute(5, 1)))
    health = smart.DriveHealth(enabled=True, hours=6)
    health.collect()
    assert tool.calls[-1][-5:] == ["-d", "sat", "-n", "standby,3", "/dev/sda"]
    before = health.report()["drives"]
    tool.answers["/dev/sda"] = (3, {})
    health.collect()
    assert health.report()["drives"] == before and health.check["asleep"] == ["sda"] and not health.check["error"]


def test_bits_about_the_drive_are_not_errors(tool):
    tool.answers["/dev/sda"] = (8 | 64, sata(attribute(5, 1), passed=False))
    health = smart.DriveHealth(enabled=True)
    health.collect()
    assert health.drives[0]["passed"] is False and health.check["error"] == ""


def test_one_drive_that_hangs_does_not_hide_the_others(tool):
    tool.answers.update({"/dev/sda": subprocess.TimeoutExpired("smartctl", 60), "/dev/nvme0": (0, NVME),
                         "/dev/sdb": (2, {"smartctl": {"messages": [{"string": "open failed"}]}}), "/dev/sdc": (1, {})})
    health = smart.DriveHealth(enabled=True)
    health.collect()
    assert [d["name"] for d in health.drives] == ["nvme0"]
    assert health.check["error"] == "sda did not answer within 60 seconds; sdb could not be read: open failed"


def test_not_root_and_not_installed_say_so(tool, monkeypatch):
    tool.answers["/dev/sda"] = (2, {})
    monkeypatch.setattr(smart.os, "geteuid", lambda: 1000, raising=False)
    health = smart.DriveHealth(enabled=True)
    health.collect()
    assert "run as root" in health.check["error"]
    monkeypatch.setattr(smart.shutil, "which", lambda *a, **k: None)
    health.collect()
    assert "not installed" in health.check["error"]
    health.collect(is_vm=True)
    assert health.check is None


def test_off_and_the_interval(tool, monkeypatch):
    assert smart.DriveHealth(enabled=False).report() == {"drives": None, "drive_check": {"off": True}}
    monkeypatch.setenv("WYRMWATCH_SMART", "off")
    assert not smart._enabled()
    for value, hours in (("4", 4), ("0", 1), ("nonsense", 6)):
        monkeypatch.setenv("WYRMWATCH_SMART_HOURS", value)
        assert smart._hours() == hours

    started = []
    monkeypatch.setattr(smart.platform, "system", lambda: "Linux")
    monkeypatch.setattr(smart.threading, "Thread", lambda **k: type("T", (), {"start": lambda s: started.append(1)})())
    health = smart.DriveHealth(enabled=True, hours=6)
    for at in (NOW, NOW + 5, NOW + 6 * 3600 - 1, NOW + 6 * 3600):
        health.maybe_start(at)
        health.running = False
    assert len(started) == 2


def test_the_type_hint_reads_sysfs(tmp_path):
    (tmp_path / "sda" / "device").mkdir(parents=True)
    (tmp_path / "sda" / "device" / "vendor").write_text("ATA     \n")
    hint = smart.__dict__["_type_hint"]
    assert hint("/dev/sda", str(tmp_path)) == "sat" and hint("/dev/sdb", str(tmp_path)) is None


def test_the_real_runner_reads_json_whatever_the_exit_status():
    code = "import json, sys; print(json.dumps({'a': 1})); sys.exit(72)"
    assert smart._run([sys.executable, "-c", code], 30) == (72, {"a": 1})


@pytest.fixture
def windows(tool, monkeypatch, tmp_path):
    """The same smartctl where Windows's installer puts it, with the types its scan gives."""
    program = tmp_path / "smartmontools" / "bin" / "smartctl.exe"
    program.parent.mkdir(parents=True)
    program.write_text("")
    monkeypatch.setattr(smart.platform, "system", lambda: "Windows")
    for variable in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    monkeypatch.setattr(smart, "_privileged", lambda: True)
    answer, types = smart._run, {}

    def run(command, timeout):
        if "--scan" in command:
            return 0, {"devices": [{"name": p, "type": types.get(p, "ata")} for p in tool.answers]}
        return answer(command, timeout)
    monkeypatch.setattr(smart, "_run", run)
    tool.types, tool.program = types, program
    return tool


def test_windows_drives(windows):
    windows.answers.update({"/dev/sda": (0, sata(attribute(5, 1))), "/dev/sdb": (0, NVME), "/dev/sdc": (3, {}),
                            "/dev/sdd": (0, sata(attribute(5, 0))), "/dev/csmi0,1": (0, sata(attribute(5, 0)))})
    windows.types.update({"/dev/sdb": "nvme", "/dev/sdd": "scsi"})
    health = smart.DriveHealth(enabled=True)
    health.collect()
    assert [d["name"] for d in health.drives] == ["Disk 0", "Disk 1", "Disk 3", "csmi0,1"]
    assert health.check["asleep"] == ["Disk 2"] and not health.check["error"]
    # The type comes from the scan, so nothing is asked of a sleeping drive to work it out.
    asked = {c[-1]: c[1:-1] for c in windows.calls}
    assert asked["/dev/sda"] == ["--json", "-a", "-d", "ata", "-n", "standby,3"]
    assert asked["/dev/sdb"] == ["--json", "-a", "-d", "nvme"]
    assert asked["/dev/sdd"] == ["--json", "-a", "-n", "standby,3"]
    assert all(c[0] == str(windows.program) for c in windows.calls)


def test_windows_disk_numbers(windows):
    assert [smart._drive_name(f"/dev/{n}") for n in ("sda", "sdz", "sdaa", "pd12", "csmi0,0")] == [
        "Disk 0", "Disk 25", "Disk 26", "Disk 12", "csmi0,0"]


def test_windows_without_smartctl_or_an_administrator(windows, monkeypatch):
    windows.answers["/dev/sda"] = (2, {})
    monkeypatch.setattr(smart, "_privileged", lambda: False)
    health = smart.DriveHealth(enabled=True)
    health.collect()
    assert health.check["error"] == "smartctl needs the agent to run as an administrator"
    windows.program.unlink()       # one in the PATH or the current folder is not used
    health.collect()
    assert "not installed" in health.check["error"]


def test_both_systems_check_and_others_do_not(monkeypatch):
    started = []
    monkeypatch.setattr(smart.threading, "Thread", lambda **k: type("T", (), {"start": lambda s: started.append(1)})())
    for system, count in (("Darwin", 0), ("Linux", 1), ("Windows", 2)):
        monkeypatch.setattr(smart.platform, "system", lambda: system)
        smart.DriveHealth(enabled=True).maybe_start(NOW)
        assert len(started) == count
