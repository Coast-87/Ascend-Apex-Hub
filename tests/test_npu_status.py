"""Synthetic 910B telemetry. No real devices, accounts or network calls."""

import io
import json
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from clients import apex_npu_status as npu

TABLE = """
| NPU  Name      | Health      | Power(W)  Temp(C)     Hugepages-Usage(page) |
| Chip           | Bus-Id      | AICore(%) Memory-Usage(MB) HBM-Usage(MB)    |
| 0    910B4-1   | OK          | N/A       42          0 / 0                  |
| 0              | 0000:01:00.0| 0         0 / 0       128 / 65536            |
| 4    910B3     | OK          | N/A       85          0 / 0                  |
| 0              | 0000:02:00.0| 0         0 / 0       512 / 65536            |
| 6    310P3     | OK          | N/A       20          0 / 0                  |
| 0              | 0000:03:00.0| 5         0 / 0       512 / 65536            |
| 7    910B2     | Alarm       | N/A       98          0 / 0                  |
| 0              | 0000:04:00.0| 0         0 / 0       512 / 65536            |
| NPU    Chip    | Process id  | Process name     | Process memory(MB)       |
| 4      0       | 12345       | private-process  | 456                      |
"""


def test_card_specific_status():
    assert npu.occupancy(TABLE, 0) == ""
    assert npu.occupancy(TABLE, 4) == "占用中（未标注）"
    assert (
        npu.occupancy(TABLE.replace("| 0         0 / 0", "| 12.5      0 / 0"), 0)
        == "占用中（未标注）"
    )
    assert npu.occupancy(TABLE.split("Process id")[0], 0) == "占用未知"
    for missing in (5, 6, 7):
        with pytest.raises(npu.StatusError):
            npu.occupancy(TABLE, missing)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.invalid",
        "https://user@example.invalid",
        "https://example.invalid/path",
        "https://example.invalid?key=v",
        "https://example.invalid:bad",
        "",
    ],
)
def test_refuses_unsafe_destination(url):
    with pytest.raises(npu.StatusError):
        npu.endpoint(url)
    with pytest.raises(npu.StatusError):
        npu.NoRedirect().redirect_request()


@pytest.fixture
def simulation(monkeypatch):
    monkeypatch.setenv("APEX_HUB_URL", "https://synthetic.invalid/")
    monkeypatch.setenv("APEX_HUB_TOKEN", "apx_" + "x" * 43)
    monkeypatch.setenv("APEX_JUDGE_TOKEN", "synthetic-private")
    hardware = Mock(return_value=SimpleNamespace(stdout=TABLE))
    network = Mock()
    network.open.return_value = io.BytesIO(b'{"online":true}')
    monkeypatch.setattr(npu.subprocess, "run", hardware)
    monkeypatch.setattr(npu, "build_opener", lambda handler: network)
    return hardware, network


@pytest.mark.parametrize(
    "args,expected", [([], "占用中（未标注）"), (["--occupant", "甲"], "甲")]
)
def test_once_minimizes_data(simulation, args, expected):
    hardware, network = simulation
    assert npu.main(["--device-id", "4", "--name", "A-4", "--once", *args]) == 0
    hardware.assert_called_once()
    assert hardware.call_args.args == (["npu-smi", "info"],)
    env = hardware.call_args.kwargs["env"]
    assert not any(k.startswith("APEX_") for k in env)
    network.open.assert_called_once()
    req = network.open.call_args.args[0]
    assert req.get_method() == "PUT"
    assert req.full_url == "https://synthetic.invalid/api/v1/dashboard/device"
    assert json.loads(req.data) == {"name": "A-4", "occupant": expected}


def test_failed_poll_never_reports_online(simulation, capsys):
    hardware, network = simulation
    hardware.side_effect = subprocess.TimeoutExpired(
        "npu-smi", 8, output=b"private-process"
    )
    assert npu.main(["--device-id", "0", "--name", "A-0", "--once"]) == 1
    network.open.assert_not_called()
    assert "private-process" not in capsys.readouterr().err
