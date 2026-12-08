using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using System.Text;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Media.Imaging;

internal sealed partial class WorkspaceWindow
{
    private Button bridgeStart, bridgeStop, bridgeRestart;
    private ComboBox enginePicker, modelPicker, reasoningPicker, chatModePicker, voiceDevicePicker, voiceModelPicker, voiceTonePicker;
    private TextBlock modelStatus, voiceStatus;
    private TextBlock modelFieldLabel, reasoningFieldLabel;
    private StackPanel chatModeOptions;
    private List<Dictionary<string, object>> voiceDevices = new List<Dictionary<string, object>>();
    private List<Dictionary<string, object>> voiceProviders = new List<Dictionary<string, object>>();
    private readonly Dictionary<string, Dictionary<string, object>> modelCatalogs =
        new Dictionary<string, Dictionary<string, object>>();
    private Dictionary<string, object> modelCatalog;
    private int modelGeneration;
    private bool fillingModel;
    private bool EditingCodex { get { return Selected(enginePicker) == "codex"; } }
    private bool EditingDesktopApp { get { return IsDesktopEngine(Selected(enginePicker)); } }
    private string ModelKey { get { return EditingDesktopApp ? Selected(enginePicker) + "ModelChoice" : EditingCodex ? "codexModelChoice" : "modelChoice"; } }
    private string ReasoningKey { get { return EditingDesktopApp ? Selected(enginePicker) + "Reasoning" : EditingCodex ? "codexReasoning" : "reasoning"; } }
    private string WorkspaceKey { get { return EditingDesktopApp ? Selected(enginePicker) + "Workspace" : EditingCodex ? "codexWorkspace" : "workspace"; } }
    private System.Action refreshEngineWorkspaceChoices;

    private void SetBridgeState(string value)
    {
        bridgeState = value;
        bridgeStatus = value == "running" ? "运行中" : value == "starting" ? "启动中" : value == "stopping" ? "停止中" : "已停止";
    }

    private void BridgeCommand(string request)
    {
        if (request == "restart_bridge" && SelectedAccount.Length == 0) { Attach(); return; }
        if (request == "restart_bridge" && !Save()) return;
        if (Send(Record("type", request))) { SetBridgeState("stopping"); Status(); }
    }

    private static string Selected(ComboBox control)
    {
        var item = control == null ? null : control.SelectedItem as ComboBoxItem;
        return item == null ? "" : (item.Tag as string ?? "");
    }

    private static ComboBoxItem Choice(string id, string title, string tooltip = "")
    {
        return new ComboBoxItem { Tag = id, Content = title, ToolTip = tooltip.Length > 0 ? tooltip : null };
    }

    private static void Pick(ComboBox control, string id)
    {
        var found = control.Items.Cast<ComboBoxItem>().FirstOrDefault(item => String.Equals(item.Tag as string, id, StringComparison.Ordinal));
        if (found != null) control.SelectedItem = found;
        else if (control.Items.Count > 0) control.SelectedIndex = 0;
    }

    private void AddModelControls(StackPanel panel)
    {
        modelPicker = new ComboBox();
        reasoningPicker = new ComboBox();
        chatModePicker = new ComboBox();
        chatModeOptions = Column();
        Field(chatModeOptions, "豆包普通对话模式", chatModePicker);
        panel.Children.Add(chatModeOptions);
        modelStatus = Label("", 12, false, "#52686B");
        modelFieldLabel = Label("模型", 13, true);
        reasoningFieldLabel = Label("推理程度", 13, true);
        panel.Children.Add(modelFieldLabel);
        panel.Children.Add(Gap(4));
        panel.Children.Add(modelPicker);
        panel.Children.Add(Gap(12));
        panel.Children.Add(reasoningFieldLabel);
        panel.Children.Add(Gap(4));
        panel.Children.Add(reasoningPicker);
        panel.Children.Add(Gap(12));
        panel.Children.Add(Row(Action("刷新模型与推理", delegate { LoadModels(Selected(modelPicker), true); }), modelStatus));
        panel.Children.Add(Gap(14));
        FillModels(Text(settings, ModelKey), Text(settings, ReasoningKey));
        modelPicker.SelectionChanged += delegate { if (!fillingModel) LoadModels(Selected(modelPicker)); };
        LoadModels(Text(settings, ModelKey));
    }

