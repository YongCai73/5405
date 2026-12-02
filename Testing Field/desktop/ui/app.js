"use strict";

const byId = (id) => document.getElementById(id);
const pending = new Map();
let nextRequest = 0;

window.copilotReceive = (reply) => {
  const request = pending.get(reply.id);
  if (!request) return;
  pending.delete(reply.id);
  if (reply.ok) request.resolve(reply.result);
  else request.reject(new Error(reply.error || "Something went wrong. Please try again."));
};

// A host that supports it sends interim events for a request that is still running.
window.copilotEvent = (message) => {
  const request = pending.get(message?.id);
  if (!request?.onEvent) return;
  try {
    request.onEvent(message);
  } catch {
    // A display problem with one event must not break the request it belongs to.
  }
};

function bridge(action, payload = {}, onEvent = null) {
  return new Promise((resolve, reject) => {
    const handler = window.webkit?.messageHandlers?.copilot;
    if (!handler) {
      reject(new Error("Open Meeting Copilot to connect to the local workspace."));
      return;
    }
    const id = String(++nextRequest);
    pending.set(id, { resolve, reject, onEvent });
    try {
      handler.postMessage({ id, action, payload });
    } catch (error) {
      pending.delete(id);
      reject(error);
    }
  });
}

const state = {
  meetings: [],
  groups: [],
  trashedMeetings: [],
  meeting: null,
  selectedId: null,
  meetingSort: "recent",
  managedMeetingId: null,
  managedGroupId: null,
  loading: true,
  busy: null,
  selection: 0,
  tab: "transcript",
  query: "",
  conversations: new Map(),
  questionSubmissions: new Set(),
  highlighted: null,
  recordingId: null,
  recordingErrors: new Map(),
  recordingStatuses: new Map(),
  endingMeetings: new Set(),
  summaryRequests: new Map(),
  initialError: null,
  skills: [],
  skill: "auto",
  feedbackTurn: null,
  settings: null,
  // Rows of a running audio import, shown before the transcript is stored.
  importPreview: null,
};

const PANE_STORAGE_KEY = "meeting-copilot.pane-widths.v1";
const PANE_MIN_SIDEBAR = 160;
const PANE_MIN_ASSISTANT = 250;
const PANE_MIN_MAIN = 360;
const PANE_GUTTERS = 16;
let paneDrag = null;

// Used until the backend's skill list arrives, and if an older backend has none.
const fallbackSkills = [
  { name: "auto", label: "Auto" },
  { name: "catch_up", label: "Catch up" },
  { name: "trace_decision", label: "Trace decision" },
  { name: "compare_options", label: "Compare options" },
  { name: "direct", label: "Direct" },
];
// Shown beside the skill so it is clear at a glance where an answer came from.
const groundingLabels = { meeting_and_model: "meeting + model knowledge", model_only: "model knowledge, not from the meeting" };
const routeLabels = { manual: "chosen", matched: "auto", continued: "session continues", ambiguous: "auto, no clear match", not_applicable: "auto, no match" };

const prompts = [
  { question: "Catch me up on the discussion.", label: "Catch me up", skill: "catch_up" },
  { question: "Why did we choose SQLite?", label: "Why did we choose SQLite?", skill: "trace_decision" },
  { question: "Compare SQLite and Kafka deployment.", label: "Compare SQLite and Kafka", skill: "compare_options" },
];
const localPrompts = [
  prompts[0],
  { question: "What did we decide?", label: "Find a decision", skill: "trace_decision" },
  { question: "What options did we compare?", label: "Compare options", skill: "compare_options" },
];
const minuteSections = [
  ["overview", "Overview", "No overview available."],
  ["topics", "Topics", "No topics identified."],
  ["decisions", "Decisions", "No decisions recorded."],
  ["actionItems", "Action items", "No action items recorded."],
  ["openQuestions", "Open questions", "No open questions recorded."],
];

let toastTimer;
function toast(message, error = false) {
  const view = byId("toast");
  byId("toast-text").textContent = message;
  view.classList.toggle("error", error);
  view.hidden = false;
  window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => { view.hidden = true; }, error ? 9000 : 4500);
}

function make(tag, className, value) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (value !== undefined) el.textContent = value;
  return el;
}

function defaultPaneWidths() {
  return window.innerWidth <= 1100 ? { sidebar: 185, assistant: 292 } : { sidebar: 220, assistant: 330 };
}

function storedPaneWidths() {
  try {
    const parsed = JSON.parse(window.localStorage.getItem(PANE_STORAGE_KEY));
    return Number.isFinite(parsed?.sidebar) && Number.isFinite(parsed?.assistant) ? parsed : null;
  } catch {
    return null;
  }
}

function savePaneWidths(widths) {
  try { window.localStorage.setItem(PANE_STORAGE_KEY, JSON.stringify(widths)); } catch { /* Local layout remains usable. */ }
}

function applyPaneWidths(widths, save = false) {
  const workspace = byId("workspace");
  if (!workspace?.style || !workspace.getBoundingClientRect) return;
  const width = workspace.getBoundingClientRect().width;
  let sidebar = Number(widths.sidebar);
  let assistant = Number(widths.assistant);
  if (!Number.isFinite(sidebar) || !Number.isFinite(assistant)) ({ sidebar, assistant } = defaultPaneWidths());
  sidebar = Math.max(PANE_MIN_SIDEBAR, Math.min(sidebar, Math.max(PANE_MIN_SIDEBAR, width - assistant - PANE_MIN_MAIN - PANE_GUTTERS)));
  assistant = Math.max(PANE_MIN_ASSISTANT, Math.min(assistant, Math.max(PANE_MIN_ASSISTANT, width - sidebar - PANE_MIN_MAIN - PANE_GUTTERS)));
  const next = { sidebar: Math.round(sidebar), assistant: Math.round(assistant) };
  workspace.style.setProperty("--sidebar-width", next.sidebar + "px");
  workspace.style.setProperty("--assistant-width", next.assistant + "px");
  byId("sidebar-resizer").setAttribute("aria-valuenow", String(next.sidebar));
  byId("assistant-resizer").setAttribute("aria-valuenow", String(next.assistant));
  if (save) savePaneWidths(next);
  return next;
}

function resizeFromPointer(event) {
  if (!paneDrag) return;
  const workspace = byId("workspace");
  const bounds = workspace.getBoundingClientRect();
  const current = paneDrag.widths;
  const widths = paneDrag.kind === "sidebar"
    ? { ...current, sidebar: event.clientX - bounds.left }
    : { ...current, assistant: bounds.right - event.clientX };
  paneDrag.widths = applyPaneWidths(widths) || current;
}

function finishPaneResize() {
  if (!paneDrag) return;
  savePaneWidths(paneDrag.widths);
  paneDrag.handle.classList.remove("dragging");
  document.body.classList.remove("resizing-panes");
  paneDrag = null;
}

function initialisePaneResizers() {
  const workspace = byId("workspace");
  if (!workspace?.style || !window.addEventListener) return;
  const initial = applyPaneWidths(storedPaneWidths() || defaultPaneWidths());
  for (const [id, kind] of [["sidebar-resizer", "sidebar"], ["assistant-resizer", "assistant"]]) {
    const handle = byId(id);
    handle.addEventListener("pointerdown", (event) => {
      if (event.button !== 0) return;
      paneDrag = { kind, handle, widths: initial || defaultPaneWidths() };
      handle.classList.add("dragging");
      document.body.classList.add("resizing-panes");
      handle.setPointerCapture?.(event.pointerId);
      event.preventDefault();
    });
    handle.addEventListener("keydown", (event) => {
      if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
      event.preventDefault();
      const direction = event.key === "ArrowLeft" ? -1 : 1;
      const current = storedPaneWidths() || defaultPaneWidths();
      const step = event.shiftKey ? 40 : 12;
      const next = kind === "sidebar"
        ? { ...current, sidebar: current.sidebar + direction * step }
        : { ...current, assistant: current.assistant - direction * step };
      applyPaneWidths(next, true);
    });
  }
  document.addEventListener("pointermove", resizeFromPointer);
  document.addEventListener("pointerup", finishPaneResize);
  window.addEventListener("resize", () => { applyPaneWidths(storedPaneWidths() || defaultPaneWidths()); });
}

function duration(milliseconds) {
  const seconds = Math.max(0, Math.floor(Number(milliseconds) / 1000) || 0);
  const mins = Math.floor(seconds / 60);
  const secs = String(seconds % 60).padStart(2, "0");
  return mins < 60
    ? String(mins).padStart(2, "0") + ":" + secs
    : Math.floor(mins / 60) + ":" + String(mins % 60).padStart(2, "0") + ":" + secs;
}

function titleFor(meeting) {
  if (!meeting) return "Meetings";
  return meeting.mode === "sample" ? meeting.title.replace(/\s*\(SIMULATED REPLAY\)\s*$/, "") : meeting.title;
}

