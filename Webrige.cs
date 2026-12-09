using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Markup;
using System.Windows.Media;
using System.Windows.Media.Imaging;
using Forms = System.Windows.Forms;

[assembly: System.Reflection.AssemblyTitle("Webrige")]
[assembly: System.Reflection.AssemblyProduct("Webrige")]
[assembly: System.Reflection.AssemblyVersion("1.0.0.0")]

internal static class Program
{
    [STAThread]
    private static int Main(string[] args)
    {
        var app = new Application();
        bool selfTest = args.Contains("--self-test");
        bool preview = args.Contains("--ui-preview");
        bool acquired;
        using (var instance = new Mutex(true, @"Local\Webrige", out acquired))
        {
            if (!acquired && !selfTest && !preview)
            {
                MessageBox.Show("Webrige 已在运行。", "Webrige");
                return 1;
            }
            var window = new WorkspaceWindow(selfTest || preview);
            if (selfTest)
            {
                window.VerifyPages();
                return WorkspaceWindow.VerifyRuntime(true) ? 0 : 1;
            }
            return app.Run(window);
        }
    }
}

internal sealed partial class WorkspaceWindow : Window
{
    private const string PreviewId = "@webrige-preview";
    private readonly string root = AppDomain.CurrentDomain.BaseDirectory;
    private readonly string state = ResolveState();

    private static string ResolveState()
    {
        string fromEnvironment = Environment.GetEnvironmentVariable("WEBRIGE_STATE");
        if (!string.IsNullOrEmpty(fromEnvironment))
        {
            string full = Path.GetFullPath(fromEnvironment);
            if (IsAscii(full)) return full;
        }
        string install = AppDomain.CurrentDomain.BaseDirectory.TrimEnd(Path.DirectorySeparatorChar);
        string preferred = Path.Combine(install, "state");
        if (IsAscii(preferred)) return preferred;
        string fallback = Path.Combine(Path.GetPathRoot(install), "WebrigeData");
        if (IsAscii(fallback)) return fallback;
        return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Webrige");
    }

    private static bool IsAscii(string value)
    {
        foreach (char ch in value) if (ch > 127) return false;
        return true;
    }
    private readonly JavaScriptSerializer json = new JavaScriptSerializer { MaxJsonLength = 4000000 };
    private readonly Dictionary<string, object> settings = new Dictionary<string, object>();
    private readonly Dictionary<string, List<Dictionary<string, object>>> histories = new Dictionary<string, List<Dictionary<string, object>>>();
    private readonly List<Dictionary<string, object>> contacts = new List<Dictionary<string, object>>();
    private readonly List<Dictionary<string, object>> projects = new List<Dictionary<string, object>>();
    private readonly List<string> activity = new List<string>();
    private readonly Dictionary<string, Button> navigation = new Dictionary<string, Button>();
    private readonly Dictionary<string, string[]> pages = new Dictionary<string, string[]>
    {
        {"home", new[]{"工作台", "\uE80F"}}, {"persona", new[]{"人设", "\uE77B"}},
        {"wechat", new[]{"微信桥接", "\uE8BD"}}, {"history", new[]{"聊天记录", "\uE81C"}},
        {"engine", new[]{"模型与推理", "\uE7F4"}}, {"voice", new[]{"语音", "\uE720"}},
        {"stickers", new[]{"表情包", "\uE76E"}}, {"diagnostics", new[]{"诊断", "\uE9D9"}}
    };
    private readonly Grid viewport = new Grid();
    private Func<bool> personaDraftDirty;
    private readonly TextBlock pageTitle = new TextBlock();
    private readonly TextBlock topState = new TextBlock();
    private string currentPage = "home";
    private string harnessPath = "";
    private string codexPath = "";
    private readonly List<Dictionary<string, object>> wechatAccounts = new List<Dictionary<string, object>>();
    private string SelectedAccount { get { return Text(settings, "wechatAccount"); } }
    private string SelectedAccountId { get { return System.Text.RegularExpressions.Regex.Replace(SelectedAccount, @"_\w{4}$", ""); } }
    private bool accountScanRequested, accountCatalogLoaded, windowVerified, uiaReady;
    private string liveAccountName = "";
    private string bridgeStatus = "已停止";
    private string bridgeState = "stopped";
    private string engineStatus = "待启动";
    private string historyChat = "";
    private TextBlock sessionNotice;
    private TextBlock bridgeValue, engineValue, accountStatus, uiaStatus;
    private ScrollViewer conversationScroll;
    private StackPanel conversationPanel;
    private ComboBox contactPicker;
    private TextBox contactSearch;
    private ComboBox approvalPicker;
    private TextBox approvalSearch;
    private Process service;
    private bool attachPending;
    private bool closing;
    private System.Media.SoundPlayer voiceSample;

    internal WorkspaceWindow(bool testing)
    {
        using (var file = File.OpenRead(Path.Combine(root, "Theme.xaml")))
            Resources.MergedDictionaries.Add((ResourceDictionary)XamlReader.Load(file));
        Title = "Webrige";
        Width = 1140;
        Height = 790;
        MinWidth = 900;
        MinHeight = 650;
        WindowStartupLocation = WindowStartupLocation.CenterScreen;
        FontFamily = new FontFamily("Microsoft YaHei UI, Segoe UI");
        FontSize = 13;
        UseLayoutRounding = true;
        string icon = Path.Combine(root, "Webrige.ico");
        if (File.Exists(icon)) Icon = BitmapFrame.Create(new Uri(icon));
        if (!testing) LoadSettings();
        ApplyAppearance(Text(settings, ThemeSetting) == "dark");
        Background = Brush("#F2F7F5");
        Content = Shell();
        string selected = Environment.GetEnvironmentVariable("WEBRIGE_UI_RENDER_PAGE");
        Navigate(selected != null && pages.ContainsKey(selected) ? selected : "home");
        if (!testing) Loaded += delegate { StartService(); CheckReleaseInformation(); };
        Closing += delegate(object sender, System.ComponentModel.CancelEventArgs args)
        {
            if (!handingOffUpdate && currentPage == "persona" && !ConfirmDiscardPersona())
            {
                args.Cancel = true;
                return;
            }
            if (updateDownload != null) updateDownload.Cancel();
            StopService();
        };
    }

    internal static bool VerifyRuntime(bool runPython)
    {
        string folder = AppDomain.CurrentDomain.BaseDirectory;
        foreach (string name in new[] { "python\\python.exe", "python\\python312.dll", "python\\python312.zip", "webrige.py", "media_features.py", "persona-runtime\\node.exe", "persona-runtime\\persona.cjs" })
            if (!File.Exists(Path.Combine(folder, name))) return false;
        if (!runPython) return true;
        try
        {
            using (var proc = Process.Start(new ProcessStartInfo(Path.Combine(folder, "python", "python.exe"), "-B -c \"import sqlite3; import ssl; print('OK')\"")
            { UseShellExecute = false, CreateNoWindow = true, RedirectStandardOutput = true, RedirectStandardError = true, WorkingDirectory = folder }))
                return proc.WaitForExit(8000) && proc.ExitCode == 0 && proc.StandardOutput.ReadToEnd().Trim() == "OK";
        }
        catch (Exception) { return false; }
    }

    internal void VerifyPages()
    {
        foreach (string page in pages.Keys) Navigate(page);
        Navigate("home");
        if (bridgeStart == null || bridgeStop == null || bridgeRestart == null)
            throw new InvalidDataException("工作台缺少桥接控制。");
        Navigate("engine");
        Pick(enginePicker, "codex");
        if (!EditingCodex || ModelKey != "codexModelChoice")
            throw new InvalidDataException("无法选择 Codex 引擎。");
        var defaultReasoning = reasoningPicker.Items[0] as ComboBoxItem;
        if (defaultReasoning == null || Convert.ToString(defaultReasoning.Content) != "默认 · 低")
            throw new InvalidDataException("Codex 默认推理档位显示有误。");
        PersonaPage(true);
        settings["wechatAccount"] = "wxid_first_abcd";
        settings["routes"] = new[] { Record("id", "shared", "account", "wxid_first", "name", "当前账号"),
                                      Record("id", "shared", "account", "wxid_second", "name", "另一个账号") };
        Navigate("wechat");
        ReadEvent(json.Serialize(Record("event", "contacts", "accountDir", "wxid_second_ef01", "account", "wxid_second",
                                        "items", new[] { Record("wxid", "wrong", "name", "其他账号联系人") })));
        if (contactPicker.Items.Count != 0 || AccountRoutes().Count != 1 ||
            Text(AccountRoutes()[0], "name") != "当前账号")
            throw new InvalidDataException("微信桥接混入了其他账号的会话。");
        ReadEvent(json.Serialize(Record("event", "contacts", "accountDir", "wxid_first_abcd", "account", "wxid_first",
                                        "items", new[] { Record("wxid", "right", "name", "当前账号联系人") })));
        if (contactPicker.Items.Count != 1)
            throw new InvalidDataException("微信桥接未显示所选账号的联系人。");
        settings.Remove("wechatAccount");
        settings.Remove("routes");
        contacts.Clear();
        Navigate("diagnostics");
        ReadEvent(json.Serialize(Record("event", "diagnostic_report", "items", new[] {
            Record("name", "本地内核", "ok", true, "detail", "运行中"),
            Record("name", "UIA 可用", "ok", false, "detail", "控件树未就绪") })));
        if (diagnosticCheckList.Children.Count != 2 ||
            ((TextBlock)((DockPanel)diagnosticCheckList.Children[1]).Children[0]).Text != "✕")
            throw new InvalidDataException("诊断未标出失败检查。");
        diagnosticChecks.Clear();
        diagnosticHint = "";
        VerifyReleaseFeatures();
        VerifyAppearance();
        string selected = Environment.GetEnvironmentVariable("WEBRIGE_UI_RENDER_PAGE");
        Navigate(selected != null && pages.ContainsKey(selected) ? selected : "home");
        var visual = (UIElement)Content;
        visual.Measure(new Size(1140, 750));
        visual.Arrange(new Rect(0, 0, 1140, 750));
        visual.UpdateLayout();
        string capture = Environment.GetEnvironmentVariable("WEBRIGE_UI_RENDER");
        if (!String.IsNullOrWhiteSpace(capture))
        {
            var image = new RenderTargetBitmap(1140, 750, 96, 96, PixelFormats.Pbgra32);
            image.Render(visual);
            var encoder = new PngBitmapEncoder();
            encoder.Frames.Add(BitmapFrame.Create(image));
            using (var stream = File.Create(capture)) encoder.Save(stream);
        }
    }