    private void LoadModels(string selected, bool refresh = false)
    {
        if (modelStatus == null) return;
        modelStatus.Text = Send(Record("type", "model_catalog", "model", selected, "engine", Selected(enginePicker),
                                        "refresh", refresh,
                                        "generation", ++modelGeneration), false)
            ? "正在读取模型列表…" : "可在本地服务启动后刷新。";
    }

    private static string EffortName(string id, string original)
    {
        switch (id) {
            case "off": return "关闭推理";
            case "minimal": return "最低";
            case "low": return "低";
            case "medium": return "中";
            case "high": return "高";
            case "xhigh": return "很高";
            case "max": return "最高";
            case "ultra": return "极高";
            default: return original;
        }
    }

    private void FillModels(string selected, string effort)
    {
        if (modelPicker == null) return;
        fillingModel = true;
        try
        {
            var models = Items(Value(modelCatalog, "models"));
            var efforts = Items(Value(modelCatalog, "reasoning"));
            string defaultName = Text(models.FirstOrDefault(item => Text(item, "id") == Text(modelCatalog, "currentModel")), "name");
            modelPicker.Items.Clear();
            bool doubao = Selected(enginePicker) == "doubao";
            if (modelFieldLabel != null) modelFieldLabel.Text = doubao ? "豆包工作任务模型" : "模型";
            if (reasoningFieldLabel != null) reasoningFieldLabel.Text = doubao ? "豆包工作推理强度" : "推理程度";
            if (chatModeOptions != null)
            {
                chatModeOptions.Visibility = doubao ? Visibility.Visible : Visibility.Collapsed;
                if (doubao && chatModePicker.Items.Count == 0)
                {
                    chatModePicker.Items.Add(Choice("", "跟随豆包客户端"));
                    chatModePicker.Items.Add(Choice("快速", "快速"));
                    chatModePicker.Items.Add(Choice("专家", "专家"));
                    Pick(chatModePicker, Text(settings, "doubaoChatMode"));
                }
            }
            string source = EditingDesktopApp ? EngineLabel(Selected(enginePicker)).Replace(" Windows 客户端", "") : EditingCodex ? "Codex" : "Harness";
            modelPicker.Items.Add(Choice("", selected.Length == 0 && defaultName.Length > 0 ? source + " 默认 · " + defaultName : "跟随 " + source + " 默认"));
            foreach (var option in models) modelPicker.Items.Add(Choice(Text(option, "id"), Text(option, "name"), Text(option, "description")));
            if (selected.Length > 0 && !models.Any(option => Text(option, "id") == selected))
                modelPicker.Items.Add(Choice(selected, "已保存的模型（等候刷新）"));
            Pick(modelPicker, selected);
            reasoningPicker.Items.Clear();
            string defaultEffort = Text(modelCatalog, "currentReasoning");
            string defaultReasoningLabel = EditingCodex ? "默认 · 低" : defaultEffort.Length > 0
                ? "客户端默认 · " + EffortName(defaultEffort, defaultEffort) : "跟随模型默认";
            reasoningPicker.Items.Add(Choice("", defaultReasoningLabel));
            foreach (var option in efforts)
                reasoningPicker.Items.Add(Choice(Text(option, "id"), EffortName(Text(option, "id"), Text(option, "name")), Text(option, "description")));
            if (effort.Length > 0 && !efforts.Any(option => Text(option, "id") == effort))
                reasoningPicker.Items.Add(Choice(effort, EffortName(effort, effort) + "（等候引擎确认）"));
            Pick(reasoningPicker, effort);
            reasoningPicker.IsEnabled = efforts.Count > 0 || effort.Length > 0;
        }
        finally { fillingModel = false; }
    }

