$ErrorActionPreference='Stop'
Add-Type -AssemblyName PresentationFramework,PresentationCore,WindowsBase,System.Drawing
Add-Type -Path 'C:\Users\Jeff\Code\projects\photowall\build\wv2probe\lib\net462\Microsoft.Web.WebView2.Core.dll'
Add-Type -Path 'C:\Users\Jeff\Code\projects\photowall\build\wv2probe\lib\net462\Microsoft.Web.WebView2.Wpf.dll'
Add-Type -Path 'C:\Users\Jeff\Code\projects\photowall\tools\wv2_composition_probe.cs' -ReferencedAssemblies 'PresentationFramework','PresentationCore','WindowsBase','System.Drawing','System.Xaml','C:\Users\Jeff\Code\projects\photowall\build\wv2probe\lib\net462\Microsoft.Web.WebView2.Core.dll','C:\Users\Jeff\Code\projects\photowall\build\wv2probe\lib\net462\Microsoft.Web.WebView2.Wpf.dll'
[CompositionProbe]::Run('C:\Users\Jeff\Code\projects\photowall\build\wv2probe\composition.png')
