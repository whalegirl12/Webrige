using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Net;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows;
using System.Windows.Controls;

internal sealed partial class WorkspaceWindow
{
    private const string LatestReleaseApi = "https://api.github.com/repos/whalegirl12/Webrige/releases/latest";
    private const string ReleasesPage = "https://github.com/whalegirl12/Webrige/releases";
    private const string AnnouncementsFeed = "https://raw.githubusercontent.com/whalegirl12/Webrige/main/announcements.json";
    private const string SponsorPage = "https://afdian.com/a/Banan1ce";
    private const long MaxInstallerSize = 2L * 1024 * 1024 * 1024;
    private static readonly Version RunningVersion = typeof(WorkspaceWindow).Assembly.GetName().Version;

    private Button updateButton, announcementButton, installUpdateButton, deferUpdateButton;
    private TextBlock releaseStatus, updateTitle, updateNotes, updateStatus, announcementTitle, announcementText;
    private ProgressBar updateProgress;
    private Border updatePopup, announcementPopup, announcementBadge;
    private bool checkingRelease, checkingAnnouncement, handingOffUpdate;
    private string announcementId;
    private ReleaseInstaller availableInstaller;
    private CancellationTokenSource updateDownload;

    private sealed class ReleaseInstaller
    {
        internal string Name, WebUrl, Digest;
        internal long Size;
    }

    private UIElement ReleaseFooter()
    {
        updateButton = Action("检查更新", delegate { CheckRelease(true); });
        var sponsor = Action("赞助", delegate { OpenReleaseLink(SponsorPage, "无法打开赞助页面。"); });
        foreach (var button in new[] { updateButton, sponsor })
        {
            button.FontSize = 12;
            button.MinHeight = 28;
            button.Padding = new Thickness(7, 3, 7, 3);
            button.Margin = new Thickness(0, 0, 5, 0);
            button.Foreground = Brush("#EEF8F4");
            button.Background = Brush("#214640");
            button.BorderBrush = Brush("#426865");
        }
        sponsor.Margin = new Thickness(0);
        sponsor.ToolTip = "在浏览器打开爱发电赞助页面";
        var buttons = Row(updateButton, sponsor);
        releaseStatus = Label("", 11, false, "#C2DED4");
        releaseStatus.Margin = new Thickness(0, 0, 0, 4);
        System.Windows.Automation.AutomationProperties.SetLiveSetting(
            releaseStatus, System.Windows.Automation.AutomationLiveSetting.Polite);
        return new Border { BorderBrush = Brush("#355B55"), BorderThickness = new Thickness(0, 1, 0, 0),
                            Padding = new Thickness(0, 5, 0, 9), Child = Column(releaseStatus, buttons) };
    }

    private Button AnnouncementButton()
    {
        var icon = new Grid { Width = 18, Height = 18 };
        icon.Children.Add(HeaderIcon("M4,13.5 L5.5,11.5 V7 A3.5,3.5 0 0 1 12.5,7 V11.5 L14,13.5 Z M7.3,15.7 A1.8,1.8 0 0 0 10.7,15.7"));
        announcementBadge = new Border { Width = 6, Height = 6, CornerRadius = new CornerRadius(3),
            HorizontalAlignment = HorizontalAlignment.Right, VerticalAlignment = VerticalAlignment.Top,
            Background = Brush("#BA343B"), Visibility = Visibility.Collapsed };
        icon.Children.Add(announcementBadge);
        announcementButton = HeaderIconButton("公告", icon, delegate
        {
            if (announcementPopup.Visibility == Visibility.Visible) DismissAnnouncement();
            else CheckAnnouncement(true);
        });
        return announcementButton;
    }

