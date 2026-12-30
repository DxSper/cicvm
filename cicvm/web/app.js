const $ = selector => document.querySelector(selector);
const name = new URLSearchParams(location.search).get("vm") || "default";
const LOG_LINES = 5000;
const LOG_CHARS = 2 * 1024 * 1024;
const DETENT = 15;              // degrees of the dial for one step of the knob
const MAX_TURN = 200;           // steps in one /input request
const STATES = { off: "Off", starting: "Starting", ready: "Running", failed: "Failed" };

let status = { name, state: "off" };
const pending = [];             // iDrive inputs not sent yet
let busy = 0;
let currentRun = "";
let view = 0;
const tripWrites = new Map();

// ---- service

async function api(method, path = "", body, vm = name) {
  const headers = { "Content-Type": "application/json", "X-Agent": "ui" };
  if (currentRun && ["/input", "/car", "/run"].includes(path)) headers["X-Cicvm-Run"] = currentRun;
  const response = await fetch(`/api/vms/${encodeURIComponent(vm)}${path}`, {
    method,
    headers,
    body: body && JSON.stringify(body),
  });
  const reply = await response.json().catch(() => ({ error: `The service failed (HTTP ${response.status})` }));
  if (!response.ok) throw Object.assign(new Error(reply.error ?? "Invalid request"), { reply });
  return reply;
}

let toastTimer;
function complain(error) {
  $("#toast").textContent = error.message;
  $("#toast").showPopover();
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => $("#toast").hidePopover(), 6000);
}

/** Runs a button's request with the controls disabled. */
async function act(method, path, body) {
  busy++;
  render();
  try {
    return await api(method, path, body);
  } catch (error) {
    complain(error);
  } finally {
    busy--;
    render();
    loadSnapshots();
  }
}

function connect() {
  const socket = new WebSocket(`${location.origin.replace("http", "ws")}/api/stream?vm=${encodeURIComponent(name)}&compact=true`);
  socket.binaryType = "blob";
  socket.onmessage = async ({ data }) => {
    if (data instanceof Blob) return draw(data);
    const message = JSON.parse(data);
    if (message.type === "log") {
      if (message.reset) selectRun(message.run_id);
      return appendLog(message);
    }
    const before = status;
    status = message.vms.find(vm => vm.name === name) ?? { name, state: "off" };
    selectRun(status.run_id);
    render();
    if (status.state !== before.state || status.snapshot !== before.snapshot || status.run_id !== before.run_id) loadSnapshots();
    renderVms(message.vms);
    renderActivity(message.activity);
  };
  socket.onclose = () => {
    selectRun("");
    status = { name, state: "off", error: "The service is not running" };
    render();
    setTimeout(connect, 1000);
  };
}

// ---- display

const canvas = $("#screen canvas").getContext("2d");
let drawing = false;
let latest;
function selectRun(id = "") {
  if (id === currentRun) return;
  if (currentRun && $("#output").childElementCount) {
    $("#output").append(element("pre", "Previous VM connection ended", { className: "typed" }));
  }
  $("#prompt").hidden = false;
  currentRun = id;
  view++;
  pending.length = 0;
  tripWrites.clear();
  $("#car").reset();
  $("#grip").onpointermove = null;
  latest = null;
  canvas.clearRect(0, 0, canvas.canvas.width, canvas.canvas.height);
}

/** Decode one picture at a time. Even a slow browser makes progress during a continuous stream. */
async function draw(blob) {
  latest = { blob, view };
  if (drawing) return;
  drawing = true;
  try {
    while (latest) {
      const now = latest;
      latest = null;
      const image = await createImageBitmap(now.blob).catch(() => null);
      if (!image) continue;
      try {
        if (now.view === view) canvas.drawImage(image, 0, 0);
      } finally {
        image.close();
      }
    }
  } finally {
    drawing = false;
  }
}