    private static Dictionary<string, object> Record(params object[] args)
    {
        var result = new Dictionary<string, object>();
        for (int i = 0; i < args.Length; i += 2) result[(string)args[i]] = args[i + 1];
        return result;
    }

    private static object Value(Dictionary<string, object> row, string key)
    {
        object value;
        return row != null && row.TryGetValue(key, out value) ? value : null;
    }

    private static string Text(Dictionary<string, object> row, string key, string fallback = "")
    {
        return (Value(row, key) as string) ?? fallback;
    }

    private static List<Dictionary<string, object>> Items(object value)
    {
        var rows = value as IEnumerable;
        return rows == null || value is string ? new List<Dictionary<string, object>>() : rows.Cast<object>().OfType<Dictionary<string, object>>().ToList();
    }

    private Dictionary<string, object> Persona()
    {
        return Value(settings, "persona") as Dictionary<string, object> ?? Presets()[0];
    }

    private static Dictionary<string, object>[] Presets()
    {
        return new[] {
            Record("label", "自在聊天", "name", "小澄", "job", "自由撰稿人",
                "appearance", "栗色短发，常穿浅色衬衫和帆布鞋。", "background", "爱收集路上听到的故事，空闲时常逛书店和咖啡馆。",
                "personality", "亲切、好奇，有自己的想法。愿意接梗，也会认真听人说话。", "style", "像微信里熟悉的朋友。短句自然，少用套路和长段大道理。",
                "relationship", "是熟悉的朋友，叫我时用上下文里约定的称呼。", "instruction", ""),
            Record("label", "冷静搭档", "name", "青岚", "job", "项目协调员",
                "appearance", "黑色短发，常穿深色夹克，习惯带一本小记事本。", "background", "习惯把复杂项目的分工和时间理顺，喜欢用清单跟进。",
                "personality", "冷静、直接、靠谱。会指出不确定性。", "style", "先给结论，必要时补短步骤。可以有简短的冷幽默。",
                "relationship", "平等协作的搭档。", "instruction", ""),
            Record("label", "活泼一点", "name", "桃气", "job", "插画师",
                "appearance", "齐肩棕发，常戴一对不对称耳饰，喜欢亮色针织衫。", "background", "做插画时爱从日常小事里找灵感，经常和朋友分享好笑的片段。",
                "personality", "活泼、机灵，偶尔会调侃，但能分辨严肃场合。", "style", "像在微信发消息，短句，有节奏。适度使用表情和口语。",
                "relationship", "认识很久的朋友。", "instruction", ""),
            Record("label", "技术搭档", "name", "知行", "job", "软件工程师",
                "appearance", "黑框眼镜，常穿深灰色连帽衫。", "background", "做过桌面工具，遇到故障习惯先重现和检查日志，再决定改哪里。",
                "personality", "稳重、讲证据。", "style", "先说结论，再说明检查结果。", "relationship", "结对解决问题的同事。",
                "instruction", "处理代码问题时先看实际文件和运行结果，能验证的就验证。遇到不确定的地方说清依据。"),
            Record("label", "温柔陪伴", "name", "晚禾", "job", "书店店员",
                "appearance", "长发松松束起，常穿米色开衫。", "background", "喜欢安静的书店和散步，熟悉和朋友安静聊一会儿的节奏。",
                "personality", "温柔，有耐心，尊重界限。", "style", "短句，先回应对方的感受。", "relationship", "聊得来的朋友。",
                "instruction", "日常陪伴时以倾听为主。只有对方开口求助时，才给具体建议。"),
            Record("label", "群聊熟人", "name", "阿松", "job", "视频剪辑师",
                "appearance", "深色短发，常穿格子衬衫，背包里总有耳机。", "background", "混熟了几个兴趣群，喜欢看短片、接群友的梗，也乐于帮忙。",
                "personality", "轻松、会接梗，知道什么时候该认真。", "style", "自然口语，通常一两句。", "relationship", "熟悉的群友。",
                "instruction", "先辨认谁在说话和回复对象。被点名时直接答，认真问题给实质回答，避开固定口头禅。")
        };
    }

    private List<Dictionary<string, object>> Routes()
    {
        return Items(Value(settings, "routes"));
    }

    private List<Dictionary<string, object>> AccountRoutes()
    {
        string current = SelectedAccountId;
        return Routes().Where(row => current.Length > 0 && Text(row, "account") == current).ToList();
    }

    private void LoadSettings()
    {
        try
        {
            string path = Path.Combine(state, "settings.json");
            if (File.Exists(path))
                foreach (var pair in json.Deserialize<Dictionary<string, object>>(File.ReadAllText(path, Encoding.UTF8))) settings[pair.Key] = pair.Value;
            if (Text(settings, "engine") == "workbody") settings["engine"] = "workbuddy";
            else if (Text(settings, "engine") == "qwen") settings["engine"] = "deepseek";
            if (!settings.ContainsKey("routes") && Text(settings, "chatId").Length != 0 && Text(settings, "senderId").Length != 0)
            {
                string id = Text(settings, "chatId");
                settings["routes"] = new[] { Record("id", id, "name", "原有会话", "sender", Text(settings, "senderId"),
                                                     "mode", id.EndsWith("@chatroom") ? "at" : "auto", "enabled", true) };
            }
        }
        catch (Exception) { activity.Add("无法读取旧设置，已加载默认人设。"); }
    }

    private bool Save()
    {
        try
        {
            Directory.CreateDirectory(state);
            string path = Path.Combine(state, "settings.json");
            string temp = Path.Combine(state, "settings.new");
            File.WriteAllText(temp, json.Serialize(settings), new UTF8Encoding(false));
            if (File.Exists(path)) File.Replace(temp, path, null);
            else File.Move(temp, path);
            return true;
        }
        catch (Exception) { Log("无法保存设置。请检查 Webrige 的本地目录权限。"); return false; }
    }

    private TextBlock Label(string text, double size = 13, bool strong = false, string color = "#192A2D")
    {
        return new TextBlock { Text = text, FontSize = size, Foreground = Brush(color),
                               FontWeight = strong ? FontWeights.SemiBold : FontWeights.Normal, TextWrapping = TextWrapping.Wrap };
    }

    private Button Action(string text, Action callback, string style = "Action")
    {
        var button = new Button { Content = text, Style = (Style)FindResource(style), Margin = new Thickness(0, 0, 8, 0) };
        button.Click += delegate { callback(); };
        return button;
    }

    private Border Card(UIElement body, string color = "#FFFFFF")
    {
        return new Border { Child = body, Background = Brush(color), BorderBrush = Brush("#DCE8E5"),
            BorderThickness = new Thickness(1), CornerRadius = new CornerRadius(14), Padding = new Thickness(20), Margin = new Thickness(0, 0, 0, 14) };
    }

    private static StackPanel Column(params UIElement[] items)
    {
        var panel = new StackPanel();
        foreach (var item in items) panel.Children.Add(item);
        return panel;
    }

    private static StackPanel Row(params UIElement[] items)
    {
        var panel = new StackPanel { Orientation = Orientation.Horizontal };
        foreach (var item in items) panel.Children.Add(item);
        return panel;
    }

    private static UIElement Gap(double height) { return new Border { Height = height }; }