function updateRecording(detail) {
  const wasRecording = state.recordingId === detail.id;
  const previous = state.recordingStatuses.get(detail.id);
  if (detail.recording) {
    state.recordingId = detail.id;
    state.recordingErrors.delete(detail.id);
    if (detail.recordingStatus) {
      const status = { ...detail.recordingStatus };
      state.recordingStatuses.set(detail.id, status);
      if (previous?.stalled === true && status.stalled === false) toast("Microphone audio resumed.");
    } else state.recordingStatuses.delete(detail.id);
  } else if (state.recordingId === detail.id) {
    state.recordingId = null;
  }
  if (!detail.recording) state.recordingStatuses.delete(detail.id);
  if (detail.recordingError && state.recordingErrors.get(detail.id) !== detail.recordingError) {
    state.recordingErrors.set(detail.id, detail.recordingError);
    toast(detail.recordingError, true);
  }
  return wasRecording !== Boolean(detail.recording)
    || JSON.stringify(previous) !== JSON.stringify(state.recordingStatuses.get(detail.id));
}

function applyCollection(result) {
  state.meetings = result.meetings || [];
  state.groups = result.groups || [];
  state.trashedMeetings = result.trashedMeetings || [];
  state.meeting = result.meeting || null;
  state.selectedId = state.meeting?.id || null;
  state.loading = false;
  state.initialError = null;
  if (state.meeting) updateRecording(state.meeting);
  resetContent();
  render();
  if (state.meeting) void refreshQuestions(state.meeting.id);
}

function resetContent() {
  state.tab = "transcript";
  state.query = "";
  state.highlighted = null;
  byId("transcript-search").value = "";
  byId("transcript-scroll").scrollTop = 0;
  byId("summary-scroll").scrollTop = 0;
  byId("question").value = "";
  clearSourceDialog();
}

function showEmpty(node, heading, message) {
  node.replaceChildren(make("h3", "", heading), make("p", "", message));
  node.hidden = false;
}

function renderMeetings() {
  const list = byId("meeting-list");
  const scroll = list.scrollTop;
  const focused = document.activeElement?.dataset?.meetingId;
  const fragment = document.createDocumentFragment();
  const meetings = [...state.meetings].sort((a, b) => {
    if (Boolean(a.pinned) !== Boolean(b.pinned)) return Number(Boolean(b.pinned)) - Number(Boolean(a.pinned));
    return state.meetingSort === "title" ? titleFor(a).localeCompare(titleFor(b), undefined, { sensitivity: "base" }) : 0;
  });
  const appendMeeting = (meeting, target) => {
    const row = make("div", "meeting-row");
    const item = make("button", "meeting-item");
    item.type = "button";
    item.dataset.meetingId = meeting.id;
    item.setAttribute("aria-current", String(meeting.id === state.selectedId));
    item.title = titleFor(meeting);
    const icon = make("span", "meeting-icon");
    icon.setAttribute("aria-hidden", "true");
    icon.append(make("span", "icon icon-note"));
    const info = make("span", "meeting-item-info");
    const status = state.recordingId === meeting.id
      ? (state.recordingStatuses.get(meeting.id)?.stalled ? "Waiting for audio" : "Recording")
      : (meeting.mode === "sample" ? "Sample meeting" : "Local meeting");
    const secondary = meeting.pinned ? "Pinned · " + status : status;
    info.append(make("span", "meeting-item-name", titleFor(meeting)), make("span", "meeting-item-type", secondary));
    item.append(icon, info);
    row.append(item);
    if (meeting.mode !== "sample") {
      const manage = make("button", "meeting-more", "⋯");
      manage.type = "button";
      manage.dataset.meetingManage = meeting.id;
      manage.setAttribute("aria-label", "Manage " + titleFor(meeting));
      manage.title = "Manage meeting";
      row.append(manage);
    }
    target.append(row);
  };
  const appendGroup = (group, rows, ungrouped = false) => {
    const section = make("section", "meeting-group");
    const heading = make("div", "meeting-group-heading");
    heading.append(make("h3", "", ungrouped ? "Ungrouped" : group.title));
    if (!ungrouped) {
      const manage = make("button", "group-more", "⋯");
      manage.type = "button";
      manage.dataset.groupManage = group.id;
      manage.setAttribute("aria-label", "Manage group " + group.title);
      manage.title = "Manage group";
      heading.append(manage);
    }
    section.append(heading);
    if (rows.length) rows.forEach((meeting) => appendMeeting(meeting, section));
    else if (!ungrouped) section.append(make("p", "group-empty", "No meetings yet"));
    fragment.append(section);
  };
  const knownGroups = new Set(state.groups.map((group) => group.id));
  for (const group of state.groups) appendGroup(group, meetings.filter((meeting) => meeting.groupId === group.id));
  const ungrouped = meetings.filter((meeting) => !meeting.groupId || !knownGroups.has(meeting.groupId));
  if (ungrouped.length || !state.groups.length) appendGroup(null, ungrouped, true);
  list.replaceChildren(fragment);
  list.scrollTop = scroll;
  if (focused) {
    Array.from(list.querySelectorAll("button[data-meeting-id]")).find((item) => item.dataset.meetingId === focused)?.focus({ preventScroll: true });
  }
  byId("meeting-count").textContent = state.meetings.length || "";
  byId("meeting-sort").value = state.meetingSort;
}

function importLabel() {
  const preview = state.importPreview;
  if (preview?.stage === "speakers") return " Labelling speakers…";
  return preview?.progress ? " Importing… " + Math.round(preview.progress * 100) + "%" : " Importing…";
}

function previewSegments() {
  const preview = state.importPreview;
  return preview && preview.meetingId === state.meeting?.id ? preview.segments : [];
}

function renderControls() {
  const meeting = state.meeting;
  const recording = meeting && state.recordingId === meeting.id;
  const busy = state.busy !== null;
  byId("new-meeting").disabled = busy || state.loading;
  byId("new-group").disabled = busy || state.loading;
  byId("record-button").disabled = !meeting || meeting.mode === "sample" || busy || (state.recordingId !== null && !recording);
  byId("record-button").title = meeting?.mode === "sample" ? "Create a meeting to record audio" : "";
  byId("record-button").classList.toggle("is-recording", Boolean(recording));
  byId("record-label").textContent = state.busy === "record" ? "Starting…" : state.busy === "stop" ? "Stopping…" : recording ? "Stop recording" : "Record";
  byId("record-low-latency").disabled = busy || state.recordingId !== null;
  byId("import-button").disabled = !meeting || meeting.mode === "sample" || busy || state.recordingId !== null;
  byId("import-button").title = meeting?.mode === "sample" ? "Create a meeting to import audio" : "";
  byId("import-button").lastChild.textContent = state.busy === "import" ? importLabel() : " Import audio";
  byId("cancel-import-button").hidden = state.busy !== "import";
  byId("cancel-import-button").disabled = false;
  byId("export-button").disabled = !meeting || busy;
  const summaryRequest = state.summaryRequests.get(meeting?.id);
  const generate = byId("generate-summary");
  generate.hidden = !recording && Boolean(meeting?.minutes) && !summaryRequest;
  generate.disabled = !meeting?.segments?.length || busy || Boolean(summaryRequest?.pending);
  generate.lastChild.textContent = summaryRequest?.pending ? " Generating…" : summaryRequest?.error ? " Retry" : " Generate summary";
  byId("transcript-search").disabled = !meeting?.segments?.length;
  updateComposer();
}

function renderHeader() {
  const meeting = state.meeting;
  const segments = meeting?.segments || [];
  byId("meeting-title").textContent = state.loading ? "Loading meetings…" : meeting ? titleFor(meeting) : "Your meetings";
  byId("meeting-context").textContent = meeting?.mode === "sample" ? "Sample meeting" : "Local workspace";
  byId("sample-label").hidden = meeting?.mode !== "sample";
  let meta = "Create a meeting or open the sample to get started.";
  if (state.initialError) meta = state.initialError;
  if (meeting) {
    const count = segments.length;
    const segmentLabel = count + (count === 1 ? " transcript segment" : " transcript segments");
    const detail = count ? duration(segments[segments.length - 1].endMs) + " · " + segmentLabel : "No transcript yet";
    const waiting = state.recordingStatuses.get(meeting.id)?.stalled;
    meta = (state.recordingId === meeting.id ? (waiting ? "Waiting for microphone audio · " : "Recording · ") : "") + detail;
  }
  byId("meeting-meta").textContent = state.loading ? "" : meta;
  renderRecordingStatus();
}

function renderRecordingStatus() {
  const recording = state.meeting && state.recordingId === state.meeting.id;
  const status = recording ? state.recordingStatuses.get(state.meeting.id) : null;
  const settings = byId("recording-settings");
  settings.hidden = !status;
  if (status) {
    const parts = [status.preset === "low-latency" ? "Low latency" : "Standard"];
    if (Number.isFinite(status.asrThreads)) parts.push(status.asrThreads + " threads");
    if (Number.isFinite(status.pauseMs)) parts.push(status.pauseMs + " ms pauses");
    const label = parts.join(" · ");
    if (settings.textContent !== label) settings.textContent = label;
    settings.title = "preset: " + (status.preset || "default");
  } else {
    settings.textContent = "";
    settings.title = "";
  }
  byId("recording-warning").hidden = !status?.stalled;
}

