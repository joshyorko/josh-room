const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const test = require("node:test");
const { startSaveSession } = require("./save-session");

const artifact = "sha256:" + "a".repeat(64);
const preview = ["composition", "plan-child-save"];
const apply = ["composition", "save-child"];
const linux = { skip: process.platform !== "linux", timeout: 6000 };

// A real pipe peer exercises process exit, partial frames, timeouts and cleanup.
// The Python tests exercise the actual controller's argument and file boundary.
function session(t, mode, timers = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "room-session-test-"));
  const executable = path.join(root, "peer.cjs");
  fs.writeFileSync(executable, `
const fs = require("node:fs");
const [receipt, mode, artifact] = process.argv.slice(2);
const keys = ["JOSH_ROOM_IDENTITY", "JOSH_ROOM_ENCRYPTION_MATERIAL", "JOSH_ROOM_PROVIDER_CREDENTIALS",
  "AWS_SECRET_ACCESS_KEY", "JOSH_ROOM_SELECTED_RECIPIENTS"];
if (keys.some(k => Object.hasOwn(process.env, k))) process.exit(64);
if (mode === "keyring" && process.env.DBUS_SESSION_BUS_ADDRESS !== "unix:path=/synthetic/session/bus") process.exit(65);
if (mode === "crash-before") process.exit(70);
if (mode === "junk") process.stdout.write("x".repeat(2048));
if (mode !== "start-timeout") console.log(JSON.stringify({ save: 1, stage: "ready" }));
const lines = require("node:readline").createInterface({ input: process.stdin });
let n = 0;
lines.on("line", line => {
  n++;
  const { args, files } = JSON.parse(line);
  if (Object.keys(files).length !== 1 || files.JOSH_ROOM_PROGRESS_FILE !== "phase-" + n) process.exit(65);
  fs.appendFileSync("phases", args[1] + "\\n");
  if (mode === "crash") process.exit(0);
  if (mode === "stall") return;
  if (mode === "preview-rejection") {
    fs.writeFileSync(receipt, JSON.stringify({artifactDigest: artifact, exitCode: 2, verification: {valid: true}}));
    process.exit(2);
  }
  if (args[1] === "status") {
    console.log('{"save":1,"stage":"checked"}');
    return;
  }
  if (args[1] === "plan-child-save") {
    process.stdout.write('{"save":');
    setImmediate(() => console.log('1,"stage":"review"}'));
    return;
  }
  if (mode === "missing") return;
  fs.writeFileSync(receipt, JSON.stringify({artifactDigest: mode === "wrong-artifact" ? "bad" : artifact,
    exitCode: mode === "mismatched" ? 2 : 0, verification: {valid: mode !== "unverified"}}));
});
`);
  const runtime = {
    command: process.execPath, controllerArtifact: artifact,
    env: { JOSH_ROOM_CONTROLLER_ROOT: root, JOSH_ROOM_IDENTITY: "excluded", JOSH_ROOM_ENCRYPTION_MATERIAL: "excluded",
      JOSH_ROOM_PROVIDER_CREDENTIALS: "excluded", AWS_SECRET_ACCESS_KEY: "excluded", JOSH_ROOM_SELECTED_RECIPIENTS: "excluded" },
    args: (args, file) => {
      assert.deepEqual(args, ["--save-session"]);
      runtime.file = file;
      return [executable, file, mode, artifact];
    },
  };
  const child = startSaveSession(runtime, process => process.kill("SIGTERM"), timers);
  t.after(async () => {
    child.dispose();
    await child.finished;
    assert.equal(fs.existsSync(path.dirname(runtime.file)), false);
    fs.rmSync(root, { recursive: true, force: true });
  });
  return { child, requests: () => fs.existsSync(path.join(root, "phases")) ? fs.readFileSync(path.join(root, "phases"), "utf8") : "" };
}