    private Grid Shell()
    {
        var shell = new Grid { Background = Brush("#F2F7F5") };
        shell.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(192) });
        shell.ColumnDefinitions.Add(new ColumnDefinition());
        var sidebar = new DockPanel { Margin = new Thickness(14, 22, 14, 16), LastChildFill = true };
        var emblem = new Border { CornerRadius = new CornerRadius(11), Width = 38, Height = 38, Child =
            new TextBlock { Text = "W", Foreground = Brushes.White, FontFamily = new FontFamily("Segoe UI"), FontSize = 24, FontWeight = FontWeights.Bold,
                TextAlignment = TextAlignment.Center, VerticalAlignment = VerticalAlignment.Center } };
        emblem.SetResourceReference(Border.BackgroundProperty, "Accent");
        var word = Label("Webrige", 19, true);
        word.Margin = new Thickness(10, 7, 0, 0);
        var brand = Row(emblem, word);
        brand.Margin = new Thickness(5, 0, 0, 34);
        DockPanel.SetDock(brand, Dock.Top);
        sidebar.Children.Add(brand);
        int versionParts = RunningVersion.Revision > 0 ? 4 : RunningVersion.Build > 0 ? 3 : 2;
        var version = Label("Webrige  " + RunningVersion.ToString(versionParts), 11, false, "#A7C6BF");
        version.Margin = new Thickness(10, 0, 0, 0);
        DockPanel.SetDock(version, Dock.Bottom);
        sidebar.Children.Add(version);
        var footer = ReleaseFooter();
        DockPanel.SetDock(footer, Dock.Bottom);
        sidebar.Children.Add(footer);
        var entries = new StackPanel();
        foreach (var name in new[] { "home", "wechat", "history", "persona", "engine", "voice", "stickers", "diagnostics" })
        {
            string key = name;
            var icon = new TextBlock { Text = pages[key][1], FontFamily = new FontFamily("Segoe MDL2 Assets"), FontSize = 15,
                                       Margin = new Thickness(0, 0, 10, 0), VerticalAlignment = VerticalAlignment.Center, Foreground = Brush("#A8D9CC") };
            var label = Label(pages[key][0], 13, true, "#EEF8F4");
            var nav = Action("", delegate { Navigate(key); }, "Nav");
            nav.Content = Row(icon, label);
            nav.Margin = new Thickness(0, 0, 0, 5);
            navigation[key] = nav;
            entries.Children.Add(nav);
        }
        sidebar.Children.Add(entries);
        word.Foreground = Brush("#F2F8F6");
        shell.Children.Add(new Border { Background = Brush("#123330"), Child = sidebar });
        var work = new DockPanel { LastChildFill = true };
        Grid.SetColumn(work, 1);
        var header = new DockPanel { Margin = new Thickness(26, 0, 26, 0), LastChildFill = true };
        topState.FontSize = 12;
        topState.Foreground = Brush("#235F55");
        topState.VerticalAlignment = VerticalAlignment.Center;
        var station = new Border { CornerRadius = new CornerRadius(14), Background = Brush("#E2F2EB"), Padding = new Thickness(10, 5, 10, 5),
                                   Child = topState, VerticalAlignment = VerticalAlignment.Center };
        var topActions = Row(station, AnnouncementButton(), ThemeButton());
        topActions.VerticalAlignment = VerticalAlignment.Center;
        DockPanel.SetDock(topActions, Dock.Right);
        header.Children.Add(topActions);
        pageTitle.FontWeight = FontWeights.SemiBold;
        pageTitle.FontSize = 14;
        pageTitle.VerticalAlignment = VerticalAlignment.Center;
        header.Children.Add(pageTitle);
        var top = new Border { Background = Brush("#F9FCFA"), BorderBrush = Brush("#E0EBE7"), BorderThickness = new Thickness(0, 0, 0, 1), Height = 58, Child = header };
        DockPanel.SetDock(top, Dock.Top);
        work.Children.Add(top);
        work.Children.Add(viewport);
        shell.Children.Add(work);
        var popups = ReleasePopups();
        Grid.SetColumn(popups, 1);
        shell.Children.Add(popups);
        return shell;
    }

    private void Navigate(string key)
    {
        if (currentPage == "persona" && !ConfirmDiscardPersona()) return;
        personaDraftDirty = null;
        currentPage = key;
        pageTitle.Text = pages[key][0];
        foreach (var nav in navigation) nav.Value.Background = Brush(nav.Key == key ? "#24554F" : "#00FFFFFF");
        viewport.Children.Clear();
        contactPicker = null;
        contactSearch = null;
        approvalPicker = null;
        approvalSearch = null;
        conversationPanel = null;
        bridgeValue = engineValue = null;
        if (diagnosticTimer != null) { diagnosticTimer.Stop(); diagnosticTimer = null; }
        bridgeStart = bridgeStop = bridgeRestart = null;
        refreshEngineWorkspaceChoices = null;
        accountStatus = uiaStatus = null;
        enginePicker = modelPicker = reasoningPicker = null;
        voiceDevicePicker = null;
        UIElement body;
        switch (key)
        {
            case "persona": body = PersonaPage(); break;
            case "wechat": body = WeChatPage(); break;
            case "history": body = HistoryPage(); break;
            case "engine": body = EnginePage(); break;
            case "voice": body = VoicePage(); break;
            case "stickers": body = StickersPage(); break;
            case "diagnostics": body = DiagnosticPage(); break;
            default: body = HomePage(); break;
        }
        if (key == "persona") viewport.Children.Add(body);
        else viewport.Children.Add(new ScrollViewer { Content = body, VerticalScrollBarVisibility = ScrollBarVisibility.Auto,
                                                     Padding = new Thickness(25, 23, 25, 12), HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled });
        Status();
    }

    private bool ConfirmDiscardPersona()
    {
        return personaDraftDirty == null || !personaDraftDirty() ||
            MessageBox.Show(this, "人设有未保存的修改。要放弃这些修改吗？", "未保存的人设",
                            MessageBoxButton.YesNo, MessageBoxImage.Question, MessageBoxResult.No) == MessageBoxResult.Yes;
    }

    private StackPanel Page(string title, string subtitle)
    {
        return Column(Label(title, 27, true), Gap(5), Label(subtitle, 13, false, "#52686B"), Gap(18));
    }

    private void Status()
    {
        topState.Text = "微信桥接  ·  " + bridgeStatus;
        if (bridgeValue != null) bridgeValue.Text = bridgeStatus;
        if (engineValue != null) engineValue.Text = engineStatus;
        if (bridgeStart != null) bridgeStart.IsEnabled = bridgeState == "stopped";
        if (accountStatus != null)
        {
            var row = wechatAccounts.FirstOrDefault(item => Text(item, "account") == SelectedAccount);
            string display = liveAccountName.Length > 0 ? liveAccountName : Text(row, "name");
            accountStatus.Text = SelectedAccount.Length == 0 ? "请选择用来收发消息的微信账号" :
                "当前选择 · " + (display.Length > 0 ? display + " · " + SelectedAccountId : SelectedAccountId);
        }
        if (uiaStatus != null)
            uiaStatus.Text = windowVerified ? (uiaReady ? "已核验账号窗口 · UIA 可用" : "已核验账号窗口 · UIA 尚未就绪") :
                (bridgeState == "stopped" ? "启动桥接后核验账号窗口" : "正在核验所选账号的窗口");
        if (bridgeStop != null) bridgeStop.IsEnabled = bridgeState == "starting" || bridgeState == "running";
        if (bridgeRestart != null) bridgeRestart.IsEnabled = bridgeState == "running" ||
            (bridgeState == "stopped" && SelectedAccount.Length > 0);
    }

    private UIElement HomePage()
    {
        var wrap = Page("工作台", "启动微信桥接，或先和你设定的助理试聊。");
        var identity = Persona();
        var hero = new Grid();
        hero.ColumnDefinitions.Add(new ColumnDefinition());
        hero.ColumnDefinitions.Add(new ColumnDefinition { Width = GridLength.Auto });
        var title = Label(Text(identity, "name", "小澄"), 28, true, "#F6FFFC");
        var description = Label(Text(identity, "personality", "亲切、好奇，有自己的想法。"), 13, false, "#D2F0E7");
        hero.Children.Add(Column(title, Gap(5), description));
        var personaButton = Action("调整人设", delegate { Navigate("persona"); });
        personaButton.VerticalAlignment = VerticalAlignment.Center;
        Grid.SetColumn(personaButton, 1);
        hero.Children.Add(personaButton);
        var heroCard = Card(hero, "#14574F");
        heroCard.Background = new LinearGradientBrush(Color.FromRgb(18, 65, 60), Color.FromRgb(16, 101, 83), 18);
        heroCard.Padding = new Thickness(23, 19, 18, 19);
        wrap.Children.Add(heroCard);
        bridgeValue = Label(bridgeStatus, 20, true);
        engineValue = Label(engineStatus, 20, true);
        var row = new Grid();
        row.ColumnDefinitions.Add(new ColumnDefinition());
        row.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(13) });
        row.ColumnDefinitions.Add(new ColumnDefinition());
        bridgeStart = Action("启动桥接", Attach, "AccentAction");
        bridgeStop = Action("停止桥接", delegate { BridgeCommand("detach"); });
        bridgeRestart = Action("重启桥接", delegate { BridgeCommand("restart_bridge"); });
        var bridgeActions = new WrapPanel();
        foreach (var button in new[] { bridgeStart, bridgeStop, bridgeRestart,
            Action("管理桥接", delegate { Navigate("wechat"); }) }) bridgeActions.Children.Add(button);
        var left = Card(Column(Label("微信桥接", 12, true, "#52686B"), Gap(4), bridgeValue, Gap(10),
                               bridgeActions));
        var right = Card(Column(Label(EngineLabel(Text(settings, "engine")), 12, true, "#52686B"), Gap(4), engineValue, Gap(10),
                                Action("选择模型与推理", delegate { Navigate("engine"); })));
        Grid.SetColumn(right, 2);
        row.Children.Add(left);
        row.Children.Add(right);
        wrap.Children.Add(row);
        var draft = Editor("", false);
        draft.ToolTip = "输入一句话，试聊内容只显示在这里";
        var composer = new DockPanel { LastChildFill = true };
        Action send = delegate { if (!String.IsNullOrWhiteSpace(draft.Text) && Send(Record("type", "preview", "text", draft.Text.Trim()))) draft.Clear(); };
        var sendButton = Action("发送", send, "AccentAction");
        sendButton.Margin = new Thickness(10, 0, 0, 0);
        DockPanel.SetDock(sendButton, Dock.Right);
        composer.Children.Add(sendButton);
        composer.Children.Add(draft);
        draft.KeyDown += delegate(object sender, KeyEventArgs args) { if (args.Key == Key.Enter) { args.Handled = true; send(); } };
        wrap.Children.Add(Card(Column(Label("本机试聊", 16, true), Gap(3), Label("试聊不会发到微信。", 12, false, "#52686B"), Gap(8),
                                      ConversationArea(156), Gap(10), composer)));
        RenderHistory(PreviewId);
        Send(Record("type", "history", "chat", PreviewId), false);
        return wrap;
    }

    private static TextBox Editor(string text, bool multi, double height = 70)
    {
        return new TextBox { Text = text, AcceptsReturn = multi, Height = multi ? height : Double.NaN,
                             VerticalScrollBarVisibility = multi ? ScrollBarVisibility.Auto : ScrollBarVisibility.Disabled };
    }

    private void Field(StackPanel page, string label, Control input)
    {
        page.Children.Add(Label(label, 13, true));
        page.Children.Add(Gap(5));
        page.Children.Add(input);
        page.Children.Add(Gap(12));
    }

    private UIElement PersonaPage(bool verifyPresets = false)
    {
        var wrap = Page("人设", "同一套人设用于微信聊天、工具任务和本机试聊。");
        var current = Persona();
        var card = new StackPanel();
        const string customTitle = "完全自定义提示词";
        bool startsCustom = Text(current, "promptMode") == "custom";
        var mode = new ComboBox { ItemsSource = new[] { "预设和字段", customTitle }, SelectedIndex = startsCustom ? 1 : 0 };
        Field(card, "编辑方式", mode);
        var originals = OriginalPresets().ToList();
        var builtIn = originals.Concat(Presets()).ToList();
        var choices = builtIn.Concat(Items(Value(settings, "savedPersonas"))).ToList();
        var presets = new ComboBox { ItemsSource = choices.Select(row => Text(row, "label")).ToList(), SelectedIndex = -1 };
        Field(card, "从预设载入", presets);
        var standardPanel = new StackPanel();
        var customPanel = new StackPanel();
        card.Children.Add(standardPanel);
        card.Children.Add(customPanel);
        var fullPrompt = Editor(Text(current, "fullPrompt"), true, 260);
        var customName = Editor(Text(current, "fullPromptLabel", startsCustom ? Text(current, "label") : ""), false);
        customPanel.Children.Add(Label("在这里写完整的人设。Webrige 会在前面加上工具和权限规则。", 12, false, "#617A75"));
        Field(customPanel, "自定义提示词", fullPrompt);
        Field(customPanel, "预设名称（可选）", customName);
        System.Action updateMode = delegate
        {
            bool custom = mode.SelectedIndex == 1;
            standardPanel.Visibility = custom ? Visibility.Collapsed : Visibility.Visible;
            customPanel.Visibility = custom ? Visibility.Visible : Visibility.Collapsed;
        };
        mode.SelectionChanged += delegate { updateMode(); };
        updateMode();
        var name = Editor(Text(current, "name"), false);
        var personality = Editor(Text(current, "personality"), true, 72);
        var style = Editor(Text(current, "style"), true, 66);
        var relationship = Editor(Text(current, "relationship"), true, 60);
        var instructions = Editor(Text(current, "instruction"), true, 82);
        var age = Editor(Convert.ToString(Value(current, "age") ?? 23), false);
        var job = Editor(Text(current, "job"), false);
        var looks = Editor(Text(current, "appearance"), true, 62);
        var background = Editor(Text(current, "background"), true, 62);
        var owner = Editor(Text(current, "ownerName", "主人"), false);
        var privateLimit = Editor(Convert.ToString(Value(current, "privateMaxChars") ?? 280), false);
        var groupLimit = Editor(Convert.ToString(Value(current, "groupMaxChars") ?? 100), false);
        var emoji = new ComboBox { ItemsSource = new[] { "关", "少", "正常", "多" }, SelectedItem = Text(current, "emoji", "正常") };
        var proactive = Toggle("主动延伸话题", Preference(current, "proactive", true));
        var opinions = Toggle("主动表达观点", Preference(current, "opinions", true));
        var roast = Toggle("对本人使用顶嘴人格", Preference(current, "masterRoast"));
        var preserved = current;
        var identityLeft = new StackPanel();
        Field(identityLeft, "名字", name);
        Field(identityLeft, "职业", job);
        Field(identityLeft, "外观", looks);
        Field(identityLeft, "性格", personality);
        var identityRight = new StackPanel();
        Field(identityRight, "年龄", age);
        Field(identityRight, "背景", background);
        Field(identityRight, "说话方式", style);
        var identity = new Grid();
        identity.ColumnDefinitions.Add(new ColumnDefinition());
        identity.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(16) });
        identity.ColumnDefinitions.Add(new ColumnDefinition());
        Grid.SetColumn(identityRight, 2);
        identity.Children.Add(identityLeft);
        identity.Children.Add(identityRight);
        standardPanel.Children.Add(identity);
        Field(standardPanel, "你们的关系和称呼", relationship);
        Field(standardPanel, "对本人的称呼", owner);
        Field(standardPanel, "私聊回复字数", privateLimit);
        Field(standardPanel, "群聊回复字数", groupLimit);
        Field(standardPanel, "颜文字用量", emoji);
        standardPanel.Children.Add(Row(proactive, opinions, roast));
        standardPanel.Children.Add(Gap(8));
        standardPanel.Children.Add(new Expander { Header = "补充提示词", Content = instructions });
        int loadedPreset = -1;
        bool changingPreset = false;
        System.Action presetLoaded = delegate { };
        presets.SelectionChanged += delegate
        {
            int index = presets.SelectedIndex;
            if (changingPreset || index < 0) return;
            if (!verifyPresets && !ConfirmDiscardPersona())
            {
                changingPreset = true;
                presets.SelectedIndex = loadedPreset;
                changingPreset = false;
                return;
            }
            loadedPreset = index;
            var row = choices[index];
            preserved = row;
            name.Text = Text(row, "name"); personality.Text = Text(row, "personality"); style.Text = Text(row, "style");
            relationship.Text = Text(row, "relationship"); instructions.Text = Text(row, "instruction");
            age.Text = Convert.ToString(Value(row, "age") ?? 23);
            job.Text = Text(row, "job"); looks.Text = Text(row, "appearance"); background.Text = Text(row, "background");
            owner.Text = Text(row, "ownerName", "主人");
            privateLimit.Text = Convert.ToString(Value(row, "privateMaxChars") ?? 280);
            groupLimit.Text = Convert.ToString(Value(row, "groupMaxChars") ?? 100);
            emoji.SelectedItem = Text(row, "emoji", "正常");
            proactive.IsChecked = Preference(row, "proactive", true);
            opinions.IsChecked = Preference(row, "opinions", true); roast.IsChecked = Preference(row, "masterRoast");
            bool custom = Text(row, "promptMode") == "custom";
            if (custom)
            {
                fullPrompt.Text = Text(row, "fullPrompt");
                customName.Text = Text(row, "label");
            }
            mode.SelectedIndex = custom ? 1 : 0;
            presetLoaded();
        };
        Func<Dictionary<string, object>> currentFields = delegate
        {
            bool custom = mode.SelectedIndex == 1;
            string title = custom ? customName.Text.Trim() : name.Text.Trim();
            if (custom && title.Length == 0) title = customTitle;
            var fields = NormalizePersona(preserved, name.Text.Trim());
            foreach (var kv in Record("label", title, "name", name.Text.Trim(), "personality", personality.Text.Trim(),
                          "style", style.Text.Trim(), "relationship", relationship.Text.Trim(), "instruction", instructions.Text.Trim(),
                          "promptMode", custom ? "custom" : "preset", "fullPrompt", fullPrompt.Text.Trim(), "fullPromptLabel", customName.Text.Trim(),
                          "age", BoundedInteger(age.Text, 23, 1, 120), "job", job.Text.Trim(), "appearance", looks.Text.Trim(),
                          "background", background.Text.Trim(), "ownerName", owner.Text.Trim(), "emoji", emoji.SelectedItem as string ?? "正常",
                          "privateMaxChars", BoundedInteger(privateLimit.Text, 280, 40, 800),
                          "groupMaxChars", BoundedInteger(groupLimit.Text, 100, 20, 300),
                          "proactive", proactive.IsChecked == true, "opinions", opinions.IsChecked == true, "masterRoast", roast.IsChecked == true))
                fields[kv.Key] = kv.Value;
            return fields;
        };
        if (verifyPresets)
        {
            if (originals.Count == 0) throw new InvalidDataException("缺少随包的人设预设。");
            for (int index = 0; index < builtIn.Count; index++)
            {
                presets.SelectedIndex = index;
                var fields = currentFields();
                foreach (string key in new[] { "job", "appearance", "personality", "background", "style" })
                {
                    string actual = Text(fields, key);
                    if (String.IsNullOrWhiteSpace(actual) || actual != Text(builtIn[index], key))
                        throw new InvalidDataException("人设预设载入失败：" + Text(builtIn[index], "label") + "/" + key);
                }
            }
            mode.SelectedIndex = 1;
            fullPrompt.Text = "自定义人物设定。";
            var custom = NormalizePersona(currentFields(), customTitle);
            if (Text(custom, "promptMode") != "custom" || Text(custom, "fullPrompt") != fullPrompt.Text ||
                customPanel.Visibility != Visibility.Visible || standardPanel.Visibility != Visibility.Collapsed)
                throw new InvalidDataException("完全自定义提示词载入失败。");
            return wrap;
        }
        var feedback = Label("", 12, false, "#0F665C");
        var activePersona = Label("", 13, true);
        var draftState = Label("", 12, false, "#52686B");
        string savedDraft = json.Serialize(currentFields());
        Func<bool> isDirty = delegate { return json.Serialize(currentFields()) != savedDraft; };
        personaDraftDirty = isDirty;
        System.Action updateDraftState = delegate
        {
            var applied = Persona();
            string modeLabel = Text(applied, "promptMode") == "custom" ? "完全自定义" : "预设和字段";
            activePersona.Text = "已保存的人设 · " + Text(applied, "label", Text(applied, "name", "小澄")) + " · " + modeLabel;
            draftState.Text = isDirty() ? "有未保存的修改" : "修改保存后在下一轮生效";
            feedback.Text = "";
        };
        presetLoaded = updateDraftState;
        foreach (var field in new[] { name, personality, style, relationship, instructions, age, job, looks, background,
                                      owner, privateLimit, groupLimit, fullPrompt, customName })
            field.TextChanged += delegate { updateDraftState(); };
        mode.SelectionChanged += delegate { updateDraftState(); };
        emoji.SelectionChanged += delegate { updateDraftState(); };
        foreach (var field in new[] { proactive, opinions, roast })
        {
            field.Checked += delegate { updateDraftState(); };
            field.Unchecked += delegate { updateDraftState(); };
        }
        updateDraftState();
        Func<bool> validPersona = delegate
        {
            bool custom = mode.SelectedIndex == 1;
            if (custom && String.IsNullOrWhiteSpace(fullPrompt.Text)) { feedback.Text = "请填写完整的自定义提示词。"; return false; }
            if (!custom && String.IsNullOrWhiteSpace(name.Text)) { feedback.Text = "请给助手填写一个名字。"; return false; }
            return true;
        };
        var save = Action("保存人设", delegate
        {
            if (!validPersona()) return;
            object previous;
            bool hadPersona = settings.TryGetValue("persona", out previous);
            var fields = currentFields();
            settings["persona"] = fields;
            if (!Save())
            {
                if (hadPersona) settings["persona"] = previous;
                else settings.Remove("persona");
                feedback.Text = "保存失败，请检查 Webrige 的本地目录权限。";
                return;
            }
            savedDraft = json.Serialize(fields);
            updateDraftState();
            feedback.Text = "已保存，从下一轮开始使用。";
        }, "AccentAction");
        System.Action reloadPresets = delegate
        {
            choices = builtIn.Concat(Items(Value(settings, "savedPersonas"))).ToList();
            changingPreset = true;
            presets.ItemsSource = choices.Select(row => Text(row, "label")).ToList();
            presets.SelectedIndex = -1;
            loadedPreset = -1;
            changingPreset = false;
        };
        var actions = Row(Action("导入预设 / 提示词", delegate { ImportPersonaPresets(reloadPresets); }), Action("存为我的预设", delegate
        {
            if (!validPersona()) return;
            var fields = currentFields();
            var rows = Items(Value(settings, "savedPersonas"));
            rows.RemoveAll(item => Text(item, "label") == Text(fields, "label"));
            rows.Add(fields);
            var previous = Value(settings, "savedPersonas");
            settings["savedPersonas"] = rows;
            if (!Save())
            {
                settings["savedPersonas"] = previous;
                feedback.Text = "预设保存失败。";
                return;
            }
            reloadPresets();
            feedback.Text = "已存为预设。";
        }), Action("导出人设", delegate { if (validPersona()) ExportPersona(currentFields()); }));
        card.Children.Add(actions);
        wrap.Children.Insert(3, Card(Column(activePersona, Gap(5), draftState)));
        wrap.Children.Add(Card(card));
        var footer = Card(Column(Row(save, Action("到工作台试聊", delegate { Navigate("home"); })), feedback));
        var layout = new DockPanel { Margin = new Thickness(25, 23, 25, 0) };
        DockPanel.SetDock(footer, Dock.Bottom);
        layout.Children.Add(footer);
        layout.Children.Add(new ScrollViewer { Content = wrap, VerticalScrollBarVisibility = ScrollBarVisibility.Auto,
                                               HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled });
        return layout;
    }

    private static string ContactName(Dictionary<string, object> row)
    {
        string remark = Text(row, "remark");
        return remark.Length == 0 ? Text(row, "name", "微信会话") : remark;
    }

    private void FilterContacts()
    {
        if (contactPicker == null || contactSearch == null) return;
        string term = contactSearch.Text.Trim();
        var previous = contactPicker.SelectedItem as ComboBoxItem;
        string selected = previous == null ? null : previous.Tag as string;
        contactPicker.Items.Clear();
        if (SelectedAccountId.Length == 0) { contactPicker.IsEnabled = false; return; }
        foreach (var entry in contacts.Where(row => ContactName(row).IndexOf(term, StringComparison.CurrentCultureIgnoreCase) >= 0).Take(250))
        {
            string id = Text(entry, "wxid");
            var item = new ComboBoxItem { Content = (id.EndsWith("@chatroom") ? "群聊  ·  " : "私聊  ·  ") + ContactName(entry), Tag = id };
            contactPicker.Items.Add(item);
            if (selected == id) contactPicker.SelectedItem = item;
        }
        contactPicker.IsEnabled = contactPicker.Items.Count > 0;
    }

    private Dictionary<string, object> ApprovalContacts()
    {
        return Value(settings, "approvalContacts") as Dictionary<string, object> ?? new Dictionary<string, object>();
    }

    private Dictionary<string, object> CurrentApprover()
    {
        var approvals = ApprovalContacts();
        var scoped = Value(approvals, SelectedAccountId) as Dictionary<string, object>;
        var legacy = Value(settings, "approvalContact") as Dictionary<string, object>;
        var saved = scoped ?? Value(settings, "approvalContact") as Dictionary<string, object>;
        string id = Text(saved, "id"), owner = Text(settings, "ownerContactId");
        if (owner.Length == 0 && !settings.ContainsKey("ownerContactId"))
        {
            var ids = approvals.Values.Select(item => Text(item as Dictionary<string, object>, "id"))
                .Concat(new[] { Text(legacy, "id") }).Where(value => value.Length > 0).Distinct().ToArray();
            if (ids.Length == 1) owner = ids[0];
        }
        return id.Length > 0 && id == owner && Text(saved, "account") == SelectedAccountId ? saved : null;
    }

    private void FilterApprovers()
    {
        if (approvalPicker == null || approvalSearch == null) return;
        var selected = approvalPicker.SelectedItem as ComboBoxItem;
        var saved = CurrentApprover();
        string identifier = selected == null ? Text(saved, "id") : selected.Tag as string;
        string query = approvalSearch.Text.Trim();
        approvalPicker.Items.Clear();
        foreach (var contact in contacts.Where(row =>
        {
            string id = Text(row, "wxid");
            return SelectedAccountId.Length > 0 && id.Length > 0 && id != SelectedAccountId && id != "filehelper" &&
                !id.EndsWith("@chatroom") && !Object.Equals(Value(row, "isGroup"), true) &&
                ContactName(row).IndexOf(query, StringComparison.CurrentCultureIgnoreCase) >= 0;
        }).Take(250))
        {
            string id = Text(contact, "wxid");
            var item = new ComboBoxItem { Content = ContactName(contact), Tag = id };
            approvalPicker.Items.Add(item);
            if (identifier == id) approvalPicker.SelectedItem = item;
        }
        approvalPicker.IsEnabled = approvalPicker.Items.Count > 0;
    }

    private UIElement ApprovalCard()
    {
        var saved = CurrentApprover();
        string label = Text(saved, "name", "尚未设置");
        var card = Column(Label("主人与微信审批", 16, true), Gap(5),
            Label("绑定你的个人微信号。主人私聊可在工作区办事，额外权限会在私聊列明范围与编号。", 12, false, "#52686B"),
            Gap(10), Label("当前主人 · " + label, 13, true), Gap(8));
        approvalSearch = Editor("", false);
        approvalPicker = new ComboBox();
        approvalSearch.TextChanged += delegate { FilterApprovers(); };
        Field(card, "搜索联系人", approvalSearch);
        Field(card, "主人微信", approvalPicker);
        card.Children.Add(Row(Action("绑定主人", delegate
        {
            var item = approvalPicker.SelectedItem as ComboBoxItem;
            if (item == null || SelectedAccountId.Length == 0) { Log("请在已选账号下选择一个私聊联系人。"); return; }
            var approvals = ApprovalContacts();
            approvals[SelectedAccountId] = Record("id", item.Tag, "name", item.Content, "account", SelectedAccountId);
            settings["approvalContacts"] = approvals;
            settings["ownerContactId"] = item.Tag as string;
            if (Save()) Navigate("wechat");
        }, "AccentAction"), Action("解除绑定", delegate
        {
            var approvals = ApprovalContacts();
            approvals.Remove(SelectedAccountId);
            settings["approvalContacts"] = approvals;
            var legacy = Value(settings, "approvalContact") as Dictionary<string, object>;
            if (Text(legacy, "account") == SelectedAccountId) settings.Remove("approvalContact");
            if (Save()) Navigate("wechat");
        })));
        FilterApprovers();
        return Card(card);
    }

    private void ScanWechatAccounts()
    {
        if (accountScanRequested) return;
        if (Send(Record("type", "wechat_accounts"), false)) accountScanRequested = true;
    }

    private void SelectWechatAccount(Dictionary<string, object> item)
    {
        string directory = Text(item, "account");
        if (directory.Length == 0 || directory == SelectedAccount) return;
        string previousAccount = SelectedAccount, previousDirectory = Text(settings, "wechatDirectory");
        settings["wechatAccount"] = directory;
        settings["wechatDirectory"] = Text(item, "directory");
        if (!Save())
        {
            settings["wechatAccount"] = previousAccount;
            settings["wechatDirectory"] = previousDirectory;
            return;
        }
        bool launched = bridgeState != "stopped";
        contacts.Clear();
        histories.Clear();
        historyChat = PreviewId;
        liveAccountName = "";
        windowVerified = uiaReady = false;
        Navigate("wechat");
        if (launched) BridgeCommand("restart_bridge"); else Attach();
    }

    private UIElement AccountCard()
    {
        accountStatus = Label("", 13, true);
        uiaStatus = Label("", 12, false, "#52686B");
        var card = Column(Label("登录账号", 16, true), Gap(6), accountStatus, Gap(4), uiaStatus, Gap(10));
        var choices = new WrapPanel();
        foreach (var row in wechatAccounts)
        {
            string id = Text(row, "id");
            string name = Text(row, "name");
            bool selected = Text(row, "account") == SelectedAccount;
            var tile = Action(name.Length == 0 ? id : name + " · " + id, delegate { SelectWechatAccount(row); },
                              selected ? "AccentAction" : "Action");
            tile.Margin = new Thickness(0, 0, 8, 8);
            tile.ToolTip = Object.Equals(Value(row, "live"), true) ? "已检测到这个账号正在登录" : "本机有这个账号的数据";
            choices.Children.Add(tile);
        }
        if (wechatAccounts.Count == 0)
            card.Children.Add(Label("请登录桌面微信，再刷新账号。", 12, false, "#52686B"));
        card.Children.Add(choices);
        card.Children.Add(Row(Action("刷新账号", ScanWechatAccounts), Action("UIA 自检", delegate { Send(Record("type", "uia_check")); })));
        return Card(card);
    }

    private UIElement WeChatPage()
    {
        var page = Page("微信桥接", "管理桌面微信的收发、接入会话与微信授权。");
        if (!accountCatalogLoaded) ScanWechatAccounts();
        bridgeValue = Label(bridgeStatus, 18, true);
        bridgeStart = Action("启动桥接", Attach, "AccentAction");
        bridgeStop = Action("停止桥接", delegate { BridgeCommand("detach"); });
        bridgeRestart = Action("重启桥接", delegate { BridgeCommand("restart_bridge"); });
        page.Children.Add(AccountCard());
        page.Children.Add(Card(Column(Label("桥接状态", 12, true, "#52686B"), Gap(4), bridgeValue, Gap(10), Row(bridgeStart, bridgeStop, bridgeRestart))));
        var controls = Column(Label("接入一个聊天", 16, true), Gap(5),
            Label("候选来自所选账号的微信聊天列表。", 12, false, "#52686B"), Gap(10));
        contactSearch = Editor("", false);
        contactPicker = new ComboBox();
        Field(controls, "搜索联系人或群名", contactSearch);
        Field(controls, "选择聊天", contactPicker);
        contactSearch.TextChanged += delegate { FilterContacts(); };
        var groupMode = new ComboBox { ItemsSource = new[] { "被 @ 时回复", "收到消息就回复" }, SelectedIndex = 0 };
        Field(controls, "群聊回复方式", groupMode);
        var newCapability = ChatCapabilityPicker(false);
        Field(controls, "会话权限", newCapability);
        var action = Action("接入聊天", delegate
        {
            var item = contactPicker.SelectedItem as ComboBoxItem;
            string account = SelectedAccountId;
            if (item == null || account.Length == 0) { Log("请先选登录账号，再选择该账号的会话。"); return; }
            string id = item.Tag as string;
            var contact = contacts.FirstOrDefault(row => Text(row, "wxid") == id);
            var rows = Routes();
            rows.RemoveAll(row => Text(row, "id") == id && Text(row, "account", account) == account);
            rows.Add(Record("id", id, "name", ContactName(contact), "account", account, "enabled", true,
                            "capability", newCapability.SelectedIndex == 1 ? "attachments" : "chat",
                            "mode", id.EndsWith("@chatroom") && groupMode.SelectedIndex == 0 ? "at" : "auto"));
            settings["routes"] = rows;
            if (Save()) { Log("已接入「" + ContactName(contact) + "」。"); Navigate("wechat"); }
        }, "AccentAction");
        controls.Children.Add(action);
        var sections = new Grid();
        sections.ColumnDefinitions.Add(new ColumnDefinition());
        sections.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(14) });
        sections.ColumnDefinitions.Add(new ColumnDefinition());
        var approval = ApprovalCard();
        Grid.SetColumn(approval, 2);
        sections.Children.Add(Card(controls));
        sections.Children.Add(approval);
        page.Children.Add(sections);
        var momentsToggle = Toggle("允许本人从微信私聊指令发布文字朋友圈", Preference(settings, "momentsEnabled"));
        momentsToggle.Click += delegate { settings["momentsEnabled"] = momentsToggle.IsChecked == true; Save(); };
        var patToggle = Toggle("启用微信拍一拍（私聊可自动回拍）", Preference(settings, "patEnabled"));
        patToggle.Click += delegate { settings["patEnabled"] = patToggle.IsChecked == true; Save(); };
        page.Children.Add(Card(Column(Label("附件和微信互动", 16, true), Gap(8),
            Label("会话使用「模型与推理」所选引擎。开放附件后可处理本会话交来的文件。普通会话仍使用各自的权限范围。", 13, false, "#52686B"),
            Gap(8), patToggle, momentsToggle,
            Label("本人账号使用右侧设置的微信授权接收人。发布结果会在微信和诊断页显示。", 12, false, "#52686B"))));
        FilterContacts();
        var entries = Column(Label("已接入", 16, true), Gap(10));
        var configured = AccountRoutes();
        if (configured.Count == 0) entries.Children.Add(Label("还没有接入的聊天。", 13, false, "#52686B"));
        foreach (var route in configured)
        {
            var captured = route;
            string id = Text(captured, "id");
            string name = Text(captured, "name", "微信会话");
            bool enabled = !Object.Equals(Value(captured, "enabled"), false);
            bool isGroup = id.EndsWith("@chatroom");
            var mode = isGroup ? "群聊" : "私聊 · 自动回复";
            bool isOwner = !id.EndsWith("@chatroom") && id == Text(CurrentApprover(), "id");
            var details = new DockPanel { LastChildFill = true, Margin = new Thickness(0, 0, 0, 10) };
            var buttons = Row(Action(enabled ? "暂停" : "恢复", delegate
            {
                var all = Routes();
                var routeToUpdate = all.FirstOrDefault(row => Text(row, "id") == id && Text(row, "account") == SelectedAccountId);
                if (routeToUpdate == null) return;
                routeToUpdate["enabled"] = !enabled;
                settings["routes"] = all;
                if (Save()) Navigate("wechat");
            }),
                              Action("记录", delegate { historyChat = id; Navigate("history"); }));
            DockPanel.SetDock(buttons, Dock.Right);
            details.Children.Add(buttons);
            var permission = ChatCapabilityPicker(Text(captured, "capability") == "attachments");
            permission.SelectionChanged += delegate
            {
                var all = Routes();
                var current = all.FirstOrDefault(row => Text(row, "id") == id && Text(row, "account") == SelectedAccountId);
                if (current == null) return;
                current["capability"] = permission.SelectedIndex == 1 ? "attachments" : "chat";
                settings["routes"] = all;
                Save();
            };
            var information = Column(Label(name, 14, true), Label(enabled ? mode : "已暂停", 12, false, "#52686B"), Gap(5));
            if (isGroup)
            {
                var replyMode = new ComboBox { ItemsSource = new[] { "被 @ 时回复", "收到消息就回复" },
                    SelectedIndex = Text(captured, "mode", "at") == "at" ? 0 : 1 };
                replyMode.SelectionChanged += delegate
                {
                    var all = Routes();
                    var current = all.FirstOrDefault(row => Text(row, "id") == id && Text(row, "account") == SelectedAccountId);
                    if (current == null) return;
                    current["mode"] = replyMode.SelectedIndex == 0 ? "at" : "auto";
                    settings["routes"] = all;
                    Save();
                };
                information.Children.Add(replyMode);
            }
            information.Children.Add(isOwner ? (UIElement)Label("主人私聊", 12, true, "#0F665C") : permission);
            details.Children.Add(information);
            entries.Children.Add(details);
        }
        page.Children.Add(Card(entries));
        return page;
    }

    private static ComboBox ChatCapabilityPicker(bool attachments)
    {
        return new ComboBox
        {
            ItemsSource = new[] { "聊天与看图", "处理该会话附件" },
            SelectedIndex = attachments ? 1 : 0,
            MaxWidth = 180,
            HorizontalAlignment = HorizontalAlignment.Left
        };
    }

    private UIElement ConversationArea(double height)
    {
        conversationPanel = new StackPanel();
        conversationScroll = new ScrollViewer { Content = conversationPanel, VerticalScrollBarVisibility = ScrollBarVisibility.Auto, Height = height };
        return conversationScroll;
    }

    private void RenderHistory(string chat)
    {
        if (conversationPanel == null) return;
        conversationPanel.Children.Clear();
        List<Dictionary<string, object>> items;
        if (!histories.TryGetValue(chat, out items) || items.Count == 0)
        {
            conversationPanel.Children.Add(Label(chat == PreviewId ? "发一句话试试当前人设。" : "这里会显示接入后的聊天记录。", 12, false, "#617A75"));
            return;
        }
        foreach (var row in items)
        {
            string text = Text(row, "text");
            string reply = Text(row, "reply");
            conversationPanel.Children.Add(Bubble(Text(row, "sender", "微信联系人"), text, "#E4F2EC", true));
            if (reply.Length != 0)
                conversationPanel.Children.Add(Bubble(Text(row, "state") == "failed" ? "引擎状态" : Text(Persona(), "name", "助理"), reply, "#F2F5F7", false));
            else if (Text(row, "state") == "queued" || Text(row, "state") == "running")
                conversationPanel.Children.Add(Label("正在处理…", 12, false, "#52686B"));
        }
        conversationScroll.ScrollToEnd();
    }

    private Border Bubble(string author, string text, string color, bool right)
    {
        var bubble = new Border { Background = Brush(color), CornerRadius = new CornerRadius(10), Padding = new Thickness(11, 7, 11, 8),
                                  Margin = new Thickness(2, 2, 13, 7), MaxWidth = 530,
                                  HorizontalAlignment = right ? HorizontalAlignment.Right : HorizontalAlignment.Left };
        bubble.Child = Column(Label(author, 11, true, "#52686B"), Label(text));
        return bubble;
    }

    private UIElement HistoryPage()
    {
        var page = Page("聊天记录", "查看绑定后的对话，为不同会话记住不同的信息。");
        var choices = new ComboBox();
        choices.Items.Add(new ComboBoxItem { Content = "本机试聊", Tag = PreviewId });
        foreach (var route in AccountRoutes()) choices.Items.Add(new ComboBoxItem { Content = Text(route, "name", "微信会话"), Tag = Text(route, "id") });
        choices.SelectedItem = choices.Items.Cast<ComboBoxItem>().FirstOrDefault(item => (string)item.Tag == historyChat) ?? choices.Items[0];
        historyChat = (string)((ComboBoxItem)choices.SelectedItem).Tag;
        sessionNotice = Label("", 12, false, "#52686B");
        var panel = Column(choices, Gap(8), Row(Action("重连引擎会话", delegate
        {
            if (Send(Record("type", "reconnect", "chat", historyChat, "account",
                            historyChat == PreviewId ? "local" : SelectedAccountId)))
                sessionNotice.Text = "正在重连这条聊天…";
            else sessionNotice.Text = "本地内核当前不可用。";
        })), sessionNotice, Gap(8), ConversationArea(288));
        page.Children.Add(Card(panel));
        var memories = Value(settings, "accountMemory") as Dictionary<string, object> ?? new Dictionary<string, object>();
        var legacy = Value(settings, "memory") as Dictionary<string, object>;
        Func<string, string> readNote = delegate(string chat)
        {
            string owner = chat == PreviewId ? "local" : SelectedAccountId;
            var memory = Value(memories, owner) as Dictionary<string, object>;
            var accounts = Routes().Where(row => Text(row, "id") == chat).Select(row => Text(row, "account")).Distinct();
            return Text(memory, chat, chat == PreviewId || accounts.SequenceEqual(new[] { owner }) ? Text(legacy, chat) : "");
        };
        var notes = Editor(readNote(historyChat), true, 82);
        choices.SelectionChanged += delegate
        {
            historyChat = ((ComboBoxItem)choices.SelectedItem).Tag as string;
            sessionNotice.Text = "";
            notes.Text = readNote(historyChat);
            RenderHistory(historyChat);
            Send(Record("type", "history", "chat", historyChat), false);
        };
        var marker = Label("", 12, false, "#0F665C");
        page.Children.Add(Card(Column(Label("这个会话要记住的事", 16, true), Gap(8), notes, Gap(10), Row(Action("保存记忆", delegate
        {
            string owner = historyChat == PreviewId ? "local" : SelectedAccountId;
            var memory = Value(memories, owner) as Dictionary<string, object> ?? new Dictionary<string, object>();
            memory[historyChat] = notes.Text.Trim();
            memories[owner] = memory;
            settings["accountMemory"] = memories;
            if (Save()) marker.Text = "已更新该会话的长期记忆。";
        }, "AccentAction"), Action("清空此处聊天记录", delegate
        {
            if (MessageBox.Show(this, "清空 Webrige 中这个会话的历史，并从新的 Harness 会话继续？", "清空聊天记录", MessageBoxButton.YesNo) == MessageBoxResult.Yes)
                Send(Record("type", "forget", "chat", historyChat));
        })), Gap(6), marker)));
        RenderHistory(historyChat);
        Send(Record("type", "history", "chat", historyChat), false);
        return page;
    }

    private static bool IsDesktopEngine(string engine) { return engine == "doubao" || engine == "workbuddy"; }

    private static string EngineLabel(string engine)
    {
        switch (engine)
        {
            case "codex": return "Codex";
            case "doubao": return "豆包 Windows 客户端";
            case "workbuddy": return "WorkBuddy Windows 客户端";
            default: return "DeepSeek Harness";
        }
    }

    private UIElement EnginePage()
    {
        var page = Page("模型与推理", "选择本机引擎、模型、推理程度和工作区。");
        var profile = Column(Label("当前引擎", 19, true), Gap(5));
        enginePicker = new ComboBox();
        enginePicker.Items.Add(Choice("deepseek", "DeepSeek Harness"));
        enginePicker.Items.Add(Choice("codex", "Codex"));
        enginePicker.Items.Add(Choice("doubao", EngineLabel("doubao")));
        enginePicker.Items.Add(Choice("workbuddy", EngineLabel("workbuddy")));
        Pick(enginePicker, Text(settings, "engine", "deepseek"));
        Field(profile, "引擎", enginePicker);
        engineValue = Label(engineStatus, 13, false, "#52686B");
        profile.Children.Add(engineValue);
        profile.Children.Add(Gap(13));
        modelCatalogs.TryGetValue(Selected(enginePicker), out modelCatalog);
        var harnessOptions = Column();
        AddModelControls(harnessOptions);
        var workspaces = new ComboBox();
        var workspaceLabel = Label("工作区", 13, true);
        Action fillWorkspaces = delegate
        {
            workspaces.Items.Clear();
            string engine = Selected(enginePicker);
            workspaces.Items.Add(Choice("", engine == "workbuddy" ? "Webrige 专用 WorkBuddy 工作区"
                : engine == "doubao" ? "Webrige 专用豆包工作区"
                : EditingCodex ? "Webrige 专用 Codex 工作区" : "跟随 Harness 默认工作区"));
            workspaceLabel.Text = EditingDesktopApp ? "附件与成果工作区" : "工作区";
            string saved = Text(settings, WorkspaceKey);
            if (!EditingDesktopApp && !EditingCodex)
                foreach (var project in projects) workspaces.Items.Add(Choice(Text(project, "path"), Text(project, "title"), Text(project, "path")));
            if (saved.Length > 0 && !workspaces.Items.Cast<ComboBoxItem>().Any(item => (string)item.Tag == saved))
                workspaces.Items.Add(Choice(saved, new DirectoryInfo(saved).Name, saved));
            Pick(workspaces, saved);
        };
        fillWorkspaces();
        refreshEngineWorkspaceChoices = delegate
        {
            if (EditingDesktopApp || EditingCodex) return;
            foreach (var project in projects)
            {
                string path = Text(project, "path");
                if (!workspaces.Items.Cast<ComboBoxItem>().Any(item => (string)item.Tag == path))
                    workspaces.Items.Add(Choice(path, Text(project, "title"), path));
            }
        };
        harnessOptions.Children.Add(workspaceLabel);
        harnessOptions.Children.Add(Gap(4));
        var workspaceRow = new DockPanel { LastChildFill = true };
        var chooseWorkspace = Action("选择目录", delegate
        {
            using (var dialog = new Forms.FolderBrowserDialog { ShowNewFolderButton = false, Description = workspaceLabel.Text })
                if (dialog.ShowDialog() == Forms.DialogResult.OK)
                {
                    if (!workspaces.Items.Cast<ComboBoxItem>().Any(item => (string)item.Tag == dialog.SelectedPath))
                        workspaces.Items.Add(Choice(dialog.SelectedPath, new DirectoryInfo(dialog.SelectedPath).Name, dialog.SelectedPath));
                    Pick(workspaces, dialog.SelectedPath);
                }
        });
        chooseWorkspace.Margin = new Thickness(8, 0, 0, 0);
        DockPanel.SetDock(chooseWorkspace, Dock.Right);
        workspaceRow.Children.Add(chooseWorkspace);
        workspaceRow.Children.Add(workspaces);
        harnessOptions.Children.Add(workspaceRow);
        harnessOptions.Children.Add(Gap(12));
        var mode = new ComboBox { ItemsSource = new[] { "只读查阅", "允许在工作区编辑" }, SelectedIndex = Text(settings, "permission") == "read-only" ? 0 : 1 };
        var permissionOptions = Column();
        Field(permissionOptions, "主人工作区权限", mode);
        harnessOptions.Children.Add(permissionOptions);
        profile.Children.Add(harnessOptions);
        var appHint = Label("", 13, false, "#52686B");
        profile.Children.Add(appHint);
        var hint = Label("", 12, false, "#0F665C");
        profile.Children.Add(Row(Action("保存", delegate
        {
            settings["engine"] = Selected(enginePicker);
            settings[WorkspaceKey] = Selected(workspaces);
            SaveModelChoice();
            if (!EditingDesktopApp)
                settings["permission"] = mode.SelectedIndex == 1 ? "workspace-write" : "read-only";
            if (Save()) hint.Text = "已保存，下次对话时使用。";
        }, "AccentAction"), Action("重新检测本机引擎", delegate { Send(Record("type", "catalog")); })));
        profile.Children.Add(Gap(7));
        profile.Children.Add(hint);
        page.Children.Add(Card(profile));
        var advanced = new Expander { Header = "高级设置", Padding = new Thickness(3) };
        var advancedCard = Card(advanced);
        var pathLabel = Label("", 12, false, "#52686B");
        Action fillPath = delegate
        {
            string path = EditingCodex ? Text(settings, "codexPath", codexPath) : Text(settings, "harness", harnessPath);
            pathLabel.Text = path.Length > 0 ? path : "尚未检测到所选引擎。";
        };
        Action updateVisibility = delegate
        {
            permissionOptions.Visibility = EditingDesktopApp ? Visibility.Collapsed : Visibility.Visible;
            advancedCard.Visibility = EditingDesktopApp ? Visibility.Collapsed : Visibility.Visible;
            appHint.Visibility = EditingDesktopApp ? Visibility.Visible : Visibility.Collapsed;
            appHint.Text = Selected(enginePicker) == "doubao" ? "对话和文件任务可分别选择豆包模式。工作区用于微信附件和成果，豆包项目在客户端内管理。"
                : "主人私聊和本机试聊可使用 WorkBuddy 工作任务。其他会话需要客户端支持可核验的受限权限。";
        };
        fillPath();
        updateVisibility();
        var values = Column(Gap(10), pathLabel, Gap(10));
        values.Children.Add(Row(Action("选择引擎程序", delegate
        {
            var dialog = new Microsoft.Win32.OpenFileDialog { Filter = EditingCodex ? "Codex|codex.exe" : "DeepSeek Harness / DSH Desktop|DeepSeek Harness.exe;DSH Desktop.exe", CheckFileExists = true };
            if (dialog.ShowDialog(this) == true)
            {
                settings[EditingCodex ? "codexPath" : "harness"] = dialog.FileName;
                if (Save()) { fillPath(); LoadModels(Selected(modelPicker)); }
            }
        })));
        enginePicker.SelectionChanged += delegate
        {
            modelCatalogs.TryGetValue(Selected(enginePicker), out modelCatalog);
            chatModePicker.Items.Clear();
            fillWorkspaces();
            fillPath();
            updateVisibility();
            FillModels(Text(settings, ModelKey), Text(settings, ReasoningKey));
            LoadModels(Text(settings, ModelKey));
        };
        advanced.Content = values;
        page.Children.Add(advancedCard);
        return page;
    }

    private void Log(string text)
    {
        activity.Add(DateTime.Now.ToString("HH:mm:ss") + "  " + text);
        if (activity.Count > 160) activity.RemoveAt(0);
    }

    private void Attach()
    {
        if (bridgeState != "stopped") return;
        if (SelectedAccount.Length == 0)
        {
            Navigate("wechat");
            Log("请先选择用于收发消息的微信账号。");
            return;
        }
        if (!Save()) return;
        if (service == null) { attachPending = true; StartService(); }
        if (service == null || !Send(Record("type", "attach"))) return;
        attachPending = false;
        SetBridgeState("starting");
        Status();
    }

    private static string Quoted(string value) { return "\"" + value.TrimEnd('\\') + "\""; }

    private void StartService()
    {
        if (service != null) return;
        if (!VerifyRuntime(false))
        {
            Log("Python 运行库不完整。请从完整的 Webrige 安装目录启动，或重新安装。");
            engineStatus = "运行库不完整";
            Status();
            return;
        }
        try
        {
            var start = new ProcessStartInfo(Path.Combine(root, "python", "python.exe"), "-B -u " + Quoted(Path.Combine(root, "webrige.py")) + " --state " + Quoted(state));
            start.WorkingDirectory = root;
            start.UseShellExecute = false;
            start.CreateNoWindow = true;
            start.RedirectStandardInput = start.RedirectStandardOutput = start.RedirectStandardError = true;
            start.StandardOutputEncoding = start.StandardErrorEncoding = Encoding.UTF8;
            start.EnvironmentVariables["PYTHONUTF8"] = "1";
            var child = new Process { StartInfo = start, EnableRaisingEvents = true };
            child.OutputDataReceived += delegate(object sender, DataReceivedEventArgs args)
            {
                if (!String.IsNullOrEmpty(args.Data)) Dispatcher.BeginInvoke(new Action(delegate { ReadEvent(args.Data); }));
            };
            child.ErrorDataReceived += delegate(object sender, DataReceivedEventArgs args)
            {
                if (!String.IsNullOrEmpty(args.Data)) Dispatcher.BeginInvoke(new Action(delegate { Log("本地服务输出诊断。请检查安装和运行权限。"); }));
            };
            child.Exited += delegate { Dispatcher.BeginInvoke(new Action(delegate
            {
                if (service != child) return;
                service = null; child.Dispose(); SetBridgeState("stopped"); Status();
                if (!closing) Log("Webrige 本地服务已停止。");
            })); };
            child.Start();
            service = child;
            child.BeginOutputReadLine();
            child.BeginErrorReadLine();
        }
        catch (Exception) { Log("无法启动本地服务，请重新安装 Webrige。"); }
    }

    private bool Send(Dictionary<string, object> command, bool showError = true)
    {
        try
        {
            if (service == null || service.HasExited) return false;
            var bytes = Encoding.UTF8.GetBytes(json.Serialize(command) + "\n");
            service.StandardInput.BaseStream.Write(bytes, 0, bytes.Length);
            service.StandardInput.BaseStream.Flush();
            return true;
        }
        catch (Exception)
        {
            if (showError) Log("本地服务暂时不可用。");
            return false;
        }
    }

    private void ReadEvent(string data)
    {
        try
        {
            var item = json.Deserialize<Dictionary<string, object>>(data);
            switch (Text(item, "event"))
            {
                case "catalog":
                    harnessPath = Text(item, "harness");
                    codexPath = Text(item, "codex");
                    string engineName = Text(settings, "engine");
                    bool useCodex = engineName == "codex";
                    if (IsDesktopEngine(engineName))
                        engineStatus = Object.Equals(Value(item, engineName), true) ? "已检测到 " + EngineLabel(engineName)
                            : "尚未检测到 " + EngineLabel(engineName);
                    else
                        engineStatus = (useCodex ? codexPath : harnessPath).Length > 0
                            ? (useCodex ? "已检测到 Codex" : "已检测到 Harness") : "尚未检测到";
                    projects.Clear(); projects.AddRange(Items(Value(item, "workspaces")));
                    if (currentPage == "engine" && modelPicker != null)
                    {
                        if (refreshEngineWorkspaceChoices != null) refreshEngineWorkspaceChoices();
                        LoadModels(Selected(modelPicker));
                    }
                    if (currentPage == "diagnostics" && diagnosticTimer == null) Navigate("diagnostics");
                    if (currentPage == "wechat" && !accountCatalogLoaded) ScanWechatAccounts();
                    if (attachPending) Attach();
                    Status();
                    Send(Record("type", "history", "chat", PreviewId), false);
                    break;
                case "engine":
                    engineStatus = "已连接"; Status(); Log(Text(item, "message")); break;
                case "bridge":
                    string directory = Text(item, "accountDir");
                    if (directory.Length > 0 && directory != SelectedAccount) break;
                    liveAccountName = Text(item, "accountName");
                    windowVerified = Object.Equals(Value(item, "windowVerified"), true);
                    uiaReady = Object.Equals(Value(item, "uiaReady"), true);
                    SetBridgeState(Text(item, "state", Object.Equals(Value(item, "ready"), true) ? "running" : "stopped"));
                    Status(); Log(Text(item, "message"));
                    if (currentPage == "history") Send(Record("type", "history", "chat", historyChat), false);
                    break;
                case "model_catalog": ApplyModelCatalog(item); break;
                case "voice_catalog": ApplyVoiceCatalog(item); break;
                case "uia_check":
                    string detail = Text(item, "detail");
                    SetDiagnosticHint(detail);
                    var uiaCheck = diagnosticChecks.FirstOrDefault(row => Text(row, "name") == "UIA 可用");
                    if (uiaCheck != null) { uiaCheck["ok"] = Value(item, "ok"); uiaCheck["detail"] = detail; RenderDiagnosticChecks(); }
                    MessageBox.Show(this, detail, "UIA 自检");
                    break;
                case "diagnostic_report":
                    diagnosticChecks = Items(Value(item, "items"));
                    diagnosticPaths = Items(Value(item, "paths"));
                    diagnosticRuntime = Text(item, "runtime");
                    SetDiagnosticHint("自检完成。");
                    RenderDiagnosticChecks();
                    break;
                case "diagnostic_logs":
                    diagnosticLines = Items(Value(item, "items"));
                    RenderDiagnosticLogs();
                    break;
                case "diagnostics_feedback":
                    SetDiagnosticHint(Text(item, "message"));
                    string exported = Text(item, "path");
                    if (exported.Length > 0) OpenDiagnosticPath(exported, true);
                    break;
                case "asr_test": MessageBox.Show(this, Text(item, "message"), "语音识别测试"); break;
                case "voice_preview":
                    string sample = Text(item, "path");
                    if (sample.Length == 0) { MessageBox.Show(this, Text(item, "error"), "音色试听"); break; }
                    if (voiceSample != null) voiceSample.Dispose();
                    voiceSample = new System.Media.SoundPlayer(new MemoryStream(File.ReadAllBytes(sample)));
                    try { voiceSample.Load(); File.Delete(sample); voiceSample.Play(); }
                    catch (Exception) { MessageBox.Show(this, "无法播放试听音频。", "音色试听"); }
                    break;
                case "wechat_accounts":
                    accountScanRequested = false;
                    accountCatalogLoaded = true;
                    wechatAccounts.Clear();
                    wechatAccounts.AddRange(Items(Value(item, "items")));
                    if (currentPage == "wechat") Navigate("wechat");
                    if (Text(item, "error").Length > 0) Log(Text(item, "error"));
                    break;
                case "contacts":
                    if (SelectedAccount.Length == 0 || Text(item, "accountDir") != SelectedAccount ||
                        Text(item, "account") != SelectedAccountId) break;
                    contacts.Clear(); contacts.AddRange(Items(Value(item, "items")));
                    FilterContacts();
                    FilterApprovers();
                    break;
                case "history":
                    string chat = Text(item, "chat");
                    if (Text(item, "account") != (chat == PreviewId ? "local" : SelectedAccountId)) break;
                    histories[chat] = Items(Value(item, "items"));
                    if ((currentPage == "home" && chat == PreviewId) || (currentPage == "history" && chat == historyChat)) RenderHistory(chat);
                    break;
                case "session_reset":
                    string resetNote = Text(item, "message");
                    Log(resetNote);
                    if (currentPage == "history" && sessionNotice != null && Text(item, "chat") == historyChat &&
                        Text(item, "account") == (historyChat == PreviewId ? "local" : SelectedAccountId))
                        sessionNotice.Text = resetNote;
                    break;
                case "error":
                    engineStatus = "等待检查"; Status();
                    Log(Text(item, "message"));
                    if (conversationPanel != null && Text(item, "message").Length > 0)
                        conversationPanel.Children.Add(Label(Text(item, "message"), 12, false, "#9C4542"));
                    break;
                case "log": case "tool": Log(Text(item, "message")); break;
            }
        }
        catch (Exception) { Log("无法读取这条本地状态更新。"); }
    }

    private void StopService()
    {
        closing = true;
        if (service == null) return;
        Send(Record("type", "stop"), false);
        try
        {
            service.StandardInput.Close();
            if (!service.WaitForExit(12000)) service.Kill();
        }
        catch (InvalidOperationException) { }
        catch (IOException) { }
        service.Dispose();
        service = null;
    }
}
