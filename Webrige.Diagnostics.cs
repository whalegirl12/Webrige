using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Text;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Threading;

internal sealed partial class WorkspaceWindow
{
    private List<Dictionary<string, object>> diagnosticChecks = new List<Dictionary<string, object>>();
    private List<Dictionary<string, object>> diagnosticLines = new List<Dictionary<string, object>>();
    private List<Dictionary<string, object>> diagnosticPaths = new List<Dictionary<string, object>>();
    private string diagnosticRuntime = "", diagnosticHint = "";
    private DispatcherTimer diagnosticTimer;
    private StackPanel diagnosticCheckList, diagnosticPathList;
    private TextBlock diagnosticRuntimeText, diagnosticHintText;
    private ListBox diagnosticLogList;
    private TextBox diagnosticSearch;
    private CheckBox diagnosticErrors;
    private ComboBox diagnosticTail;
    private bool diagnosticCleared;

    private void OpenDiagnosticPath(string path, bool select = false)
    {
        try
        {
            if (!select) Directory.CreateDirectory(path);
            Process.Start("explorer.exe", (select ? "/select," : "") + Quoted(path));
        }
        catch (Exception) { SetDiagnosticHint("打不开这个位置。"); }
    }

    private void SetDiagnosticHint(string message)
    {
        diagnosticHint = message;
        if (diagnosticHintText != null) diagnosticHintText.Text = message;
    }

    private void RequestDiagnostic(string type, bool raw = false)
    {
        if (Send(Record("type", type, "raw", raw)))
            SetDiagnosticHint(type == "diagnostic_export" ? "正在打包日志…" : "正在检查…");
        else
            SetDiagnosticHint("本地内核当前不可用。");
    }

