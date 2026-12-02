using Microsoft.Web.WebView2.Core;
using Microsoft.Win32;
using System.Collections.Concurrent;
using System.IO;
using System.Text.Json.Nodes;
using System.Windows;
using System.Windows.Media.Imaging;

namespace MeetingCopilot.Windows;

public partial class MainWindow : Window
{
    private static readonly HashSet<string> Actions = new(StringComparer.Ordinal)
    {
        "bootstrap", "meeting", "demo", "create", "renameMeeting", "pinMeeting", "trashMeeting", "restoreMeeting", "deleteMeeting", "createGroup", "renameGroup", "deleteGroup", "assignMeetingGroup", "ask", "summary", "export", "importAudio", "cancelImport",
        "devices", "startRecording", "stopRecording", "beginQuestion", "resumeQuestion", "questionHistory", "correctTranscript",
        "skills", "feedback", "preferences", "suggest", "settings", "saveModelSettings", "downloadSpeakerLabels", "testModel", "deleteApiKey", "usage",
    };
    private readonly BackendClient backend = new();
    private readonly ConcurrentDictionary<string, FileTransfer> transfers = new();
    private readonly ConcurrentDictionary<string, byte> pending = new();
    private string? root;
    private string? activeImportId;

    public MainWindow()
    {
        InitializeComponent();
        LoadDraftIcon();
        Loaded += StartAsync;
        Closing += CloseAsync;
        backend.Reply += reply => Dispatcher.InvokeAsync(() => ReplyAsync(reply));
        backend.Stopped += () => Dispatcher.InvokeAsync(BackendStopped);
    }

    private void LoadDraftIcon()
    {
        try
        {
            var path = Path.Combine(AppContext.BaseDirectory, "Assets", "MeetingCopilot-draft.ico");
            if (File.Exists(path)) Icon = BitmapFrame.Create(new Uri(path), BitmapCreateOptions.None, BitmapCacheOption.OnLoad);
        }
        catch (Exception)
        {
            // A missing draft asset must never stop the meeting workspace from opening.
        }
    }

    private async void StartAsync(object sender, RoutedEventArgs args)
    {
        try
        {
            root = BackendPaths.Root();
            RemoveStaleTransfers();
            await backend.StartAsync(root, CancellationToken.None);
            await Web.EnsureCoreWebView2Async();
            Web.CoreWebView2.WebMessageReceived += WebMessageReceived;
            Web.CoreWebView2.NavigationStarting += NavigationStarting;
            await Web.CoreWebView2.AddScriptToExecuteOnDocumentCreatedAsync("""
                window.webkit ??= {};
                window.webkit.messageHandlers ??= {};
                window.webkit.messageHandlers.copilot = {
                    postMessage: (message) => window.chrome.webview.postMessage(message)
                };
                """);
            Web.Source = new Uri(Path.Combine(root, "desktop", "ui", "index.html"));
        }
        catch (Exception error)
        {
            MessageBox.Show(error.Message, "Meeting Copilot couldn't open", MessageBoxButton.OK, MessageBoxImage.Error);
            Close();
        }
    }

    private void NavigationStarting(object? sender, CoreWebView2NavigationStartingEventArgs args)
    {
        var expected = new Uri(Path.Combine(root!, "desktop", "ui", "index.html")).AbsoluteUri;
        args.Cancel = !string.Equals(args.Uri, expected, StringComparison.OrdinalIgnoreCase);
    }