    private void ApplyModelCatalog(Dictionary<string, object> data)
    {
        if (!String.Equals(Convert.ToString(Value(data, "generation")), modelGeneration.ToString(), StringComparison.Ordinal)
            || (Text(data, "engine").Length > 0 && Text(data, "engine") != Selected(enginePicker))) return;
        if (Text(data, "error").Length > 0)
        {
            if (currentPage == "engine" && modelStatus != null) modelStatus.Text = Text(data, "error");
            return;
        }
        modelCatalog = data;
        modelCatalogs[Selected(enginePicker)] = data;
        if (modelPicker == null || currentPage != "engine") return;
        FillModels(Selected(modelPicker), Selected(reasoningPicker));
        modelStatus.Text = Text(data, "message",
            reasoningPicker.IsEnabled ? "档位越高，通常分析越深入，回复也更慢。" : "当前模型没有可调整的推理档位。");
    }

    private void SaveModelChoice()
    {
        settings[ModelKey] = Selected(modelPicker);
        settings[ReasoningKey] = Selected(reasoningPicker);
        if (Selected(enginePicker) == "doubao")
            settings["doubaoChatMode"] = Selected(chatModePicker);
    }

    private static int BoundedInteger(string text, int fallback, int min, int max)
    {
        int parsed;
        return Int32.TryParse(text, out parsed) ? Math.Max(min, Math.Min(max, parsed)) : fallback;
    }

    private static Dictionary<string, object> NormalizePersona(Dictionary<string, object> row, string fallback)
    {
        string title = Text(row, "label", Text(row, "name", fallback)).Trim();
        string name = Text(row, "personaName", Text(row, "name", fallback)).Trim();
        string prompt = Text(row, "instruction", Text(row, "customPrompt", Text(row, "systemPrompt", Text(row, "prompt", Text(row, "text"))))).Trim();
        var fields = Record("label", title.Length == 0 ? fallback : title, "name", name.Length == 0 ? fallback : name,
                            "personality", Text(row, "personality"), "style", Text(row, "style"),
                            "relationship", Text(row, "relationship"), "instruction", prompt);
        string mode = Text(row, "promptMode");
        if (mode == "custom" || mode == "preset") fields["promptMode"] = mode;
        if (Value(row, "fullPrompt") is string) fields["fullPrompt"] = Text(row, "fullPrompt").Trim();
        if (Value(row, "fullPromptLabel") is string) fields["fullPromptLabel"] = Text(row, "fullPromptLabel").Trim();
        foreach (string key in new[] { "job", "appearance", "background", "ownerName", "emoji" })
            if (Value(row, key) is string) fields[key] = Value(row, key);
        foreach (string key in new[] { "age", "privateMaxChars", "groupMaxChars", "historyTurns", "groupHistoryTurns",
                                       "discussionMaxChars", "maxBubbles", "emojiChance" })
            if (Value(row, key) is int || Value(row, key) is decimal || Value(row, key) is double) fields[key] = Value(row, key);
        foreach (string key in new[] { "masterRoast", "proactive", "opinions" })
            if (Value(row, key) is bool) fields[key] = Value(row, key);
        var aliases = Value(row, "aliases") as System.Collections.IEnumerable;
        if (aliases != null && !(aliases is string))
            fields["aliases"] = aliases.Cast<object>().OfType<string>().Where(x => x.Length <= 40).Take(30).ToArray();
        return fields;
    }

    private IEnumerable<Dictionary<string, object>> OriginalPresets()
    {
        string folder = Path.Combine(root, "persona-runtime", "assets", "personas");
        if (!Directory.Exists(folder)) yield break;
        foreach (string file in Directory.GetFiles(folder, "*.json").OrderBy(x => x))
        {
            var original = json.Deserialize<Dictionary<string, object>>(File.ReadAllText(file, Encoding.UTF8));
            if (!original.ContainsKey("personaName")) original["personaName"] = "鲸鲸";
            yield return NormalizePersona(original, "鲸鲸");
        }
    }

