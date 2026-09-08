if (-not ('HarnessVmmonWindow' -as [type])) {
  Add-Type @'
using System;
using System.Runtime.InteropServices;
using System.Text;

public static class HarnessVmmonWindow {
    private delegate bool WindowCallback(IntPtr window, IntPtr parameter);

    [DllImport("user32.dll")]
    private static extern bool EnumWindows(WindowCallback callback, IntPtr parameter);
    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr window, out uint processId);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int GetWindowText(IntPtr window, StringBuilder text, int capacity);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int GetClassName(IntPtr window, StringBuilder text, int capacity);
    [DllImport("user32.dll")]
    private static extern IntPtr GetWindow(IntPtr window, uint command);
    [DllImport("user32.dll")]
    private static extern bool IsWindowVisible(IntPtr window);
    [DllImport("user32.dll")]
    private static extern bool IsIconic(IntPtr window);
    [DllImport("user32.dll")]
    private static extern bool ShowWindowAsync(IntPtr window, int command);

    public static IntPtr FindMainWindow(int processId) {
        IntPtr result = IntPtr.Zero;
        EnumWindows(delegate(IntPtr window, IntPtr parameter) {
            uint ownerProcess;
            GetWindowThreadProcessId(window, out ownerProcess);
            if (ownerProcess != processId || GetWindow(window, 4) != IntPtr.Zero) return true;
            var title = new StringBuilder(512);
            var windowClass = new StringBuilder(256);
            GetWindowText(window, title, title.Capacity);
            GetClassName(window, windowClass, windowClass.Capacity);
            // MainWindowHandle omits hidden windows. Exclude vmmon's tooltips,
            // combo popups and IME windows instead of showing every HWND.
            if (windowClass.ToString() != "#32770" ||
                title.ToString().IndexOf("Virtual Machine Monitor", StringComparison.OrdinalIgnoreCase) < 0)
                return true;
            result = window;
            return false;
        }, IntPtr.Zero);
        return result;
    }

    public static bool Show(int processId) {
        IntPtr window = FindMainWindow(processId);
        if (window == IntPtr.Zero) return false;
        if (IsIconic(window)) ShowWindowAsync(window, 9);
        else if (!IsWindowVisible(window)) ShowWindowAsync(window, 5);
        return IsWindowVisible(window) && !IsIconic(window);
    }
}
'@
}

function Show-VmmonWindow {
  param([int]$ProcessId)
  $deadline = [DateTime]::UtcNow.AddSeconds(3)
  do {
    if ([HarnessVmmonWindow]::Show($ProcessId)) { return $true }
    Start-Sleep -Milliseconds 100
  } while ([DateTime]::UtcNow -lt $deadline)
  return $false
}