function render() {
  const { state, error, task, usb, network, phone, paused } = status;
  const ready = state === "ready";
  document.title = $("#name").textContent = name;
  $("#state").textContent = error || (ready && task ? task : paused ? "Paused" : STATES[state]);
  $("#state").className = error ? "failed" : "";

  $("#start").hidden = ready || state === "starting";
  $("#start").disabled = busy;
  $("#stop").hidden = state === "off";
  $("#pause").textContent = paused ? "Resume" : "Pause";
  for (const id of ["#pause", "#reboot", "#shot"]) $(id).hidden = !ready;
  for (const control of document.querySelectorAll("aside button, aside input, #prompt input")) control.disabled = !ready;
  for (const button of document.querySelectorAll("#pause, #reboot, aside form button, .plugged button")) button.disabled = !ready || busy;
  for (const button of document.querySelectorAll("#snapshots button")) {
    const allowed = button.classList.contains("verify") ||
      (button.classList.contains("start-snapshot") ? state === "off" || state === "failed" : ready);
    button.disabled = busy || !allowed || button.closest("li").ariaBusy === "true";
  }

  if (!ready) pending.length = 0;
  if (ready && status.trip) showTrip(status.trip);
  $("#screen canvas").hidden = !ready;
  $("#notice").hidden = ready;
  $("#notice").textContent = state === "starting" ? "Starting" : error || "This VM is off";
  $("#progress").hidden = state !== "starting";
  $("#progress").value = status.progress ?? 0;

  showPlugged("#plug", "#plugged", usb && `${usb.source} on ${usb.mount}`);
  showPlugged("#connect", "#connected", network && [network.address,
    ...Object.entries(network.ports).map(([guest, host]) => `Port ${guest}: 127.0.0.1:${host}`)].join("\n"));
  showPlugged("#phone", "#phoned", phone && (phone.error || `${phone.to}\n${phone.connected ? "Connected" : "Waiting for the CIC"}`));
  $("#warp").checked = Boolean(status.warp);
  watchVideo(Boolean(status.video) && !$("#video").hidden);

  const [processor, memory, uptime] = document.querySelectorAll("#usage dd");
  processor.textContent = ready ? `${status.cores.toFixed(2)} cores` : "–";
  memory.textContent = ready ? `${status.memory} MB` : "–";
  uptime.textContent = ready ? duration(status.uptime) : "–";
}

const duration = seconds => [seconds / 3600, seconds / 60 % 60, seconds % 60].map(n => String(Math.floor(n)).padStart(2, "0")).join(":");

/** Shows the form of an accessory, or what is plugged in. */
function showPlugged(form, plugged, text) {
  $(form).hidden = Boolean(text);
  $(plugged).hidden = !text;
  $(`${plugged} p`).textContent = text || "";
}

function element(tag, text, properties) {
  return Object.assign(document.createElement(tag), { textContent: text }, properties);
}

function renderVms(vms) {
  const shown = vms.some(vm => vm.name === name) ? vms : [...vms, status];
  const list = $("#vms");
  const names = shown.map(vm => vm.name).join();
  if (list.dataset.names !== names) {
    list.dataset.names = names;
    list.replaceChildren(...shown.map(vm => {
      const button = element("button", "", { onclick: () => { location.search = `vm=${vm.name}`; } });
      button.ariaCurrent = vm.name === name;
      button.append(element("span", ""), vm.name,
        element("small", "", { title: "Average over the last minute. 100% is one processor core." }));
      const item = document.createElement("li");
      item.append(button);
      return item;
    }));
  }
  // Updated in place: the button that has the keyboard focus must keep it.
  shown.forEach((vm, i) => {
    const button = list.children[i].firstChild;
    Object.assign(button.firstChild, { className: `dot ${vm.paused ? "paused" : vm.state}`, title: vm.paused ? "Paused" : STATES[vm.state] });
    button.lastChild.textContent = vm.paused ? "Paused" : vm.state === "ready" ? `CPU ${Math.round(vm.cores * 100)}%` : "";
  });
}

// ---- video decoder

let film;               // the connection, while the panel is open and the CIC plays

function join(parts) {
  const whole = new Uint8Array(parts.reduce((size, part) => size + part.length, 0));
  let at = 0;
  for (const part of parts) {
    whole.set(part, at);
    at += part.length;
  }
  return whole;
}

