import AppKit
import AVFoundation
import Foundation
import UniformTypeIdentifiers
import WebKit

final class BackendProcess {
    private var process: Process?
    private var input: Pipe?
    private var output: Pipe?
    private var diagnostics: Pipe?
    private let readerQueue = DispatchQueue(label: "com.meetingcopilot.desktop.backend")
    private var buffered = Data()
    private var pending = Set<String>()
    private var ready = false
    private var closing = false
    var onReply: (([String: Any]) -> Void)?
    var onExit: (() -> Void)?

    func start(backendRoot: URL) throws {
        guard process?.isRunning != true else { return }
        let python = backendRoot.appendingPathComponent(".venv/bin/python")
        let script = backendRoot.appendingPathComponent("desktop/bridge.py")
        guard FileManager.default.isExecutableFile(atPath: python.path),
              FileManager.default.isReadableFile(atPath: script.path) else {
            throw CocoaError(.fileNoSuchFile)
        }
        let override = ProcessInfo.processInfo.environment["MEETING_COPILOT_DESKTOP_DATA_DIR"]
        let support = try FileManager.default.url(for: .applicationSupportDirectory, in: .userDomainMask,
                                                  appropriateFor: nil, create: true)
        let dataRoot = override.flatMap { $0.hasPrefix("/") ? $0 : nil }
            ?? support.appendingPathComponent("Meeting Copilot/Workspace").path
        var environment = ProcessInfo.processInfo.environment
        var arguments = ["-u", script.path, "--data-dir", dataRoot]
        if let config = environment["MEETING_COPILOT_DESKTOP_CONFIG"], config.hasPrefix("/") {
            arguments += ["--config", config]
        }
        let nextProcess = Process()
        let nextInput = Pipe()
        let nextOutput = Pipe()
        let nextDiagnostics = Pipe()
        nextProcess.executableURL = python
        nextProcess.arguments = arguments
        nextProcess.currentDirectoryURL = backendRoot
        environment["PYTHONPATH"] = backendRoot.appendingPathComponent("src").path
        environment.removeValue(forKey: "PYTHONHOME")
        nextProcess.environment = environment
        nextProcess.standardInput = nextInput
        nextProcess.standardOutput = nextOutput
        nextProcess.standardError = nextDiagnostics
        nextDiagnostics.fileHandleForReading.readabilityHandler = { handle in
            if handle.availableData.isEmpty { handle.readabilityHandler = nil }
        }
        nextOutput.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            if data.isEmpty {
                handle.readabilityHandler = nil
                return
            }
            self?.readerQueue.async { [weak self] in self?.receive(data) }
        }
        nextProcess.terminationHandler = { [weak self] _ in
            DispatchQueue.main.async { self?.didExit() }
        }
        process = nextProcess
        input = nextInput
        output = nextOutput
        diagnostics = nextDiagnostics
        closing = false
        try nextProcess.run()
        ready = true
    }

    func send(id: String, action: String, payload: [String: Any]) {
        guard ready && !closing else {
            fail(id: id, message: "The meeting backend is unavailable. Reopen the app to retry.")
            return
        }
        do {
            let request: [String: Any] = ["id": id, "action": action, "payload": payload]
            var bytes = try JSONSerialization.data(withJSONObject: request)
            bytes.append(10)
            pending.insert(id)
            try input?.fileHandleForWriting.write(contentsOf: bytes)
        } catch {
            pending.remove(id)
            fail(id: id, message: "Could not send the request to the meeting backend.")
        }
    }

    func close() -> Bool {
        guard ready, process?.isRunning == true else { return false }
        if !closing {
            closing = true
            try? input?.fileHandleForWriting.close()
            DispatchQueue.main.asyncAfter(deadline: .now() + 20) { [weak self] in
                guard let self, self.process?.isRunning == true else { return }
                self.process?.terminate()
            }
        }
        return true
    }

    func cancelPending(id: String) {
        pending.remove(id)
    }

    func abort() -> Bool {
        guard ready, process?.isRunning == true else { return false }
        closing = true
        process?.terminate()
        return true
    }

    private func receive(_ data: Data) {
        buffered.append(data)
        while let newline = buffered.firstIndex(of: 10) {
            let line = buffered.prefix(upTo: newline)
            buffered.removeSubrange(...newline)
            guard let reply = try? JSONSerialization.jsonObject(with: line) as? [String: Any],
                  let id = reply["id"] as? String else { continue }
            DispatchQueue.main.async { [weak self] in
                guard let self, self.pending.remove(id) != nil else { return }
                self.onReply?(reply)
            }
        }
    }

    private func didExit() {
        ready = false
        for id in pending { fail(id: id, message: "The meeting backend stopped. Reopen the app to retry.") }
        pending.removeAll()
        process = nil
        input = nil
        output = nil
        diagnostics = nil
        onExit?()
    }

    private func fail(id: String, message: String) {
        onReply?(["id": id, "ok": false, "error": message])
    }
}

