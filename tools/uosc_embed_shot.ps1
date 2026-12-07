Add-Type -AssemblyName System.Windows.Forms, System.Drawing
Add-Type @"
using System;using System.Runtime.InteropServices;
public class U {
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int x,int y);
  [DllImport("user32.dll")] public static extern bool GetCursorPos(out POINT p);
  public struct POINT{public int X,Y;}
}
"@
$src = $args[0]
$out = $args[1]
$form = New-Object System.Windows.Forms.Form
$form.Text = "uosc embed probe"
$form.Width = 1216; $form.Height = 700
$form.StartPosition = 'Manual'
$form.Left = 120; $form.Top = 120
$form.TopMost = $true
$panel = New-Object System.Windows.Forms.Panel
$panel.Dock = 'Fill'
$panel.BackColor = [System.Drawing.Color]::Black
$form.Controls.Add($panel)
$form.Show()
[System.Windows.Forms.Application]::DoEvents()
Start-Sleep -Milliseconds 300
$hwnd = $panel.Handle.ToInt64()
"panel hwnd=$hwnd"

$mpv = "C:\Users\Jeff\Code\projects\photowall\app\mpv\mpv.exe"
$cfg = "C:\Users\Jeff\Code\projects\photowall\app\mpv\portable_config"
$null = [U]::SetForegroundWindow($form.Handle)
$p = Start-Process -FilePath $mpv -ArgumentList @("--config-dir=$cfg","--force-window=yes","--keep-open=yes","--hwdec=auto-safe","--vo=gpu","--tone-mapping=bt.2390","--hdr-compute-peak=yes","--keepaspect=no","--volume=0","--wid=$hwnd","--",$src) -PassThru

for ($i = 0; $i -lt 30; $i++) { [System.Windows.Forms.Application]::DoEvents(); Start-Sleep -Milliseconds 100 }

$cur = New-Object U+POINT
[U]::GetCursorPos([ref]$cur) | Out-Null
[U]::SetCursorPos(($form.Left + 600), ($form.Top + 320)) | Out-Null
for ($i = 0; $i -lt 25; $i++) { [System.Windows.Forms.Application]::DoEvents(); Start-Sleep -Milliseconds 60 }

$bmp = New-Object System.Drawing.Bitmap(1200, 640)
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.CopyFromScreen($form.Left + 8, $form.Top + 30, 0, 0, (New-Object System.Drawing.Size(1200, 640)))
$bmp.Save($out, [System.Drawing.Imaging.ImageFormat]::Png)
$g.Dispose(); $bmp.Dispose()
"shot=$out"

[U]::SetCursorPos($cur.X, $cur.Y) | Out-Null
Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
$form.Close(); $form.Dispose()