function watchVideo(wanted) {
  if (!wanted) return film?.close();
  if (film) return;
  const picture = $("#video canvas");
  const message = $("#video p");
  const socket = film = new WebSocket(`${location.origin.replace("http", "ws")}/api/video?vm=${name}`);
  socket.binaryType = "arraybuffer";
  let failed = false;
  const fail = () => {
    failed = true;
    picture.hidden = true;
    message.hidden = false;
    message.textContent = "This browser cannot decode the video. Record it with: cicvm video";
  };
  if (!window.VideoDecoder) fail();
  const decoder = failed ? null : new VideoDecoder({
    output: frame => {
      if (picture.width !== frame.displayWidth) picture.width = frame.displayWidth;
      if (picture.height !== frame.displayHeight) picture.height = frame.displayHeight;
      picture.getContext("2d").drawImage(frame, 0, 0);
      frame.close();
      picture.hidden = false;
      message.hidden = true;
    },
    error: fail,
  });
  let head = [];        // sequence and picture parameters, sent again with each key picture
  let codec = "";
  let count = 0;
  socket.onmessage = ({ data }) => {
    if (failed) return;
    const unit = new Uint8Array(data);
    const kind = unit[4] & 31;
    if (kind === 7) {
      head = [];
      const found = `avc1.${[...unit.slice(5, 8)].map(byte => byte.toString(16).padStart(2, "0")).join("")}`;
      if (found !== codec) decoder.configure({ codec: codec = found, optimizeForLatency: true });
    }
    if (kind === 7 || kind === 8) head.push(unit);
    if (!codec || (kind !== 1 && kind !== 5)) return;
    const key = kind === 5;
    decoder.decode(new EncodedVideoChunk({
      type: key ? "key" : "delta", timestamp: count++,
      data: join(key ? [...head, unit] : [unit]),
    }));
  };
  socket.onclose = () => {
    film = null;
    if (decoder && decoder.state !== "closed") decoder.close();
    if (failed) return;
    picture.hidden = true;
    message.hidden = false;
  };
}

// ---- log

const lines = [];
let partial = "";
let following = true;
let logSize = 0;
let nextLine = 0;
let rendered = 0;
let paintLog = false;

function severity(line) {
  if (/\b(error|fail(ed|ure)?|fatal|exception|sigsegv)\b/i.test(line)) return "error";
  return /\bwarn(ing)?\b/i.test(line) ? "warning" : "";
}

function appendLog({ text, reset }) {
  if (reset) {
    lines.length = 0;
    partial = "";
    logSize = nextLine = rendered = 0;
    following = true;
    $("#follow").hidden = true;
    $("#log").replaceChildren();
  }
  const parts = (partial + text).split("\n");
  partial = parts.pop().slice(-LOG_CHARS);
  // A single message can exceed the browser's argument limit. Never spread it into a call.
  for (const line of parts.filter(Boolean).slice(-LOG_LINES)) {
    const tail = line.slice(-LOG_CHARS);
    lines.push(tail);
    logSize += tail.length;
    nextLine++;
  }
  let remove = 0;
  while (lines.length - remove > LOG_LINES || logSize > LOG_CHARS) logSize -= lines[remove++].length;
  if (remove) lines.splice(0, remove);
  if (!paintLog && !$("#log").hidden) {
    paintLog = true;
    requestAnimationFrame(() => { paintLog = false; showLines(); });
  }
}

function showLines() {
  const log = $("#log");
  if (log.hidden) return;
  const wanted = $("#filter").value.toLowerCase();
  const first = nextLine - lines.length;
  if (rendered <= first) log.replaceChildren();
  // Evict old matches even when none of the incoming lines pass the filter.
  while (log.firstChild && Number(log.firstChild.dataset.line) < first) log.firstChild.remove();
  const rows = document.createDocumentFragment();
  for (let i = Math.max(rendered, first); i < nextLine; i++) {
    const line = lines[i - first];
    if (wanted && !line.toLowerCase().includes(wanted)) continue;
    const row = element("p", line, { className: severity(line) });
    row.dataset.line = i;
    rows.append(row);
  }
  log.append(rows);
  rendered = nextLine;
  if (following) log.scrollTop = log.scrollHeight;
}