final class DesktopApp: NSObject, NSApplicationDelegate, WKScriptMessageHandler, WKNavigationDelegate {
    private let backend = BackendProcess()
    private var window: NSWindow!
    private var web: WKWebView!
    private var indexURL: URL!
    private var backendRoot: URL?
    private var waitingForBackend = false
    private var restartAfterCancelledImport = false
    private let transferQueue = DispatchQueue(label: "com.meetingcopilot.desktop.transfer")
    private var transfers: [String: FileTransfer] = [:]
    private var activeImportId: String?
    private let actions = Set([
        "bootstrap", "meeting", "demo", "create", "renameMeeting", "pinMeeting", "trashMeeting", "restoreMeeting", "deleteMeeting", "createGroup", "renameGroup", "deleteGroup", "assignMeetingGroup", "ask", "summary", "export", "importAudio", "cancelImport",
        "devices", "startRecording", "stopRecording", "beginQuestion", "resumeQuestion", "questionHistory", "correctTranscript",
        "skills", "feedback", "preferences", "suggest", "settings", "saveModelSettings", "downloadSpeakerLabels", "testModel", "deleteApiKey", "usage",
    ])

    func applicationDidFinishLaunching(_ notification: Notification) {
        guard let ui = Bundle.main.resourceURL?.appendingPathComponent("ui", isDirectory: true),
              let locator = Bundle.main.url(forResource: "backend-root", withExtension: "txt"),
              let location = try? String(contentsOf: locator, encoding: .utf8) else {
            showLaunchError("The app bundle is missing resources. Rebuild it from the desktop folder.")
            return
        }

        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        configuration.userContentController.add(self, name: "copilot")
        web = WKWebView(frame: .zero, configuration: configuration)
        web.navigationDelegate = self
        indexURL = ui.appendingPathComponent("index.html").standardizedFileURL

        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1280, height: 820),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        window.title = "Meeting Copilot"
        window.contentMinSize = NSSize(width: 980, height: 650)
        window.contentView = web
        window.center()
        installMenu()

        backend.onReply = { [weak self] reply in self?.reply(reply) }
        backend.onExit = { [weak self] in
            guard let self else { return }
            if self.restartAfterCancelledImport, let root = self.backendRoot {
                self.restartAfterCancelledImport = false
                do {
                    try self.backend.start(backendRoot: root)
                } catch {
                    self.showLaunchError("The local backend could not restart after cancelling the import. Reopen the app to retry.")
                }
                return
            }
            guard self.waitingForBackend else { return }
            NSApp.reply(toApplicationShouldTerminate: true)
        }
        do {
            backendRoot = URL(fileURLWithPath: location.trimmingCharacters(in: .newlines), isDirectory: true)
            try backend.start(backendRoot: backendRoot!)
        } catch {
            showLaunchError("The local Python backend could not start. Check the project's virtual environment and rebuild the app.")
            return
        }

