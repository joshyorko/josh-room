"use strict";

const childProcess = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const handoff = [
  "JOSH_ROOM_PROGRESS_FILE", "JOSH_ROOM_RESULT_FILE", "JOSH_ROOM_PROVIDER_CREDENTIALS",
  "JOSH_ROOM_ENCRYPTION_MATERIAL", "JOSH_ROOM_SELECTED_DOMAIN", "JOSH_ROOM_SELECTED_RECIPIENTS",
];

// The idle interpreter has no workspace credentials, identity or authority.
// A phase gets fresh paths only after the normal VS Code operation starts.
function launchEnvironment(runtime) {
  const env = {};
  for (const name of ["PATH", "PYTHONPATH", "PYTHONNOUSERSITE", "PYTHONSAFEPATH", "PYTHONDONTWRITEBYTECODE",
    "ROBOCORP_HOME", "RCC_HOLOTREE_MODE", "XDG_RUNTIME_DIR", "JOSH_ROOM_EXTENSION_MODE",
    "JOSH_ROOM_EXTENSION_VERSION", "JOSH_ROOM_CONFIG_DIR", "JOSH_ROOM_INSTANCE", "JOSH_ROOM_WORKSPACE_ROOT",
    "JOSH_ROOM_CONTROLLER_ROOT", "JOSH_ROOM_CONTROLLER_ARTIFACT", "JOSH_ROOM_RESTIC_SHA256",
    "JOSH_ROOM_RCC_EXE", "JOSH_ROOM_RCC_VERSION", "JOSH_ROOM_RCC_HOME", "JOSH_ROOM_JAT_ARTIFACT",
    "JOSH_ROOM_JAT_SHA", "JOSH_ROOM_JAT_RCC_EXE", "JOSH_ROOM_JAT_ROOT"]) {
    if (runtime.env[name] !== undefined) env[name] = runtime.env[name];
  }
  // The status phase needs the OS session bus to reach Secret Service.
  // Only inherit the host address. Credentials still arrive per request.
  for (const name of ["DBUS_SESSION_BUS_ADDRESS", "HOME", "TMPDIR", "LANG", "LC_ALL", "TZ", "XDG_CACHE_HOME", "XDG_STATE_HOME",
    "XDG_CONFIG_HOME", "SSL_CERT_FILE", "SSL_CERT_DIR", "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL"]) {
    if (process.env[name] !== undefined) env[name] = process.env[name];
  }
  return env;
}

function startSaveSession(runtime, terminate, {
  startMs = 15000, idleMs = 75000, reviewMs = 110000, phaseMs = 30 * 60 * 1000,
} = {}) {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-save-"));
  const receipt = path.join(directory, "receipt.json");
  let child;
  try {
    child = childProcess.spawn(runtime.command, runtime.args(["--save-session"], receipt), {
      cwd: runtime.env.JOSH_ROOM_CONTROLLER_ROOT, env: launchEnvironment(runtime),
      detached: true, stdio: ["pipe", "pipe", "pipe"],
    });
  } catch (error) {
    fs.rmSync(directory, { recursive: true, force: true });
    throw error;
  }
  let stage = "starting";
  let timer;
  let buffer = "";
  let ready;
  const started = new Promise(resolve => { ready = resolve; });
  let pending;
  let stopped;
  const finished = new Promise(resolve => { stopped = resolve; });
  const arm = ms => {
    clearTimeout(timer);
    timer = setTimeout(dispose, ms);
    timer.unref?.();
  };
  function dispose() {
    if (stage === "closed" || stage === "closing") return;
    const idle = ["ready", "checked", "review"].includes(stage);
    stage = "closing";
    clearTimeout(timer);
    ready(false);
    if (idle) child.stdin.end();
    else if (child.pid) terminate(child);
    timer = setTimeout(() => {
      if (stage === "closed" || !child.pid) return;
      try { process.kill(-child.pid, "SIGKILL"); } catch { /* already exited */ }
    }, 2000);
    timer.unref?.();
  }
  function fail() {
    if (stage !== "closed") dispose();
  }
  child.stdin.on("error", fail);
  child.stdout.on("error", fail);
  child.stderr.on("error", fail);
  child.stderr.resume();
  child.once("error", fail);
  child.stdout.on("data", chunk => {
    buffer += chunk.toString();
    if (buffer.length > 1024) return fail();
    if (!buffer.includes("\n")) return;
    let packet;
    try { packet = JSON.parse(buffer); } catch { return fail(); }
    buffer = "";
    if (packet?.save !== 1) return fail();
    if (stage === "starting" && packet.stage === "ready") {
      stage = "ready";
      arm(idleMs);
      ready(true);
    } else if ((stage === "preview" && packet.stage === "review")
        || (stage === "status" && packet.stage === "checked")) {
      stage = packet.stage;
      arm(stage === "review" ? reviewMs : idleMs);
      pending(0);
      pending = undefined;
    } else fail();
  });
  child.once("close", code => {
    clearTimeout(timer);
    let verified = false;
    try {
      const result = JSON.parse(fs.readFileSync(receipt, "utf8"));
      verified = Number.isInteger(code) && result.exitCode === code && result.verification?.valid === true
        && result.artifactDigest === runtime.controllerArtifact && !buffer
        && (stage === "apply" || (["status", "preview"].includes(stage) && code !== 0));
    } catch { /* Missing or malformed receipts fail closed. */ }
    stage = "closed";
    ready(false);
    try { fs.rmSync(directory, { recursive: true, force: true }); } catch { verified = false; }
    pending?.(verified ? code : null);
    pending = undefined;
    stopped();
  });
  arm(startMs);
  return {
    started, finished, dispose,
    get stage() { return stage; },
    async request(args, environment, token) {
      const cancellation = token?.onCancellationRequested(dispose);
      try {
        // Only a request which has not entered the pipe may use cold fallback.
        if (token?.isCancellationRequested) {
          dispose();
          return undefined;
        }
        if (!await started || token?.isCancellationRequested) return undefined;
        const status = args[0] === "encryption" && args[1] === "status";
        const plan = args[1].startsWith("plan-");
        if (status ? stage !== "ready" : plan ? !["ready", "checked"].includes(stage) : stage !== "review") return undefined;
        const files = Object.fromEntries(handoff.filter(k => environment[k]).map(k => [k, environment[k]]));
        const packet = JSON.stringify({ args, files }) + "\n";
        if (Buffer.byteLength(packet) > 256 * 1024) return undefined;
        stage = status ? "status" : plan ? "preview" : "apply";
        arm(phaseMs);
        const reply = new Promise(resolve => { pending = resolve; });
        child.stdin.write(packet);
        if (stage === "apply") child.stdin.end();
        const code = await reply;
        if (code === null) throw new Error("Save controller closed without a verified execution receipt. Inspect the pending operation before retrying.");
        return code;
      } finally {
        cancellation?.dispose();
      }
    },
  };
}

module.exports = { startSaveSession };