$("#filter").oninput = () => {
  rendered = 0;
  showLines();
};
$("#log").onscroll = ({ target }) => {
  if (target.hidden) return;
  following = target.scrollHeight - target.scrollTop - target.clientHeight < 30;
  $("#follow").hidden = following;
};
$("#follow").onclick = () => {
  $("#log").focus();
  $("#log").scrollTop = $("#log").scrollHeight;
};

const tabs = [...document.querySelectorAll("[role=tab]")];

/** Opens one panel, or none, and remembers it. */
function show(panel) {
  localStorage.setItem("panel", panel);
  for (const tab of tabs) {
    tab.ariaSelected = tab.dataset.panel === panel;
    $(`#${tab.dataset.panel}`).hidden = tab.dataset.panel !== panel;
  }
  const log = panel === "log";
  $(".work").classList.toggle("closed", !panel);
  $("#hide").hidden = !panel;
  $("#filter").hidden = !log;
  $("#follow").hidden = !log || following;
  if (log) showLines();
  if (panel === "activity") renderActivity();
  if (panel === "terminal") $("#prompt input").focus();
  watchVideo(Boolean(status.video) && panel === "video");
}

for (const tab of tabs) tab.onclick = () => show(tab.ariaSelected === "true" ? "" : tab.dataset.panel);
$("#hide").onclick = () => {
  tabs.find(tab => tab.ariaSelected === "true").focus();
  show("");
};

// ---- terminal

const history = [];
let recalled = 0;
let draft = "";

$("#prompt").onsubmit = async event => {
  event.preventDefault();
  if (event.target.hidden || status.state !== "ready" || currentRun !== status.run_id) return;
  const started = view;
  const input = event.target.command;
  const command = input.value.trim();
  if (!command) return;
  history.push(command);
  recalled = history.length;
  input.value = "";
  const print = (text, className) => {
    if (text) $("#output").append(element("pre", text, { className }));
    $("#terminal").scrollTop = $("#terminal").scrollHeight;
  };
  print(`# ${command}`, "typed");
  $("#prompt").hidden = true;
  try {
    const { output, status: code } = await api("POST", "/run", { command });
    if (started !== view) return;
    print(output.replace(/\n$/, ""));
    if (code) print(`status ${code}`, "error");
  } catch (error) {
    if (started !== view) return;
    print(error.reply?.output);
    print(error.message, "error");
  }
  $("#prompt").hidden = false;
  if (document.activeElement === document.body) input.focus();
};
$("#prompt input").onkeydown = event => {
  const step = { ArrowUp: -1, ArrowDown: 1 }[event.key];
  if (!step) return;
  event.preventDefault();
  if (recalled === history.length) draft = event.target.value;
  recalled = Math.min(Math.max(recalled + step, 0), history.length);
  event.target.value = history[recalled] ?? draft;
};
$("#terminal").onclick = () => {
  if (!getSelection().toString()) $("#prompt input").focus();
};

// ---- activity