    private StackPanel ReleasePopups()
    {
        updateTitle = Label("", 16, true, "#0F665C");
        updateNotes = Label("", 13);
        var notes = new ScrollViewer { Content = updateNotes, MaxHeight = 150, VerticalScrollBarVisibility = ScrollBarVisibility.Auto,
                                       HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled };
        installUpdateButton = Action("立即更新", InstallRelease, "AccentAction");
        deferUpdateButton = Action("稍后再说", delegate { updatePopup.Visibility = Visibility.Collapsed; });
        var releases = Action("发布页", delegate { OpenReleaseLink(ReleasesPage + "/latest", "无法打开发布页。"); });
        updateStatus = Label("", 12, false, "#52686B");
        updateProgress = new ProgressBar { Height = 5, Maximum = 100, Margin = new Thickness(0, 5, 0, 0),
            Background = Brush("#DCE8E5"), Foreground = Brush("#0F665C"), Visibility = Visibility.Collapsed };
        updatePopup = Card(Column(updateTitle, Gap(8), notes, Gap(9), updateStatus, updateProgress, Gap(12),
            Row(installUpdateButton, deferUpdateButton, releases)), "#FBFEFC");
        announcementTitle = Label("", 16, true, "#0F665C");
        announcementText = Label("", 13);
        var notice = new ScrollViewer { Content = announcementText, MaxHeight = 120, VerticalScrollBarVisibility = ScrollBarVisibility.Auto,
                                        HorizontalScrollBarVisibility = ScrollBarVisibility.Disabled };
        announcementPopup = Card(Column(announcementTitle, Gap(8), notice, Gap(12), Row(Action("知道了", DismissAnnouncement))), "#FBFEFC");
        updatePopup.Visibility = announcementPopup.Visibility = Visibility.Collapsed;
        var popups = Column(announcementPopup, updatePopup);
        popups.HorizontalAlignment = HorizontalAlignment.Right;
        popups.VerticalAlignment = VerticalAlignment.Top;
        popups.Margin = new Thickness(0, 65, 26, 0);
        popups.Width = 415;
        return popups;
    }

    private void CheckReleaseInformation()
    {
        CheckRelease(false);
        CheckAnnouncement(false);
    }

    private async void CheckRelease(bool manual)
    {
        if (checkingRelease || updateDownload != null) return;
        checkingRelease = true;
        updateButton.IsEnabled = false;
        installUpdateButton.IsEnabled = false;
        if (manual) releaseStatus.Text = "正在检查更新…";
        try
        {
            var release = await Task.Run(delegate { return ReadReleaseJson(LatestReleaseApi); });
            if (closing) return;
            var latest = PublishedVersion(release);
            if (latest > RunningVersion)
            {
                ShowRelease(release, latest);
                if (manual) releaseStatus.Text = "";
            }
            else if (manual)
            {
                availableInstaller = null;
                updateButton.Content = "检查更新";
                updatePopup.Visibility = Visibility.Collapsed;
                releaseStatus.Text = "当前已是最新版本";
            }
        }
        catch (Exception)
        {
            if (manual && !closing) releaseStatus.Text = "更新检查失败，请稍后重试。";
        }
        finally
        {
            checkingRelease = false;
            if (!closing)
            {
                updateButton.IsEnabled = true;
                installUpdateButton.IsEnabled = availableInstaller != null;
            }
        }
    }

    private void ShowRelease(Dictionary<string, object> release, Version latest)
    {
        string tag = Text(release, "tag_name").Trim();
        availableInstaller = FindReleaseInstaller(release, tag, latest);
        updateTitle.Text = "发现新版本 " + tag.TrimStart('v', 'V');
        updateNotes.Text = ShortText(release, "body", 4000);
        if (updateNotes.Text.Length == 0) updateNotes.Text = "更新内容请查看 GitHub 发布页。";
        updateStatus.Text = availableInstaller != null ? "下载并校验后，将关闭 Webrige 并打开安装向导。"
                                                        : "此版本暂无可校验的安装包，可查看发布页。";
        updateButton.Content = "有新版本";
        updatePopup.Visibility = Visibility.Visible;
    }

    private static ReleaseInstaller FindReleaseInstaller(Dictionary<string, object> release, string tag, Version version)
    {
        ReleaseInstaller installer = null;
        foreach (var asset in Items(Value(release, "assets")))
        {
            string name = Text(asset, "name");
            var match = Regex.Match(name, @"\AWebrige-(\d+\.\d+(?:\.\d+){0,2})-Setup-x64\.exe\z");
            Version installerVersion;
            if (!match.Success || !Version.TryParse(match.Groups[1].Value, out installerVersion) ||
                WithAllVersionParts(installerVersion) != version) continue;

            string url = ReleasesPage + "/download/" + tag + "/" + name;
            string digest = Text(asset, "digest");
            var rawSize = Value(asset, "size");
            long size = rawSize is int || rawSize is long ? Convert.ToInt64(rawSize) : 0;
            if (Text(asset, "browser_download_url") != url || !Regex.IsMatch(digest, @"\Asha256:[0-9a-fA-F]{64}\z") ||
                size <= 0 || size > MaxInstallerSize || installer != null) return null;
            installer = new ReleaseInstaller { Name = name, WebUrl = url, Digest = digest.Substring(7), Size = size };
        }
        return installer;
    }