    private void ExportPersona(Dictionary<string, object> fields)
    {
        var dialog = new Microsoft.Win32.SaveFileDialog { Filter = "人设 JSON|*.json", FileName = "Webrige-persona.json" };
        if (dialog.ShowDialog(this) != true) return;
        fields["schemaVersion"] = 1;
        fields["personaName"] = fields["name"];
        fields["customPrompt"] = Text(fields, "promptMode") == "custom" ? fields["fullPrompt"] : fields["instruction"];
        try { File.WriteAllText(dialog.FileName, json.Serialize(fields), new UTF8Encoding(false)); }
        catch (Exception) { Log("无法导出人设。"); }
    }

    private void ImportPersonaPresets(System.Action reloadPresets)
    {
        var dialog = new Microsoft.Win32.OpenFileDialog { Multiselect = true, Filter = "提示词和人设|*.json;*.txt;*.md;*.zip" };
        if (dialog.ShowDialog(this) != true) return;
        var existing = Items(Value(settings, "savedPersonas"));
        int added = 0;
        foreach (var file in dialog.FileNames)
        {
            try
            {
                if (new FileInfo(file).Length > 1024 * 1024) continue;
                string extension = Path.GetExtension(file).ToLowerInvariant();
                string body;
                if (extension == ".zip")
                {
                    using (var archive = System.IO.Compression.ZipFile.OpenRead(file))
                    {
                        var entry = archive.GetEntry("persona.json");
                        if (entry == null || entry.Length > 192 * 1024) continue;
                        using (var reader = new StreamReader(entry.Open(), Encoding.UTF8)) body = reader.ReadToEnd();
                    }
                }
                else body = File.ReadAllText(file, Encoding.UTF8).Trim();
                string filename = Path.GetFileNameWithoutExtension(file);
                var rows = new List<Dictionary<string, object>>();
                if (extension != ".json" && extension != ".zip")
                    rows.Add(Record("name", filename, "promptMode", "custom", "fullPrompt", body));
                else
                {
                    object parsed = json.DeserializeObject(body);
                    var row = parsed as Dictionary<string, object>;
                    if (row != null)
                    {
                        rows.AddRange(Items(Value(row, "presets")));
                        if (rows.Count == 0) rows.Add(Value(row, "persona") as Dictionary<string, object> ?? row);
                    }
                    else rows.AddRange(Items(parsed));
                }
                foreach (var row in rows.Take(30))
                {
                    var fields = NormalizePersona(row, filename);
                    string title = Text(fields, "label");
                    if (Text(fields, "fullPrompt").Length == 0 && Text(fields, "instruction").Length == 0 && Text(fields, "personality").Length == 0 &&
                        Text(fields, "style").Length == 0 && !row.ContainsKey("personaName")) continue;
                    existing.RemoveAll(item => Text(item, "label") == title);
                    existing.Add(fields);
                    added++;
                }
            }
            catch (Exception) { Log("有一个文件无法作为人设导入。"); }
        }
        if (added > 0)
        {
            object previous;
            bool hadPresets = settings.TryGetValue("savedPersonas", out previous);
            settings["savedPersonas"] = existing;
            if (Save())
            {
                reloadPresets();
                MessageBox.Show(this, "已导入 " + added + " 个预设。可在「从预设载入」里选用。", "导入人设");
            }
            else if (hadPresets) settings["savedPersonas"] = previous;
            else settings.Remove("savedPersonas");
        }
        else MessageBox.Show(this, "没有读到可用的人设或提示词。", "导入人设");
    }

    private static CheckBox Toggle(string text, bool value)
    {
        return new CheckBox { Content = text, IsChecked = value, Margin = new Thickness(0, 0, 18, 4) };
    }

    private static bool Preference(Dictionary<string, object> row, string key, bool fallback = false)
    {
        return Value(row, key) is bool ? (bool)Value(row, key) : fallback;
    }

    private static int Percent(TextBox box)
    {
        int value;
        return Int32.TryParse(box.Text, out value) ? Math.Max(0, Math.Min(100, value)) : 0;
    }

    private static void SaveVoiceKey(string filename, PasswordBox field)
    {
        if (String.IsNullOrWhiteSpace(field.Password)) return;
        Directory.CreateDirectory(Path.GetDirectoryName(filename));
        File.WriteAllBytes(filename, ProtectedData.Protect(Encoding.UTF8.GetBytes(field.Password.Trim()), null, DataProtectionScope.CurrentUser));
        field.Clear();
    }