function renderTabs() {
  for (const name of ["transcript", "summary"]) {
    const active = state.tab === name;
    const tab = byId(name + "-tab");
    tab.classList.toggle("active", active);
    tab.setAttribute("aria-selected", String(active));
    tab.tabIndex = active ? 0 : -1;
    byId(name + "-panel").hidden = !active;
  }
}

function appendMatched(text, target) {
  const search = state.query.toLocaleLowerCase();
  const folded = text.toLocaleLowerCase();
  if (!search) {
    target.textContent = text;
    return;
  }
  // Preserve character positions for Unicode case mappings that change string length.
  if (folded.length !== text.length) {
    target.textContent = text;
    return;
  }
  let cursor = 0;
  let index = folded.indexOf(search);
  while (index !== -1) {
    target.append(document.createTextNode(text.slice(cursor, index)), make("mark", "", text.slice(index, index + search.length)));
    cursor = index + search.length;
    index = folded.indexOf(search, cursor);
  }
  target.append(document.createTextNode(text.slice(cursor)));
}

function renderTranscript() {
  const list = byId("transcript-list");
  const empty = byId("transcript-empty");
  const scroll = byId("transcript-scroll");
  const position = scroll.scrollTop;
  const segments = (state.meeting?.segments || []).concat(previewSegments());
  const query = state.query.toLocaleLowerCase();
  const visible = query ? segments.filter((item) => String(item.text).toLocaleLowerCase().includes(query)) : segments;
  const rows = document.createDocumentFragment();
  for (const segment of visible) {
    const id = String(segment.id);
    const row = make("li", segment.preview ? "transcript-row transcript-row-preview" : "transcript-row");
    row.id = "segment-" + id;
    row.dataset.sourceId = id;
    row.classList.toggle("highlighted", id === state.highlighted);
    const timestamp = make("time", "transcript-time", duration(segment.startMs));
    const meta = make("div", "transcript-meta");
    meta.append(timestamp);
    if (segment.speaker) meta.append(make("span", "transcript-speaker", String(segment.speaker)));
    const body = make("p", "transcript-text");
    appendMatched(String(segment.text), body);
    const edit = make("button", "transcript-edit", "Edit");
    edit.type = "button";
    edit.disabled = Boolean(state.meeting?.recording) || state.busy !== null;
    edit.setAttribute("aria-label", "Correct transcript at " + duration(segment.startMs));
    edit.addEventListener("click", () => openTranscriptEdit(segment));
    // A preview row is not stored yet, so there is nothing to correct.
    if (segment.preview) row.append(meta, body);
    else row.append(meta, body, edit);
    rows.append(row);
  }
  list.replaceChildren(rows);
  byId("transcript-count").textContent = query ? visible.length + " of " + segments.length + " segments" : "";
  if (visible.length) empty.hidden = true;
  else if (state.loading) showEmpty(empty, "Loading transcript…", "");
  else if (query) showEmpty(empty, "No matching segments", "Try a different search.");
  else if (state.meeting) {
    if (state.busy === "import") showEmpty(empty, "Transcribing audio locally — no API key required.", "The first transcription may download a speech model.");
    else if (state.recordingId === state.meeting.id) {
      if (state.recordingStatuses.get(state.meeting.id)?.stalled) showEmpty(empty, "Waiting for microphone audio", "Check your microphone connection. You can stop recording or wait for audio to return.");
      else showEmpty(empty, "Listening for speech…", "Transcript segments appear here as they’re ready.");
    }
    else showEmpty(empty, "No transcript yet", "Record this meeting or import an audio file to get started.");
  } else showEmpty(empty, "No meeting selected", "Open a meeting to view its transcript.");
  scroll.scrollTop = position;
}

function openTranscriptEdit(segment) {
  if (!state.meeting || state.meeting.recording || state.busy) return;
  const dialog = byId("transcript-edit-dialog");
  dialog.dataset.meetingId = state.meeting.id;
  dialog.dataset.segmentId = String(segment.id);
  byId("transcript-edit-time").textContent = "Timestamp · " + duration(segment.startMs);
  byId("transcript-edit-text").value = String(segment.text);
  dialog.showModal();
}

function appendAnswer(line, paragraph, citations, sourceNumbers) {
  let cursor = 0;
  for (const match of line.matchAll(/\[E(\d+)\]/g)) {
    paragraph.append(document.createTextNode(line.slice(cursor, match.index)));
    const citation = citations.get(match[1]);
    if (citation) {
      const button = make("button", "inline-citation", sourceNumbers?.get(match[1]) || match[1]);
      button.type = "button";
      button.setAttribute("aria-label", "Open source " + citation.label);
      button.addEventListener("click", () => showSource(citation));
      paragraph.append(button);
    } else {
      paragraph.append(document.createTextNode(match[0]));
    }
    cursor = match.index + match[0].length;
  }
  paragraph.append(document.createTextNode(line.slice(cursor)));
}

function renderSummary() {
  const detail = state.meeting;
  const summary = byId("summary-content");
  const empty = byId("summary-empty");
  const request = state.summaryRequests.get(detail?.id);
  summary.replaceChildren();
  byId("summary-panel").setAttribute("aria-busy", String(Boolean(request?.pending)));
  if (request?.pending) {
    showEmpty(empty, request.final ? "Preparing meeting minutes…" : "Preparing a summary…", "");
    return;
  }
  if (request?.error) {
    showEmpty(empty, request.final ? "Couldn’t generate minutes" : "Couldn’t generate a summary", request.error);
    return;
  }
  if (!detail?.segments?.length) {
    showEmpty(empty, "No summary yet", "A transcript is needed before you can generate a summary.");
    renderSessionHealth(detail?.sessionHealth, summary);
    return;
  }
  if (!detail.recording && detail.minutes) {
    empty.hidden = true;
    renderMinutes(detail.minutes, summary);
    renderSessionHealth(detail.sessionHealth, summary);
    return;
  }
  if (!detail?.summary) {
    showEmpty(empty, "No summary yet", "Generate a recap from this meeting’s transcript.");
    renderSessionHealth(detail.sessionHealth, summary);
    return;
  }
  empty.hidden = true;
  const segmentCitations = new Map(detail.segments.map((segment) => [
    String(segment.id),
    { id: segment.id, label: duration(segment.startMs), quote: segment.text, kind: "segment" },
  ]));
  for (const line of String(detail.summary).split(/\r?\n/).filter((part) => part.trim())) {
    const p = make("p", "summary-line");
    appendAnswer(line, p, segmentCitations);
    summary.append(p);
  }
  renderSessionHealth(detail.sessionHealth, summary);
}

function healthNumber(health, key) {
  const value = health?.[key];
  return Number.isFinite(value) && value >= 0 ? value : null;
}

function healthSeconds(value) {
  return (Math.round(value * 100) / 100) + " s";
}

function renderSessionHealth(health, container) {
  if (!health || typeof health !== "object" || Array.isArray(health)) return;
  const metrics = [
    ["processed", "Segments processed", (value) => String(value)],
    ["dropped_segments", "Dropped segments", (value) => String(value)],
    ["errors", "Transcription errors", (value) => String(value)],
    ["speech_to_ready_p95_s", "Speech-to-ready p95", healthSeconds],
    ["capture_missing_seconds", "Missing audio", healthSeconds],
    ["capture_stalls", "Capture stalls", (value) => String(value)],
    ["input_overflows", "Input overflows", (value) => String(value)],
  ].flatMap(([key, label, format]) => {
    const value = healthNumber(health, key);
    return value === null ? [] : [[label, format(value)]];
  });
  const preset = health.preset === "low-latency" ? "Low latency" : health.preset === "default" ? "Standard" : null;
  if (preset) {
    const settings = [preset];
    const threads = healthNumber(health, "asrThreads");
    const pause = healthNumber(health, "pauseMs");
    if (threads !== null) settings.push(threads + " threads");
    if (pause !== null) settings.push(pause + " ms pauses");
    metrics.unshift(["Capture preset", settings.join(" · ")]);
  }
  if (!metrics.length) return;

  const section = make("section", "session-health");
  section.setAttribute("aria-label", "Session health");
  section.append(make("h2", "", "Session health"));
  section.append(make("p", "session-health-note", "Saved locally after recording. These are operational diagnostics, not an accuracy score."));
  const list = make("dl", "session-health-list");
  for (const [label, value] of metrics) {
    const row = make("div", "session-health-row");
    row.append(make("dt", "", label), make("dd", "", value));
    list.append(row);
  }
  section.append(list);
  container.append(section);
}

function renderMinutes(minutes, container) {
  const header = make("div", "minutes-header");
  header.append(make("h2", "", "Meeting minutes"));
  container.append(header);
  for (const [key, label, emptyText] of minuteSections) {
    const section = make("section", "minutes-section");
    section.append(make("h3", "", label));
    const entries = minutes[key] || [];
    if (!entries.length) {
      section.append(make("p", "minutes-empty", emptyText));
    } else {
      const list = make("ul", "minutes-list");
      for (const entry of entries) {
        const item = make("li", "minutes-item");
        item.append(make("p", "minutes-text", entry.text));
        const details = make("div", "minutes-details");
        if (entry.owner) details.append(make("span", "minutes-meta", "Owner · " + entry.owner));
        if (entry.due) details.append(make("span", "minutes-meta", "Due · " + entry.due));
        for (const source of entry.sources || []) {
          const button = make("button", "citation minutes-source", source.label);
          button.type = "button";
          button.setAttribute("aria-label", "Open source " + source.label);
          button.addEventListener("click", () => showSource(source));
          details.append(button);
        }
        if (details.childElementCount) item.append(details);
        list.append(item);
      }
      section.append(list);
    }
    container.append(section);
  }
}