    private async void InstallRelease()
    {
        if (availableInstaller == null || checkingRelease || updateDownload != null || closing) return;
        var installer = availableInstaller;
        var cancellation = new CancellationTokenSource();
        updateDownload = cancellation;
        updateButton.IsEnabled = installUpdateButton.IsEnabled = deferUpdateButton.IsEnabled = false;
        updateProgress.Value = 0;
        updateProgress.Visibility = Visibility.Visible;
        updateStatus.Text = "正在下载官方安装包…";
        string downloaded = null;
        try
        {
            var progress = new Progress<int>(percent =>
            {
                if (updateDownload != cancellation || closing) return;
                updateProgress.Value = percent;
                updateStatus.Text = percent == 100 ? "正在校验安装包…" : "正在下载官方安装包 · " + percent + "%";
            });
            downloaded = await Task.Run(delegate { return DownloadInstaller(installer, progress, cancellation.Token); });
            if (closing) return;
            if (!ConfirmDiscardPersona())
            {
                updateStatus.Text = "已取消安装，可在保存人设后重试。";
                return;
            }
            string installDirectory = Path.Combine(root, ".");
            using (var setup = Process.Start(new ProcessStartInfo(downloaded, "/DIR=\"" + installDirectory + "\"") { UseShellExecute = true }))
            {
                if (setup == null) throw new InvalidOperationException("安装程序未启动。");
                handingOffUpdate = true;
            }
            Close();
        }
        catch (Exception)
        {
            if (!closing) updateStatus.Text = "更新失败。可重试，或从发布页下载。";
        }
        finally
        {
            updateDownload = null;
            cancellation.Dispose();
            if (!handingOffUpdate && downloaded != null) DeleteUpdateFile(downloaded);
            if (!closing)
            {
                updateButton.IsEnabled = installUpdateButton.IsEnabled = deferUpdateButton.IsEnabled = true;
                updateProgress.Visibility = Visibility.Collapsed;
            }
        }
    }

    private static string DownloadInstaller(ReleaseInstaller installer, IProgress<int> progress, CancellationToken cancellation)
    {
        string file = Path.Combine(Path.GetTempPath(), "Webrige-update-" + Guid.NewGuid().ToString("N") + "-" + installer.Name);
        Uri uri = new Uri(installer.WebUrl);
        try
        {
            for (int attempt = 0; attempt < 5; attempt++)
            {
                cancellation.ThrowIfCancellationRequested();
                var request = GithubRequest(uri);
                using (cancellation.Register(request.Abort))
                using (var response = (HttpWebResponse)request.GetResponse())
                {
                    int status = (int)response.StatusCode;
                    if (status == 301 || status == 302 || status == 303 || status == 307 || status == 308)
                    {
                        uri = FollowInstallerRedirect(uri, response.Headers[HttpResponseHeader.Location]);
                        continue;
                    }
                    if (status != 200 || (response.ContentLength >= 0 && response.ContentLength != installer.Size))
                        throw new InvalidDataException("安装包大小不符。");
                    using (var stream = response.GetResponseStream())
                    using (var output = new FileStream(file, FileMode.CreateNew, FileAccess.Write, FileShare.None))
                        WriteVerifiedInstaller(stream, output, installer, progress, cancellation);
                    cancellation.ThrowIfCancellationRequested();
                    return file;
                }
            }
            throw new InvalidDataException("安装包下载跳转次数过多。");
        }
        catch
        {
            DeleteUpdateFile(file);
            throw;
        }
    }

    private static Uri FollowInstallerRedirect(Uri uri, string location)
    {
        Uri next;
        if (string.IsNullOrEmpty(location) || !Uri.TryCreate(uri, location, out next) ||
            next.Scheme != Uri.UriSchemeHttps || !next.IsDefaultPort || next.UserInfo.Length != 0 ||
            (next.Host != "release-assets.githubusercontent.com" && next.Host != "objects.githubusercontent.com" &&
             (next.Host != "github.com" || !next.AbsolutePath.StartsWith("/whalegirl12/Webrige/releases/download/", StringComparison.Ordinal))))
            throw new InvalidDataException("安装包下载地址无效。");
        return next;
    }

    private static void WriteVerifiedInstaller(Stream stream, Stream output, ReleaseInstaller installer, IProgress<int> progress, CancellationToken cancellation)
    {
        using (var hash = SHA256.Create())
        {
            var block = new byte[128 * 1024];
            long size = 0;
            int read, previousPercent = -1;
            while ((read = stream.Read(block, 0, block.Length)) != 0)
            {
                cancellation.ThrowIfCancellationRequested();
                size += read;
                if (size > installer.Size) throw new InvalidDataException("安装包大小不符。");
                hash.TransformBlock(block, 0, read, block, 0);
                output.Write(block, 0, read);
                int percent = (int)(size * 100 / installer.Size);
                if (percent != previousPercent)
                {
                    progress.Report(percent);
                    previousPercent = percent;
                }
            }
            hash.TransformFinalBlock(block, 0, 0);
            string digest = BitConverter.ToString(hash.Hash).Replace("-", "");
            if (size != installer.Size || !digest.Equals(installer.Digest, StringComparison.OrdinalIgnoreCase))
                throw new InvalidDataException("安装包 SHA-256 校验未通过。");
        }
    }