    private async void WebMessageReceived(object? sender, CoreWebView2WebMessageReceivedEventArgs args)
    {
        JsonObject? request;
        try { request = JsonNode.Parse(args.WebMessageAsJson) as JsonObject; }
        catch (System.Text.Json.JsonException) { return; }
        var id = Text(request?["id"]);
        var action = Text(request?["action"]);
        if (request is null
            || id is not { Length: > 0 and <= 80 }
            || action is null || !Actions.Contains(action)
            || request["payload"] is not JsonObject payload)
            return;

        try
        {
            if (action == "cancelImport")
            {
                await CancelImportAsync(id);
                return;
            }
            if (action is "importAudio" or "export")
            {
                if (!await ChooseTransferAsync(id, action, payload)) return;
                return;
            }
            pending.TryAdd(id, 0);
            await backend.SendAsync(request);
        }
        catch (Exception error)
        {
            pending.TryRemove(id, out _);
            await DeliverAsync(new JsonObject { ["id"] = id, ["ok"] = false, ["error"] = SafeError(error) });
        }
    }

    private async Task<bool> ChooseTransferAsync(string id, string action, JsonObject payload)
    {
        var meeting = Text(payload["meetingId"]) ?? "";
        string? selected = action == "importAudio" ? PickAudio() : PickExport();
        if (selected is null)
        {
            await DeliverAsync(new JsonObject { ["id"] = id, ["ok"] = true, ["result"] = new JsonObject { ["cancelled"] = true } });
            return false;
        }
        int? speakerCount = null;
        if (action == "importAudio" && payload["speakerLabels"] is JsonValue labels
            && labels.TryGetValue<bool>(out var useLabels) && useLabels)
        {
            // Ask only after the user has selected the file, and keep this
            // choice scoped to this one import rather than global Settings.
            speakerCount = SpeakerCountDialog.Pick(this);
            if (speakerCount is null)
            {
                await DeliverAsync(new JsonObject { ["id"] = id, ["ok"] = true, ["result"] = new JsonObject { ["cancelled"] = true } });
                return false;
            }
        }
        var folder = Path.Combine(TransferRoot, Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(folder);
        var temporary = Path.Combine(folder, action == "importAudio" ? Path.GetFileName(selected) : "meeting.json");
        if (action == "importAudio")
        {
            try
            {
                File.Copy(selected, temporary, overwrite: false);
                // File.Copy keeps a read-only attribute, and a read-only copy cannot be removed afterwards.
                File.SetAttributes(temporary, FileAttributes.Normal);
            }
            catch (Exception)
            {
                RemoveTransferFolder(folder);
                throw;
            }
        }
        transfers[id] = new FileTransfer(folder, temporary, action == "export" ? selected : null);
        pending.TryAdd(id, 0);
        var backendPayload = new JsonObject { ["meetingId"] = meeting, ["path"] = temporary };
        if (speakerCount is not null) backendPayload["speakerCount"] = speakerCount.Value;
        // This host forwards interim events, so the transcript can appear while the file is decoded.
        if (action == "importAudio") backendPayload["streamTranscript"] = true;
        if (action == "importAudio") activeImportId = id;
        await backend.SendAsync(new JsonObject
        {
            ["id"] = id, ["action"] = action,
            ["payload"] = backendPayload,
        });
        return true;
    }

    private static string? PickAudio()
    {
        var dialog = new OpenFileDialog { Title = "Import meeting audio", Filter = "Audio and video|*.wav;*.mp3;*.m4a;*.mp4;*.flac;*.ogg;*.webm|All files|*.*", Multiselect = false };
        return dialog.ShowDialog() == true ? dialog.FileName : null;
    }

    private static string? PickExport()
    {
        var dialog = new SaveFileDialog { Title = "Export meeting", Filter = "JSON|*.json", DefaultExt = ".json", FileName = "meeting-export.json" };
        return dialog.ShowDialog() == true ? dialog.FileName : null;
    }

    private async Task ReplyAsync(JsonObject reply)
    {
        var id = Text(reply["id"]);
        if (id is null) return;
        if (reply["event"] is not null)
        {
            // An interim event leaves the request open: only the reply that follows ends it.
            if (pending.ContainsKey(id)) await DeliverAsync(reply, "copilotEvent");
            return;
        }
        pending.TryRemove(id, out _);
        if (id == activeImportId) activeImportId = null;
        if (transfers.TryRemove(id, out var transfer))
        {
            try
            {
                if (transfer.ExportDestination is not null && reply["ok"] is JsonValue ok
                    && ok.TryGetValue<bool>(out var succeeded) && succeeded)
                {
                    File.Copy(transfer.TemporaryPath, transfer.ExportDestination, overwrite: true);
                    reply["result"] = new JsonObject { ["path"] = transfer.ExportDestination };
                }
            }
            catch (Exception error) when (error is IOException or UnauthorizedAccessException)
            {
                reply = new JsonObject { ["id"] = id, ["ok"] = false, ["error"] = "Could not save the export to the selected folder." };
            }
            // Cleaning up the private copy must never keep the result from the window.
            RemoveTransferFolder(transfer.Folder);
        }
        await DeliverAsync(reply);
    }

    private static string TransferRoot => Path.Combine(Path.GetTempPath(), "MeetingCopilot");

    private static void RemoveTransferFolder(string folder)
    {
        try
        {
            foreach (var file in Directory.EnumerateFiles(folder, "*", SearchOption.AllDirectories))
                File.SetAttributes(file, FileAttributes.Normal);
            Directory.Delete(folder, recursive: true);
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException)
        {
            // Still open or already gone. RemoveStaleTransfers retries on a later start.
        }
    }

    /// <summary>Remove private copies that an earlier run could not delete.</summary>
    private static void RemoveStaleTransfers()
    {
        try
        {
            foreach (var folder in Directory.EnumerateDirectories(TransferRoot))
            {
                // Only this app's own folders, and never one that another window may still be importing.
                if (Guid.TryParseExact(Path.GetFileName(folder), "N", out _)
                    && Directory.GetCreationTimeUtc(folder) < DateTime.UtcNow.AddDays(-1))
                    RemoveTransferFolder(folder);
            }
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException) { }
    }

    private async Task CancelImportAsync(string cancelRequestId)
    {
        var importId = activeImportId;
        if (importId is null)
        {
            await DeliverAsync(new JsonObject { ["id"] = cancelRequestId, ["ok"] = true, ["result"] = new JsonObject { ["cancelled"] = false } });
            return;
        }
        activeImportId = null;
        pending.TryRemove(importId, out _);
        // Stop the backend first: it may still hold the private copy open.
        await backend.AbortAsync();
        if (transfers.TryRemove(importId, out var transfer)) RemoveTransferFolder(transfer.Folder);
        await DeliverAsync(new JsonObject { ["id"] = importId, ["ok"] = false, ["error"] = "Cancelled." });
        try
        {
            await backend.StartAsync(root!, CancellationToken.None);
            await DeliverAsync(new JsonObject { ["id"] = cancelRequestId, ["ok"] = true, ["result"] = new JsonObject { ["cancelled"] = true } });
        }
        catch (Exception error)
        {
            await DeliverAsync(new JsonObject { ["id"] = cancelRequestId, ["ok"] = false, ["error"] = SafeError(error) });
        }
    }

    private async Task DeliverAsync(JsonObject reply, string receiver = "copilotReceive")
    {
        if (Web.CoreWebView2 is null) return;
        await Web.CoreWebView2.ExecuteScriptAsync($"window.{receiver}?.({reply.ToJsonString()});");
    }

    private void BackendStopped()
    {
        foreach (var id in pending.Keys)
        {
            pending.TryRemove(id, out _);
            _ = DeliverAsync(new JsonObject { ["id"] = id, ["ok"] = false, ["error"] = "The meeting backend stopped. Reopen the app to retry." });
        }
    }

    private async void CloseAsync(object? sender, System.ComponentModel.CancelEventArgs args) => await backend.DisposeAsync();

    private static string SafeError(Exception error) => error is InvalidOperationException ? error.Message : "Could not complete the desktop request.";

    private static string? Text(JsonNode? node) => node is JsonValue value
        && value.TryGetValue<string>(out var text) ? text : null;

    private sealed record FileTransfer(string Folder, string TemporaryPath, string? ExportDestination);
}