async function requestSummary(meetingId, final) {
  const previous = state.summaryRequests.get(meetingId);
  if (previous?.pending && (!final || previous.final)) return;
  const request = { pending: true, final };
  state.summaryRequests.set(meetingId, request);
  if (state.meeting?.id === meetingId) {
    renderSummary();
    renderControls();
  }
  try {
    const result = await bridge("summary", { meetingId, final });
    if (state.summaryRequests.get(meetingId) !== request) return;
    state.summaryRequests.delete(meetingId);
    if (state.meeting?.id === meetingId) {
      state.meeting.summary = result.text;
      if (final) state.meeting.minutes = result.minutes ?? null;
    }
  } catch (error) {
    request.pending = false;
    request.error = error.message;
  } finally {
    if (state.meeting?.id === meetingId) {
      renderSummary();
      renderControls();
    }
  }
}

function finishRecording(detail) {
  if (detail.recording || !state.endingMeetings.delete(detail.id)) return;
  if (state.meeting?.id === detail.id) selectTab("summary", true);
  if (detail.segments.length) void requestSummary(detail.id, true);
}

function currentTurns(meetingId = state.meeting?.id) {
  return state.conversations.get(meetingId) || [];
}

function renderConversation(scrollToEnd = false) {
  const turns = currentTurns();
  const scroll = byId("assistant-scroll");
  const position = scroll.scrollTop;
  const container = byId("conversation");
  const welcome = byId("assistant-welcome");
  welcome.hidden = turns.length > 0;
  const list = byId("prompt-list");
  list.replaceChildren();
  const examples = state.meeting?.mode === "sample" ? prompts : localPrompts;
  for (const prompt of examples) {
    const button = make("button", "prompt", prompt.label);
    button.type = "button";
    button.dataset.skill = prompt.skill;
    const arrow = make("span", "", "↗");
    arrow.setAttribute("aria-hidden", "true");
    button.append(arrow);
    button.addEventListener("click", () => { void ask(prompt.question, prompt.skill); });
    list.append(button);
  }
  container.replaceChildren();
  for (const turn of turns) {
    const section = make("section", "turn");
    section.append(make("p", "question-bubble", turn.question));
    const answer = make("div", "answer-bubble");
    answer.append(make("p", "answer-title", "Copilot"));
    if (turn.pending) {
      answer.append(make("p", "answer-pending", "Finding meeting evidence…"));
    } else if (turn.resumable) {
      answer.append(make("p", "answer-error", turn.error || "This question is unfinished."));
      const resume = make("button", "prompt", "Continue question");
      resume.type = "button";
      resume.disabled = state.questionSubmissions.has(state.meeting.id) || turns.some((item) => item.pending);
      resume.addEventListener("click", () => {
        void submitQuestion("resumeQuestion", { meetingId: state.meeting.id, questionId: turn.id });
      });
      answer.append(resume);
    } else if (turn.error) {
      answer.append(make("p", "answer-error", turn.error));
    } else if (turn.answer) {
      const citations = new Map((turn.answer.citations || []).map((citation) => [String(citation.id), citation]));
      const sourceNumbers = new Map(Array.from(citations.keys(), (id, index) => [id, String(index + 1)]));
      for (const line of String(turn.answer.text).split(/\r?\n/).filter((part) => part.trim())) {
        const p = make("p", "answer-line");
        appendAnswer(line, p, citations, sourceNumbers);
        answer.append(p);
      }
      if (turn.transcriptChanged) {
        answer.append(make("p", "answer-error", "Transcript updated after this answer. It remains tied to the original sources."));
      }
      if (citations.size) {
        const sources = make("div", "citations");
        sources.setAttribute("aria-label", "Answer sources");
        for (const citation of citations.values()) {
          const button = make("button", "citation");
          button.type = "button";
          button.title = citation.label;
          const icon = make("span", "", citation.kind === "segment" ? "◷" : "▤");
          icon.setAttribute("aria-hidden", "true");
          button.append(icon, make("span", "", citation.label));
          button.addEventListener("click", () => showSource(citation));
          sources.append(button);
        }
        answer.append(sources);
      }
      if (turn.id !== undefined) answer.append(answerMeta(turn));
    }
    section.append(answer);
    container.append(section);
  }
  scroll.scrollTop = scrollToEnd ? scroll.scrollHeight : position;
  updateComposer();
}

function updateComposer() {
  const field = byId("question");
  const mode = state.meeting?.answerMode;
  const modeLabel = mode === "api" ? (state.meeting.providerLabel || "Configured model") + " API" : mode === "local" ? "Local excerpt answers" : "";
  byId("composer-mode-label").textContent = modeLabel;
  byId("composer-mode").hidden = !modeLabel;
  const enabled = Boolean(state.meeting?.segments?.length)
    && !state.questionSubmissions.has(state.meeting?.id)
    && !currentTurns().some((turn) => turn.pending);
  renderSetupHint();
  field.disabled = !enabled;
  byId("skill-select").disabled = !enabled;
  byId("send-question").disabled = !enabled || !field.value.trim();
  byId("prompt-list").querySelectorAll("button").forEach((button) => { button.disabled = !enabled; });
}

function render() {
  renderMeetings();
  renderHeader();
  renderTabs();
  renderTranscript();
  renderSummary();
  renderConversation();
  renderControls();
}

function showSource(citation) {
  if (citation.kind === "segment" && state.meeting?.segments.some((segment) => String(segment.id) === String(citation.id))) {
    state.tab = "transcript";
    state.query = "";
    state.highlighted = String(citation.id);
    byId("transcript-search").value = "";
    renderTabs();
    renderTranscript();
    const row = byId("segment-" + citation.id);
    if (row) {
      row.tabIndex = -1;
      row.scrollIntoView({ block: "center", behavior: "auto" });
      row.focus({ preventScroll: true });
    }
    return;
  }
  byId("source-label").textContent = citation.label;
  byId("source-quote").textContent = citation.quote;
  byId("source-dialog").showModal();
}

function clearSourceDialog() {
  const dialog = byId("source-dialog");
  if (dialog.open) dialog.close();
  byId("source-label").textContent = "";
  byId("source-quote").textContent = "";
}

async function selectMeeting(meetingId) {
  if (state.selectedId === meetingId && !state.loading) return;
  const selection = ++state.selection;
  state.selectedId = meetingId;
  state.meeting = null;
  state.loading = true;
  resetContent();
  render();
  try {
    const detail = await bridge("meeting", { meetingId });
    if (selection !== state.selection) return;
    state.meeting = detail;
    updateRecording(detail);
    void refreshQuestions(meetingId);
  } catch (error) {
    if (selection !== state.selection) return;
    state.selectedId = null;
    toast(error.message, true);
  } finally {
    if (selection === state.selection) {
      state.loading = false;
      render();
    }
  }
}

async function action(name, work) {
  if (state.busy) return;
  state.busy = name;
  renderControls();
  renderTranscript();
  try {
    await work();
  } catch (error) {
    if (!/^(cancelled|canceled|cancelled\.|canceled\.)$/i.test(error.message)) toast(error.message, true);
  } finally {
    state.busy = null;
    renderControls();
    renderTranscript();
  }
}

const questionRefreshes = new Map();

function refreshQuestions(meetingId) {
  if (questionRefreshes.has(meetingId)) return questionRefreshes.get(meetingId);
  const refresh = (async () => {
    const previous = currentTurns(meetingId);
    let turns = [];
    try {
      turns = (await bridge("questionHistory", { meetingId })).turns;
    } catch {
      // A failed authorization or backend connection cannot keep cached answers visible.
    }
    state.conversations.set(meetingId, turns);
    if (state.meeting?.id === meetingId && JSON.stringify(previous) !== JSON.stringify(turns)) {
      const visibleIds = new Set(turns.map((turn) => turn.id));
      if (previous.some((turn) => !visibleIds.has(turn.id))) clearSourceDialog();
      renderConversation(turns.length > previous.length || previous.some((turn) => turn.pending));
    }
  })().finally(() => questionRefreshes.delete(meetingId));
  questionRefreshes.set(meetingId, refresh);
  return refresh;
}

// The regular refresh runs every 1.5 s. While an answer is pending, look more often so a
// one-second answer is not shown a second and a half late.
async function watchPending(meetingId) {
  if (watchPending.active.has(meetingId)) return;
  watchPending.active.add(meetingId);
  try {
    while (currentTurns(meetingId).some((turn) => turn.pending)) {
      await new Promise((resolve) => window.setTimeout(resolve, 300));
      await refreshQuestions(meetingId);
    }
  } finally {
    watchPending.active.delete(meetingId);
  }
}
watchPending.active = new Set();