    private void FillVoicePicker(ComboBox control, List<Dictionary<string, object>> items, string current)
    {
        control.Items.Clear();
        foreach (var row in items)
            control.Items.Add(Choice(Text(row, "id", Text(row, "Id")), Text(row, "name", Text(row, "Name"))));
        if (current.Length > 0 && !control.Items.Cast<ComboBoxItem>().Any(item => (string)item.Tag == current))
            control.Items.Add(Choice(current, current));
        if (current.Length > 0) Pick(control, current);
        else if (control.Items.Count > 0 && control != voiceDevicePicker) control.SelectedIndex = 0;
    }

    private void ApplyVoiceCatalog(Dictionary<string, object> data)
    {
        if (Text(data, "error").Length > 0)
        {
            if (voiceDevicePicker != null) voiceStatus.Text = Text(data, "error");
            return;
        }
        voiceDevices = Items(Value(data, "devices"));
        voiceProviders = Items(Value(data, "providers"));
        if (currentPage == "voice" && voiceDevicePicker != null) Navigate("voice");
    }

    private UIElement VoicePage()
    {
        var page = Page("语音", "设置微信语音识别、音色和自动语音回复。");
        var recognition = Value(settings, "voiceAsr") as Dictionary<string, object>;
        var reply = Value(settings, "voiceSend") as Dictionary<string, object>;
        var asr = Column(Label("接收语音", 17, true), Gap(10));
        var on = Toggle("把微信语音转成文字", Preference(recognition, "enabled"));
        asr.Children.Add(on);
        asr.Children.Add(Gap(8));
        var asrProvider = new ComboBox();
        asrProvider.Items.Add(Choice("deepseek", "DeepSeek"));
        asrProvider.Items.Add(Choice("dashscope", "阿里云百炼 · 千问 ASR"));
        asrProvider.Items.Add(Choice("follow", "跟随当前引擎"));
        asrProvider.Items.Add(Choice("auto", "按接口地址自动匹配"));
        asrProvider.Items.Add(Choice("custom", "自定义接口（百炼格式）"));
        Pick(asrProvider, Text(recognition, "provider", "deepseek"));
        Field(asr, "识别服务商", asrProvider);
        var asrKey = new PasswordBox { ToolTip = "留空保留已保存的密钥", MinHeight = 33 };
        Field(asr, "识别专用 API Key", asrKey);
        var asrUrl = Editor(Text(recognition, "baseUrl"), false);
        var asrModel = Editor(Text(recognition, "model"), false);
        var timeout = Editor(Convert.ToString(Value(recognition, "timeout") ?? 70), false);
        var maximum = Editor(Convert.ToString(Value(recognition, "maxSeconds") ?? 60), false);
        Field(asr, "识别接口地址（自动或自定义时使用）", asrUrl);
        Field(asr, "识别模型（留空用预设）", asrModel);
        Field(asr, "识别超时（秒）", timeout);
        Field(asr, "语音时长上限（秒）", maximum);
        var readStatus = Label("", 12, false, "#52686B");
        asr.Children.Add(Row(Action("保存识别设置", delegate
        {
            try
            {
                string service = Selected(asrProvider);
                string keyFile = Path.Combine(state, service + "-asr.key");
                if (on.IsChecked == true && service == "custom" && asrUrl.Text.Trim().Length == 0) { readStatus.Text = "请填写自定义识别接口地址。"; return; }
                SaveVoiceKey(keyFile, asrKey);
                settings["voiceAsr"] = Record("enabled", on.IsChecked == true, "provider", service, "baseUrl", asrUrl.Text.Trim(),
                    "model", asrModel.Text.Trim(), "timeout", BoundedInteger(timeout.Text, 70, 1, 300),
                    "maxSeconds", BoundedInteger(maximum.Text, 60, 1, 600));
                if (Save()) readStatus.Text = "已保存。";
            }
            catch (Exception) { readStatus.Text = "无法保存语音识别设置。"; }
        }, "AccentAction"), Action("选 WAV 测试已保存设置", delegate
        {
            var dialog = new Microsoft.Win32.OpenFileDialog { Filter = "WAV 音频|*.wav" };
            if (dialog.ShowDialog(this) == true) Send(Record("type", "asr_test", "path", dialog.FileName));
        }), readStatus));
        page.Children.Add(Card(asr));

        var speech = Column(Label("发送语音", 17, true), Gap(10));
        var profiles = Value(reply, "Profiles") as Dictionary<string, object> ?? new Dictionary<string, object>();
        var enabled = Toggle("允许语音回复", Preference(reply, "Enabled"));
        var privateChat = Toggle("私聊", Preference(reply, "Private", true));
        var groupChat = Toggle("群聊", Preference(reply, "Groups", true));
        speech.Children.Add(Row(enabled, privateChat, groupChat));
        var chance = Editor(Convert.ToString(Value(reply, "Probability") ?? 0), false);
        Field(speech, "自动语音概率（0–100，明确要求语音时也会发送）", chance);
        var provider = new ComboBox();
        provider.Items.Add(Choice("deepseek", "DeepSeek")); provider.Items.Add(Choice("breezeblue", "BreezeBlue"));
        provider.Items.Add(Choice("minimax", "MiniMax")); provider.Items.Add(Choice("siliconflow", "硅基流动"));
        Pick(provider, Text(reply, "Provider", "deepseek"));
        Field(speech, "合成服务商", provider);
        voiceModelPicker = new ComboBox { IsEditable = true };
        voiceTonePicker = new ComboBox { IsEditable = true };
        Field(speech, "语音模型", voiceModelPicker);
        Field(speech, "音色", voiceTonePicker);
        Action updateProvider = delegate
        {
            string id = Selected(provider);
            var providerInfo = voiceProviders.FirstOrDefault(item => Text(item, "id") == id);
            var defaults = Value(providerInfo, "defaults") as Dictionary<string, object>;
            var selected = Value(profiles, id) as Dictionary<string, object>;
            if (selected == null && id == Text(reply, "Provider", "deepseek")) selected = reply;
            FillVoicePicker(voiceModelPicker, Items(Value(providerInfo, "models")), Text(selected, "Model", Text(defaults, "Model")));
            FillVoicePicker(voiceTonePicker, Items(Value(providerInfo, "voices")), Text(selected, "Voice", Text(defaults, "Voice")));
        };
        updateProvider();
        var ttsKey = new PasswordBox { MinHeight = 33, ToolTip = "留空保留该服务商已保存的密钥" };
        Field(speech, "合成专用 API Key", ttsKey);
        voiceDevicePicker = new ComboBox();
        FillVoicePicker(voiceDevicePicker, voiceDevices, Text(reply, "Device"));
        Field(speech, "虚拟声卡的播放设备", voiceDevicePicker);
        var shortcut = new ComboBox { IsEditable = true };
        foreach (string key in new[] { "Ctrl+Alt", "Ctrl+Shift", "Alt+Shift" }) shortcut.Items.Add(Choice(key, key));
        Pick(shortcut, Text(reply, "RecordingHotkey", "Ctrl+Alt"));
        shortcut.Text = Text(reply, "RecordingHotkey", "Ctrl+Alt");
        Field(speech, "微信发语音快捷键", shortcut);
        var instructions = Editor(Text(reply, "Instructions"), true, 65);
        provider.SelectionChanged += delegate
        {
            updateProvider();
            ttsKey.Clear();
            string id = Selected(provider);
            var selected = Value(profiles, id) as Dictionary<string, object>;
            if (selected == null && id == Text(reply, "Provider", "deepseek")) selected = reply;
            instructions.Text = Text(selected, "Instructions");
        };
        Field(speech, "音色表达提示词（服务商支持时使用）", instructions);
        speech.Children.Add(Label("把微信的麦克风设为对应的虚拟声卡录制端。", 12, false, "#52686B"));
        speech.Children.Add(Gap(10));
        voiceStatus = Label("", 12, false, "#52686B");
        speech.Children.Add(Row(Action("保存语音发送设置", delegate
        {
            try
            {
                string id = Selected(provider);
                string keyfile = Path.Combine(state, "transport", "data", id == "breezeblue" ? "voice-send-breeze.key" : "voice-send-" + id + ".key");
                if (enabled.IsChecked == true && Selected(voiceDevicePicker).Length == 0) { voiceStatus.Text = "请选择虚拟声卡播放设备。"; return; }
                if (enabled.IsChecked == true && String.IsNullOrEmpty(ttsKey.Password) && !File.Exists(keyfile)) { voiceStatus.Text = "请填写合成专用 API Key。"; return; }
                SaveVoiceKey(keyfile, ttsKey);
                string model = Selected(voiceModelPicker);
                string tone = Selected(voiceTonePicker);
                var modelItem = voiceModelPicker.SelectedItem as ComboBoxItem;
                var toneItem = voiceTonePicker.SelectedItem as ComboBoxItem;
                if (modelItem == null || voiceModelPicker.Text != Convert.ToString(modelItem.Content)) model = voiceModelPicker.Text.Trim();
                if (toneItem == null || voiceTonePicker.Text != Convert.ToString(toneItem.Content)) tone = voiceTonePicker.Text.Trim();
                profiles[id] = Record("Model", model, "Voice", tone, "Instructions", instructions.Text.Trim());
                settings["voiceSend"] = Record("Enabled", enabled.IsChecked == true, "Private", privateChat.IsChecked == true,
                    "Groups", groupChat.IsChecked == true, "Probability", Percent(chance), "Provider", id, "Model", model, "Voice", tone,
                    "Device", Selected(voiceDevicePicker), "RecordingHotkey", shortcut.Text.Trim(), "Instructions", instructions.Text.Trim(),
                    "Profiles", profiles);
                if (Save()) { Send(Record("type", "media_changed"), false); voiceStatus.Text = "已保存。"; }
            }
            catch (Exception) { voiceStatus.Text = "无法保存语音发送设置。"; }
        }, "AccentAction"), Action("试听已保存音色", delegate { Send(Record("type", "voice_preview")); }),
            Action("刷新设备与音色", delegate { Send(Record("type", "voice_catalog")); }), voiceStatus));
        if (voiceProviders.Count == 0) Send(Record("type", "voice_catalog"), false);
        page.Children.Add(Card(speech));
        return page;
    }

