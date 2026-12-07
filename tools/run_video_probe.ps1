$ErrorActionPreference='Stop'
Add-Type -AssemblyName PresentationFramework,PresentationCore,WindowsBase,System.Drawing
Add-Type -Path 'C:\Users\Jeff\Code\projects\photowall\build\wv2probe\lib\net462\Microsoft.Web.WebView2.Core.dll'
Add-Type -Path 'C:\Users\Jeff\Code\projects\photowall\build\wv2probe\lib\net462\Microsoft.Web.WebView2.Wpf.dll'
Add-Type -Path 'C:\Users\Jeff\Code\projects\photowall\tools\wv2_video_overlay_probe.cs' -ReferencedAssemblies 'PresentationFramework','PresentationCore','WindowsBase','System.Drawing','System.Xaml','C:\Users\Jeff\Code\projects\photowall\build\wv2probe\lib\net462\Microsoft.Web.WebView2.Core.dll','C:\Users\Jeff\Code\projects\photowall\build\wv2probe\lib\net462\Microsoft.Web.WebView2.Wpf.dll'
[VideoOverlayProbe]::Run('C:\Users\Jeff\Code\_run\PhotoWall\vidcache\093866bc984d64d2.mp4','C:\Users\Jeff\Code\projects\photowall\build\wv2probe\video_overlay.png')