        web.loadFileURL(indexURL, allowingReadAccessTo: ui)
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        waitingForBackend = backend.close()
        return waitingForBackend ? .terminateLater : .terminateNow
    }

    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        let allowed = navigationAction.request.url?.standardizedFileURL == indexURL
            && navigationAction.targetFrame?.isMainFrame == true
        decisionHandler(allowed ? .allow : .cancel)
    }

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.name == "copilot", message.frameInfo.isMainFrame,
              message.frameInfo.request.url?.standardizedFileURL == indexURL,
              let request = message.body as? [String: Any],
              let id = request["id"] as? String, !id.isEmpty, id.count <= 80,
              let action = request["action"] as? String, actions.contains(action),
              let payload = request["payload"] as? [String: Any] else { return }

        switch action {
        case "cancelImport":
            cancelImport(cancelRequestId: id)
        case "startRecording":
            if AVCaptureDevice.authorizationStatus(for: .audio) == .authorized {
                backend.send(id: id, action: action, payload: payload)
            } else {
                AVCaptureDevice.requestAccess(for: .audio) { [weak self] allowed in
                    DispatchQueue.main.async {
                        if allowed {
                            self?.backend.send(id: id, action: action, payload: payload)
                        } else {
                            self?.reply(["id": id, "ok": false,
                                         "error": "Allow Meeting Copilot to use the microphone in System Settings › Privacy & Security › Microphone."])
                        }
                    }
                }
            }
        case "importAudio":
            let picker = NSOpenPanel()
            picker.title = "Import meeting audio"
            picker.allowedContentTypes = [.audio, .movie]
            picker.allowsMultipleSelection = false
            picker.beginSheetModal(for: window) { [weak self] response in
                self?.handleImportedFileSelection(picker.url, response: response, id: id, payload: payload)
            }
        case "export":
            let picker = NSSavePanel()
            picker.title = "Export meeting"
            picker.allowedContentTypes = [.json]
            picker.nameFieldStringValue = "meeting-export.json"
            picker.beginSheetModal(for: window) { [weak self] response in
                self?.sendPickedFile(picker.url, response: response, id: id, action: action, payload: payload, speakerCount: nil)
            }
        default:
            backend.send(id: id, action: action, payload: payload)
        }
    }

    private func handleImportedFileSelection(_ url: URL?, response: NSApplication.ModalResponse,
                                             id: String, payload: [String: Any]) {
        guard response == .OK, let url else {
            reply(["id": id, "ok": true, "result": ["cancelled": true]])
            return
        }
        guard payload["speakerLabels"] as? Bool == true else {
            sendPickedFile(url, response: response, id: id, action: "importAudio", payload: payload, speakerCount: nil)
            return
        }

        let alert = NSAlert()
        alert.messageText = "How many people are in this meeting?"
        alert.informativeText = "Speaker labels are Beta. Choosing the known participant count gives local clustering a better starting point."
        alert.alertStyle = .informational
        let picker = NSPopUpButton(frame: NSRect(x: 0, y: 0, width: 260, height: 28), pullsDown: false)
        for count in 1...8 {
            picker.addItem(withTitle: "\(count) \(count == 1 ? "person" : "people")")
        }
        picker.selectItem(at: 1)
        alert.accessoryView = picker
        alert.addButton(withTitle: "Continue")
        alert.addButton(withTitle: "Cancel import")
        alert.beginSheetModal(for: window) { [weak self] result in
            guard result == .alertFirstButtonReturn else {
                self?.reply(["id": id, "ok": true, "result": ["cancelled": true]])
                return
            }
            self?.sendPickedFile(url, response: response, id: id, action: "importAudio", payload: payload,
                                 speakerCount: picker.indexOfSelectedItem + 1)
        }
    }

    private func sendPickedFile(_ url: URL?, response: NSApplication.ModalResponse, id: String,
                                action: String, payload: [String: Any], speakerCount: Int?) {
        guard response == .OK, let url else {
            reply(["id": id, "ok": true, "result": ["cancelled": true]])
            return
        }
        let meeting = payload["meetingId"] as? String ?? ""
        transferQueue.async { [weak self] in
            do {
                let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
                try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: false,
                                                        attributes: [.posixPermissions: 0o700])
                let temporary = folder.appendingPathComponent(action == "importAudio" ? url.lastPathComponent : "meeting.json")
                do {
                    if action == "importAudio" { try FileManager.default.copyItem(at: url, to: temporary) }
                } catch {
                    try? FileManager.default.removeItem(at: folder)
                    throw error
                }
                let transfer = FileTransfer(temporary: temporary, destination: action == "export" ? url : nil)
                DispatchQueue.main.async { [weak self] in
                    guard let self else { return }
                    self.transfers[id] = transfer
                    var backendPayload: [String: Any] = ["meetingId": meeting, "path": temporary.path]
                    if let speakerCount { backendPayload["speakerCount"] = speakerCount }
                    if action == "importAudio" { self.activeImportId = id }
                    self.backend.send(id: id, action: action, payload: backendPayload)
                }
            } catch {
                DispatchQueue.main.async { [weak self] in
                    self?.reply(["id": id, "ok": false, "error": "Could not open the selected file."])
                }
            }
        }
    }

    private func cancelImport(cancelRequestId: String) {
        guard let importId = activeImportId else {
            reply(["id": cancelRequestId, "ok": true, "result": ["cancelled": false]])
            return
        }
        activeImportId = nil
        backend.cancelPending(id: importId)
        if let transfer = transfers.removeValue(forKey: importId) {
            transferQueue.async {
                try? FileManager.default.removeItem(at: transfer.temporary.deletingLastPathComponent())
            }
        }
        restartAfterCancelledImport = backend.abort()
        deliver(["id": importId, "ok": true, "result": ["cancelled": true]])
        reply(["id": cancelRequestId, "ok": true, "result": ["cancelled": true]])
    }

    private struct FileTransfer {
        let temporary: URL
        let destination: URL?
    }

    private func reply(_ message: [String: Any]) {
        if message["id"] as? String == activeImportId { activeImportId = nil }
        guard let id = message["id"] as? String, let transfer = transfers.removeValue(forKey: id) else {
            deliver(message)
            return
        }
        transferQueue.async { [weak self] in
            var result = message
            if let destination = transfer.destination, message["ok"] as? Bool == true {
                do {
                    let contents = try Data(contentsOf: transfer.temporary)
                    try contents.write(to: destination, options: .atomic)
                    result["result"] = ["path": destination.path]
                } catch {
                    result = ["id": id, "ok": false, "error": "Could not save the export to the selected folder."]
                }
            }
            try? FileManager.default.removeItem(at: transfer.temporary.deletingLastPathComponent())
            let reply = result
            DispatchQueue.main.async { [weak self] in self?.deliver(reply) }
        }
    }

    private func deliver(_ message: [String: Any]) {
        web.callAsyncJavaScript("window.copilotReceive(message)", arguments: ["message": message],
                                in: nil, in: .page, completionHandler: nil)
    }

    private func showLaunchError(_ message: String) {
        NSApp.activate(ignoringOtherApps: true)
        let alert = NSAlert()
        alert.alertStyle = .critical
        alert.messageText = "Meeting Copilot couldn't open"
        alert.informativeText = message
        alert.runModal()
        NSApp.terminate(nil)
    }

    private func installMenu() {
        let mainMenu = NSMenu()
        let appItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "About Meeting Copilot", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Quit Meeting Copilot", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu
        mainMenu.addItem(appItem)
        let editItem = NSMenuItem()
        let editMenu = NSMenu(title: "Edit")
        for (name, selector, shortcut) in [("Undo", "undo:", "z"), ("Cut", "cut:", "x"),
                                            ("Copy", "copy:", "c"), ("Paste", "paste:", "v"),
                                            ("Select All", "selectAll:", "a")] {
            editMenu.addItem(withTitle: name, action: Selector(selector), keyEquivalent: shortcut)
        }
        editItem.submenu = editMenu
        mainMenu.addItem(editItem)
        NSApp.mainMenu = mainMenu
    }
}

let app = NSApplication.shared
let delegate = DesktopApp()
app.setActivationPolicy(.regular)
app.delegate = delegate
app.run()