function files(phase) {
  return { JOSH_ROOM_PROGRESS_FILE: "phase-" + phase, AWS_SECRET_ACCESS_KEY: "excluded" };
}

test("a prepared interpreter has no credentials and handles only one review and apply", linux, async t => {
  const { child, requests } = session(t, "ok");
  assert.equal(await child.started, true);
  assert.equal(await child.request(apply, files(2)), undefined);
  assert.equal(requests(), "");
  assert.equal(await child.request(preview, files(1)), 0);
  assert.equal(child.stage, "review");
  assert.equal(await child.request(apply, files(2)), 0);
  assert.equal(requests(), "plan-child-save\nsave-child\n");
  assert.equal(child.stage, "closed");
});

test("a cold sidebar retains the host Secret Service address without inheriting credentials", linux, async t => {
  const old = process.env.DBUS_SESSION_BUS_ADDRESS;
  process.env.DBUS_SESSION_BUS_ADDRESS = "unix:path=/synthetic/session/bus";
  t.after(() => {
    if (old === undefined) delete process.env.DBUS_SESSION_BUS_ADDRESS;
    else process.env.DBUS_SESSION_BUS_ADDRESS = old;
  });
  const { child, requests } = session(t, "keyring");
  const status = ["encryption", "status", "--dimension", "synthetic"];
  assert.equal(await child.request(status, files(1)), 0);
  assert.equal(await child.request(status, files(1)), undefined);
  assert.equal(await child.request(apply, files(2)), undefined);
  assert.equal(await child.request(preview, files(2)), 0);
  assert.equal(await child.request(apply, files(3)), 0);
  assert.equal(requests(), "status\nplan-child-save\nsave-child\n");
});

for (const mode of ["start-timeout", "crash-before", "junk"]) {
  test("only an unsent preview can fall back after " + mode, linux, async t => {
    const { child, requests } = session(t, mode, { startMs: mode === "start-timeout" ? 100 : 2000 });
    assert.equal(await child.request(preview, files(1)), undefined);
    await child.finished;
    assert.equal(requests(), "");
  });
}

for (const mode of ["missing", "wrong-artifact", "mismatched", "unverified"]) {
  test("apply never replays after " + mode + " receipt", linux, async t => {
    const { child, requests } = session(t, mode);
    assert.equal(await child.request(preview, files(1)), 0);
    await assert.rejects(child.request(apply, files(2)), /without a verified execution receipt/);
    assert.equal(requests(), "plan-child-save\nsave-child\n");
  });
}

test("nonzero preview requires a verified matching exit", linux, async t => {
  const { child } = session(t, "preview-rejection");
  assert.equal(await child.request(preview, files(1)), 2);
});

for (const mode of ["crash", "stall"]) {
  test("a dispatched preview fails closed on " + mode, linux, async t => {
    const { child, requests } = session(t, mode, { phaseMs: 300 });
    await assert.rejects(child.request(preview, files(1)), /without a verified execution receipt/);
    assert.equal(requests(), "plan-child-save\n");
  });
}

test("a cancelled request closes its child and releases the listener", linux, async t => {
  const { child } = session(t, "stall");
  await child.started;
  let cancel;
  const result = child.request(preview, files(1), {
    onCancellationRequested(fn) { cancel = fn; return { dispose() { cancel = undefined; } }; },
  });
  await new Promise(resolve => setImmediate(resolve));
  cancel();
  await assert.rejects(result, /without a verified execution receipt/);
  assert.equal(cancel, undefined);
});

for (const step of ["idle", "review"]) {
  test("a timed out " + step + " session cannot receive an apply", linux, async t => {
    const { child, requests } = session(t, "ok", { idleMs: 150, reviewMs: 150 });
    if (step === "review") await child.request(preview, files(1));
    await child.finished;
    assert.equal(await child.request(apply, files(2)), undefined);
    assert.equal(requests(), step === "idle" ? "" : "plan-child-save\n");
  });
}