    private static bool ImageFile(string file)
    {
        return new[] { ".png", ".jpg", ".jpeg", ".gif", ".webp" }.Contains(Path.GetExtension(file).ToLowerInvariant());
    }

    private UIElement StickersPage()
    {
        var page = Page("表情包", "管理自己的表情包分类，设置哪些对话会收到表情包。");
        var preferences = Value(settings, "stickers") as Dictionary<string, object>;
        var folder = Path.Combine(state, "stickers");
        string[] folders = Directory.Exists(folder) ? Directory.GetDirectories(folder).Select(Path.GetFileName).OrderBy(name => name).ToArray() : new string[0];
        var controls = Column(Label("发送设置", 17, true), Gap(9));
        var enabled = Toggle("启用表情包回复", Preference(preferences, "enabled"));
        var direct = Toggle("私聊", Preference(preferences, "private", true));
        var groups = Toggle("群聊", Preference(preferences, "groups", true));
        var collect = Toggle("收集已接入会话里缓存的表情包", Preference(preferences, "collect"));
        controls.Children.Add(Row(enabled, direct, groups));
        controls.Children.Add(collect);
        controls.Children.Add(Gap(8));
        var chance = Editor(Convert.ToString(Value(preferences, "chance") ?? 15), false);
        Field(controls, "自动发送概率（0–100）", chance);
        var category = new ComboBox();
        category.Items.Add(Choice("", "所有分类"));
        foreach (string name in folders) category.Items.Add(Choice(name, name));
        Pick(category, Text(preferences, "category"));
        Field(controls, "发送分类", category);
        controls.Children.Add(Action("保存发送设置", delegate
        {
            settings["stickers"] = Record("enabled", enabled.IsChecked == true, "private", direct.IsChecked == true, "groups", groups.IsChecked == true,
                "collect", collect.IsChecked == true, "chance", Percent(chance), "category", Selected(category));
            if (Save()) Log("表情包发送设置已保存。");
        }, "AccentAction"));
        page.Children.Add(Card(controls));

        var library = Column(Label("表情包库", 17, true), Gap(9));
        var target = new ComboBox { IsEditable = true };
        foreach (string name in folders) target.Items.Add(name);
        target.Text = folders.FirstOrDefault() ?? "我的表情";
        Field(library, "导入到分类（可直接输入新分类）", target);
        library.Children.Add(Row(Action("导入图片", delegate
        {
            string name = target.Text.Trim();
            if (name.Length == 0 || name.Length > 32 || name == "." || name == ".." || name.IndexOfAny(Path.GetInvalidFileNameChars()) >= 0) return;
            var files = new Microsoft.Win32.OpenFileDialog { Multiselect = true, Filter = "图片|*.png;*.gif;*.jpg;*.jpeg;*.webp" };
            if (files.ShowDialog(this) != true) return;
            try
            {
                string destination = Path.Combine(folder, name);
                Directory.CreateDirectory(destination);
                if ((File.GetAttributes(destination) & FileAttributes.ReparsePoint) != 0) return;
                foreach (string file in files.FileNames.Where(ImageFile))
                {
                    var info = new FileInfo(file);
                    if (info.Length > 8 * 1024 * 1024 || info.Length == 0) continue;
                    string path = Path.Combine(destination, info.Name);
                    if (File.Exists(path)) path = Path.Combine(destination, Path.GetFileNameWithoutExtension(info.Name) + "-" + Guid.NewGuid().ToString("N").Substring(0, 6) + info.Extension);
                    File.Copy(info.FullName, path, false);
                }
                Navigate("stickers");
            }
            catch (Exception) { Log("未能完成表情包导入。"); }
        }, "AccentAction"), Action("打开表情包文件夹", delegate
        {
            try { Directory.CreateDirectory(folder); System.Diagnostics.Process.Start("explorer.exe", "\"" + folder + "\""); }
            catch (Exception) { Log("无法打开表情包文件夹。"); }
        })));
        foreach (string name in folders.Take(20))
        {
            library.Children.Add(Gap(12));
            string path = Path.Combine(folder, name);
            if ((File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0) continue;
            var files = Directory.GetFiles(path).Where(ImageFile).ToArray();
            library.Children.Add(Label(name + " · " + files.Length + " 张", 13, true));
            var gallery = new WrapPanel { Margin = new Thickness(0, 6, 0, 0) };
            foreach (string imagePath in files.Take(20))
            {
                try
                {
                    var image = new BitmapImage(); image.BeginInit(); image.UriSource = new Uri(imagePath);
                    image.CacheOption = BitmapCacheOption.OnLoad; image.DecodePixelWidth = 104; image.EndInit(); image.Freeze();
                    var tile = new Border { Width = 90, Height = 82, Background = Brush("#F2F7F5"), CornerRadius = new CornerRadius(7),
                        Margin = new Thickness(0, 0, 7, 6), ToolTip = Path.GetFileName(imagePath), Child = new Image { Source = image, Stretch = Stretch.Uniform } };
                    var menu = new ContextMenu();
                    var delete = new MenuItem { Header = "删除这张表情包" };
                    string captured = imagePath;
                    delete.Click += delegate
                    {
                        if (MessageBox.Show(this, "删除「" + Path.GetFileName(captured) + "」？", "删除表情包", MessageBoxButton.YesNo) != MessageBoxResult.Yes) return;
                        try
                        {
                            if ((File.GetAttributes(Path.GetDirectoryName(captured)) & FileAttributes.ReparsePoint) != 0) return;
                            File.Delete(captured);
                            Navigate("stickers");
                        }
                        catch (Exception) { Log("无法删除该表情包。"); }
                    };
                    menu.Items.Add(delete);
                    tile.ContextMenu = menu;
                    gallery.Children.Add(tile);
                }
                catch (Exception) { }
            }
            library.Children.Add(gallery);
        }
        page.Children.Add(Card(library));
        return page;
    }
}
