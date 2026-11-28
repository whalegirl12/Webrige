using System;
using System.Threading;
using System.Linq;
using System.Text;
using System.Text.Json;
using System.Threading.Tasks;
using NAudio.CoreAudioApi;

namespace WebrigeVoice;

internal static class Program
{
    [STAThread]
    private static async Task<int> Main(string[] args)
    {
        if (args is ["--voice-reply-job", var root, var job])
            return await AutoVoiceWorker.Run(root, job);
        if (args is ["--preview", var previewRoot, var file])
        {
            var config = AutoVoiceSettings.LoadOrDefault(previewRoot);
            var key = BreezeSpeech.LoadKey(SpeechProviders.KeyFile(previewRoot, config.Provider));
            if (string.IsNullOrWhiteSpace(key)) return 3;
            try
            {
                await SpeechProviders.Generate(config.Provider, key, config.Model, config.Voice,
                    "你好，这是一句 Webrige 的语音试听。", config.Instructions, file, CancellationToken.None);
                return 0;
            }
            catch (Exception)
            {
                return 4;
            }
        }
        if (args is ["--catalog"])
        {
            Console.OutputEncoding = Encoding.UTF8;
            using var devices = new MMDeviceEnumerator();
            var outputs = devices.EnumerateAudioEndPoints(DataFlow.Render, DeviceState.Active)
                .Select(item => new { id = item.ID, name = item.FriendlyName }).ToArray();
            var providers = SpeechProviders.All.Select(item => new {
                id = item.Id, name = item.Name, defaults = SpeechProviders.Defaults(item.Id),
                models = SpeechProviders.Choices(item.Id, null, null, false),
                voices = SpeechProviders.Choices(item.Id, null, null, true),
            });
            Console.WriteLine(JsonSerializer.Serialize(new { devices = outputs, providers }));
            return 0;
        }
        return 2;
    }
}