async function submitQuestion(action, payload) {
  const { meetingId } = payload;
  if (state.questionSubmissions.has(meetingId) || currentTurns(meetingId).some((turn) => turn.pending)) return;
  state.questionSubmissions.add(meetingId);
  renderConversation();
  try {
    await bridge(action, payload);
    if (action === "beginQuestion" && state.meeting?.id === meetingId) byId("question").value = "";
    // Finish a poll started before submission, then fetch the newly created turn.
    await questionRefreshes.get(meetingId);
    await refreshQuestions(meetingId);
    void watchPending(meetingId);
  } catch (error) {
    await refreshQuestions(meetingId);
    if (state.meeting?.id === meetingId) toast(error.message, true);
  } finally {
    state.questionSubmissions.delete(meetingId);
    if (state.meeting?.id === meetingId) {
      renderConversation(true);
      if (!byId("question").disabled) byId("question").focus();
    }
  }
}

// Typed questions are routed automatically; the prompt buttons name their skill.
async function ask(question, skill = "auto") {
  const meetingId = state.meeting?.id;
  if (!question || !meetingId || !state.meeting.segments.length) return;
  await submitQuestion("beginQuestion", { meetingId, question, skill });
}

async function refreshRecording() {
  const meetingId = state.recordingId;
  if (!meetingId || state.busy || refreshRecording.pending) return;
  refreshRecording.pending = true;
  try {
    const detail = await bridge("meeting", { meetingId });
    if (state.recordingId !== meetingId) return;
    const wasRecording = state.recordingId === meetingId;
    const visible = state.meeting?.id === meetingId;
    const statusChanged = updateRecording(detail);
    if (wasRecording && !detail.recording) {
      if (!detail.recordingError) state.endingMeetings.add(meetingId);
    }
    if (statusChanged) renderMeetings();
    if (visible) {
      const scroller = byId("transcript-scroll");
      const follow = state.tab === "transcript" && !state.query && scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 28;
      const changed = JSON.stringify(state.meeting.segments) !== JSON.stringify(detail.segments);
      const summaryChanged = state.meeting.summary !== detail.summary || (!detail.recording && JSON.stringify(state.meeting.minutes) !== JSON.stringify(detail.minutes));
      state.meeting = detail;
      renderHeader();
      if (changed || !detail.recording || statusChanged) {
        renderTranscript();
        if (changed && follow) scroller.scrollTop = scroller.scrollHeight;
      }
      if (summaryChanged) renderSummary();
      renderControls();
    }
    finishRecording(detail);
  } catch (error) {
    toast(error.message, true);
  } finally {
    refreshRecording.pending = false;
  }
}

function useDetail(detail) {
  updateRecording(detail);
  if (state.meeting?.id === detail.id) {
    state.meeting = detail;
    renderHeader();
    renderTranscript();
    renderSummary();
    renderControls();
  }
  renderMeetings();
}

function managedMeeting() {
  return state.meetings.find((meeting) => meeting.id === state.managedMeetingId) || null;
}

function managedGroup() {
  return state.groups.find((group) => group.id === state.managedGroupId) || null;
}

function applyGrouping(result) {
  state.meetings = result.meetings || state.meetings;
  state.groups = result.groups || state.groups;
  renderMeetings();
}

function openGroupDialog(group = null) {
  state.managedGroupId = group?.id || null;
  byId("group-dialog-title").textContent = group ? "Edit group" : "New group";
  byId("group-name").value = group?.title || "";
  byId("save-group").textContent = group ? "Save group" : "Create group";
  byId("delete-group").hidden = !group;
  byId("group-dialog-hint").textContent = group
    ? "Deleting a group keeps its meetings and returns them to Ungrouped."
    : "Groups only organize the sidebar. They do not move or duplicate your meeting data.";
  byId("group-dialog").showModal();
}

function openMeetingMenu(meetingId) {
  const meeting = state.meetings.find((item) => item.id === meetingId);
  if (!meeting || meeting.mode === "sample") return;
  state.managedMeetingId = meeting.id;
  byId("meeting-menu-name").textContent = titleFor(meeting);
  byId("pin-meeting").textContent = meeting.pinned ? "Unpin" : "Pin";
  byId("meeting-menu-dialog").showModal();
}

function renderTrash() {
  const list = byId("trash-list");
  if (!state.trashedMeetings.length) {
    list.replaceChildren(make("p", "dialog-hint", "Trash is empty."));
    return;
  }
  list.replaceChildren(...state.trashedMeetings.map((meeting) => {
    const row = make("div", "trash-row");
    row.append(make("strong", "", titleFor(meeting)));
    const actions = make("div", "trash-row-actions");
    const restore = make("button", "button button-outline", "Restore");
    restore.type = "button";
    restore.dataset.restoreMeeting = meeting.id;
    const remove = make("button", "button button-danger", "Delete");
    remove.type = "button";
    remove.dataset.deleteMeeting = meeting.id;
    remove.setAttribute("aria-label", "Permanently delete " + titleFor(meeting));
    actions.append(restore, remove);
    row.append(actions);
    return row;
  }));
}

byId("meeting-list").addEventListener("click", (event) => {
  const groupManage = event.target.closest("button[data-group-manage]");
  if (groupManage && !state.busy) {
    openGroupDialog(state.groups.find((group) => group.id === groupManage.dataset.groupManage));
    return;
  }
  const manage = event.target.closest("button[data-meeting-manage]");
  if (manage && !state.busy) {
    openMeetingMenu(manage.dataset.meetingManage);
    return;
  }
  const item = event.target.closest("button[data-meeting-id]");
  if (item && !state.busy) void selectMeeting(item.dataset.meetingId);
});
byId("meeting-sort").addEventListener("change", (event) => {
  state.meetingSort = event.target.value === "title" ? "title" : "recent";
  renderMeetings();
});
byId("open-trash").addEventListener("click", () => {
  renderTrash();
  byId("trash-dialog").showModal();
});
byId("rename-meeting").addEventListener("click", () => {
  const meeting = managedMeeting();
  if (!meeting) return;
  byId("meeting-menu-dialog").close();
  byId("rename-meeting-input").value = titleFor(meeting);
  byId("rename-meeting-dialog").showModal();
});
byId("rename-meeting-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const meeting = managedMeeting();
  const title = byId("rename-meeting-input").value.trim();
  if (!meeting || !title) return;
  byId("rename-meeting-dialog").close();
  void action("rename", async () => {
    applyCollection(await bridge("renameMeeting", { meetingId: meeting.id, title }));
    toast("Meeting renamed.");
  });
});
byId("pin-meeting").addEventListener("click", () => {
  const meeting = managedMeeting();
  if (!meeting) return;
  byId("meeting-menu-dialog").close();
  void action("pin", async () => {
    applyCollection(await bridge("pinMeeting", { meetingId: meeting.id, pinned: !meeting.pinned }));
    toast(meeting.pinned ? "Meeting unpinned." : "Meeting pinned.");
  });
});
byId("move-meeting-group").addEventListener("click", () => {
  const meeting = managedMeeting();
  if (!meeting) return;
  byId("meeting-menu-dialog").close();
  const select = byId("meeting-group-select");
  select.replaceChildren();
  const ungrouped = make("option", "", "Ungrouped");
  ungrouped.value = "";
  select.append(ungrouped);
  for (const group of state.groups) {
    const option = make("option", "", group.title);
    option.value = group.id;
    select.append(option);
  }
  select.value = meeting.groupId || "";
  byId("meeting-group-name").textContent = titleFor(meeting);
  byId("meeting-group-dialog").showModal();
});
byId("meeting-group-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const meeting = managedMeeting();
  if (!meeting) return;
  const groupId = byId("meeting-group-select").value || null;
  byId("meeting-group-dialog").close();
  void action("group meeting", async () => {
    applyCollection(await bridge("assignMeetingGroup", { meetingId: meeting.id, groupId }));
    toast(groupId ? "Meeting moved to its group." : "Meeting moved to Ungrouped.");
  });
});
byId("new-group").addEventListener("click", () => openGroupDialog());
byId("group-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const title = byId("group-name").value.trim();
  const group = managedGroup();
  if (!title) return;
  byId("group-dialog").close();
  void action("save group", async () => {
    applyGrouping(await bridge(group ? "renameGroup" : "createGroup", group ? { groupId: group.id, title } : { title }));
    toast(group ? "Group renamed." : "Group created.");
  });
});
byId("delete-group").addEventListener("click", () => {
  const group = managedGroup();
  if (!group || !window.confirm("Delete '" + group.title + "'? Its meetings will stay and return to Ungrouped.")) return;
  byId("group-dialog").close();
  void action("delete group", async () => {
    applyGrouping(await bridge("deleteGroup", { groupId: group.id }));
    toast("Group deleted. Its meetings are still available under Ungrouped.");
  });
});
byId("trash-meeting").addEventListener("click", () => {
  if (!managedMeeting()) return;
  byId("meeting-menu-dialog").close();
  byId("trash-meeting-dialog").showModal();
});
byId("confirm-trash-meeting").addEventListener("click", () => {
  const meeting = managedMeeting();
  if (!meeting) return;
  byId("trash-meeting-dialog").close();
  void action("trash", async () => {
    applyCollection(await bridge("trashMeeting", { meetingId: meeting.id }));
    toast("Meeting moved to Trash.");
  });
});
byId("trash-list").addEventListener("click", (event) => {
  const restore = event.target.closest("button[data-restore-meeting]");
  if (restore) {
    void action("restore", async () => {
      applyCollection(await bridge("restoreMeeting", { meetingId: restore.dataset.restoreMeeting }));
      renderTrash();
      toast("Meeting restored.");
    });
    return;
  }
  const remove = event.target.closest("button[data-delete-meeting]");
  const meeting = state.trashedMeetings.find((item) => item.id === remove?.dataset.deleteMeeting);
  if (!meeting) return;
  state.managedMeetingId = meeting.id;
  byId("permanent-delete-name").textContent = titleFor(meeting);
  byId("permanent-delete-dialog").showModal();
});
byId("confirm-permanent-delete").addEventListener("click", () => {
  const meeting = state.trashedMeetings.find((item) => item.id === state.managedMeetingId);
  if (!meeting) return;
  byId("permanent-delete-dialog").close();
  void action("delete", async () => {
    applyCollection(await bridge("deleteMeeting", { meetingId: meeting.id }));
    renderTrash();
    toast("Meeting permanently deleted.");
  });
});
byId("new-meeting").addEventListener("click", () => {
  byId("new-form").reset();
  byId("new-dialog").showModal();
});
byId("new-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const title = byId("new-name").value.trim();
  if (!title) {
    toast("Enter a meeting name.", true);
    return;
  }
  byId("new-dialog").close();
  void action("create", async () => { applyCollection(await bridge("create", { title })); });
});
document.querySelectorAll("[data-close]").forEach((button) => {
  button.addEventListener("click", () => byId(button.dataset.close).close());
});
byId("transcript-edit-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const dialog = byId("transcript-edit-dialog");
  const meetingId = dialog.dataset.meetingId;
  const segmentId = Number(dialog.dataset.segmentId);
  const text = byId("transcript-edit-text").value.trim();
  if (!meetingId || !Number.isSafeInteger(segmentId) || segmentId < 1 || !text) {
    toast("Enter a transcript correction.", true);
    return;
  }
  dialog.close();
  void action("correct", async () => {
    useDetail(await bridge("correctTranscript", { meetingId, segmentId, text }));
    await refreshQuestions(meetingId);
    toast("Transcript corrected. New answers use the revision; older answers remain marked with their original sources.");
  });
});
byId("dismiss-toast").addEventListener("click", () => { byId("toast").hidden = true; });

