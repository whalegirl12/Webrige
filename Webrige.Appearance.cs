using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Interop;
using System.Windows.Media;
using System.Windows.Shapes;

internal sealed partial class WorkspaceWindow
{
    private const string ThemeSetting = "appearanceTheme";
    private const string MoonIcon = "M15,12 A7,7 0 0 1 6,3 A7.2,7.2 0 1 0 15,12 Z";
    private const string SunIcon = "M9,1 V3 M9,15 V17 M1,9 H3 M15,9 H17 M3,3 L4.5,4.5 M13.5,13.5 L15,15 M15,3 L13.5,4.5 M4.5,13.5 L3,15 M9,5.5 A3.5,3.5 0 1 0 9,12.5 A3.5,3.5 0 1 0 9,5.5";
    private static readonly Dictionary<string, string> DarkColors = new Dictionary<string, string>
    {
        { "#192A2D", "#EDF1F2" }, { "#52686B", "#B6C3C6" }, { "#617A75", "#9EAFB3" },
        { "#FFFFFF", "#23292F" }, { "#F2F7F5", "#191E23" }, { "#F9FCFA", "#20262C" },
        { "#FBFEFC", "#293239" }, { "#FBFDFC", "#1B2126" }, { "#DCE8E5", "#3A464E" },
        { "#E0EBE7", "#343E46" }, { "#E2F2EB", "#263E3A" }, { "#235F55", "#AFF1DC" },
        { "#0F665C", "#81DCC9" }, { "#237568", "#70CDBA" }, { "#3C8E81", "#7ED5C3" },
        { "#39766D", "#A0D0C6" }, { "#E4F2EC", "#2B433E" }, { "#F2F5F7", "#29343D" },
        { "#123330", "#172328" }, { "#24554F", "#2A4543" }, { "#214640", "#22373A" },
        { "#426865", "#466166" }, { "#355B55", "#354D51" },
        { "#126D4D", "#83DAB1" }, { "#BA343B", "#FF858A" }, { "#9C4542", "#FFA3A0" },
        { "#A9BCB7", "#586970" }
    };
    private static readonly Dictionary<string, string> ThemeResources = new Dictionary<string, string>
    {
        { "Ink", "#192A2D" }, { "Secondary", "#52686B" }, { "Line", "#DCE8E5" }, { "Page", "#F2F7F5" },
        { "Focus", "#237568" }, { "Surface", "#FFFFFF" }, { "InputSurface", "#FBFDFC" },
        { "FocusBorder", "#3C8E81" }, { "InputGlyph", "#39766D" }, { "SelectionSurface", "#E2F2EB" },
        { "ScrollThumb", "#A9BCB7" }
    };
    private readonly Dictionary<string, SolidColorBrush> appearanceBrushes = new Dictionary<string, SolidColorBrush>();
    private bool darkTheme;
    private Button themeButton;
    private Path themeIcon;

    private Color ThemeColor(string lightColor)
    {
        string darkColor;
        return (Color)ColorConverter.ConvertFromString(
            darkTheme && DarkColors.TryGetValue(lightColor, out darkColor) ? darkColor : lightColor);
    }

    private SolidColorBrush Brush(string color)
    {
        SolidColorBrush brush;
        if (!appearanceBrushes.TryGetValue(color, out brush))
        {
            brush = new SolidColorBrush(ThemeColor(color));
            appearanceBrushes[color] = brush;
        }
        return brush;
    }

    private void ApplyAppearance(bool dark)
    {
        darkTheme = dark;
        foreach (var item in appearanceBrushes) item.Value.Color = ThemeColor(item.Key);
        foreach (var item in ThemeResources) Resources[item.Key] = new SolidColorBrush(ThemeColor(item.Value));
        Resources["Accent"] = new SolidColorBrush((Color)ColorConverter.ConvertFromString(dark ? "#1B7568" : "#0F665C"));
        if (themeButton != null) UpdateThemeButton();
        ApplyTitleBarTheme();
    }

    private Button ThemeButton()
    {
        themeIcon = HeaderIcon(MoonIcon);
        themeButton = HeaderIconButton("切换深色模式", themeIcon, delegate
        {
            ApplyAppearance(!darkTheme);
            settings[ThemeSetting] = darkTheme ? "dark" : "light";
            Save();
        });
        UpdateThemeButton();
        return themeButton;
    }

    private void UpdateThemeButton()
    {
        themeIcon.Data = Geometry.Parse(darkTheme ? SunIcon : MoonIcon);
        string instruction = darkTheme ? "切换浅色模式" : "切换深色模式";
        themeButton.ToolTip = instruction;
        AutomationProperties.SetName(themeButton, instruction);
    }

    private Path HeaderIcon(string geometry)
    {
        return new Path { Data = Geometry.Parse(geometry), Width = 17, Height = 17, Stretch = Stretch.Uniform,
                          Stroke = Brush("#192A2D"), StrokeThickness = 1.6, StrokeStartLineCap = PenLineCap.Round,
                          StrokeEndLineCap = PenLineCap.Round, StrokeLineJoin = PenLineJoin.Round };
    }

    private Button HeaderIconButton(string label, UIElement icon, Action callback)
    {
        var button = Action("", callback);
        button.Content = icon;
        button.Width = 34;
        button.Height = 34;
        button.Padding = new Thickness(0);
        button.Margin = new Thickness(8, 0, 0, 0);
        button.ToolTip = label;
        AutomationProperties.SetName(button, label);
        return button;
    }

    protected override void OnSourceInitialized(EventArgs args)
    {
        base.OnSourceInitialized(args);
        ApplyTitleBarTheme();
    }

    private void ApplyTitleBarTheme()
    {
        IntPtr handle = new WindowInteropHelper(this).Handle;
        if (handle == IntPtr.Zero) return;
        const int useImmersiveDarkMode = 20;
        int enabled = darkTheme ? 1 : 0;
        DwmSetWindowAttribute(handle, useImmersiveDarkMode, ref enabled, sizeof(int));
    }

    [DllImport("dwmapi.dll")]
    private static extern int DwmSetWindowAttribute(IntPtr window, int attribute, ref int value, int size);

    private void VerifyAppearance()
    {
        var surface = Brush("#FFFFFF");
        var original = surface.Color;
        ApplyAppearance(true);
        if (themeButton == null || surface.Color == original ||
            ((SolidColorBrush)FindResource("Surface")).Color != surface.Color ||
            AutomationProperties.GetName(themeButton) != "切换浅色模式")
            throw new InvalidOperationException("深色主题或切换按钮有误。");
        ApplyAppearance(false);
        if (surface.Color != original || AutomationProperties.GetName(themeButton) != "切换深色模式")
            throw new InvalidOperationException("浅色主题未恢复。");
        if (Environment.GetEnvironmentVariable("WEBRIGE_UI_RENDER_DARK") == "1") ApplyAppearance(true);
    }
}