    private UIElement DiagnosticPage()
    {
        var page = Page("诊断", "检查微信收发、账号窗口、UIA 和模型引擎。");
        var raw = Toggle("包含日志原文", false);
        var toolbar = new WrapPanel();
        toolbar.Children.Add(Action("重新自检", delegate { RequestDiagnostic("diagnostic_check"); }, "AccentAction"));
        toolbar.Children.Add(Action("UIA 自检", delegate { RequestDiagnostic("uia_check"); }));
        toolbar.Children.Add(Action("数据目录", delegate { OpenDiagnosticPath(state); }));
        toolbar.Children.Add(Action("日志目录", delegate { OpenDiagnosticPath(Path.Combine(state, "diagnostics")); }));
        toolbar.Children.Add(raw);
        toolbar.Children.Add(Action("导出日志", delegate
        {
            if (raw.IsChecked == true && MessageBox.Show(this, "日志原文可能包含会话内容和昵称。继续导出到本机？",
                "导出日志原文", MessageBoxButton.YesNo) != MessageBoxResult.Yes) return;
            RequestDiagnostic("diagnostic_export", raw.IsChecked == true);
        }));
        diagnosticHintText = Label(diagnosticHint, 12, false, "#52686B");
        page.Children.Add(Card(Column(toolbar, Gap(6), diagnosticHintText)));

        diagnosticCheckList = new StackPanel();
        diagnosticLogList = new ListBox { Height = 540, BorderThickness = new Thickness(0),
            FontFamily = new FontFamily("Cascadia Mono, Consolas, Microsoft YaHei UI"), FontSize = 12 };
        ScrollViewer.SetHorizontalScrollBarVisibility(diagnosticLogList, ScrollBarVisibility.Auto);
        VirtualizingStackPanel.SetIsVirtualizing(diagnosticLogList, true);
        diagnosticSearch = Editor("", false);
        diagnosticSearch.Width = 140;
        diagnosticSearch.ToolTip = "搜索日志";
        diagnosticErrors = Toggle("仅异常", false);
        diagnosticTail = new ComboBox { ItemsSource = new[] { "尾部 500", "尾部 2000", "全部已加载" }, SelectedIndex = 0 };
        diagnosticSearch.TextChanged += delegate { RenderDiagnosticLogs(); };
        diagnosticTail.SelectionChanged += delegate { RenderDiagnosticLogs(); };
        diagnosticErrors.Click += delegate { RenderDiagnosticLogs(); };
        var logToolbar = new WrapPanel();
        foreach (UIElement element in new UIElement[] { diagnosticSearch, diagnosticErrors, diagnosticTail,
            Action("刷新", delegate { diagnosticCleared = false; Send(Record("type", "diagnostic_logs")); }),
            Action("清屏", delegate { diagnosticCleared = true; RenderDiagnosticLogs(); }),
            Action("复制", delegate
            {
                var visible = diagnosticLogList.ItemsSource as IEnumerable<string>;
                if (visible == null || !visible.Any()) return;
                try { Clipboard.SetText(String.Join(Environment.NewLine, visible)); }
                catch (System.Runtime.InteropServices.ExternalException) { SetDiagnosticHint("剪贴板暂时不可用。"); }
            }) }) logToolbar.Children.Add(element);
        var columns = new Grid();
        columns.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(244) });
        columns.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(12) });
        columns.ColumnDefinitions.Add(new ColumnDefinition());
        columns.Children.Add(Card(Column(Label("自检项目", 16, true), Gap(8), diagnosticCheckList)));
        var logCard = Card(Column(Label("内核和桥接日志", 16, true), Gap(8), logToolbar, Gap(6), diagnosticLogList));
        Grid.SetColumn(logCard, 2);
        columns.Children.Add(logCard);
        page.Children.Add(columns);

        diagnosticPathList = new StackPanel();
        diagnosticRuntimeText = Label("", 13, false, "#52686B");
        page.Children.Add(Card(Column(Label("路径与占用", 16, true), Gap(8), diagnosticPathList,
            Gap(10), Label("运行与通道", 16, true), Gap(8), diagnosticRuntimeText)));
        page.Children.Add(Card(Column(Label("数据维护", 16, true), Gap(8),
            Row(Action("备份记忆", BackupMemory), Action("恢复记忆", RestoreMemory), Action("重置全部", ResetLocalData)),
            Label("记忆备份包含会话备注。重置前会保留一份完整 Webrige 数据目录。", 12, false, "#52686B"))));
        RenderDiagnosticChecks();
        RenderDiagnosticLogs();
        if (service != null)
        {
            RequestDiagnostic("diagnostic_check");
            diagnosticTimer = new DispatcherTimer { Interval = TimeSpan.FromSeconds(5) };
            diagnosticTimer.Tick += delegate
            {
                if (!diagnosticCleared && diagnosticHint != "正在检查…" && diagnosticHint != "正在打包日志…")
                    Send(Record("type", "diagnostic_logs"), false);
            };
            diagnosticTimer.Start();
        }
        return page;
    }

    private void RenderDiagnosticChecks()
    {
        if (diagnosticCheckList == null || currentPage != "diagnostics") return;
        diagnosticCheckList.Children.Clear();
        foreach (var row in diagnosticChecks)
        {
            object status = Value(row, "ok");
            bool ok = Object.Equals(status, true);
            var mark = status == null ? Label("–", 16, true, "#52686B")
                : Label(ok ? "✓" : "✕", 16, true, ok ? "#126D4D" : "#BA343B");
            mark.Width = 22;
            var item = new DockPanel { Margin = new Thickness(0, 0, 0, 7) };
            DockPanel.SetDock(mark, Dock.Left);
            item.Children.Add(mark);
            item.Children.Add(Column(Label(Text(row, "name"), 13, true), Label(Text(row, "detail"), 12, false, "#52686B")));
            diagnosticCheckList.Children.Add(item);
        }
        diagnosticPathList.Children.Clear();
        foreach (var row in diagnosticPaths)
        {
            object bytes = Value(row, "bytes");
            var item = Label(Text(row, "name") + " · " +
                (bytes == null ? "尚未创建" : (Convert.ToDouble(bytes) / 1048576).ToString("0.##") + " MB"), 12);
            item.ToolTip = Text(row, "path");
            diagnosticPathList.Children.Add(item);
        }
        diagnosticRuntimeText.Text = diagnosticRuntime;
    }

    private void RenderDiagnosticLogs()
    {
        if (diagnosticLogList == null || currentPage != "diagnostics") return;
        string term = diagnosticSearch.Text.Trim();
        var rows = diagnosticLines.Where(row => diagnosticErrors.IsChecked != true || Object.Equals(Value(row, "error"), true))
            .Where(row => Text(row, "text").IndexOf(term, StringComparison.CurrentCultureIgnoreCase) >= 0).ToList();
        int count = diagnosticTail.SelectedIndex == 0 ? 500 : diagnosticTail.SelectedIndex == 1 ? 2000 : rows.Count;
        diagnosticLogList.ItemsSource = diagnosticCleared ? new string[0] : rows.Skip(Math.Max(0, rows.Count - count))
            .Select(row => Text(row, "time") + "  " + Text(row, "source") + "  " + Text(row, "text")).ToArray();
    }

    private Dictionary<string, object> MemorySnapshot()
    {
        return Record("schemaVersion", 1, "memory", Value(settings, "memory") as Dictionary<string, object> ?? new Dictionary<string, object>(),
            "accountMemory", Value(settings, "accountMemory") as Dictionary<string, object> ?? new Dictionary<string, object>());
    }

    private string BackupFolder { get { return state.TrimEnd(Path.DirectorySeparatorChar) + "-backups"; } }

    private void BackupMemory()
    {
        var picker = new Microsoft.Win32.SaveFileDialog { Filter = "Webrige 记忆备份|*.json",
            FileName = "Webrige-memory-" + DateTime.Now.ToString("yyyyMMdd-HHmmss") + ".json" };
        if (picker.ShowDialog(this) != true) return;
        try
        {
            File.WriteAllText(picker.FileName, json.Serialize(MemorySnapshot()), new UTF8Encoding(false));
            SetDiagnosticHint("记忆已备份到 " + picker.FileName);
        }
        catch (Exception) { SetDiagnosticHint("无法写入记忆备份。"); }
    }

    private void RestoreMemory()
    {
        var picker = new Microsoft.Win32.OpenFileDialog { Filter = "Webrige 记忆备份|*.json" };
        if (Directory.Exists(BackupFolder)) picker.InitialDirectory = BackupFolder;
        if (picker.ShowDialog(this) != true) return;
        try
        {
            if (new FileInfo(picker.FileName).Length > json.MaxJsonLength) throw new InvalidDataException();
            var imported = json.Deserialize<Dictionary<string, object>>(File.ReadAllText(picker.FileName, Encoding.UTF8));
            var memory = Value(imported, "memory") as Dictionary<string, object>;
            var accountMemory = Value(imported, "accountMemory") as Dictionary<string, object>;
            if (!Object.Equals(Value(imported, "schemaVersion"), 1) || memory == null || accountMemory == null ||
                memory.Values.Any(value => !(value is string)) ||
                accountMemory.Values.Any(value => !(value is Dictionary<string, object>) ||
                    ((Dictionary<string, object>)value).Values.Any(note => !(note is string))))
                throw new InvalidDataException();
            if (MessageBox.Show(this, "恢复将替换当前会话备注，并先保存一份旧备注。继续？",
                "恢复记忆", MessageBoxButton.YesNo) != MessageBoxResult.Yes) return;
            Directory.CreateDirectory(BackupFolder);
            string backup = Path.Combine(BackupFolder, "memory-" + DateTime.Now.ToString("yyyyMMdd-HHmmss-fff") + ".json");
            var snapshot = MemorySnapshot();
            File.WriteAllText(backup, json.Serialize(snapshot), new UTF8Encoding(false));
            settings["memory"] = memory;
            settings["accountMemory"] = accountMemory;
            if (Save()) SetDiagnosticHint("记忆已恢复。旧备注备份在 " + backup);
            else { settings["memory"] = snapshot["memory"]; settings["accountMemory"] = snapshot["accountMemory"]; }
        }
        catch (Exception) { SetDiagnosticHint("无法恢复这个 Webrige 记忆备份。"); }
    }

    private void ResetLocalData()
    {
        if (MessageBox.Show(this, "重置会清空 Webrige 的设置、聊天记录、人设、授权和本机凭据。重置前会完整备份。继续？",
            "重置全部", MessageBoxButton.YesNo) != MessageBoxResult.Yes ||
            MessageBox.Show(this, "确认停止桥接并重置 Webrige 数据？",
            "确认重置 Webrige", MessageBoxButton.YesNo) != MessageBoxResult.Yes) return;
        string backup = Path.Combine(BackupFolder, "reset-" + DateTime.Now.ToString("yyyyMMdd-HHmmss-fff"));
        try
        {
            StopService();
            closing = false;
            Directory.CreateDirectory(BackupFolder);
            if (Directory.Exists(state)) Directory.Move(state, backup);
        }
        catch (Exception)
        {
            closing = false;
            StartService();
            SetDiagnosticHint("无法备份现有数据，重置已中止。");
            return;
        }
        settings.Clear();
        histories.Clear();
        contacts.Clear();
        activity.Clear();
        diagnosticLines.Clear();
        diagnosticChecks.Clear();
        diagnosticPaths.Clear();
        diagnosticRuntime = "";
        wechatAccounts.Clear();
        accountCatalogLoaded = accountScanRequested = windowVerified = uiaReady = false;
        liveAccountName = "";
        historyChat = PreviewId;
        SetBridgeState("stopped");
        StartService();
        Navigate("diagnostics");
        SetDiagnosticHint("Webrige 已重置。原数据备份在 " + backup);
    }
}