function selectTab(tab, focus = false) {
  state.tab = tab;
  renderTabs();
  if (focus) byId(tab + "-tab").focus();
}

for (const tab of ["transcript", "summary"]) {
  const node = byId(tab + "-tab");
  node.addEventListener("click", () => selectTab(tab));
  node.addEventListener("keydown", (event) => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    const target = event.key === "Home" ? "transcript" : event.key === "End" ? "summary" : tab === "summary" ? "transcript" : "summary";
    selectTab(target, true);
  });
}
byId("transcript-search").addEventListener("input", (event) => {
  state.query = event.target.value.trim();
  state.highlighted = null;
  byId("transcript-scroll").scrollTop = 0;
  renderTranscript();
});
document.addEventListener("keydown", (event) => {
  if (event.key.toLowerCase() === "f" && (event.metaKey || event.ctrlKey) && !document.querySelector("dialog[open]") && state.meeting?.segments?.length) {
    event.preventDefault();
    selectTab("transcript");
    byId("transcript-search").focus();
    byId("transcript-search").select();
  }
});
byId("generate-summary").addEventListener("click", () => {
  const meeting = state.meeting;
  if (meeting?.segments.length) void requestSummary(meeting.id, !meeting.recording);
});
// The backend stores an import only when the whole file is transcribed. Until then the
// rows it reports are shown as a preview, like a recording, and the reply replaces them.
function useImportEvent(meetingId, event) {
  const preview = state.importPreview;
  if (!preview || preview.meetingId !== meetingId || event?.event !== "importProgress") return;
  if (typeof event.stage === "string") preview.stage = event.stage;
  if (Number.isFinite(event.progress)) preview.progress = Math.max(0, Math.min(1, event.progress));
  const rows = Array.isArray(event.segments) ? event.segments : [];
  for (const row of rows) {
    preview.segments.push({
      id: "import-preview-" + (preview.segments.length + 1), preview: true, speaker: null,
      text: String(row?.text ?? ""), startMs: Number(row?.startMs) || 0, endMs: Number(row?.endMs) || 0,
    });
  }
  renderControls();
  if (!rows.length || state.meeting?.id !== meetingId) return;
  const scroller = byId("transcript-scroll");
  const follow = state.tab === "transcript" && !state.query && scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 28;
  renderTranscript();
  if (follow) scroller.scrollTop = scroller.scrollHeight;
}

