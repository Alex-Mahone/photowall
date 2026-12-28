# PhotoWall 最大化/还原动画 · 真实窗口演示
# F11 或双击画面：最大化 / 还原    1/2/3：切换方案 A/B/C    Esc：退出
param([switch]$AutoDemo)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName PresentationFramework
Add-Type -AssemblyName PresentationCore
Add-Type -AssemblyName WindowsBase

$xamlString = @'
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
        xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml"
        Width="1000" Height="640" Left="30" Top="80"
        WindowStyle="None" ResizeMode="NoResize" AllowsTransparency="False"
        Background="#0A0B0F" Topmost="True" ShowInTaskbar="True"
        Title="PhotoWall 动画演示"
        TextOptions.TextFormattingMode="Display" UseLayoutRounding="True">
  <Grid Background="#05060A" x:Name="Shell">
    <Grid x:Name="Stage" Width="1200" Height="760"
          HorizontalAlignment="Center" VerticalAlignment="Center"
          RenderTransformOrigin="0.5,0.5">
      <Grid.RenderTransform>
        <ScaleTransform x:Name="SC" ScaleX="1" ScaleY="1"/>
      </Grid.RenderTransform>
      <Grid>
        <Grid.Background>
          <RadialGradientBrush GradientOrigin="0.3,0.4" Center="0.3,0.4" RadiusX="0.9" RadiusY="0.9">
            <GradientStop Color="#4A4F5E" Offset="0"/>
            <GradientStop Color="#23262F" Offset="0.55"/>
            <GradientStop Color="#14161C" Offset="1"/>
          </RadialGradientBrush>
        </Grid.Background>
        <Ellipse Width="430" Height="430" Fill="#AEB6C8">
          <Ellipse.Effect>
            <DropShadowEffect BlurRadius="60" ShadowDepth="24" Opacity="0.55" Color="#000000"/>
          </Ellipse.Effect>
        </Ellipse>
        <Border Background="#E8433F" HorizontalAlignment="Left" VerticalAlignment="Top"
                Margin="56,44,0,0" Padding="14,10">
          <TextBlock Text="PHOTO&#10;WALL" Foreground="White" FontSize="24" FontWeight="Bold" LineHeight="26"/>
        </Border>
        <TextBlock Text="2015-12  ·  08" Foreground="#55FFFFFF" FontSize="13"
                   HorizontalAlignment="Right" VerticalAlignment="Bottom" Margin="0,0,44,150"/>
      </Grid>
      <Border Width="1080" Height="76" CornerRadius="22" HorizontalAlignment="Center" VerticalAlignment="Bottom"
              Margin="0,0,0,34" BorderThickness="1" BorderBrush="#1AFFFFFF">
        <Border.Background>
          <LinearGradientBrush StartPoint="0,0" EndPoint="0,1">
            <GradientStop Color="#6B0C0E14" Offset="0"/>
            <GradientStop Color="#B80C0E14" Offset="1"/>
          </LinearGradientBrush>
        </Border.Background>
        <StackPanel Orientation="Horizontal" VerticalAlignment="Center" Margin="24,0">
          <Ellipse Width="40" Height="40" Fill="White"/>
          <TextBlock Text="0:00" Foreground="#EEFFFFFF" FontSize="14" VerticalAlignment="Center" Margin="22,0,0,0"/>
          <Grid Width="520" Height="5" Margin="18,0,0,0" VerticalAlignment="Center">
            <Rectangle Fill="#38FFFFFF" RadiusX="2.5" RadiusY="2.5"/>
            <Rectangle Fill="White" RadiusX="2.5" RadiusY="2.5" HorizontalAlignment="Left" Width="130"/>
          </Grid>
          <TextBlock Text="0:10" Foreground="#EEFFFFFF" FontSize="14" VerticalAlignment="Center" Margin="18,0,0,0"/>
          <Rectangle Width="100" Height="4" RadiusX="2" RadiusY="2" Fill="#38FFFFFF" Margin="46,0,0,0" VerticalAlignment="Center"/>
          <TextBlock Text="&#x26F6;" Foreground="#CCFFFFFF" FontSize="17" VerticalAlignment="Center" Margin="38,0,0,0"/>
        </StackPanel>
      </Border>
    </Grid>
    <TextBlock x:Name="Hint" Foreground="#8890A0" FontSize="12" HorizontalAlignment="Right" VerticalAlignment="Top"
               Margin="0,10,16,0"/>
  </Grid>
</Window>
'@

$win = [System.Windows.Markup.XamlReader]::Parse($xamlString)
$sc = $win.FindName('SC')
$hint = $win.FindName('Hint')

$script:mode = 'C'
$script:maxed = $false
$script:anim = $false
$script:animKind = 'win'
$script:normal = $null
$script:sw = $null

function Get-CurScale([double]$w, [double]$h) {
  return [Math]::Min($w / 1200.0, $h / 760.0)
}

function Update-Hint {
  $names = @{ 'A' = 'A 无动画'; 'B' = 'B 窗口瞬变 + 内容缩放'; 'C' = 'C 窗口逐帧长大' }
  $hint.Text = $names[$script:mode] + '   |   F11 / 双击 最大化   |   1 / 2 / 3 换方案   |   Esc 退出'
}