    private static void DeleteUpdateFile(string path)
    {
        try { File.Delete(path); }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
    }

    private async void CheckAnnouncement(bool manual)
    {
        if (checkingAnnouncement) return;
        checkingAnnouncement = true;
        announcementButton.IsEnabled = false;
        if (manual) ShowAnnouncementStatus("正在读取公告…");
        try
        {
            var notice = await Task.Run(delegate { return ReadReleaseJson(AnnouncementsFeed, optional: true); });
            if (closing) return;
            if (ShowAnnouncement(notice, manual) || !manual) return;
            ShowAnnouncementStatus("暂无公告。");
        }
        catch (Exception)
        {
            if (manual && !closing) ShowAnnouncementStatus("公告读取失败，请稍后重试。");
        }
        finally
        {
            checkingAnnouncement = false;
            if (!closing) announcementButton.IsEnabled = true;
        }
    }

    private void ShowAnnouncementStatus(string message)
    {
        announcementId = null;
        announcementTitle.Text = "公告";
        announcementText.Text = message;
        announcementPopup.Visibility = Visibility.Visible;
    }

    private bool ShowAnnouncement(Dictionary<string, object> notice, bool manual)
    {
        string id = ShortText(notice, "id", 80);
        string title = ShortText(notice, "title", 100);
        string body = ShortText(notice, "body", 3000);
        if (!Regex.IsMatch(id, @"\A[A-Za-z0-9._-]{1,80}\z") || title.Length == 0 || body.Length == 0) return false;
        bool unread = id != ReadAnnouncementSeen();
        announcementBadge.Visibility = unread ? Visibility.Visible : Visibility.Collapsed;
        if (!manual && !unread) return false;
        announcementId = id;
        announcementTitle.Text = title;
        announcementText.Text = body;
        announcementPopup.Visibility = Visibility.Visible;
        return true;
    }

    private string ReadAnnouncementSeen()
    {
        string file = Path.Combine(state, "announcement-seen.txt");
        try { return File.Exists(file) ? File.ReadAllText(file, Encoding.UTF8).Trim() : ""; }
        catch (IOException) { return ""; }
        catch (UnauthorizedAccessException) { return ""; }
    }

    private void DismissAnnouncement()
    {
        announcementPopup.Visibility = Visibility.Collapsed;
        if (announcementId == null) return;
        try
        {
            Directory.CreateDirectory(state);
            File.WriteAllText(Path.Combine(state, "announcement-seen.txt"), announcementId, Encoding.UTF8);
            announcementBadge.Visibility = Visibility.Collapsed;
            announcementId = null;
        }
        catch (IOException) { releaseStatus.Text = "无法保存公告已读状态。"; }
        catch (UnauthorizedAccessException) { releaseStatus.Text = "无法保存公告已读状态。"; }
    }

    private static Version PublishedVersion(Dictionary<string, object> release)
    {
        var tag = ShortText(release, "tag_name", 100);
        Version version;
        if (Equals(Value(release, "draft"), true) || Equals(Value(release, "prerelease"), true) ||
            !Regex.IsMatch(tag, @"\A[vV]?\d+\.\d+(?:\.\d+){0,2}\z") ||
            !Version.TryParse(tag.TrimStart('v', 'V'), out version))
            throw new InvalidDataException("无有效的正式版本号。");
        return WithAllVersionParts(version);
    }

    private static Version WithAllVersionParts(Version version)
    {
        return new Version(version.Major, version.Minor, Math.Max(version.Build, 0), Math.Max(version.Revision, 0));
    }

    private static string ShortText(Dictionary<string, object> document, string key, int limit)
    {
        var value = Value(document, key) as string;
        if (value == null) return "";
        value = value.Trim();
        return value.Length <= limit ? value : value.Substring(0, limit);
    }

