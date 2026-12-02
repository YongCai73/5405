"use strict";
// Browser host for Meeting Copilot (see desktop/web_host.py).
//
// The shared UI talks to window.webkit.messageHandlers.copilot on macOS and on
// Windows. This script provides that object in an ordinary browser: requests go
// to the local server, and its replies come back through one event stream and
// are handed to window.copilotReceive / window.copilotEvent exactly as the
// native hosts do. Picking an audio file and saving an export, which the native
// hosts do with system dialogs, use the browser's own file picker and download.
(() => {
  const tab = Array.from(crypto.getRandomValues(new Uint8Array(8)), (byte) => byte.toString(16).padStart(2, "0")).join("");
  const prefix = tab + ":";
  const audioTypes = ".wav,.mp3,.m4a,.mp4,.flac,.ogg,.webm,audio/*,video/*";

  const deliver = (receiver, message) => window[receiver]?.(message);
  const fail = (id, error) => deliver("copilotReceive", { id, ok: false, error });
  const cancelled = (id) => deliver("copilotReceive", { id, ok: true, result: { cancelled: true } });

  async function post(url, body, contentType) {
    let response;
    try {
      response = await fetch(url, {
        method: "POST", body, cache: "no-store", credentials: "same-origin",
        headers: { "Content-Type": contentType, "X-Meeting-Copilot": "1" },
      });
    } catch {
      throw new Error("Meeting Copilot is not running. Start the container and reload this page.");
    }
    if (response.ok) return;
    let message = "";
    try { message = (await response.json()).error; } catch { /* not JSON */ }
    throw new Error(message || "The local Meeting Copilot server refused the request.");
  }

  function download(url, fileName) {
    const link = document.createElement("a");
    link.href = url;
    link.download = fileName || "meeting-export.json";
    link.hidden = true;
    document.body.append(link);
    link.click();
    link.remove();
  }

  function pickFile() {
    return new Promise((resolve) => {
      const input = document.createElement("input");
      input.type = "file";
      input.accept = audioTypes;
      input.className = "web-host-file-input";
      let settled = false;
      const finish = (file) => {
        if (settled) return;
        settled = true;
        input.remove();
        resolve(file);
      };
      input.addEventListener("change", () => finish(input.files?.[0] || null));
      input.addEventListener("cancel", () => finish(null));
      document.body.append(input);
      input.click();
    });
  }

  // Asked after the file is chosen, as on macOS and Windows; only when speaker labels are on.
  function askSpeakerCount() {
    return new Promise((resolve) => {
      const dialog = document.createElement("dialog");
      dialog.className = "web-host-dialog";
      dialog.setAttribute("aria-labelledby", "web-host-speakers-title");
      const title = document.createElement("h2");
      title.id = "web-host-speakers-title";
      title.textContent = "How many people are in this meeting?";
      const note = document.createElement("p");
      note.textContent = "Speaker labels are Beta. Choosing the known participant count gives local clustering a better starting point.";
      const label = document.createElement("label");
      label.htmlFor = "web-host-speakers";
      label.textContent = "Participants";
      const select = document.createElement("select");
      select.id = "web-host-speakers";
      for (let count = 1; count <= 8; count += 1) {
        select.append(new Option(`${count} ${count === 1 ? "person" : "people"}`, String(count), false, count === 2));
      }
      const actions = document.createElement("div");
      actions.className = "dialog-actions";
      const cancel = document.createElement("button");
      cancel.type = "button";
      cancel.className = "button button-outline";
      cancel.textContent = "Cancel import";
      const proceed = document.createElement("button");
      proceed.type = "button";
      proceed.className = "button button-primary";
      proceed.textContent = "Continue";
      actions.append(cancel, proceed);
      dialog.append(title, note, label, select, actions);
      let result = null;
      cancel.addEventListener("click", () => dialog.close());
      proceed.addEventListener("click", () => { result = Number(select.value); dialog.close(); });
      dialog.addEventListener("close", () => { dialog.remove(); resolve(result); });
      document.body.append(dialog);
      dialog.showModal();
    });
  }

  async function importAudio(id, payload) {
    const file = await pickFile();
    if (!file) return cancelled(id);
    let speakerCount = null;
    if (payload?.speakerLabels === true) {
      speakerCount = await askSpeakerCount();
      if (speakerCount === null) return cancelled(id);
    }
    const query = new URLSearchParams({ id: prefix + id, meetingId: String(payload?.meetingId ?? ""), name: file.name });
    if (speakerCount !== null) query.set("speakerCount", String(speakerCount));
    // The reply and the transcript preview arrive on the event stream, as for any other request.
    await post("import?" + query, file, "application/octet-stream");
  }

  const events = new EventSource("events");
  events.addEventListener("message", (event) => {
    let data;
    try { data = JSON.parse(event.data); } catch { return; }
    const message = data?.message;
    if (typeof message?.id !== "string" || !message.id.startsWith(prefix)) return;  // Another tab's request.
    message.id = message.id.slice(prefix.length);
    if (data.receiver === "copilotEvent") return deliver("copilotEvent", message);
    if (data.receiver !== "copilotReceive") return;
    if (message.ok && typeof message.result?.download === "string") {
      download(message.result.download, message.result.fileName);
    }
    deliver("copilotReceive", message);
  });

  window.webkit ??= {};
  window.webkit.messageHandlers ??= {};
  window.webkit.messageHandlers.copilot = {
    postMessage(message) {
      const id = String(message?.id ?? "");
      const work = message?.action === "importAudio"
        ? importAudio(id, message.payload)
        : post("request", JSON.stringify({ id: prefix + id, action: message?.action, payload: message?.payload ?? {} }),
          "application/json");
      work.catch((error) => fail(id, error.message));
    },
  };
})();
