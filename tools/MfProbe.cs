using System;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Threading;

// 最小 Media Foundation 播放器（MediaElement），用同一份素材和 mpv 对比
public class MfProbe
{
    [STAThread]
    public static void Main(string[] a)
    {
        string path = a[0];
        double secs = a.Length > 1 ? double.Parse(a[1]) : 6.0;
        Application app = new Application();
        app.Startup += delegate
        {
            Window w = new Window();
            w.Width = 1280;
            w.Height = 760;
            w.Left = 80;
            w.Top = 80;
            w.Title = "mf probe";
            w.Background = Brushes.Black;

            MediaElement me = new MediaElement();
            me.LoadedBehavior = MediaState.Manual;
            me.UnloadedBehavior = MediaState.Manual;
            me.Stretch = Stretch.Uniform;
            me.MediaOpened += delegate
            {
                Console.WriteLine("OPENED " + me.NaturalVideoWidth + "x" + me.NaturalVideoHeight
                    + " dur=" + me.NaturalDuration);
            };
            me.MediaEnded += delegate { Console.WriteLine("ENDED"); };
            me.MediaFailed += delegate(object s, ExceptionRoutedEventArgs e)
            {
                Console.WriteLine("FAILED " + e.ErrorException.GetType().Name + ": "
                    + e.ErrorException.Message);
            };
            w.Content = me;
            w.Show();

            me.Source = new Uri(path);
            me.Play();

            DispatcherTimer t = new DispatcherTimer();
            t.Interval = TimeSpan.FromSeconds(secs);
            t.Tick += delegate
            {
                t.Stop();
                Console.WriteLine("DONE");
                w.Close();
                app.Shutdown();
            };
            t.Start();
        };
        app.Run();
    }
}
