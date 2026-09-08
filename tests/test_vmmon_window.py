from __future__ import annotations

import json
import os
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(os.name == "nt", "Windows desktop window enumeration")
class VmmonWindowTests(unittest.TestCase):
    def test_only_hidden_unowned_monitor_dialog_is_selected(self):
        scripts = Path(__file__).resolve().parents[1] / "skills/windows-drv-harness/scripts"
        script_path = str(scripts).replace("'", "''")
        command = f"$ErrorActionPreference = 'Stop'; . '{script_path}/powershell-env.ps1'; . '{script_path}/vmmon-window.ps1'\n" + r'''
Add-Type @'
using System;
using System.Runtime.InteropServices;
public static class WindowFixture {
    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    public static extern IntPtr CreateWindowEx(uint exStyle, string windowClass,
        string title, uint style, int x, int y, int width, int height,
        IntPtr parent, IntPtr menu, IntPtr instance, IntPtr parameter);
    [DllImport("user32.dll")]
    public static extern bool DestroyWindow(IntPtr window);
    [DllImport("user32.dll")]
    public static extern bool IsWindowVisible(IntPtr window);
}
'@
$windows = @()
try {
    $title = 'VirtualKD-Redux Virtual Machine Monitor Test'
    $main = [WindowFixture]::CreateWindowEx(0, '#32770', $title, 0, 0, 0, 200, 100, 0, 0, 0, 0)
    $windows += $main
    $unrelated = [WindowFixture]::CreateWindowEx(0, '#32770', 'Unrelated dialog', 0, 0, 0, 200, 100, 0, 0, 0, 0)
    $windows += $unrelated
    $windows += [WindowFixture]::CreateWindowEx(0, 'STATIC', $title, 0, 0, 0, 200, 100, 0, 0, 0, 0)
    $windows += [WindowFixture]::CreateWindowEx(0, '#32770', $title, 0, 0, 0, 200, 100, $unrelated, 0, 0, 0)
    if ($windows -contains [IntPtr]::Zero) { throw 'Failed to create fixture windows.' }
    [pscustomobject]@{
        selected_main = ([HarnessVmmonWindow]::FindMainWindow($PID) -eq $main)
        other_process_absent = ([HarnessVmmonWindow]::FindMainWindow([int]::MaxValue) -eq [IntPtr]::Zero)
        absent_show_false = (-not [HarnessVmmonWindow]::Show([int]::MaxValue))
        visible_count = @($windows | Where-Object { [WindowFixture]::IsWindowVisible($_) }).Count
    } | ConvertTo-Json -Compress
} finally {
    [array]::Reverse($windows)
    foreach ($window in $windows) {
        if ($window -ne [IntPtr]::Zero) { [WindowFixture]::DestroyWindow($window) | Out-Null }
    }
}
'''
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
            capture_output=True, timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        evidence = json.loads(result.stdout)
        self.assertTrue(evidence["selected_main"])
        self.assertTrue(evidence["other_process_absent"])
        self.assertTrue(evidence["absent_show_false"])
        self.assertEqual(evidence["visible_count"], 0)


if __name__ == "__main__":
    unittest.main()
