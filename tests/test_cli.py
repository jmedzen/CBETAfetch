"""
Unit tests for run.py entry point and CLI commands.
"""

import sys
import subprocess
import os
import re


def test_cli_help():
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cmd = [sys.executable, "run.py", "--help"]
    res = subprocess.run(cmd, cwd=base_dir, capture_output=True, text=True)
    assert res.returncode == 0
    assert "CBETAfetch 2.0" in res.stdout
    assert "--port" in res.stdout
    assert "--self-test" in res.stdout


def test_cli_self_test():
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cmd = [sys.executable, "run.py", "--self-test"]
    res = subprocess.run(cmd, cwd=base_dir, capture_output=True, text=True)
    assert res.returncode == 0
    assert "Running CBETAfetch 2.0 Diagnostics" in res.stdout
    # The DILA connectivity check reports a "warning" (not a failure) when offline,
    # so require all 13 checks to pass or warn, with zero failures.
    m = re.search(r"Results: (\d+)/(\d+) passed, (\d+) warnings, (\d+) failed", res.stdout)
    assert m, res.stdout
    passed, total, warnings, failed = map(int, m.groups())
    assert total == 13
    assert failed == 0
    assert passed + warnings == total


def test_self_test_only_network_check_may_warn():
    from core.diagnostics import SystemDiagnostics
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    report = SystemDiagnostics.run_all_checks(base_dir)
    for check in report.results:
        if check.category == "network":
            assert check.status in ("passed", "warning"), check.message
        else:
            assert check.status == "passed", f"{check.name}: {check.message}"
