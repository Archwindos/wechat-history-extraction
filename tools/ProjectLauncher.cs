using System;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;

internal static class ProjectLauncher
{
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int MessageBox(IntPtr owner, string text, string title, uint flags);

    [STAThread]
    private static int Main()
    {
        string folder = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "release");
        string program = Path.Combine(folder, "微信聊天导出.exe");
        try
        {
            if (!File.Exists(program))
                throw new FileNotFoundException("找不到最新版程序。请保留项目中的 release 文件夹。", program);
            Process.Start(new ProcessStartInfo(program) { WorkingDirectory = folder, UseShellExecute = true });
            return 0;
        }
        catch (Exception error)
        {
            MessageBox(IntPtr.Zero, error.Message, "微信聊天导出", 0x10);
            return 1;
        }
    }
}
