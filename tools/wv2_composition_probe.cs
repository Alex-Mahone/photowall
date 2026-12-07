using System;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Media.Animation;
using System.Windows.Shapes;
using Microsoft.Web.WebView2.Wpf;

// 组合面验证：
// 底层 = 渐变矩形（模拟视频画面）
// 中层 = WebView2CompositionControl（组合控制器，透明底，HTML 渲染）
// 上层 = WPF Border（带滑动动画）
// 三者若同屏正确叠放，且网页透明处透出下层渐变，说明"网页 UI 压视频"在组合模式下成立。
public class CompositionProbe
{
    static Window _win;
    static WebView2CompositionControl _web;
    static Border _bar;
    static TranslateTransform _shift;
    static string _outPath;

    public static void Run(string outPath)
    {
        _outPath = outPath;
        Application app = new Application();
        app.Startup += delegate { Build(); };
        app.Run();
    }

    static void Build()
    {
        _win = new Window();
        _win.Title = "composition probe";
        _win.Width = 1100;
        _win.Height = 660;
        _win.Left = 120;
        _win.Top = 100;
        _win.Topmost = true;
        _win.WindowStartupLocation = WindowStartupLocation.Manual;

        Grid root = new Grid();

        // 底层：模拟视频画面
        System.Windows.Shapes.Rectangle video = new System.Windows.Shapes.Rectangle();
        LinearGradientBrush lg = new LinearGradientBrush();
        lg.StartPoint = new Point(0, 0);
        lg.EndPoint = new Point(1, 1);
        lg.GradientStops.Add(new GradientStop(System.Windows.Media.Color.FromRgb(0x0B, 0x3D, 0x2E), 0));
        lg.GradientStops.Add(new GradientStop(System.Windows.Media.Color.FromRgb(0x1B, 0x6B, 0x4A), 0.5));
        lg.GradientStops.Add(new GradientStop(System.Windows.Media.Color.FromRgb(0x09, 0x30, 0x28), 1));
        video.Fill = lg;
        root.Children.Add(video);

        // 中层：网页
        _web = new WebView2CompositionControl();
        _web.DefaultBackgroundColor = System.Drawing.Color.Transparent;
        root.Children.Add(_web);

        // 上层：WPF 覆盖条
        _bar = new Border();
        _bar.Height = 56;
        _bar.VerticalAlignment = VerticalAlignment.Bottom;
        _bar.Background = new SolidColorBrush(System.Windows.Media.Color.FromArgb(0xE6, 0x2B, 0x2B, 0x2B));
        _bar.BorderBrush = new SolidColorBrush(System.Windows.Media.Color.FromRgb(0x4C, 0xC2, 0xFF));
        _bar.BorderThickness = new Thickness(0, 1, 0, 0);
        _shift = new TranslateTransform(0, 0);
        _bar.RenderTransform = _shift;

        StackPanel sp = new StackPanel();
        sp.Orientation = Orientation.Horizontal;
        sp.VerticalAlignment = VerticalAlignment.Center;
        sp.Margin = new Thickness(14, 0, 14, 0);
        TextBlock t1 = new TextBlock();
        t1.Text = "WPF 覆盖层";
        t1.Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(0xF0, 0xF0, 0xF0));
        t1.FontSize = 15;
        t1.VerticalAlignment = VerticalAlignment.Center;
        TextBlock t2 = new TextBlock();
        t2.Text = "   ← 这一条是 WPF 画的，不是网页里的";
        t2.Foreground = new SolidColorBrush(System.Windows.Media.Color.FromRgb(0x4C, 0xC2, 0xFF));
        t2.FontSize = 13;
        t2.VerticalAlignment = VerticalAlignment.Center;
        sp.Children.Add(t1);
        sp.Children.Add(t2);
        _bar.Child = sp;
        root.Children.Add(_bar);

        _win.Content = root;
        _win.Show();
        Go();
    }

    static async void Go()
    {
        try
        {
            // 用户数据目录必须可写：默认会放到 powershell.exe 所在目录（System32），必然 E_ACCESSDENIED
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
            ".pic{position:absolute;inset:0;background:" +
            "radial-gradient(circle at 30% 30%,#4cc2ff55,transparent 60%)," +
            "repeating-linear-gradient(45deg,#ffffff10 0 12px,#ffffff00 12px 24px)}" +
            "h1{position:absolute;left:32px;top:110px;font-size:40px;margin:0;opacity:.92}" +
            "p{position:absolute;left:34px;top:170px;opacity:.8;max-width:660px}" +
            ".badge{position:absolute;right:24px;top:24px;background:#4cc2ff;color:#06202c;" +
            "padding:6px 12px;border-radius:99px;font-weight:600}" +
            "</style></head><body><div class='pic'></div>" +
            "<h1>网页层（WebView2 组合控制器）</h1>" +
            "<p>标题、斜纹底、右上角徽标都是 HTML/CSS。斜纹处能透出下面的绿色渐变，" +
            "说明网页是透明地画在同一棵合成树里，而不是一块不透明的原生表面。</p>" +
            "<div class='badge'>HTML</div></body></html>";
        _web.CoreWebView2.NavigateToString(html);

        DoubleAnimation anim = new DoubleAnimation(70, 0, TimeSpan.FromMilliseconds(500));
        anim.AutoReverse = true;
        anim.RepeatBehavior = new RepeatBehavior(3);
        _shift.BeginAnimation(TranslateTransform.YProperty, anim);

        await Task.Delay(6000);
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
