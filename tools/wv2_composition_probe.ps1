# 组合面验证（Windows PowerShell 5.1 / .NET Framework WPF）
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName PresentationFramework, PresentationCore, WindowsBase, System.Drawing

$lib = 'C:\Users\Jeff\Code\projects\photowall\build\wv2probe\lib\net462'
Add-Type -Path (Join-Path $lib 'Microsoft.Web.WebView2.Core.dll')
Add-Type -Path (Join-Path $lib 'Microsoft.Web.WebView2.Wpf.dll')

$out = 'C:\Users\Jeff\Code\projects\photowall\build\wv2probe\composition.png'

$xaml = @'
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
        xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml"
        xmlns:wv2="clr-namespace:Microsoft.Web.WebView2.Wpf;assembly=Microsoft.Web.WebView2.Wpf"
        Title="composition probe" Width="1100" Height="660"
        WindowStartupLocation="Manual" Left="140" Top="120" Topmost="True">
  <Grid>
    <Rectangle>
      <Rectangle.Fill>
        <LinearGradientBrush StartPoint="0,0" EndPoint="1,1">
          <GradientStop Color="#FF0B3D2E" Offset="0"/>
          <GradientStop Color="#FF1B6B4A" Offset="0.5"/>
          <GradientStop Color="#FF093028" Offset="1"/>
        </LinearGradientBrush>
      </Rectangle.Fill>
    </Rectangle>
    <wv2:WebView2CompositionControl x:Name="web" DefaultBackgroundColor="Transparent"/>
    <Border x:Name="bar" Height="56" VerticalAlignment="Bottom"
            Background="#E62B2B2B" BorderBrush="#FF4CC2FF" BorderThickness="0,1,0,0">
      <Border.RenderTransform>
        <TranslateTransform x:Name="barShift" Y="0"/>
      </Border.RenderTransform>
      <StackPanel Orientation="Horizontal" VerticalAlignment="Center" Margin="14,0">
        <TextBlock Text="WPF 覆盖层" Foreground="#FFF0F0F0" FontSize="15" VerticalAlignment="Center"/>
        <TextBlock Text="  ← 这一条是 WPF 画的，不是网页里的" Foreground="#FF4CC2FF"
                   FontSize="13" VerticalAlignment="Center" Margin="8,0,0,0"/>
      </StackPanel>
    </Border>
  </Grid>
</Window>
'@

$win = [Windows.Markup.XamlReader]::Parse($xaml)
$web = $win.FindName('web')
$bar = $win.FindName('bar')
$shift = $win.FindName('barShift')

$html = @'
<!doctype html><html><head><meta charset="utf-8"><style>
html,body{margin:0;height:100%;background:transparent;color:#fff;
  font:14px/1.5 "Segoe UI","Microsoft YaHei UI",sans-serif}
.pic{position:absolute;inset:0;
  background:
    radial-gradient(circle at 30% 30%, #4cc2ff55, transparent 60%),
    repeating-linear-gradient(45deg,#ffffff10 0 12px,#ffffff00 12px 24px)}
h1{position:absolute;left:32px;top:110px;font-size:40px;margin:0;opacity:.92}
p{position:absolute;left:34px;top:170px;opacity:.78;max-width:660px}
.badge{position:absolute;right:24px;top:24px;background:#4cc2ff;color:#06202c;
  padding:6px 12px;border-radius:99px;font-weight:600}
</style></head><body>
<div class="pic"></div>
<h1>网页层（WebView2 组合控制器）</h1>
<p>这块标题、背景纹理、右上角徽标都是 HTML/CSS 渲染的。如果背景纹理会跟下面那层绿色渐变
   混在一起，就说明网页是透明地画在同一个合成树里，而不是一块不透明的原生表面。</p>
<div class="badge">HTML</div>
</body></html>
'@

$win.Show()

# 泵消息直到 WebView2 初始化完成
$task = $web.CreateCoreWebView2Async()
$frame = New-Object System.Windows.Threading.DispatcherFrame
$timer = New-Object System.Windows.Threading.DispatcherTimer
$timer.Interval = [TimeSpan]::FromMilliseconds(120)
$timer.Add_Tick({
  if ($task.IsCompleted) { $frame.Continue = $false }
})
$timer.Start()
[System.Windows.Threading.Dispatcher]::PushFrame($frame)
$timer.Stop()
$web.CoreWebView2.NavigateToString($html)

$anim = New-Object System.Windows.Media.Animation.DoubleAnimation
$anim.From = 70; $anim.To = 0; $anim.Duration = [TimeSpan]::FromMilliseconds(500)
$anim.AutoReverse = $true
$anim.RepeatBehavior = New-Object System.Windows.Media.Animation.RepeatBehavior(3)
$shift.BeginAnimation([System.Windows.Media.TranslateTransform]::YProperty, $anim)

$frame2 = New-Object System.Windows.Threading.DispatcherFrame
$t2 = New-Object System.Windows.Threading.DispatcherTimer
$t2.Interval = [TimeSpan]::FromMilliseconds(6000)
$t2.Add_Tick({ $frame2.Continue = $false })
$t2.Start()
[System.Windows.Threading.Dispatcher]::PushFrame($frame2)
$t2.Stop()

$p = $win.PointToScreen((New-Object System.Windows.Point(0, 0)))
$w = [int]$win.ActualWidth; $h = [int]$win.ActualHeight
$b = New-Object System.Drawing.Bitmap($w, $h)
$g = [System.Drawing.Graphics]::FromImage($b)
$g.CopyFromScreen([int]$p.X, [int]$p.Y, 0, 0, (New-Object System.Drawing.Size($w, $h)))
$b.Save($out, [System.Drawing.Imaging.ImageFormat]::Png)
$g.Dispose(); $b.Dispose()
"shot=$out  size=${w}x${h}"
"webview ok=$($web.CoreWebView2 -ne $null)"

$win.Close()
