using System;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using Microsoft.Web.WebView2.Wpf;

// 组合面验证 v2：
//   底层 = MediaElement（真视频，Media Foundation 解码，硬件加速）
//   上层 = WebView2CompositionControl（组合控制器，透明底，HTML 含底部控制条）
// 若视频画面里能看见 HTML 控制条，说明"视频层 + 网页 UI 同一合成面"成立。
public class VideoOverlayProbe
{
    static Window _win;
    static WebView2CompositionControl _web;
    static MediaElement _video;
    static string _outPath;
    static string _videoPath;

    public static void Run(string videoPath, string outPath)
    {
        _videoPath = videoPath;
        _outPath = outPath;
        Application app = new Application();
        app.Startup += delegate { Build(); };
        app.Run();
    }

    static void Build()
    {
        _win = new Window();
        _win.Title = "video + web overlay probe";
        _win.Width = 1100;
        _win.Height = 660;
        _win.Left = 140;
        _win.Top = 120;
        _win.Topmost = true;
        _win.Background = Brushes.Black;
        _win.WindowStartupLocation = WindowStartupLocation.Manual;

        Grid root = new Grid();

        _video = new MediaElement();
        _video.LoadedBehavior = MediaState.Manual;
        _video.UnloadedBehavior = MediaState.Manual;
        _video.Stretch = Stretch.Uniform;
        _video.Source = new Uri(_videoPath);
        root.Children.Add(_video);

        _web = new WebView2CompositionControl();
        _web.DefaultBackgroundColor = System.Drawing.Color.Transparent;
        root.Children.Add(_web);

        _win.Content = root;
        _win.Show();
        Go();
    }

    static async void Go()
    {
        try
        {
            Microsoft.Web.WebView2.Core.CoreWebView2Environment env =
                await Microsoft.Web.WebView2.Core.CoreWebView2Environment.CreateAsync(
                    null,
                    @"C:\Users\Jeff\Code\projects\photowall\build\wv2probe\udf",
                    null);
            await _web.EnsureCoreWebView2Async(env);
        }
        catch (Exception ex)
        {
            Console.WriteLine("webview init failed: " + ex.Message);
            _win.Close();
            return;
        }

        string html =
            "<!doctype html><html><head><meta charset='utf-8'><style>" +
            "html,body{margin:0;height:100%;background:transparent;color:#fff;" +
            "font:14px/1.5 'Segoe UI','Microsoft YaHei UI',sans-serif}" +
            ".meta{position:absolute;left:20px;top:16px;background:rgba(20,22,26,.62);" +
            "padding:8px 14px;border-radius:10px;backdrop-filter:blur(6px)}" +
            ".meta b{font-size:14px}.meta span{opacity:.72;margin-left:8px;font-size:12px}" +
            ".bar{position:absolute;left:0;right:0;bottom:0;height:56px;display:flex;" +
            "align-items:center;gap:10px;padding:0 16px;" +
            "background:rgba(43,43,43,.9);border-top:1px solid #4cc2ff55}" +
            ".dot{width:34px;height:34px;border-radius:50%;background:#4cc2ff;" +
            "display:grid;place-items:center;color:#06202c;font-weight:700}" +
            ".track{flex:1;height:4px;border-radius:4px;background:#ffffff2e;position:relative}" +
            ".track i{position:absolute;left:0;top:0;bottom:0;width:32%;border-radius:4px;background:#4cc2ff}" +
            ".t{font-variant-numeric:tabular-nums;font-size:12px;opacity:.85}" +
            "</style></head><body>" +
            "<div class='meta'><b>网页 UI 压在视频上</b><span>这条 bar 和标题都是 HTML</span></div>" +
            "<div class='bar'><div class='dot'>▶</div>" +
            "<span class='t'>00:32</span><div class='track'><i></i></div>" +
            "<span class='t'>-01:18</span></div>" +
            "</body></html>";
        _web.CoreWebView2.NavigateToString(html);

        _video.Play();

        await Task.Delay(7000);
        Capture();
        _win.Close();
        Application.Current.Shutdown();
    }

    static void Capture()
    {
        try
        {
            Point p = _win.PointToScreen(new Point(0, 0));
            int w = (int)_win.ActualWidth;
            int h = (int)_win.ActualHeight;
            System.Drawing.Bitmap bmp = new System.Drawing.Bitmap(w, h);
            using (System.Drawing.Graphics g = System.Drawing.Graphics.FromImage(bmp))
            {
                g.CopyFromScreen((int)p.X, (int)p.Y, 0, 0, new System.Drawing.Size(w, h));
            }
            bmp.Save(_outPath, System.Drawing.Imaging.ImageFormat.Png);
            bmp.Dispose();
            Console.WriteLine("shot=" + _outPath + " " + w + "x" + h);
        }
        catch (Exception ex)
        {
            Console.WriteLine("capture failed: " + ex.Message);
        }
    }
}