    private static Dictionary<string, object> ReadReleaseJson(string url, bool optional = false)
    {
        const int limit = 256 * 1024;
        var request = GithubRequest(new Uri(url));
        request.Accept = "application/json";
        HttpWebResponse response;
        try { response = (HttpWebResponse)request.GetResponse(); }
        catch (WebException ex)
        {
            using (var failure = ex.Response as HttpWebResponse)
            {
                if (optional && failure != null && failure.StatusCode == HttpStatusCode.NotFound) return null;
            }
            throw;
        }
        using (response)
        using (var stream = response.GetResponseStream())
        using (var buffer = new MemoryStream())
        {
            if (response.StatusCode != HttpStatusCode.OK || response.ContentLength > limit)
                throw new InvalidDataException("GitHub 响应不可用。");
            var block = new byte[4096];
            int read;
            while ((read = stream.Read(block, 0, block.Length)) != 0)
            {
                if (buffer.Length + read > limit) throw new InvalidDataException("GitHub 响应过长。");
                buffer.Write(block, 0, read);
            }
            var json = new JavaScriptSerializer { MaxJsonLength = limit };
            var document = json.DeserializeObject(Encoding.UTF8.GetString(buffer.ToArray()).TrimStart('\uFEFF'))
                as Dictionary<string, object>;
            if (document == null) throw new InvalidDataException("GitHub 响应格式错误。");
            return document;
        }
    }

    private static HttpWebRequest GithubRequest(Uri uri)
    {
        var request = (HttpWebRequest)WebRequest.Create(uri);
        request.UserAgent = "Webrige/" + RunningVersion.ToString(3);
        request.Timeout = request.ReadWriteTimeout = 8000;
        request.AllowAutoRedirect = false;
        return request;
    }

    private void OpenReleaseLink(string url, string failure)
    {
        try { Process.Start(new ProcessStartInfo(url) { UseShellExecute = true }); }
        catch (System.ComponentModel.Win32Exception) { releaseStatus.Text = failure; }
        catch (InvalidOperationException) { releaseStatus.Text = failure; }
    }

    private void VerifyReleaseFeatures()
    {
        if (updateButton == null || announcementButton == null ||
            PublishedVersion(Record("tag_name", "v1.0")) != new Version(1, 0, 0, 0) ||
            PublishedVersion(Record("tag_name", "v1.10.0")) <= PublishedVersion(Record("tag_name", "v1.2.0")))
            throw new InvalidDataException("更新入口或版本排序异常。");
        foreach (var release in new[] { Record("tag_name", "v1.1.0-beta"), Record("tag_name", "v1.1.0", "draft", true),
                                        Record("tag_name", "v1.1.0", "prerelease", true) })
        {
            try { PublishedVersion(release); }
            catch (InvalidDataException) { continue; }
            throw new InvalidDataException("未发布的版本不能触发更新。");
        }
        if (ShowAnnouncement(null, true) ||
            ShowAnnouncement(Record("id", "../unsafe", "title", "公告", "body", "测试"), true) ||
            !ShowAnnouncement(Record("id", "self-test", "title", "项目公告", "body", "最新使用说明与下载地址可在 Webrige 项目主页查看。"), true))
            throw new InvalidDataException("公告验证失败。");

        const string sampleTag = "v1.1.0";
        const string sampleName = "Webrige-1.1.0-Setup-x64.exe";
        const string sampleDigest = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad";
        var asset = Record("name", sampleName, "size", 3, "digest", "sha256:" + sampleDigest,
                           "browser_download_url", ReleasesPage + "/download/" + sampleTag + "/" + sampleName);
        var sample = Record("tag_name", sampleTag, "body", "更新了微信桥接与桌面端设置。",
                            "assets", new[] { asset });
        var newer = PublishedVersion(sample);
        var installer = FindReleaseInstaller(sample, sampleTag, newer);
        if (installer == null || installer.Digest != sampleDigest ||
            FindReleaseInstaller(sample, "v9.9", newer) != null)
            throw new InvalidDataException("更新安装包选择异常。");
        using (var output = new MemoryStream())
        using (var source = new MemoryStream(Encoding.ASCII.GetBytes("abc")))
            WriteVerifiedInstaller(source, output, installer, new Progress<int>(), CancellationToken.None);
        bool rejected = false;
        using (var output = new MemoryStream())
        using (var source = new MemoryStream(Encoding.ASCII.GetBytes("bad")))
        {
            try { WriteVerifiedInstaller(source, output, installer, new Progress<int>(), CancellationToken.None); }
            catch (InvalidDataException) { rejected = true; }
        }
        if (!rejected) throw new InvalidDataException("更新校验接受了损坏的安装包。");
        if (Environment.GetEnvironmentVariable("WEBRIGE_UI_RENDER_RELEASE") == "1")
        {
            ShowRelease(sample, newer);
            installUpdateButton.IsEnabled = true;
        }
        else
        {
            announcementPopup.Visibility = Visibility.Collapsed;
            announcementBadge.Visibility = Visibility.Collapsed;
        }
    }
}