function took({ state, ms }) {
  if (state === "running") return "…";
  return ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(1)} s`;
}

let activity = [];
let paintedActivity;
function renderActivity(events) {
  if (events && (events.length !== activity.length || events.some((event, i) => {
    const old = activity[i];
    return old.id !== event.id || old.time !== event.time || old.ms !== event.ms ||
      old.agent !== event.agent || old.command !== event.command ||
      old.state !== event.state || old.detail !== event.detail;
  }))) activity = events;
  if ($("#activity").hidden || activity === paintedActivity) return;
  paintedActivity = activity;
  $("#activity tbody").replaceChildren(...activity.toReversed().map(event => {
    const row = document.createElement("tr");
    const command = element("td", event.command);
    if (event.detail) command.append(element("small", event.detail));
    row.append(element("td", new Date(event.time * 1000).toLocaleTimeString()), element("td", event.agent || "–"),
      command, element("td", took(event)));
    return row;
  }));
}

// ---- power, accessories, snapshots, engine

$("#start").onclick = () => act("POST", "/start", {});
$("#pause").onclick = () => act("POST", status.paused ? "/resume" : "/pause");
$("#reboot").onclick = () => act("POST", "/reboot");
$("#stop").onclick = () => api("DELETE").catch(complain);
$("#shot").onclick = () => {
  element("a", "", { href: `/api/vms/${name}/screen.png`, download: `${name}.png` }).click();
};
$("#new-vm").onsubmit = event => {
  event.preventDefault();
  const created = event.target.elements.name.value;
  // The start goes on without this page, which only stays to show an early refusal.
  const early = new Promise(resolve => setTimeout(resolve, 700));
  Promise.race([api("POST", "/start", {}, created), early])
    .then(() => location.search = new URLSearchParams({ vm: created }), complain);
};
$("#plug").onsubmit = event => {
  event.preventDefault();
  const { path, usb0 } = event.target;
  act("POST", "/usb", { path: path.value.trim().replace(/^"|"$/g, ""), usb0: usb0.checked });
};
$("#unplug").onclick = () => act("DELETE", "/usb");
function showTrip(trip) {
  for (const [key, value] of Object.entries(trip)) {
    const field = $("#car").elements[key];
    if (field && field !== document.activeElement && !tripWrites.has(key) && field.valueAsNumber !== value) {
      field.value = value;
    }
  }
}
$("#car").onsubmit = event => event.preventDefault();
$("#car").onchange = async ({ target }) => {
  if (!target.reportValidity() || status.state !== "ready" || currentRun !== status.run_id) return;
  const key = target.name, value = target.valueAsNumber, started = view;
  const previous = tripWrites.get(key);
  const write = (previous ?? Promise.resolve()).catch(() => {}).then(() => {
    if (view === started) return api("POST", "/car", { [key]: value });
  });
  tripWrites.set(key, write);
  try {
    const trip = await write;
    if (tripWrites.get(key) === write && trip) status.trip = { ...status.trip, [key]: trip[key] };
  } catch (error) {
    if (view === started) complain(error);
  } finally {
    if (tripWrites.get(key) === write) tripWrites.delete(key);
  }
};
$("#connect").onsubmit = event => {
  event.preventDefault();
  const ports = event.target.ports.value.match(/\d+/g) ?? [];
  act("POST", "/network", { ports: ports.map(port => [0, Number(port)]) });
};
$("#disconnect").onclick = () => act("DELETE", "/network");
$("#phone").onsubmit = event => {
  event.preventDefault();
  const [port, host] = event.target.to.value.split(":").reverse();
  act("POST", "/phone", { host, port: Number(port) });
};
$("#hang-up").onclick = () => act("DELETE", "/phone");
$("#warp").onchange = event => act("PUT", "/warp", { on: event.target.checked });
$("#save").onsubmit = async event => {
  event.preventDefault();
  const { name: field } = event.target.elements;
  const saved = field.value;
  if (await act("POST", "/snapshots", { name: saved }) && field.value === saved) field.value = "";
};

let listing = 0;
$("#snapshots-fold").addEventListener("toggle", event => event.target.open && loadSnapshots());

async function verifySnapshot(item, url) {
  const result = item.querySelector("output");
  item.ariaBusy = "true";
  result.className = "";
  result.textContent = "Checking…";
  render();
  try {
    const { sha256, backup } = await api("GET", url);
    result.textContent = sha256 ? "Checksum verified" : "Layout checked · no checksum";
    if (backup) result.textContent += " · backup metadata";
    result.className = sha256 && !backup ? "verified" : "";
  } catch (error) {
    result.textContent = error.message;
    result.className = "failed";
  } finally {
    item.ariaBusy = "false";
    render();
  }
}

async function loadSnapshots() {
  const request = ++listing;
  let found;
  try {
    found = await api("GET", "/snapshots");
  } catch (error) {
    if (request !== listing) return;
    const item = document.createElement("li");
    item.append(element("output", error.message, { className: "failed" }));
    $("#snapshots").replaceChildren(item);
    return;
  }
  if (request !== listing) return;
  $("#snapshots").replaceChildren(...Object.entries(found).map(([snapshot, info]) => {
    const item = document.createElement("li");
    const url = `/snapshots/${encodeURIComponent(snapshot)}`;
    const created = new Date(info.created * 1000).toLocaleString();
    // Keep the action bound to the label. A stale Start button must never restore a running VM.
    const load = status.state === "ready"
      ? element("button", "Restore", { ariaLabel: `Restore ${snapshot}`, onclick: () => act("POST", `${url}/restore`) })
      : element("button", "Start", { className: "start-snapshot", ariaLabel: `Start from ${snapshot}`, onclick: () => act("POST", `${url}/start`) });
    item.append(
      element("span", snapshot, { className: snapshot === status.snapshot ? "loaded" : "", title: `${snapshot} · ${created}` }),
      element("small", `${Math.ceil(info.size / 1048576)} MiB`, { title: created }),
      load,
      element("button", "Verify", { className: "verify", ariaLabel: `Verify ${snapshot}`, onclick: () => verifySnapshot(item, `${url}/verify`) }),
      element("button", "Delete", { ariaLabel: `Delete ${snapshot}`, onclick: () => act("DELETE", url) }),
      element("output", "", { ariaLabel: `Verification of ${snapshot}` }));
    return item;
  }));
  render();
}

// ---- iDrive

let sending = null;
/** Combine turns in the same direction without losing motion at menu boundaries. */
async function send(input) {
  if (status.state !== "ready" || currentRun !== status.run_id) return;
  const last = pending.at(-1);
  if (input.turn && last?.turn && Math.sign(input.turn) === Math.sign(last.turn) &&
      Math.abs(input.turn + last.turn) <= MAX_TURN) {
    last.turn += input.turn;
  } else {
    pending.push(input);
  }
  if (sending === view) return;
  const started = sending = view;
  try {
    while (started === view && pending.length) {
      try {
        await api("POST", "/input", pending.shift());
      } catch (error) {
        if (started === view) complain(error);
      }
    }
  } finally {
    if (sending === started) sending = null;
  }
}

for (const button of document.querySelectorAll("[data-key]")) button.onclick = () => send({ key: button.dataset.key });
for (const button of document.querySelectorAll("[data-volume]")) button.onclick = () => send({ volume: +button.dataset.volume });

let grip = 0;
function rotate(degrees) {
  const before = Math.round(grip / DETENT);
  grip += degrees;
  $("#grip").style.rotate = `${grip}deg`;
  const steps = Math.round(grip / DETENT) - before;
  if (steps) send({ turn: steps });
}

$("#grip").onpointerdown = event => {
  if (status.state !== "ready" || event.target.onpointermove) return;
  const { left, top, width, height } = $("#dial").getBoundingClientRect();
  const angle = e => Math.atan2(e.clientY - top - height / 2, e.clientX - left - width / 2) * 180 / Math.PI;
  let last = angle(event);
  event.target.setPointerCapture(event.pointerId);
  event.target.onpointermove = move => {
    if (move.pointerId !== event.pointerId) return;
    const now = angle(move);
    rotate((now - last + 540) % 360 - 180);
    last = now;
  };
  event.target.onlostpointercapture = lost => {
    if (lost.pointerId === event.pointerId) event.target.onpointermove = null;
  };
};

for (const id of ["#screen", "#dial"]) {
  $(id).addEventListener("wheel", event => {
    if (status.state !== "ready" || event.ctrlKey || !event.deltaY) return;
    event.preventDefault();
    rotate(Math.sign(event.deltaY) * DETENT);
  }, { passive: false });
}

const KEYBOARD = { ArrowUp: "up", ArrowDown: "down", ArrowLeft: "left", ArrowRight: "right", Enter: "push", Escape: "back", m: "menu", o: "option" };
$("#screen").onkeydown = event => {
  const key = KEYBOARD[event.key];
  const steps = { PageUp: -1, PageDown: 1 }[event.key];
  if (!(key || steps) || event.ctrlKey || event.metaKey || status.state !== "ready") return;
  event.preventDefault();
  if (steps) rotate(steps * DETENT);
  else send({ key });
};

for (const fold of document.querySelectorAll("details")) {
  fold.open = localStorage.getItem(fold.id) === "open";
  fold.ontoggle = () => localStorage.setItem(fold.id, fold.open ? "open" : "");
}
const remembered = localStorage.getItem("panel");
if (tabs.some(tab => tab.dataset.panel === remembered)) show(remembered);
render();
loadSnapshots();
connect();