$script:timer = New-Object System.Windows.Threading.DispatcherTimer
$script:timer.Interval = [TimeSpan]::FromMilliseconds(15)

$script:timer.Add_Tick({
  $t = $script:sw.Elapsed.TotalMilliseconds / 190.0
  if ($t -gt 1) { $t = 1 }
  $e = 1 - [Math]::Pow(1 - $t, 3)
  if ($script:animKind -eq 'win') {
    $L = $script:fromL + ($script:toL - $script:fromL) * $e
    $T = $script:fromT + ($script:toT - $script:fromT) * $e
    $W = $script:fromW + ($script:toW - $script:fromW) * $e
    $H = $script:fromH + ($script:toH - $script:fromH) * $e
    $win.Left = $L; $win.Top = $T; $win.Width = $W; $win.Height = $H
    $s = Get-CurScale $W $H
    $sc.ScaleX = $s; $sc.ScaleY = $s
  }
  else {
    $s = $script:fromS + ($script:toS - $script:fromS) * $e
    $sc.ScaleX = $s; $sc.ScaleY = $s
  }
  if ($t -ge 1) {
    $script:timer.Stop()
    $script:anim = $false
    if ($script:animKind -eq 'win') {
      $win.Left = $script:toL; $win.Top = $script:toT; $win.Width = $script:toW; $win.Height = $script:toH
    }
    else {
      $sc.ScaleX = $script:toS; $sc.ScaleY = $script:toS
    }
  }
})

function Start-Play {
  $script:anim = $true
  $script:timer.Stop()
  $script:sw = [System.Diagnostics.Stopwatch]::StartNew()
  $script:timer.Start()
}

function Toggle-Max {
  if ($script:anim) { return }
  $wa = [System.Windows.SystemParameters]::WorkArea

  if (-not $script:maxed) {
    $script:normal = @{ L = $win.Left; T = $win.Top; W = $win.Width; H = $win.Height }
    $script:maxed = $true
    $script:fromL = $win.Left; $script:fromT = $win.Top; $script:fromW = $win.Width; $script:fromH = $win.Height
    $script:toL = $wa.Left; $script:toT = $wa.Top; $script:toW = $wa.Width; $script:toH = $wa.Height

    if ($script:mode -eq 'A') {
      $win.Left = $script:toL; $win.Top = $script:toT; $win.Width = $script:toW; $win.Height = $script:toH
      $s = Get-CurScale $script:toW $script:toH
      $sc.ScaleX = $s; $sc.ScaleY = $s
      return
    }
    if ($script:mode -eq 'B') {
      $script:fromS = Get-CurScale $script:fromW $script:fromH
      $script:toS = Get-CurScale $script:toW $script:toH
      $win.Left = $script:toL; $win.Top = $script:toT; $win.Width = $script:toW; $win.Height = $script:toH
      $sc.ScaleX = $script:fromS; $sc.ScaleY = $script:fromS
      $script:animKind = 'scale'
      Start-Play
      return
    }
    $script:animKind = 'win'
    Start-Play
    return
  }

  $script:maxed = $false
  $n = $script:normal
  $script:fromL = $win.Left; $script:fromT = $win.Top; $script:fromW = $win.Width; $script:fromH = $win.Height
  $script:toL = $n.L; $script:toT = $n.T; $script:toW = $n.W; $script:toH = $n.H

  if ($script:mode -eq 'A') {
    $win.Left = $n.L; $win.Top = $n.T; $win.Width = $n.W; $win.Height = $n.H
    $s = Get-CurScale $n.W $n.H
    $sc.ScaleX = $s; $sc.ScaleY = $s
    return
  }
  if ($script:mode -eq 'B') {
    $script:fromS = Get-CurScale $script:fromW $script:fromH
    $script:toS = Get-CurScale $n.W $n.H
    $win.Left = $n.L; $win.Top = $n.T; $win.Width = $n.W; $win.Height = $n.H
    $sc.ScaleX = $script:fromS; $sc.ScaleY = $script:fromS
    $script:animKind = 'scale'
    Start-Play
    return
  }
  $script:animKind = 'win'
  Start-Play
}

$win.Add_MouseDoubleClick({ Toggle-Max })
$win.Add_KeyDown({
  param($s, $e)
  $k = $e.Key.ToString()
  if ($k -eq 'F11') { Toggle-Max }
  elseif ($k -eq 'Escape') { $win.Close() }
  elseif ($k -eq 'D1' -or $k -eq 'NumPad1') { $script:mode = 'A'; Update-Hint }
  elseif ($k -eq 'D2' -or $k -eq 'NumPad2') { $script:mode = 'B'; Update-Hint }
  elseif ($k -eq 'D3' -or $k -eq 'NumPad3') { $script:mode = 'C'; Update-Hint }
})
$win.Add_SizeChanged({
  if (-not $script:anim) {
    $s = Get-CurScale $win.Width $win.Height
    $sc.ScaleX = $s; $sc.ScaleY = $s
  }
})
$win.Add_Loaded({
  $win.Activate() | Out-Null
  $win.Focus() | Out-Null
})

Update-Hint
$win.ShowDialog() | Out-Null