function importAudio(meetingId) {
  void action("import", async () => {
    state.importPreview = { meetingId, segments: [], progress: 0, stage: "" };
    try {
      const detail = await bridge("importAudio", { meetingId, speakerLabels: Boolean(state.settings?.speakerLabels) },
        (event) => useImportEvent(meetingId, event));
      state.importPreview = null;
      if (!detail || detail.cancelled) return;
      useDetail(detail);
      toast(detail.speakerLabelsWarning || "Audio import completed.");
    } finally {
      // Cancelled or failed: nothing was stored, so the preview rows go away again.
      state.importPreview = null;
    }
  });
}
byId("import-button").addEventListener("click", () => {
  const meetingId = state.meeting?.id;
  if (!meetingId) return;
  importAudio(meetingId);
});
byId("cancel-import-button").addEventListener("click", () => {
  if (state.busy !== "import") return;
  byId("cancel-import-button").disabled = true;
  bridge("cancelImport").then((result) => {
    if (result?.cancelled) toast("Import cancelled.");
  }).catch((error) => toast(error.message, true));
});
byId("export-button").addEventListener("click", () => {
  const meetingId = state.meeting?.id;
  if (!meetingId) return;
  void action("export", async () => {
    const result = await bridge("export", { meetingId });
    if (result?.path) toast("Meeting exported.");
  });
});
byId("record-button").addEventListener("click", () => {
  const meetingId = state.meeting?.id;
  if (!meetingId) return;
  if (state.recordingId === meetingId) {
    void action("stop", async () => {
      state.endingMeetings.add(meetingId);
      const detail = await bridge("stopRecording", { meetingId });
      useDetail(detail);
      finishRecording(detail);
      if (!detail.recording && !detail.recordingError) toast("Recording saved.");
    });
    return;
  }
  void action("devices", async () => {
    const { devices } = await bridge("devices");
    if (!devices.length) {
      toast("No microphone was found. Connect a microphone and try again.", true);
      return;
    }
    const dialog = byId("record-dialog");
    dialog.dataset.meetingId = meetingId;
    byId("record-consent").checked = false;
    byId("record-low-latency").checked = false;
    const select = byId("device-select");
    select.replaceChildren(...devices.map((device) => {
      const option = make("option", "", device.name);
      option.value = device.id;
      option.selected = device.isDefault;
      return option;
    }));
    dialog.showModal();
  });
});
byId("record-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const dialog = byId("record-dialog");
  const meetingId = dialog.dataset.meetingId;
  const deviceId = byId("device-select").value;
  const lowLatency = byId("record-low-latency").checked;
  if (!meetingId || !deviceId || !byId("record-consent").checked || state.recordingId !== null || state.busy) return;
  dialog.close();
  void action("record", async () => { useDetail(await bridge("startRecording", { meetingId, deviceId, lowLatency })); });
});
byId("question").addEventListener("input", updateComposer);
byId("question").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    byId("ask-form").requestSubmit();
  }
});
byId("ask-form").addEventListener("submit", (event) => {
  event.preventDefault();
  void ask(byId("question").value.trim(), state.skill);
});
byId("skill-select").addEventListener("change", (event) => {
  const chosen = event.target.value;
  state.skill = (state.skills.length ? state.skills : fallbackSkills).some((skill) => skill.name === chosen) ? chosen : "auto";
});
byId("feedback-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const turn = state.feedbackTurn;
  byId("feedback-dialog").close();
  if (turn) void rate(turn.meetingId, turn.id, "down", byId("feedback-note").value.trim());
});
byId("open-settings").addEventListener("click", () => { void openSettings(); });
byId("setup-model").addEventListener("click", () => { void openSettings(); });
function count(value) { return typeof value === "number" ? value.toLocaleString() : "—"; }
function ms(value) { return typeof value === "number" ? Math.round(value).toLocaleString() + " ms" : "—"; }
function money(value) { return typeof value === "number" ? "$" + value.toFixed(value < 0.01 ? 4 : 2) : "Not configured"; }
function renderUsage(report) {
  const data = report.requests || {};
  byId("usage-scope").textContent = report.scope || "This computer only.";
  byId("usage-requests").textContent = count(data.requests);
  byId("usage-success-rate").textContent = data.successRate == null ? "—" : data.successRate + "%";
  byId("usage-tokens").textContent = data.tokenMeasurements ? count(data.inputTokens) + " in · " + count(data.outputTokens) + " out" : "Not returned";
  byId("usage-cost").textContent = money(data.estimatedCostUsd);
  byId("usage-p50").textContent = ms(data.p50LatencyMs);
  byId("usage-p95").textContent = ms(data.p95LatencyMs);
  byId("usage-detail").textContent = data.requests ? count(data.succeeded) + " succeeded · " + count(data.failed) + " failed" : "No observed model calls yet. New calls will appear here without storing their content.";
  const breakdown = byId("usage-breakdown");
  breakdown.replaceChildren(...(report.byModel || []).map((row) => {
    const item = make("section", "usage-row");
    item.append(make("strong", "", row.configuration));
    item.append(make("span", "", count(row.requests) + " calls · " + (row.successRate ?? "—") + "% success · p95 " + ms(row.p95LatencyMs)));
    return item;
  }));
  byId("usage-limits").textContent = report.limits || "";
}
async function openUsage() {
  await settingsAction(async () => {
    renderUsage(await bridge("usage"));
    byId("usage-dialog").showModal();
  });
}
byId("open-usage").addEventListener("click", () => { void openUsage(); });
byId("refresh-usage").addEventListener("click", () => { void openUsage(); });
function chosenPreset(id = byId("model-preset").value) {
  return (state.settings?.presets || []).find((preset) => preset.id === id);
}
function renderModelChoice(presetId, model) {
  const preset = chosenPreset(presetId);
  const models = Array.isArray(preset?.models) ? preset.models.filter((value) => typeof value === "string" && value) : [];
  const local = presetId === "local";
  const known = models.includes(model);
  const select = byId("model-choice");
  select.replaceChildren(...models.map((value) => {
    const option = make("option", "", value);
    option.value = value;
    return option;
  }));
  const custom = make("option", "", "Custom model name…");
  custom.value = "__custom__";
  select.append(custom);
  select.value = local ? "__custom__" : (known ? model : "__custom__");
  byId("model-name").value = known ? "" : model;
  byId("custom-model-row").hidden = local || known;
}
function selectedModelName() {
  return byId("model-choice").value === "__custom__" ? byId("model-name").value.trim() : byId("model-choice").value;
}
function renderEndpointSettings(presetId) {
  const local = presetId === "local";
  const required = presetId === "custom";
  const expanded = required || byId("toggle-endpoint").dataset.expanded === "true";
  // A custom compatible endpoint cannot work without its URL, so keep its field
  // plainly visible rather than offering a misleading hide/show control.
  byId("toggle-endpoint").hidden = local || required;
  byId("toggle-endpoint").disabled = local || required;
  byId("toggle-endpoint").textContent = expanded ? "Hide advanced connection settings" : "Advanced connection settings";
  byId("endpoint-settings").hidden = local || !expanded;
  byId("endpoint-required").textContent = required ? "(required)" : "(optional)";
  byId("endpoint-hint").textContent = required
    ? "This provider needs its OpenAI-compatible endpoint, for example a company gateway or local server."
    : "Most providers use their default address. Change this only for a compatible gateway, proxy or local server.";
}
byId("model-preset").addEventListener("change", (event) => {
  const preset = chosenPreset(event.target.value);
  if (!preset) return;
  // Switching provider starts from that provider's defaults; the saved one keeps its saved values.
  const saved = state.settings.preset === preset.id;
  renderModelChoice(preset.id, saved ? state.settings.model : preset.model);
  byId("model-base-url").value = saved ? state.settings.baseUrl : preset.baseUrl;
  byId("toggle-endpoint").dataset.expanded = preset.id === "custom" ? "true" : "false";
  if (!saved) byId("model-consent").checked = false;
  byId("model-test-status").textContent = "";
  renderModelFields(preset.id);
  if (!saved && preset.id !== "local") {
    byId("settings-key-status").textContent = "Keys are kept per provider and never reused for another one. Paste this provider's key.";
  } else if (saved) renderSettings(state.settings);
});
byId("model-choice").addEventListener("change", () => {
  const custom = byId("model-choice").value === "__custom__";
  byId("custom-model-row").hidden = !custom;
  if (!custom) byId("model-name").value = "";
});
byId("toggle-endpoint").addEventListener("click", () => {
  const toggle = byId("toggle-endpoint");
  toggle.dataset.expanded = toggle.dataset.expanded === "true" ? "false" : "true";
  renderEndpointSettings(byId("model-preset").value);
});
byId("model-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const field = byId("api-key-input");
  const key = field.value.trim();
  // Clear the field before anything else so the key never lingers in the page.
  field.value = "";
  const payload = {
    preset: byId("model-preset").value,
    model: selectedModelName(),
    baseUrl: byId("model-base-url").value.trim(),
    sendEvidence: byId("model-consent").checked,
    researchRetries: wholeNumber("research-retries", state.settings.researchRetriesLimit ?? 5),
    toolRounds: wholeNumber("tool-rounds", state.settings.toolRoundsLimit ?? 2),
    speakerLabels: byId("speaker-labels").checked,
    key,
  };
  if (Object.hasOwn(state.settings || {}, "inputCostPerMillion")) {
    payload.pricing = {
      inputCostPerMillion: optionalPrice("input-cost-per-million"),
      outputCostPerMillion: optionalPrice("output-cost-per-million"),
    };
  }
  void settingsAction(async () => {
    applySettings(await bridge("saveModelSettings", payload));
    byId("model-test-status").textContent = "";
    toast(state.settings.provider === "demo" ? "Using local answers." : "Model saved. It is used from the next question.");
    if (state.meeting) useDetail(await bridge("meeting", { meetingId: state.meeting.id }));
  });
});
byId("test-model").addEventListener("click", () => {
  const status = byId("model-test-status");
  const button = byId("test-model");
  button.disabled = true;
  status.textContent = "Contacting the provider…";
  bridge("testModel").then(
    (result) => { status.textContent = "Connected. " + result.model + " answered a test request."; },
    (error) => { status.textContent = "Not connected. " + error.message; },
  ).finally(() => { renderModelFields(byId("model-preset").value); });
});
byId("remove-key").addEventListener("click", () => {
  void settingsAction(async () => {
    applySettings(await bridge("deleteApiKey"));
    toast("Saved API key removed.");
  });
});
byId("download-speaker-labels").addEventListener("click", () => {
  void settingsAction(async () => {
    byId("speaker-labels-status").textContent = "Downloading the local speaker-label pack…";
    applySettings(await bridge("downloadSpeakerLabels"));
    toast("Local speaker-label pack installed. Enable it and save when you want labels on imported audio.");
  });
});
byId("preference-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const field = byId("preference-input");
  const value = field.value.trim();
  if (!value) return;
  void settingsAction(async () => {
    renderPreferences(await bridge("preferences", { action: "add", value }));
    field.value = "";
  });
});
byId("open-suggest").addEventListener("click", () => {
  if (!state.meeting) return;
  byId("suggest-use-model").checked = false;
  byId("suggest-status").textContent = "";
  byId("suggest-results").replaceChildren();
  byId("suggest-dialog").showModal();
});
byId("run-suggest").addEventListener("click", () => { void runSuggest(); });

function skillLabel(name) {
  const known = (state.skills.length ? state.skills : fallbackSkills).find((skill) => skill.name === name);
  return known ? known.label : String(name).replace(/_/g, " ");
}

function renderSkillPicker() {
  const select = byId("skill-select");
  const skills = state.skills.length ? state.skills : fallbackSkills;
  if (!skills.some((skill) => skill.name === state.skill)) state.skill = "auto";
  select.replaceChildren(...skills.map((skill) => {
    const option = make("option", "", skill.label);
    option.value = skill.name;
    option.selected = skill.name === state.skill;
    const triggers = (skill.triggers || []).join(", ");
    option.title = skill.name === "auto" ? "Chooses a skill from the words in your question"
      : triggers ? "Auto picks this for: " + triggers : "";
    return option;
  }));
  select.value = state.skill;
}

async function loadSkills() {
  renderSkillPicker();
  try {
    const result = await bridge("skills");
    if (Array.isArray(result?.skills) && result.skills.length) state.skills = result.skills;
  } catch {
    // The fallback list keeps the composer usable.
  }
  renderSkillPicker();
}

function answerMeta(turn) {
  const meta = make("div", "answer-meta");
  const skill = turn.answer.skill;
  const route = routeLabels[turn.answer.skillRoute];
  const grounding = groundingLabels[turn.answer.grounding];
  const again = turn.answer.searchedAgain > 0 ? " · searched again" + (turn.answer.searchedAgain > 1 ? " ×" + turn.answer.searchedAgain : "") : "";
  meta.append(make("span", "skill-tag", (skill ? skillLabel(skill) + (route ? " · " + route : "") : "") + (grounding ? " · " + grounding : "") + again));
  const meetingId = state.meeting.id;
  for (const [rating, symbol, label] of [["up", "👍", "Helpful"], ["down", "👎", "Not helpful"]]) {
    const button = make("button", "rate-button" + (turn.rating === rating ? " selected" : ""), symbol);
    button.type = "button";
    button.title = label;
    button.setAttribute("aria-label", label);
    button.setAttribute("aria-pressed", String(turn.rating === rating));
    button.addEventListener("click", () => {
      if (rating === "up") {
        void rate(meetingId, turn.id, "up", "");
        return;
      }
      state.feedbackTurn = { meetingId, id: turn.id };
      byId("feedback-note").value = "";
      byId("feedback-dialog").showModal();
    });
    meta.append(button);
  }
  return meta;
}

async function rate(meetingId, questionId, rating, note) {
  try {
    await bridge("feedback", { meetingId, questionId, rating, note });
    await refreshQuestions(meetingId);
    toast(rating === "up" ? "Marked as helpful." : "Rating saved.");
  } catch (error) {
    toast(error.message, true);
  }
}

// What still stands between the user and model answers, or "" when nothing does.
function setupGap(settings) {
  if (!settings) return "";
  if (settings.provider === "demo") return "Answers use local excerpts. Set up a model for fuller answers →";
  if (!settings.keySaved && !settings.keyInEnvironment) return "The model needs an API key. Add it in Settings →";
  if (!settings.sendEvidence) return "The model is not used until you allow sending excerpts. Open Settings →";
  return "";
}

function renderSetupHint() {
  const hint = byId("setup-model");
  const message = setupGap(state.settings);
  hint.textContent = message;
  hint.hidden = !message;
}

// A number field's value as a whole number within 0..limit; out-of-range or empty input is clamped.
function wholeNumber(id, limit) {
  const typed = Math.round(Number(byId(id).value));
  return Number.isFinite(typed) ? Math.min(limit, Math.max(0, typed)) : 0;
}

function optionalPrice(id) {
  const value = byId(id).value.trim();
  if (!value) return null;
  const number = Number(value);
  return Number.isFinite(number) && number >= 0 ? number : null;
}

function renderModelFields(presetId) {
  const local = presetId === "local";
  const settings = state.settings;
  byId("model-choice").disabled = local;
  byId("model-name").disabled = local;
  byId("model-base-url").disabled = local;
  byId("model-consent").disabled = local;
  byId("research-retries").disabled = local;
  byId("tool-rounds").disabled = local;
  byId("input-cost-per-million").disabled = local;
  byId("output-cost-per-million").disabled = local;
  byId("api-key-input").disabled = local || !settings.keyStoreAvailable;
  byId("remove-key").disabled = !settings.keySaved;
  // Testing uses what is saved, so it is offered for the saved provider only.
  byId("test-model").disabled = settings.provider === "demo" || settings.preset !== presetId;
  renderEndpointSettings(presetId);
}

function renderSettings(settings) {
  state.settings = settings;
  const local = settings.provider === "demo";
  byId("settings-provider").textContent = local
    ? "No model is set up, so answers come from local excerpts. Choose a provider, paste its key and save. You only do this once."
    : settings.ready ? "Ready. Questions use " + settings.model + ". Saved in " + settings.configFile + "."
      : setupGap(settings).replace(/ (Add it in|Open) Settings →$/, "").replace(/ →$/, "");
  const select = byId("model-preset");
  select.replaceChildren(...settings.presets.map((preset) => {
    const option = make("option", "", preset.label);
    option.value = preset.id;
    option.selected = preset.id === settings.preset;
    return option;
  }));
  select.value = settings.preset;
  renderModelChoice(settings.preset, settings.model);
  byId("model-base-url").value = settings.baseUrl;
  byId("toggle-endpoint").dataset.expanded = settings.preset === "custom" ? "true" : "false";
  byId("model-consent").checked = settings.sendEvidence;
  byId("research-retries").value = String(settings.researchRetries ?? 1);
  byId("tool-rounds").value = String(settings.toolRounds ?? 1);
  byId("input-cost-per-million").value = settings.inputCostPerMillion ?? "";
  byId("output-cost-per-million").value = settings.outputCostPerMillion ?? "";
  const speakerPack = settings.speakerPack || { installed: false, downloadBytes: 46_000_000 };
  const speakerToggle = byId("speaker-labels");
  const speakerDownload = byId("download-speaker-labels");
  speakerToggle.checked = Boolean(settings.speakerLabels);
  speakerToggle.disabled = !speakerPack.installed;
  speakerDownload.disabled = state.busy !== null || speakerPack.installed;
  speakerDownload.textContent = speakerPack.installed
    ? "Local speaker-label pack installed"
    : "Download local speaker-label pack (about " + Math.round((speakerPack.downloadBytes || 46_000_000) / 1_000_000) + " MB)";
  byId("speaker-labels-status").textContent = speakerPack.installed
    ? "Installed privately on this computer. Labels are anonymous (Speaker 1, Speaker 2) and run offline."
    : "Download once without an account. The pack is only used if you turn this option on and then import audio.";
  // The Docker image has no OS credential store; it keeps keys in a private file on its own data volume.
  const inContainer = settings.keyStore === "file";
  const where = inContainer ? "this container's private data volume" : "this computer's credential store";
  let status = settings.keySaved
    ? "A key for " + settings.keyHost + " is saved in " + where + ". Paste a new one only to replace it."
    : (settings.keyHost ? "No key is saved for " + settings.keyHost + " yet. " : "")
      + (inContainer
        ? "Stored only in this container's private data volume (removed by docker compose down -v), and not shown again."
        : "Stored in this computer's credential store, never in a file, and not shown again.");
  if (settings.keyInEnvironment) status = "The environment variable " + settings.keyName + " is set and takes priority." + (settings.keySaved ? " A saved key also exists." : "");
  if (!settings.keyStoreAvailable) status += " The credential store is unavailable in this build, so a key cannot be saved here.";
  byId("settings-key-status").textContent = status;
  renderModelFields(settings.preset);
}

function applySettings(settings) {
  renderSettings(settings);
  renderSetupHint();
}

async function loadSettings() {
  try {
    state.settings = await bridge("settings");
  } catch {
    // The hint stays hidden when the backend cannot report its settings.
  }
  renderSetupHint();
}

function renderPreferences(result) {
  const list = byId("preference-list");
  const saved = result.preferences || [];
  list.replaceChildren(...(saved.length ? saved.map((text, index) => {
    const item = make("li");
    item.append(make("span", "", text));
    const remove = make("button", "close-button", "×");
    remove.type = "button";
    remove.setAttribute("aria-label", "Remove preference: " + text);
    remove.addEventListener("click", () => {
      void settingsAction(async () => { renderPreferences(await bridge("preferences", { action: "remove", index })); });
    });
    item.append(remove);
    return item;
  }) : [make("li", "empty", "No preferences saved.")]));
  const full = saved.length >= (result.limit || 5);
  byId("preference-input").disabled = full;
  byId("add-preference").disabled = full;
}

async function settingsAction(work) {
  try {
    await work();
  } catch (error) {
    toast(error.message, true);
  }
}

async function openSettings() {
  byId("api-key-input").value = "";
  await settingsAction(async () => {
    const [settings, preferences] = await Promise.all([bridge("settings"), bridge("preferences", { action: "list" })]);
    byId("model-test-status").textContent = "";
    applySettings(settings);
    renderPreferences(preferences);
    byId("settings-dialog").showModal();
  });
}

async function runSuggest() {
  const meetingId = state.meeting?.id;
  if (!meetingId) return;
  const status = byId("suggest-status");
  const results = byId("suggest-results");
  const button = byId("run-suggest");
  button.disabled = true;
  status.textContent = "Analysing your questions…";
  results.replaceChildren();
  try {
    const report = await bridge("suggest", { meetingId, useModel: byId("suggest-use-model").checked });
    status.textContent = report.turnsAnalysed + " question(s) and " + report.feedbackRows + " rating(s) analysed. " + report.activation;
    results.replaceChildren(...report.suggestions.map((suggestion) => {
      const card = make("section", "suggestion");
      card.append(make("p", "suggestion-kind", String(suggestion.kind).replace(/_/g, " ") + (suggestion.support ? " · seen " + suggestion.support + " times" : "")));
      card.append(make("h3", "", suggestion.title));
      if (suggestion.observed) card.append(make("p", "", suggestion.observed));
      if (suggestion.action) card.append(make("p", "", suggestion.action));
      if (suggestion.kind === "preference" && suggestion.preference) {
        const save = make("button", "button button-outline", "Save this preference");
        save.type = "button";
        save.addEventListener("click", () => {
          void settingsAction(async () => {
            await bridge("preferences", { action: "add", value: suggestion.preference });
            save.disabled = true;
            save.textContent = "Saved";
          });
        });
        card.append(save);
      }
      return card;
    }));
  } catch (error) {
    status.textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

async function boot() {
  render();
  void loadSkills();
  void loadSettings();
  try {
    applyCollection(await bridge("bootstrap"));
  } catch (error) {
    state.initialError = error.message;
    state.loading = false;
    render();
    toast(error.message, true);
  }
}
initialisePaneResizers();
void boot();
window.setInterval(() => { void refreshRecording(); }, 1500);
window.setInterval(() => {
  if (state.meeting) void refreshQuestions(state.meeting.id);
}, 1500);
