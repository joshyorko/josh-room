const assert = require("node:assert/strict");
const { spawnSync } = require("node:child_process");
const crypto = require("node:crypto");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const test = require("node:test");
const { EventEmitter } = require("node:events");
const Module = require("node:module");
const { buildProviderTree, flattenDimensionRooms } = require("./registry");
const managedRuntime = require("./runtime");
const extensionPackageJson = require("./package.json");

function sha256Hex(value) {
  return crypto.createHash("sha256").update(String(value)).digest("hex");
}

function writeMarker(root, {
  dimension_id = "archive",
  project_id = "demo-room",
  display_name = "Demo Room",
  snapshot_id = "jat-1",
  workspace_fingerprint = "a".repeat(64),
  workspace_path_sha256 = sha256Hex(root),
} = {}) {
  fs.writeFileSync(path.join(root, ".josh-room.json"), `${JSON.stringify({
    format_version: 2,
    dimension_id,
    project_id,
    display_name,
    snapshot_id,
    workspace_fingerprint,
    workspace_path_sha256,
  })}\n`);
}

function writeStatMarker(root, {
  dimension_id = "backup",
  encryption_domain_id = "domain-a",
  project_id = "demo-room",
  display_name = "Demo Room",
  snapshot_id = "jat-1",
  workspace_signature = "b".repeat(64),
  capture_policy_sha256 = require("./dirty").loadCapturePolicy(root).sha256,
} = {}) {
  fs.writeFileSync(path.join(root, ".josh-room.json"), `${JSON.stringify({
    format_version: 3,
    dimension_id,
    encryption_domain_id,
    project_id,
    display_name,
    snapshot_id,
    workspace_path_sha256: sha256Hex(path.resolve(root)),
    workspace_signature,
    signature_algorithm: "josh-room-stat-v1",
    capture_policy_sha256,
  })}\n`);
}

function createSpawnHarness(respond) {
  const calls = [];
  function spawn(command, args, options) {
    const child = new EventEmitter();
    child.pid = 1000 + calls.length;
    child.stdin = new EventEmitter();
    child.stdin.end = (value) => { child.stdinPayload = value; };
    child.stdout = new EventEmitter();
    child.stderr = new EventEmitter();
    child.kill = (signal = "SIGTERM") => {
      child.killed = signal;
      if (!child.closed) {
        child.closed = true;
        child.emit("close", null, signal);
      }
    };
    child.closeWith = ({ stdout = "", stderr = "", code = 0 } = {}) => {
      if (child.closed) return;
      if (stdout) child.stdout.emit("data", Buffer.from(stdout));
      if (stderr) child.stderr.emit("data", Buffer.from(stderr));
      child.closed = true;
      child.emit("close", code);
    };
    calls.push({ command, args, options, child });
    const response = respond({ command, args, options, child, calls });
    const receiptIndex = args.indexOf("--receipt-file");
    const artifactIndex = args.indexOf("--artifact");
    if (!response?.skipReceipt && receiptIndex >= 0 && artifactIndex >= 0 && !fs.existsSync(args[receiptIndex + 1])) {
      fs.writeFileSync(args[receiptIndex + 1], JSON.stringify({
        verification: { valid: true },
        artifactDigest: args[artifactIndex + 1],
        exitCode: 0,
      }));
    }
    if (response?.autoClose !== false) {
      setImmediate(() => child.closeWith(response));
    }
    return child;
  }
  return { calls, spawn };
}

async function createLocalFallbackFixture(t, { fail = false } = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-local-fallback-regression-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const controllerRoot = path.join(root, "controller");
  const jatRoot = path.join(root, "runtime", "jat", "a".repeat(40));
  fs.mkdirSync(controllerRoot, { recursive: true });
  fs.mkdirSync(jatRoot, { recursive: true });
  fs.writeFileSync(path.join(controllerRoot, "controller.py"), "# synthetic\n");
  fs.writeFileSync(path.join(jatRoot, "robot.yaml"), "tasks: {}\n");
  fs.writeFileSync(path.join(jatRoot, ".josh-room-source"), `${"a".repeat(40)}\n`);
  const artifact = "sha256:" + "c".repeat(64);
  const spawnHarness = createSpawnHarness(({ command, args, options }) => {
    if (args[0] === "env" && args[1] === "publish") {
      return {
        stdout: JSON.stringify({
          verification: { valid: true },
          artifactDigest: artifact,
          specificationDigest: "sha256:" + "d".repeat(64),
          legacyBlueprintKey: "local",
        }),
      };
    }
    if (args[0] === "--no-build" && args[1] === "env") {
      if (fail) return { stderr: "unavailable", code: 1, skipReceipt: true };
      if (args.includes("josh_room")) {
        return { stdout: JSON.stringify({ ok: true, operation: args[args.indexOf("josh_room") + 1] }) };
      }
      return { stdout: "" };
    }
    throw new Error(`unexpected fallback command: ${command} ${args.join(" ")}`);
  });
  const { vscode, warningResponses, statusItem } = createVscodeMock(root);
  const extension = loadExtension(vscode, spawnHarness.spawn);
  warningResponses.push("Build Locally");
  const context = {
    globalStorageUri: { fsPath: root },
    extensionPath: __dirname,
    extension: { packageJSON: extensionPackageJson },
    secrets: { get: async () => undefined },
  };
  const manifest = {
    extension_version: "0.1.25",
    jat: {
      git_sha: "a".repeat(40),
      source_archive: {
        asset: "josh-all-the-things.tar.gz",
        url: "https://api.github.com/repos/joshyorko/josh-all-the-things/tarball/" + "a".repeat(40),
        sha256: "a".repeat(64),
      },
      environment_artifact: { digest: "sha256:" + "b".repeat(64) },
    },
    controller: { source_sha256: managedRuntime.sourceDigest(controllerRoot) },
  };
  const rcc = { executable: "/private/managed/rcc", version: "v18.19.5", platform: "linux-x64" };
  const jat = { jatRoot, sourceSha: manifest.jat.git_sha };
  const error = new Error("environment is incompatible");
  error.fallbackReason = "environment-compatibility";
  const ready = extension.__test__.localRuntimeState(
    context, manifest, rcc, error, { event() {} }, controllerRoot,
  );
  if (fail) {
    await assert.rejects(ready);
    assert.equal(managedRuntime.readLocalFallbackRecord(context), undefined);
    return;
  }
  const state = await ready;
  extension.__test__.setRuntimeForTests(undefined);
  extension.__test__.setExtensionContextForTests(context);
  extension.__test__.setRuntimeReadinessForTests(state);
  extension.__test__.setStatusItem(statusItem);
  return { root, context, controllerRoot, jatRoot, manifest, rcc, jat, error, state, artifact, spawnHarness, extension };
}

function createVscodeMock(workspaceFolder, textDocuments = [], settings = {}) {
  const quickPickCalls = [];
  const openDialogCalls = [];
  const inputBoxCalls = [];
  const infoCalls = [];
  const errorCalls = [];
  const warningCalls = [];
  const openExternalCalls = [];
  const executeCalls = [];
  const commandCallbacks = new Map();
  const watcherCallbacks = [];
  const quickPickResponses = [];
  const openDialogResponses = [];
  const inputBoxResponses = [];
  const infoResponses = [];
  const warningResponses = [];
  const progressCalls = [];
  const progressReports = [];
  const logLines = [];
  const treeViewCalls = [];
  const statusItem = {
    text: "",
    tooltip: "",
    command: "",
    show() {},
    hide() {},
  };
  const outputChannel = {
    info() {},
    warn() {},
    error() {},
    appendLine(line) { logLines.push(line); },
    show() { outputChannel.shown = true; },
  };
  return {
    vscode: {
      Uri: {
        file: (fsPath) => ({ fsPath }),
        parse: (value) => ({ value }),
      },
      StatusBarAlignment: { Left: 0 },
      ProgressLocation: { Notification: 0 },
      RelativePattern: class RelativePattern {
        constructor(base, pattern) {
          this.base = base;
          this.pattern = pattern;
        }
      },
      TreeItemCollapsibleState: { None: 0, Collapsed: 1, Expanded: 2 },
      ThemeIcon: class ThemeIcon {
        constructor(id) {
          this.id = id;
        }
      },
      TreeItem: class TreeItem {
        constructor(label, collapsibleState) {
          this.label = label;
          this.collapsibleState = collapsibleState;
        }
      },
      MarkdownString: class MarkdownString {
        constructor() { this.value = ""; }
        appendCodeblock(value) { this.value += value; }
        appendMarkdown(value) { this.value += value; }
      },
      DataTransferItem: class DataTransferItem {
        constructor(value) {
          this.value = value;
        }
        async asString() {
          return this.value;
        }
      },
      EventEmitter: class VscodeEventEmitter {
        constructor() {
          this.listeners = [];
          this.event = (listener) => {
            this.listeners.push(listener);
            return { dispose: () => { this.listeners = this.listeners.filter((entry) => entry !== listener); } };
          };
        }
        fire(value) {
          for (const listener of this.listeners) listener(value);
        }
        dispose() { this.listeners = []; }
      },
      env: {
        clipboard: { writeText: async () => {} },
        openExternal: async (uri) => {
          openExternalCalls.push(uri);
          return true;
        },
      },
      workspace: {
        isTrusted: true,
        workspaceFolders: workspaceFolder ? [{ uri: { scheme: "file", fsPath: workspaceFolder } }] : [],
        textDocuments,
        getConfiguration(section) {
          return { get(key, fallback) { return settings[`${section}.${key}`] ?? fallback; } };
        },
        createFileSystemWatcher(pattern) {
          const watcher = {
            pattern,
            didChange: undefined,
            didCreate: undefined,
            didDelete: undefined,
            dispose() {},
            onDidChange(cb) { watcher.didChange = cb; },
            onDidCreate(cb) { watcher.didCreate = cb; },
            onDidDelete(cb) { watcher.didDelete = cb; },
          };
          watcherCallbacks.push(watcher);
          return watcher;
        },
        onDidChangeTextDocument() { return { dispose() {} }; },
        onDidSaveTextDocument() { return { dispose() {} }; },
        onDidCloseTextDocument() { return { dispose() {} }; },
        registerFileSystemProvider() { return { dispose() {} }; },
        onDidRenameFiles() { return { dispose() {} }; },
      },
      window: {
        showOpenDialog: async (options) => {
          openDialogCalls.push(options);
          return openDialogResponses.shift();
        },
        showQuickPick: async (items, options) => {
          quickPickCalls.push({ items, options });
          return quickPickResponses.shift();
        },
        showInputBox: async (options) => {
          inputBoxCalls.push(options);
          return inputBoxResponses.shift();
        },
        showInformationMessage: async (...args) => {
          infoCalls.push(args);
          return infoResponses.shift();
        },
        showErrorMessage: async (...args) => {
          errorCalls.push(args);
          return undefined;
        },
        showWarningMessage: async (...args) => {
          warningCalls.push(args);
          return warningResponses.shift();
        },
        withProgress: async (options, task) => {
          const listeners = [];
          const token = {
            isCancellationRequested: false,
            onCancellationRequested(callback) {
              listeners.push(callback);
              return { dispose: () => listeners.splice(listeners.indexOf(callback), 1) };
            },
            cancel() {
              if (token.isCancellationRequested) return;
              token.isCancellationRequested = true;
              for (const callback of [...listeners]) callback();
            },
          };
          progressCalls.push({ options, token });
          return task({ report: (value) => progressReports.push(value) }, token);
        },
        createStatusBarItem: () => statusItem,
        createOutputChannel: () => outputChannel,
        createTreeView: (id, options) => {
          treeViewCalls.push({ id, options });
          return { dispose() {} };
        },
        createTerminal: () => ({ show() {}, sendText() {}, dispose() {} }),
        onDidCloseTerminal() { return { dispose() {} }; },
      },
      commands: {
        registerCommand(name, callback) {
          commandCallbacks.set(name, callback);
          return { dispose() {} };
        },
        executeCommand: async (name, ...args) => {
          executeCalls.push([name, ...args]);
          if (name === "vscode.openFolder") return undefined;
          return undefined;
        },
      },
      quickPickResponses,
      openDialogResponses,
      inputBoxResponses,
      infoResponses,
      warningResponses,
    },
    statusItem,
    outputChannel,
    quickPickCalls,
    openDialogCalls,
    inputBoxCalls,
    infoCalls,
    errorCalls,
    warningCalls,
    openExternalCalls,
    executeCalls,
    commandCallbacks,
    watcherCallbacks,
    quickPickResponses,
    openDialogResponses,
    inputBoxResponses,
    infoResponses,
    warningResponses,
    progressCalls,
    progressReports,
    logLines,
    treeViewCalls,
  };
}

function syntheticServeEndpoints(mode = "files") {
  return {
    mode,
    fileserver_url: mode !== "registry" ? "http://127.0.0.1:41257" : null,
    registry_url: mode !== "files" ? "http://127.0.0.1:41258" : null,
    fileserver_bind: mode !== "registry" ? "all-interfaces" : null,
    registry_bind: mode !== "files" ? "loopback" : null,
  };
}

function loadExtension(vscodeMock, spawnMock, registryMock) {
  const originalLoad = Module._load;
  const targets = [
    require.resolve("./extension"),
    require.resolve("./dirty"),
    require.resolve("./registry"),
    require.resolve("./progress"),
    require.resolve("./runtime"),
  ];
  for (const target of targets) delete require.cache[target];
  Module._load = function patchedLoad(request, parent, isMain) {
    if (request === "vscode") return vscodeMock;
    if (request === "child_process") return { spawn: spawnMock };
    if (request === "./registry") {
      return {
        ...originalLoad(request, parent, isMain),
        waitForServeStartup: async (_file, { mode }) => syntheticServeEndpoints(mode === "auto" ? "files" : mode),
        probeRegistry: async () => ({ repositories: ["demo/app"] }),
        ...registryMock,
      };
    }
    return originalLoad(request, parent, isMain);
  };
  try {
    const extension = require("./extension");
    extension.__test__.setRuntimeForTests({
      command: "/test/managed-rcc",
      args: (args) => [...args, "--json"],
      env: {},
      jatRoot: path.join(os.tmpdir(), "josh-room-test-jat"),
    });
    return extension;
  } finally {
    Module._load = originalLoad;
  }
}

function loadExtensionWithRealProcesses(vscodeMock) {
  const originalLoad = Module._load;
  const targets = [require.resolve("./extension"), require.resolve("./runtime")];
  for (const target of targets) delete require.cache[target];
  Module._load = function patchedLoad(request, parent, isMain) {
    if (request === "vscode") return vscodeMock;
    return originalLoad(request, parent, isMain);
  };
  try {
    return require("./extension");
  } finally {
    Module._load = originalLoad;
  }
}

function preparedCatalogFixture(t) {
  const root = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "catalog-preparation-")));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const { vscode } = createVscodeMock(root);
  const extension = loadExtensionWithRealProcesses(vscode);
  const hook = extension.__test__;
  t.after(() => extension.deactivate());
  writeStatMarker(root);
  const marker = path.join(root, ".josh-room.json");
  fs.writeFileSync(marker, JSON.stringify({ ...JSON.parse(fs.readFileSync(marker)), format_version: 4,
    composition_namespace: "1".repeat(32) }));
  fs.writeFileSync(path.join(root, ".josh-room-composition.json"), "{}");
  const controllerRoot = path.join(root, "controller");
  fs.mkdirSync(controllerRoot);
  const source = path.join(controllerRoot, "module.py");
  fs.writeFileSync(source, "# initial");
  const executable = path.join(root, "owned-rcc");
  fs.writeFileSync(executable, `#!${process.execPath}
    if (!process.argv.includes("--save-session") || process.env.JOSH_ROOM_PROVIDER_CREDENTIALS
        || process.env.JOSH_ROOM_ENCRYPTION_MATERIAL) process.exit(2);
    console.log(JSON.stringify({ save: 1, stage: "ready" }));
    process.stdin.resume();
  `, { mode: 0o700 });
  const state = {
    mode: "artifact", controllerRoot, sessionSource: hook.controllerSourceVersion(controllerRoot),
    rcc: { executable, version: "v18.20.2", platform: "linux-x64" },
    controller: { artifact: "sha256:" + "a".repeat(64) },
  };
  hook.setExtensionContextForTests({ extensionPath: __dirname, globalStorageUri: { fsPath: path.join(root, "storage") },
    extension: { packageJSON: extensionPackageJson }, secrets: { get: () => assert.fail("idle credential read") } });
  hook.setRuntimeReadinessForTests(state);
  return { root, vscode, extension, hook, source, state };
}

test("a prepared controller closes on unreadable or replaced source and on runtime invalidation",
  { skip: process.platform !== "linux" }, async t => {
    const { root, hook, source, state } = preparedCatalogFixture(t);
    for (const damage of ["symlink", "replace", "invalidate"]) {
      hook.setRuntimeReadinessForTests(state);
      await hook.runtimeFor(root);
      const session = hook.preparedSave();
      assert.ok(session && await session.started);
      if (damage === "invalidate") {
        hook.setRuntimeReadinessForTests(undefined);
      } else {
        if (damage === "replace") fs.writeFileSync(source, "# changed");
        else {
          fs.unlinkSync(source);
          fs.symlinkSync(path.join(root, "absent"), source);
        }
        await assert.rejects(hook.runtimeFor(root), /installed controller changed/);
        fs.unlinkSync(source);
        fs.writeFileSync(source, "# initial");
      }
      assert.equal(hook.preparedSave(), undefined);
      await session.finished;
      assert.equal(session.stage, "closed");
    }
  });

test("an untrusted or mismatched workspace cannot prewarm the Save controller",
  { skip: process.platform !== "linux" }, async t => {
    const { root, hook, state, vscode } = preparedCatalogFixture(t);
    vscode.workspace.isTrusted = false;
    await hook.runtimeFor(root);
    assert.equal(hook.preparedSave(), undefined);
    vscode.workspace.isTrusted = true;
    const marker = path.join(root, ".josh-room.json");
    fs.writeFileSync(marker, JSON.stringify({ ...JSON.parse(fs.readFileSync(marker)),
      workspace_path_sha256: "0".repeat(64) }));
    hook.setRuntimeReadinessForTests(state);
    await hook.runtimeFor(root);
    assert.equal(hook.preparedSave(), undefined);
    hook.setRuntimeReadinessForTests(state);
    writeStatMarker(root, { project_id: "ordinary" });
    await hook.runtimeFor(root);
    assert.equal(hook.preparedSave(), undefined);
  });

test("late readiness after deactivation never starts a Save process",
  { skip: process.platform !== "linux" }, async t => {
    const { root, hook, extension, state } = preparedCatalogFixture(t);
    let ready;
    hook.setRuntimeReadinessForTests(new Promise(resolve => { ready = resolve; }));
    const acquiring = hook.runtimeFor(root);
    await extension.deactivate();
    ready(state);
    await assert.rejects(acquiring, /cancel/i);
    assert.equal(hook.preparedSave(), undefined);
  });

function stubRuntimeAcquisition(t, extension, acquire) {
  extension.__test__.setRuntimeForTests(undefined);
  const runtime = require("./runtime");
  const originals = { ensureManagedRcc: runtime.ensureManagedRcc, readManifest: runtime.readManifest,
    sourceDigest: runtime.sourceDigest, ensureJatRuntime: runtime.ensureJatRuntime,
    verifyJatArtifact: runtime.verifyJatArtifact, ensureJatSource: runtime.ensureJatSource };
  runtime.sourceDigest = () => "e".repeat(64);
  runtime.readManifest = () => ({ controller: { source_sha256: runtime.sourceDigest() }, jat: { git_sha: "a".repeat(40) } });
  runtime.verifyJatArtifact = async () => "sha256:" + "b".repeat(64);
  runtime.ensureJatSource = async () => "/synthetic/jat";
  t.after(() => Object.assign(runtime, originals));
  let starts = 0;
  runtime.ensureManagedRcc = async (_context, _manifest, options) => {
    starts += 1;
    options.onProgress?.({ message: "Downloading RCC" });
    return { executable: "/synthetic/managed-rcc", version: "v18.19.5" };
  };
  runtime.ensureJatRuntime = async (_context, _manifest, _rcc, options) => {
    options.onProgress?.({ message: "Importing controller Environment Artifact" });
    options.onOutput?.("stdout", '{"private":"synthetic-private-result"}\n');
    options.onOutput?.("stderr", "RCC importing environment\nBearer synthetic-");
    options.onOutput?.("stderr", "runtime-token\n");
    await acquire?.(options, starts);
    return { artifact: "sha256:" + "b".repeat(64) };
  };
  return { get starts() { return starts; } };
}

function activateTestExtension(extension, root, vscode, values = new Map()) {
  const context = {
    extensionPath: root, globalStorageUri: { fsPath: root }, subscriptions: [],
    extension: { packageJSON: extensionPackageJson },
    secrets: { get: async (key) => values.get(key), store: async (key, value) => values.set(key, value) },
  };
  extension.activate(context);
  return context;
}

test("extension backend commands use the managed RCC controller boundary", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-managed-command-test-"));
  const { vscode, statusItem, errorCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => ({ stdout: JSON.stringify({ ok: true }) }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setRuntimeForTests({
    command: "/private/runtime/rcc",
    args: (args) => ["run", "-r", "/private/controller/robot.yaml", "-t", "Josh Room", "--", ...args, "--json"],
    env: { ROBOCORP_HOME: "/private/runtime/robocorp", RCC_HOLOTREE_MODE: "private" },
  });

  await extension.__test__.runJoshRoom(["status"], root);

  assert.equal(spawnHarness.calls[0].command, "/private/runtime/rcc");
  assert.deepEqual(spawnHarness.calls[0].args.slice(0, 6), [
    "run", "-r", "/private/controller/robot.yaml", "-t", "Josh Room", "--",
  ]);
  assert.equal(spawnHarness.calls[0].options.env.ROBOCORP_HOME, "/private/runtime/robocorp");
  assert.equal(spawnHarness.calls[0].options.env.RCC_HOLOTREE_MODE, "private");
  assert.notEqual(spawnHarness.calls[0].command, "josh-room");
});

test("managed extension controller invocation keeps receipt handling and stream inheritance", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-managed-argv-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args, options }) => {
    const receiptIndex = args.indexOf("--receipt-file");
    fs.writeFileSync(args[receiptIndex + 1], JSON.stringify({
      verification: { valid: true },
      artifactDigest: "sha256:" + "b".repeat(64),
      exitCode: 0,
    }));
    fs.writeFileSync(options.env.JOSH_ROOM_RESULT_FILE, '{"ok":true,"operation":"status"}');
    return { stdout: "" };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setRuntimeForTests(undefined);
  extension.__test__.setExtensionContextForTests({
    extensionPath: root,
    globalStorageUri: { fsPath: root },
    extension: { packageJSON: extensionPackageJson },
    secrets: { get: async () => undefined },
  });
  extension.__test__.setRuntimeReadinessForTests(Promise.resolve({
    rcc: { executable: "/private/runtime/rcc" },
    controller: { artifact: "sha256:" + "b".repeat(64) },
    controllerRoot: "/private/controller",
    mode: "managed",
  }));

  assert.deepEqual(await extension.__test__.runJoshRoom(["status"], root), { ok: true, operation: "status" });
  const args = spawnHarness.calls[0].args;

  assert.equal(args.includes("--inherit-streams"), true);
  assert.equal(args.includes("--receipt-file"), true);
  assert.equal(args.includes("--json"), true);
  assert.deepEqual(args.slice(args.indexOf("--") + 1, args.indexOf("--") + 4), ["python", "-m", "josh_room"]);
});
test("managed extension controller execution requires a matching RCC receipt", async () => {
  for (const receipt of [undefined, { artifactDigest: "sha256:" + "c".repeat(64), exitCode: 0, verification: { valid: true } }, { artifactDigest: "sha256:" + "b".repeat(64), exitCode: 0, verification: { valid: false } }]) {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-managed-receipt-required-"));
    const { vscode, statusItem } = createVscodeMock(root);
    const spawnHarness = createSpawnHarness(({ args }) => {
      if (receipt) {
        const receiptIndex = args.indexOf("--receipt-file");
        fs.writeFileSync(args[receiptIndex + 1], JSON.stringify(receipt));
      }
      return receipt ? { stdout: "" } : { stdout: "", skipReceipt: true };
    });
    const extension = loadExtension(vscode, spawnHarness.spawn);
    extension.__test__.setStatusItem(statusItem);
    extension.__test__.setRuntimeForTests(undefined);
    extension.__test__.setExtensionContextForTests({
      extensionPath: root,
      globalStorageUri: { fsPath: root },
      extension: { packageJSON: extensionPackageJson },
      secrets: { get: async () => undefined },
    });
    extension.__test__.setRuntimeReadinessForTests(Promise.resolve({
      rcc: { executable: "/private/runtime/rcc" },
      controller: { artifact: "sha256:" + "b".repeat(64) },
      controllerRoot: "/private/controller",
      mode: "managed",
    }));
    await assert.rejects(
      extension.__test__.runJoshRoom(["status"], root),
      /controller receipt/,
    );
  }
});

test("Windows terminal launch passes environment through terminal options", () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-windows-terminal-test-"));
  const { vscode } = createVscodeMock(root);
  const extension = loadExtension(vscode, () => { throw new Error("spawn must not run"); });
  const launch = extension.__test__.buildTerminalLaunch(
    {
      command: "C:\\Program Files\\Josh Room\\rcc.exe",
      args: (args) => ["--no-build", "env", "exec", "--", ...args],
    },
    ["jat", "serve", "--haul", "C:\\Users\\Josh\\Room Files\\images.tar.zst"],
    {
      JOSH_ROOM_EXTENSION_MODE: "1",
      JOSH_ROOM_PROGRESS_FILE: "C:\\Users\\Josh\\AppData\\Local\\progress.jsonl",
      PATH: "C:\\managed;C:\\Windows\\System32",
    },
    "win32",
  );

  assert.doesNotMatch(launch.command, /JOSH_ROOM_EXTENSION_MODE=/);
  assert.doesNotMatch(launch.command, /JOSH_ROOM_PROGRESS_FILE=/);
  assert.match(launch.command, /^"C:\\Program Files\\Josh Room\\rcc\.exe"/);
  assert.equal(launch.environment.JOSH_ROOM_EXTENSION_MODE, "1");
  assert.equal(launch.environment.PATH, "C:\\managed;C:\\Windows\\System32");
});

test("restore destination names reject Windows separators, drives, UNC paths, and dot segments", () => {
  const { vscode } = createVscodeMock(os.tmpdir());
  const extension = loadExtension(vscode, () => { throw new Error("spawn must not run"); });
  const safe = extension.__test__.isSafeRestoreName;
  assert.equal(safe("room-01"), true);
  for (const value of ["..", ".", "..\\outside", ".. /outside", "C:\\outside", "C:/outside", "\\\\server\\share", "/outside", "room/name", "room\\name", "room\0name"]) {
    assert.equal(safe(value), false, value);
  }
});

test("Windows child cancellation terminates the child directly", () => {
  const { vscode } = createVscodeMock(os.tmpdir());
  const extension = loadExtension(vscode, () => { throw new Error("spawn must not run"); });
  const originalKill = process.kill;
  let killed;
  process.kill = () => { throw new Error("negative process-group kill is forbidden on Windows"); };
  try {
    extension.__test__.terminateChild({ pid: 123, kill: (signal) => { killed = signal; } }, "win32");
  } finally {
    process.kill = originalKill;
  }
  assert.equal(killed, "SIGTERM");
});

test("JAT source acquisition is lazy and limited to JAT-backed operations", () => {
  const { vscode } = createVscodeMock(os.tmpdir());
  const extension = loadExtension(vscode, () => { throw new Error("spawn must not run"); });
  const needsJat = extension.__test__.operationNeedsJat;
  assert.equal(needsJat(["dimensions", "list"]), false);
  assert.equal(needsJat(["auth", "status"]), false);
  assert.equal(needsJat(["status"]), false);
  assert.equal(needsJat(["snapshot", "create"]), true);
  assert.equal(needsJat(["snapshot", "inspect"]), false);
  assert.equal(needsJat(["snapshot", "export"]), true);
  assert.equal(needsJat(["snapshot", "serve"]), true);
  assert.equal(needsJat(["snapshot", "extract"]), true);
  assert.equal(needsJat(["hydrate"]), true);
  assert.equal(needsJat(["serve"]), true);
  assert.equal(needsJat(["jat", "build"]), true);
  assert.equal(needsJat(["doctor"]), true);
  assert.equal(needsJat(["enter"]), true);
});

test("initial readiness acquires one shared JAT artifact and defers its source", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-lazy-jat-startup-"));
  const { vscode } = createVscodeMock(root);
  const extension = loadExtension(vscode, () => { throw new Error("spawn must not run"); });
  const liveRuntime = require("./runtime");
  const originals = {
    readManifest: liveRuntime.readManifest,
    ensureManagedRcc: liveRuntime.ensureManagedRcc,
    ensureJatSource: liveRuntime.ensureJatSource,
    ensureJatRuntime: liveRuntime.ensureJatRuntime,
  };
  let sourceCalls = 0;
  let jatCalls = 0;
  liveRuntime.readManifest = () => ({
    schema_version: 1,
    extension_version: "test",
    rcc: { version: "v18.19.5", platforms: {} },
    controller: { source_sha256: liveRuntime.sourceDigest(path.join(__dirname, "runtime", "controller")) },
    jat: { git_sha: "a".repeat(40) },
  });
  liveRuntime.ensureManagedRcc = async () => ({ executable: "/managed/rcc", version: "v18.19.5" });
  liveRuntime.ensureJatSource = async () => { sourceCalls += 1; };
  liveRuntime.ensureJatRuntime = async (context, manifest, rcc, options) => {
    assert.equal(await options.ensureSource(context, manifest.jat), undefined);
    jatCalls += 1;
    return { artifact: "sha256:" + "c".repeat(64) };
  };
  try {
    const state = await extension.__test__.initializeManagedRuntime(
      { globalStorageUri: { fsPath: root }, extensionPath: __dirname },
      { event() {} },
    );
    assert.equal(sourceCalls, 0);
    assert.equal(jatCalls, 1);
    assert.equal(state.controller, state.jat);
    assert.equal(state.jat.jatRoot, undefined);
  } finally {
    Object.assign(liveRuntime, originals);
  }
});

test("cached managed JAT operations reverify after source materialization is removed", async (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-managed-jat-reverify-"));
  const { vscode } = createVscodeMock(root);
  const extension = loadExtension(vscode, () => { throw new Error("spawn must not run"); });
  const runtime = require("./runtime");
  const originals = {
    ensureJatSource: runtime.ensureJatSource,
    verifyJatArtifact: runtime.verifyJatArtifact,
    ensureJatRuntime: runtime.ensureJatRuntime,
  };
  let sourceCalls = 0;
  let verifyCalls = 0;
  let reacquireCalls = 0;
  runtime.ensureJatSource = async () => {
    sourceCalls += 1;
    fs.mkdirSync(root, { recursive: true });
    return root;
  };
  runtime.verifyJatArtifact = async () => {
    verifyCalls += 1;
    assert.equal(fs.existsSync(root), true);
  };
  runtime.ensureJatRuntime = async () => {
    reacquireCalls += 1;
    return { artifact: "sha256:" + "c".repeat(64), jatRoot: root };
  };
  t.after(() => Object.assign(runtime, originals));
  const state = {
    mode: "managed",
    manifest: { jat: { git_sha: "a".repeat(40) } },
    rcc: { executable: "/managed/rcc", version: "v18.19.5" },
    controller: { artifact: "sha256:" + "c".repeat(64) },
    jat: { artifact: "sha256:" + "c".repeat(64), jatRoot: root },
  };
  const context = { globalStorageUri: { fsPath: root }, extensionPath: root };
  await extension.__test__.ensureJatForState(context, state);
  fs.rmSync(root, { recursive: true, force: true });
  await extension.__test__.ensureJatForState(context, state);
  assert.equal(sourceCalls, 2);
  assert.equal(verifyCalls, 2);
  assert.equal(reacquireCalls, 0);
});

test("extension consumes the private controller result receipt when RCC suppresses stdout", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-result-receipt-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ options }) => {
    fs.writeFileSync(options.env.JOSH_ROOM_RESULT_FILE, '{"ok":true,"operation":"status"}');
    return { stdout: "" };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);

  const result = await extension.__test__.runJoshRoom(["status"], root);

  assert.deepEqual(result, { ok: true, operation: "status" });
});

for (const receiptExit of [0, 130]) test(`managed Save retains typed partial across cancellation boundary, receipt=${receiptExit}`, async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-managed-agent-partial-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const { vscode } = createVscodeMock(root);
  const artifact = "sha256:" + "b".repeat(64);
  const plan = { format: "josh-room.save-agent-plan.v2", attempt_id: "1".repeat(64), workspace_candidate_id: "c".repeat(32),
    target_scope_sha256: "2".repeat(64), workspace_content_sha256: "3".repeat(64), capture_policy_sha256: "4".repeat(64),
    workspace_signature: "5".repeat(64), reviewed_point: null, digest: "6".repeat(64),
    entries: [{ tool: "codex", profile_ref: "7".repeat(64), content_sha256: "8".repeat(64), authority_sha256: "9".repeat(64), new_point_capture_id: "a".repeat(64), existing_point: null }] };
  const workspace = { ok: true, status: "saved", snapshot_id: "exact-point", project_id: "synthetic-room", data_added_bytes: 0 };
  const partial = { ok: false, error: "agent-save-partial", attempt_id: plan.attempt_id, candidate_logical_jat_id: "exact-point",
    workspace_result: workspace, cancelled: true, reconciliation_required: true,
    agent_result: { ok: false, state: "uncertain", entries: [{ tool: "codex", capture_id: "a".repeat(64), data_uploaded: 13 }] } };
  const token = { isCancellationRequested: false, onCancellationRequested: () => ({ dispose() {} }) };
  let privateResult;
  const spawnHarness = createSpawnHarness(({ args, options }) => {
    assert.deepEqual(JSON.parse(args[args.indexOf("--agent-plan") + 1]), plan);
    fs.writeFileSync(args[args.indexOf("--receipt-file") + 1], JSON.stringify({ verification: { valid: true }, artifactDigest: artifact, exitCode: receiptExit }));
    privateResult = options.env.JOSH_ROOM_RESULT_FILE;
    fs.writeFileSync(privateResult, JSON.stringify(partial));
    token.isCancellationRequested = true;
    return { code: receiptExit, stdout: "" };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setRuntimeForTests({ command: "/test/rcc", args: (args, receipt) => [...args, "--artifact", artifact, "--receipt-file", receipt],
    env: {}, controllerArtifact: artifact, jatRoot: root });
  await assert.rejects(extension.__test__.runJoshRoom(["snapshot", "create", "synthetic-room", "--agent-plan", JSON.stringify(plan)], root, token), error => {
    assert.equal(error.result.error, "agent-save-partial");
    assert.equal(error.result.attempt_id, plan.attempt_id);
    assert.deepEqual(error.result.workspace_result, workspace);
    assert.equal(error.result.cancelled, true);
    assert.equal(error.result.agent_result.entries[0].data_uploaded, 13);
    return true;
  });
  assert.equal(fs.existsSync(privateResult), false);
});

test("failed Save exposes its operation stage and reason", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-save-diagnostic-test-"));
  const { vscode } = createVscodeMock(root);
  const diagnostic = "Save failed at snapshot-verification: snapshot contains an unsafe symlink";
  const spawnHarness = createSpawnHarness(() => ({
    code: 2,
    stdout: JSON.stringify({ ok: false, error: "save-failed", stage: "snapshot-verification", diagnostic }),
  }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  try {
    await assert.rejects(extension.__test__.runJoshRoom(["snapshot", "create", "synthetic-room"], root), (error) => {
      assert.match(error.message, /snapshot-verification/);
      assert.match(error.message, /snapshot contains an unsafe symlink/);
      assert.equal(error.diagnostic, diagnostic);
      return true;
    });
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test("failed controller result exposes bounded layered statuses and one redacted JAT diagnostic", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-layered-failure-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const actionable = "archive member has unsupported member type: symlink";
  const secret = "Bearer synthetic-controller-token";
  const originalArgv = [
    "jat", "restore", "https://user:pw@example.invalid/x?token=secret#fragment",
    "--secret-key=sekret", "--secret-key", "sekret", "MINIO_SECRET_TOKEN=sekret", secret,
  ];
  const originalResult = {
    ok: false,
    error: `JAT restore failed with exit 1 (Bearer synthetic-result-token) ${actionable}; retry ${actionable}` + "y".repeat(10000),
    jat: { exit_status: 1, argv: originalArgv, diagnostic: actionable, diagnostics: actionable },
  };
  const spawnHarness = createSpawnHarness(() => ({
    code: 2,
    stderr: `${secret}\ncontroller stderr detail ${"x".repeat(10000)}\n`,
    stdout: JSON.stringify(originalResult),
  }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);

  await assert.rejects(
    extension.__test__.runJoshRoom(["hydrate", "demo-room"], root),
    (error) => {
      assert.match(error.message, new RegExp(actionable));
      assert.equal(error.message.match(new RegExp(actionable, "g")).length, 1);
      assert.equal(error.controller_exit_status, 2);
      assert.equal(error.jat_exit_status, 1);
      assert.equal(error.diagnostic, actionable);
      assert.doesNotMatch(error.message, /synthetic-result-token/);
      assert.ok(error.message.length <= 4096);
      assert.equal(error.message.match(new RegExp(actionable, "g")).length, 1);
      assert.ok(error.controller_stderr.length <= 4096);
      assert.doesNotMatch(error.controller_stderr, /synthetic-controller-token/);
      assert.equal(error.result.controller_exit_status, 2);
      assert.equal(error.result.jat_exit_status, 1);
      assert.doesNotMatch(JSON.stringify(error.result), /synthetic-result-token/);
      assert.doesNotMatch(JSON.stringify(error.result), /user:pw|token=secret|fragment|sekret/);
      assert.deepEqual(error.result.jat.argv, [
        "jat", "restore", "https://example.invalid/x/[REDACTED]",
        "--secret-key=[REDACTED]", "--secret-key", "[REDACTED]",
        "MINIO_SECRET_TOKEN=[REDACTED]", "Bearer [REDACTED]",
      ]);
      return true;
    },
  );
  assert.deepEqual(originalResult.jat.argv, originalArgv);
});

test("nonzero RCC receipt preserves the sanitized structured JAT failure", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-failed-rcc-jat-receipt-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const artifact = "sha256:" + "b".repeat(64);
  const actionable = "archive member workspace/example-project/service/.venv/bin/python has an absolute symlink target";
  const secret = "Bearer synthetic-rcc-token";
  const spawnHarness = createSpawnHarness(({ args, options }) => {
    fs.writeFileSync(args[args.indexOf("--receipt-file") + 1], JSON.stringify({
      verification: { valid: true },
      artifactDigest: artifact,
      exitCode: 2,
      error: { message: `Controller failed for /home/synthetic-user/private-room: ${secret}` },
    }));
    fs.writeFileSync(options.env.JOSH_ROOM_RESULT_FILE, JSON.stringify({
      ok: false,
      error: `JAT build failed: ${actionable}; source /home/synthetic-user/private-room`,
      jat: { exit_status: 1, diagnostic: actionable },
    }));
    return { code: 2, stdout: "" };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setRuntimeForTests({
    command: "/test/rcc",
    args: (args, receipt) => [...args, "--artifact", artifact, "--receipt-file", receipt],
    env: {},
    controllerArtifact: artifact,
    jatRoot: root,
  });

  await assert.rejects(extension.__test__.runJoshRoom(["jat", "build"], root), (error) => {
    assert.ok(error.message.includes(actionable), error.message);
    assert.equal(error.controller_exit_status, 2);
    assert.equal(error.receipt_exit_status, undefined);
    assert.equal(error.jat_exit_status, 1);
    assert.doesNotMatch(JSON.stringify(error), /synthetic-rcc-token|\/home\/synthetic-user/);
    assert.match(JSON.stringify(error), /\[REDACTED PATH\]/);
    return true;
  });
});

test("failed controller result also accepts top-level JAT status and diagnostics", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-top-level-failure-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const actionable = "archive member has unsupported member type: symlink";
  const spawnHarness = createSpawnHarness(() => ({
    code: 2,
    stderr: "controller stderr detail",
    stdout: JSON.stringify({
      ok: false,
      error: "JAT restore failed with exit 1",
      exit_status: 1,
      diagnostic: actionable,
      diagnostics: actionable,
    }),
  }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);

  await assert.rejects(
    extension.__test__.runJoshRoom(["hydrate", "demo-room"], root),
    (error) => {
      assert.equal(error.controller_exit_status, 2);
      assert.equal(error.jat_exit_status, 1);
      assert.equal(error.message.match(new RegExp(actionable, "g")).length, 1);
      return true;
    },
  );
});

test("Save exposes inner capture evidence instead of the RCC final wrapper", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-capture-evidence-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const artifact = "sha256:" + "b".repeat(64);
  const cause = "artifact is not local and no provider was supplied";
  const spawnHarness = createSpawnHarness(({ args, options }) => {
    fs.writeFileSync(args[args.indexOf("--receipt-file") + 1], JSON.stringify({
      verification: { valid: true },
      artifactDigest: artifact, exitCode: 2,
    }));
    fs.writeFileSync(options.env.JOSH_ROOM_RESULT_FILE, JSON.stringify({
      ok: false, error: "rcc-capture-failed", stage: "rcc-component-capture",
      command: "rcc env acquire", exit_status: 1, diagnostic: cause,
      stdout: cause, stderr: `[rcc] exit status will be: 1! /home/synthetic-user/private`,
    }));
    return { code: 2, stdout: "", stderr: "[rcc] exit status will be: 2!" };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setRuntimeForTests({
    command: "/test/rcc",
    args: (args, receipt) => [...args, "--artifact", artifact, "--receipt-file", receipt],
    env: {}, controllerArtifact: artifact, jatRoot: root,
  });
  await assert.rejects(extension.__test__.runJoshRoom(["snapshot", "create", "synthetic"], root), (error) => {
    assert.ok(error.message.includes(cause), error.message);
    assert.equal(error.controller_exit_status, 2);
    assert.equal(error.result.exit_status, 1);
    assert.equal(error.result.stage, "rcc-component-capture");
    assert.equal(error.result.command, "rcc env acquire");
    assert.doesNotMatch(JSON.stringify(error), /\/home\/synthetic-user/);
    assert.ok(error.message.length <= 4096);
    return true;
  });
});

test("Cloudflare authorization remains R2-only", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-encryption-auth-error-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => ({ stdout: JSON.stringify({ ok: true }) }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);

  await assert.rejects(extension.__test__.connectCloudflare({ dimension: { id: "backup", provider: "minio" } }), /R2-only/);
  assert.equal(spawnHarness.calls.length, 0);
});

test("MinIO credentials use VS Code SecretStorage and stay out of controller argv", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-secretstorage-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const values = new Map();
  const secrets = {
    get: async (key) => values.get(key),
    store: async (key, value) => values.set(key, value),
  };
  let providerBroker;
  const spawnHarness = createSpawnHarness(({ args, options }) => {
    if (args[0] === "provider" && args[1] === "connection" && args[2] === "list") {
      return { stdout: JSON.stringify({ ok: true, connections: [] }) };
    }
    if (args[0] === "provider" && args[1] === "connection" && args[2] === "create") {
      return { stdout: JSON.stringify({ ok: true, connection: { id: "secret-minio", provider: "minio", credential_profile: "secret-profile" } }) };
    }
    if (args[0] === "provider" && args[1] === "bucket" && args[2] === "list") {
      return { stdout: JSON.stringify({ ok: true, buckets: ["secret-room"] }) };
    }
    if (args[0] === "provider" && args[1] === "bucket" && args[2] === "check") {
      return { stdout: JSON.stringify({ ok: true, accessible: true }) };
    }
    if (args[0] === "dimensions" && args[1] === "add") return { stdout: JSON.stringify({ ok: true }) };
    if (args[0] === "dimensions" && args[1] === "list") {
      const filename = options.env.JOSH_ROOM_PROVIDER_CREDENTIALS;
      providerBroker = {
        private: Boolean(filename) && (fs.statSync(filename).mode & 0o077) === 0,
        profiles: Object.keys(JSON.parse(fs.readFileSync(filename, "utf8")).profiles),
        runtimeAlias: options.env.JOSH_ROOM_RUNTIME_CREDENTIALS,
      };
      return { stdout: JSON.stringify({ ok: true, dimensions: [] }) };
    }
    throw new Error(`unexpected command: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setExtensionContextForTests({ secrets });
  vscode.quickPickResponses.push(
    { label: "MinIO", provider: "minio" },
    { label: "secret-room", bucket: "secret-room" },
  );
  vscode.inputBoxResponses.push("https://minio.example.invalid:9000", "secret-access", "secret-key");

  assert.equal(await extension.__test__.addStorage(), "added");
  const stored = JSON.parse(values.get("josh-room.credentials.v1"));
  assert.deepEqual(stored.profiles["secret-profile"], {
    "access-key-id": "secret-access",
    "secret-access-key": "secret-key",
  });
  for (const call of spawnHarness.calls) {
    assert.doesNotMatch(call.args.join(" "), /secret-access|secret-key/);
  }
  assert.match(String(spawnHarness.calls.find((call) => call.args[0] === "provider" && call.args[1] === "connection" && call.args[2] === "create").child.stdinPayload), /secret-access/);
  await extension.__test__.runJoshRoom(["dimensions", "list"], root);
  assert.deepEqual(providerBroker, { private: true, profiles: ["secret-profile"], runtimeAlias: undefined });
});

test("real managed extension runner reaches the packaged controller", {
  skip: !process.env.JOSH_ROOM_MANAGED_RUNTIME_ROOT,
}, async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-real-runner-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const extension = loadExtensionWithRealProcesses(vscode);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setExtensionContextForTests({
    extensionPath: __dirname,
    globalStorageUri: { fsPath: process.env.JOSH_ROOM_MANAGED_RUNTIME_ROOT },
    secrets: { get: async () => undefined },
  });
  extension.__test__.setRuntimeForTests(undefined);

  let result;
  try {
    result = await extension.__test__.runJoshRoom(["auth", "status"], root);
  } catch (error) {
    console.error(JSON.stringify({ message: error.message, command: error.command, args: error.args, resultPath: error.resultPath }));
    throw error;
  }

  assert.equal(result.ok, true);
  assert.equal(result.state, "missing");
});

test("real extension process uses an already resolved managed runtime", {
  skip: !process.env.JOSH_ROOM_MANAGED_RUNTIME_ROOT,
}, async () => {
  const storage = process.env.JOSH_ROOM_MANAGED_RUNTIME_ROOT;
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-real-process-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const extension = loadExtensionWithRealProcesses(vscode);
  const rcc = path.join(storage, "runtime/rcc/v18.19.2/linux-x64/rcc");
  const jatRoot = path.join(storage, "runtime/jat/096c5f3c5d735a67f41c4fabbf63e4af1aacadf1");
  const environment = managedRuntime.runtimeEnvironment({
    globalStorageUri: { fsPath: storage },
    extension: { packageJSON: require("./package.json") },
  }, {
    rccExecutable: rcc,
    controllerRoot: path.join(__dirname, "runtime/controller"),
    jatRoot,
    jatArtifact: "sha256:0b5891d1ddc82ffa6dd8d0616b5b77693ec733709492307b2ef947ff0f8f34fb",
    jatSourceSha: "096c5f3c5d735a67f41c4fabbf63e4af1aacadf1",
  }, root);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setRuntimeForTests({
    command: rcc,
    args: (args) => ["run", "--silent", "-r", path.join(__dirname, "runtime/controller/robot.yaml"), "-t", "Josh Room", "--", ...args, "--json"],
    env: environment,
    jatRoot,
  });

  const result = await extension.__test__.runJoshRoom(["auth", "status"], root);

  assert.equal(result.ok, true);
  assert.equal(result.state, "missing");
});

test("enter Room keeps the selected Dimension when the project id already exists elsewhere", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-enter-test-"));
  writeMarker(root, { dimension_id: "archive", project_id: "demo-room", display_name: "Demo Room" });
  const { vscode, statusItem, executeCalls, commandCallbacks } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "projects") {
      return {
        stdout: JSON.stringify({
          dimensions: [
            {
              id: "archive",
              display_name: "Archive",
              provider: "r2",
              projects: [{ id: "demo-room", display_name: "Demo Room" }],
            },
            {
              id: "backup",
              display_name: "Backup",
              provider: "minio",
              projects: [{ id: "demo-room", display_name: "Demo Room" }],
            },
          ],
        }),
      };
    }
    if (args[0] === "snapshots") {
      return {
        stdout: JSON.stringify({
          ok: true,
          latest: "jat-2",
          snapshots: [{ snapshot_id: "jat-2", created_at: "2026-08-26T12:00:00Z" }],
        }),
      };
    }
    if (args[0] === "hydrate") {
      return { stdout: JSON.stringify({ ok: true, project_id: args[1], dimension_id: "backup" }) };
    }
    return { stdout: JSON.stringify({ ok: true }) };
  });

  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setSelectedDimensionId(undefined);
  await extension.__test__.enterRoom({
    id: "demo-room",
    display_name: "Demo Room",
    dimension: { id: "backup", display_name: "Backup", provider: "minio" },
  });

  assert.equal(spawnHarness.calls.filter((entry) => entry.args[0] === "hydrate").length, 1);
  assert.match(spawnHarness.calls.at(-1).args.join(" "), /--dimension backup/);
  assert.equal(executeCalls.some(([name]) => name === "vscode.openFolder"), true);
});

test("Save Room asks for a Dimension before creating when no selection exists", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-save-test-"));
  const source = path.join(root, "source-room");
  fs.mkdirSync(source);
  const { vscode, statusItem, quickPickCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "auth" && args[1] === "status") {
      return { stdout: JSON.stringify({ ok: true, state: "connected", encryption_state: "connected" }) };
    }
    if (args[0] === "dimensions") {
      return {
        stdout: JSON.stringify({
          ok: true,
          dimensions: [
            { id: "archive", display_name: "Archive", provider: "r2", projects: [] },
            { id: "backup", display_name: "Backup", provider: "minio", projects: [] },
          ],
        }),
      };
    }
    if (args[0] === "projects") {
      return {
        stdout: JSON.stringify({
          dimensions: [
            { id: "archive", display_name: "Archive", provider: "r2", projects: [] },
            { id: "backup", display_name: "Backup", provider: "minio", projects: [] },
          ],
        }),
      };
    }
    if (args[0] === "snapshot" && args[1] === "preview") {
      return { stdout: JSON.stringify(nativePreview()) };
    }
    if (args[0] === "snapshot" && args[1] === "create") {
      return { stdout: JSON.stringify({ ok: true, status: "saved", project_id: args[2], snapshot_id: "jat-1", data_added_bytes: 0, scanned_bytes: 0 }) };
    }
    return { stdout: JSON.stringify({ ok: true }) };
  });

  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setSelectedDimensionId(undefined);
  vscode.openDialogResponses.push([{ fsPath: source }]);
  vscode.inputBoxResponses.push("New Room");
  vscode.quickPickResponses.push(
    { create: true },
    { dimension: { id: "backup", display_name: "Backup", provider: "minio" } },
    [],
  );
  vscode.infoResponses.push("Continue", "Save");

  await extension.__test__.saveRoom();

  assert.equal(quickPickCalls.length >= 3, true);
  assert.deepEqual(quickPickCalls[1].items.map((item) => item.display_name || item.label), ["Archive", "Backup"]);
  assert.match(spawnHarness.calls.at(-1).args.join(" "), /--dimension backup/);
});

for (const repairDecision of ["Clean stale worktree records and retry", "Cancel"]) test(`Save never mutates Git records after preview failure (${repairDecision})`, async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-save-worktree-repair-"));
  const source = path.join(root, "source");
  fs.mkdirSync(source);
  const dimension = { id: "backup", display_name: "Backup", provider: "minio", rooms: [] };
  const digest = "d".repeat(64);
  const repairRecord = {
    repository: path.join(source, "repo"),
    administrative_path: path.join(source, "repo", ".git", "worktrees", "stale"),
    worktree_path: path.join(source, "deleted-worktree"),
  };
  const { vscode, statusItem, warningCalls } = createVscodeMock(root);
  const previewError = {
    ok: false,
    error: "stale-worktree-repair-available",
    message: "stale Git worktree records can be cleaned before retrying Save",
    repair_records: [repairRecord],
    repair_repository: repairRecord.repository,
    proposal_digest: digest,
  };
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions") return { stdout: JSON.stringify({ ok: true, dimensions: [dimension] }) };
    if (args[0] === "encryption" && args[1] === "status") return { stdout: JSON.stringify({ ok: true, state: "ready" }) };
    if (args[0] === "snapshot" && args[1] === "preview") {
      return spawnHarness.calls.filter((call) => call.args[0] === "snapshot" && call.args[1] === "preview").length === 1
        ? { code: 1, stdout: JSON.stringify(previewError) }
        : { stdout: JSON.stringify(nativePreview()) };
    }
    if (args[0] === "workspace" && args[1] === "worktree-repair") return { stdout: JSON.stringify({ ok: true, state: "repaired" }) };
    if (args[0] === "snapshot" && args[1] === "create") return { stdout: JSON.stringify({ ok: true, status: "saved", project_id: "synthetic-room", snapshot_id: "jat-1", data_added_bytes: 0, scanned_bytes: 0 }) };
    return { stdout: JSON.stringify({ ok: true }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  vscode.openDialogResponses.push([{ fsPath: source }]);
  vscode.inputBoxResponses.push("Synthetic Room");
  vscode.quickPickResponses.push({ create: true }, dimension, []);
  vscode.warningResponses.push(repairDecision);
  vscode.infoResponses.push("Continue", "Save");

  await assert.rejects(extension.__test__.saveRoom({ forceCreate: true }));
  assert.equal(spawnHarness.calls.some((call) => call.args[0] === "workspace" && call.args[1] === "worktree-repair"), false);
  assert.equal(spawnHarness.calls.some((call) => call.args[0] === "snapshot" && call.args[1] === "create"), false);
  assert.equal(warningCalls.some(([message]) => message.includes(repairRecord.worktree_path)), false);
  fs.rmSync(root, { recursive: true, force: true });
});

test("Check Workspace accepts the CLI's nonzero validation receipt and shows sanitized guidance", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-check-workspace-test-"));
  fs.writeFileSync(path.join(root, "notes.txt"), "keep me\n");
  const payload = {
    ok: false,
    code: "workspace-invalid",
    error: "Linked worktree Git administrative record blocks saving",
    remediation: "Linked worktrees block Save. /tmp/synthetic worktree: clean with no commits ahead; remove with `git worktree remove -- '/tmp/synthetic worktree'`",
    findings: [
      {
        code: "git-storage",
        paths: ["repo/.git/worktrees/live/gitdir"],
        message: "Linked worktree Git administrative record blocks saving",
        linked_worktree: { workdir: "/tmp/synthetic worktree", safety: "safe-to-remove" },
      },
      {
        code: "git-storage",
        paths: ["repo/.git/worktrees/private/gitdir"],
        message: "Linked worktree Git administrative record blocks saving",
        linked_worktree: { workdir: "/home/synthetic/private/worktree", safety: "unique-local-work" },
      },
    ],
    diagnostic: "Rejected private path /home/synthetic/host/worktree and AGE-SECRET-KEY-PRIVATE",
  };
  const { vscode, statusItem, errorCalls, outputChannel, logLines } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    assert.deepEqual(args.slice(0, 1), ["workspace-check"]);
    return { code: 2, stdout: JSON.stringify(payload) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setOutputChannelForTests(outputChannel);
  const before = fs.readFileSync(path.join(root, "notes.txt"));

  const result = await extension.__test__.checkWorkspace();

  assert.equal(result.ok, false);
  assert.equal(result.code, "workspace-invalid");
  assert.ok(errorCalls[0][0].includes("git worktree remove -- '/tmp/synthetic worktree'"));
  assert.equal(errorCalls[0][0].includes("/home/synthetic/host"), false);
  assert.equal(errorCalls[0][0].includes("AGE-SECRET-KEY-PRIVATE"), false);
  assert.ok(logLines.some((line) => line.includes("workspace-invalid")));
  assert.ok(logLines.some((line) => line.includes("clean; no commits ahead")));
  assert.ok(logLines.some((line) => line.includes("git worktree remove -- '/tmp/synthetic worktree'")));
  assert.ok(logLines.some((line) => line.includes("Linked worktree [REDACTED PATH]: contains uncommitted or unpushed work")));
  assert.equal(JSON.stringify(result).includes("/home/synthetic/private/worktree"), false);
  assert.equal(logLines.some((line) => line.includes("/home/synthetic/private/worktree")), false);
  assert.equal(spawnHarness.calls.length, 1);
  assert.equal(spawnHarness.calls[0].args.includes("--workspace"), true);
  assert.deepEqual(fs.readFileSync(path.join(root, "notes.txt")), before);
  fs.rmSync(root, { recursive: true, force: true });
});

test("Check Workspace runs without a Room marker or storage/provider query", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-check-workspace-clean-"));
  const { vscode, statusItem, infoCalls, outputChannel } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    assert.equal(args[0], "workspace-check");
    return { stdout: JSON.stringify({
      ok: true, scope: "local-workspace-validation", entry_count: 0,
      workspace_signature: "a".repeat(64), signature_algorithm: "josh-room-stat-v1",
      capture_policy_sha256: "b".repeat(64), logical_bytes: 0,
    }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setOutputChannelForTests(outputChannel);

  const result = await extension.__test__.checkWorkspace();

  assert.equal(result.ok, true);
  assert.equal(infoCalls[0][0], "Workspace valid · 0 entries");
  assert.deepEqual(spawnHarness.calls.map((call) => call.args[0]), ["workspace-check"]);
  assert.equal(fs.existsSync(path.join(root, ".josh-room.json")), false);
  fs.rmSync(root, { recursive: true, force: true });
});

for (const forceCreate of [false, true]) for (const refreshFailure of [false, true]) test(`${forceCreate ? "New" : "Save"} Room uses a migrated MinIO keyset without an extension cache; refresh failure=${refreshFailure}`, async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-migrated-save-"));
  const source = path.join(root, "source");
  fs.mkdirSync(source);
  const dimension = { id: "backup", display_name: "Backup", provider: "minio", encryption_state: "ready", encryption_domain_id: "11111111-1111-4111-8111-111111111111", key_generation: 1, rooms: [] };
  const { vscode, statusItem, openExternalCalls, warningCalls } = createVscodeMock(root);
  let saved = false;
  const spawnHarness = createSpawnHarness(({ args, options }) => {
    if (args[0] === "dimensions" && saved && refreshFailure) return { code: 1, stdout: JSON.stringify({ ok: false, error: "synthetic storage unavailable" }) };
    if (args[0] === "dimensions") return { stdout: JSON.stringify({ ok: true, dimensions: [{ ...dimension, rooms: saved ? [{ id: "test-room", display_name: "Test Room", snapshots: [{ snapshot_id: "new-jat" }] }] : [] }] }) };
    if (args[0] === "encryption" && args[1] === "status") return { stdout: JSON.stringify({ ok: true, ...dimension, state: "ready" }) };
    if (args[0] === "snapshot" && args[1] === "preview") {
      return { stdout: JSON.stringify(nativePreview()) };
    }
    if (args[0] === "snapshot" && args[1] === "create") {
      assert.equal(options.env.JOSH_ROOM_ENCRYPTION_MATERIAL, undefined);
      assert.equal(args[args.indexOf("--dimension") + 1], "backup");
      saved = true;
      return { stdout: JSON.stringify({ ok: true, status: "saved", project_id: "test-room", snapshot_id: "new-jat", data_added_bytes: 5, scanned_bytes: 10 }) };
    }
    if (args[0] === "workspace" && args[1] === "init") return { stdout: JSON.stringify({ ok: true, state: "created" }) };
    if (args[0] === "workspace-check") return { stdout: JSON.stringify({ ok: true, complete: true, findings: [] }) };
    throw new Error(`Unexpected controller operation: ${args[0]} ${args[1]}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setExtensionContextForTests({ secrets: { get: async () => undefined, store: async () => { throw new Error("must not enroll"); } } });
  extension.__test__.setSelectedDimensionId(undefined);
  const provider = new extension.__test__.HierarchyRoomsProvider();
  extension.__test__.setRoomsProvider(provider);
  vscode.openDialogResponses.push([{ fsPath: source }]);
  vscode.inputBoxResponses.push("Test Room");
  if (!forceCreate) vscode.quickPickResponses.push({ create: true });
  vscode.quickPickResponses.push([]);
  vscode.infoResponses.push("Continue", "Save");
  assert.equal(await extension.__test__.saveRoom({ forceCreate }), "saved");
  assert.equal(spawnHarness.calls.filter(({ args }) => args[0] === "snapshot" && args[1] === "create").length, 1);
  if (refreshFailure) {
    assert.equal(provider.state, "error");
    assert.ok(warningCalls.some(([message]) => /saved.*refresh/i.test(message)));
  } else {
    const room = provider.roots[0].children[0];
    assert.equal(room.id, "test-room");
    assert.equal(room.children[0].id, "new-jat");
  }
  assert.deepEqual(openExternalCalls, []);
});

test("Save Room to a fresh MinIO Dimension continues without dismissing its ready notice", { timeout: 3000 }, async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-save-minio-auth-test-"));
  const source = path.join(root, "source-room");
  fs.mkdirSync(source);
  const { vscode, statusItem, openExternalCalls, infoCalls } = createVscodeMock(root);
  const showInformationMessage = vscode.window.showInformationMessage;
  vscode.window.showInformationMessage = (...args) => {
    if (args[0].includes("MinIO encryption is ready")) {
      infoCalls.push(args);
      return new Promise(() => {});
    }
    return showInformationMessage(...args);
  };
  const recovery = path.join(root, "recovery.identity");
  fs.writeFileSync(recovery, "AGE-SECRET-KEY-recovery\n", { mode: 0o600 });
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions" && args.includes("--with-hierarchy")) {
      return { stdout: JSON.stringify({ ok: true, dimensions: [
        { id: "backup", display_name: "Backup", provider: "minio", rooms: [] },
      ] }) };
    }
    if (args[0] === "dimensions") {
      return { stdout: JSON.stringify({ ok: true, dimensions: [
        { id: "backup", display_name: "Backup", provider: "minio" },
      ] }) };
    }
    if (args[0] === "encryption" && args[1] === "status") {
      return { stdout: JSON.stringify({ ok: true, state: "uninitialized" }) };
    }
    if (args[0] === "encryption" && args[1] === "initialize") {
      return { stdout: JSON.stringify({ ok: true, state: "ready", encryption_domain_id: "domain-a", key_generation: 1, encryption_material: "AGE-SECRET-KEY-operational\n" }) };
    }
    if (args[0] === "snapshot" && args[1] === "preview") {
      return { stdout: JSON.stringify(nativePreview()) };
    }
    if (args[0] === "snapshot" && args[1] === "create") {
      return { stdout: JSON.stringify({ ok: true, status: "saved", project_id: "new-room", snapshot_id: "jat-1", data_added_bytes: 0, scanned_bytes: 0 }) };
    }
    return { stdout: JSON.stringify({ ok: true }) };
  });

  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setExtensionContextForTests({ secrets: {
    get: async () => undefined,
    store: async () => {},
  } });
  extension.__test__.setSelectedDimensionId(undefined);
  vscode.openDialogResponses.push([{ fsPath: source }]);
  vscode.openDialogResponses.push([{ fsPath: recovery }]);
  vscode.inputBoxResponses.push("New Room");
  vscode.quickPickResponses.push(
    { create: true },
    { label: "Import Existing Recovery Key", action: "import" },
    [],
  );
  vscode.infoResponses.push("Continue", "Save");

  assert.equal(await extension.__test__.saveRoom(), "saved");
  assert.deepEqual(openExternalCalls, []);
  assert.ok(infoCalls.some((call) => call[0].includes("MinIO encryption is ready")));
  const encryptionInit = spawnHarness.calls.find((call) => call.args[0] === "encryption" && call.args[1] === "initialize");
  assert.ok(encryptionInit);
  const snapshots = spawnHarness.calls.filter((call) => call.args[0] === "snapshot" && call.args[1] === "create");
  assert.equal(snapshots.length, 1);
  assert.match(snapshots[0].args.join(" "), /--dimension backup/);
  assert.equal(spawnHarness.calls.some((call) => call.args[0] === "auth" && call.args[1] === "start" && call.args.includes("r2")), false);
});

test("startup refuses to mark a copied workspace as Saved when path binding is stale", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-path-test-"));
  writeMarker(root, { dimension_id: "archive", project_id: "demo-room", display_name: "Demo Room" });
  const { vscode, statusItem, inputBoxCalls, openExternalCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "status") {
      return {
        stdout: JSON.stringify({
          ok: false,
          path_matches: false,
          fingerprint_matches: true,
          state: "changed",
          current_workspace_fingerprint: "a".repeat(64),
          saved_workspace_fingerprint: "a".repeat(64),
        }),
      };
    }
    return { stdout: JSON.stringify({ ok: true }) };
  });

  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  await extension.__test__.startDirtyTracking({ subscriptions: [] });

  assert.match(statusItem.tooltip, /Changes to save|Unsaved editors|Checking/);
  assert.doesNotMatch(statusItem.text, /Saved/);
});

test("startup refuses to mark a workspace Saved when authoritative status is not clean", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-status-test-"));
  writeMarker(root, { dimension_id: "archive", project_id: "demo-room", display_name: "Demo Room" });
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "status") {
      return {
        stdout: JSON.stringify({
          ok: true,
          path_matches: true,
          fingerprint_matches: true,
          state: "changed",
          current_workspace_fingerprint: "a".repeat(64),
          saved_workspace_fingerprint: "a".repeat(64),
        }),
      };
    }
    return { stdout: JSON.stringify({ ok: true }) };
  });

  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  await extension.__test__.startDirtyTracking({ subscriptions: [] });

  assert.match(statusItem.tooltip, /Changes to save|Unsaved editors|Checking/);
  assert.doesNotMatch(statusItem.text, /Saved/);
});

test("v3 stat status starts unknown and uses one scan after extension restart", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-stat-status-test-"));
  writeStatMarker(root);
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => args[0] === "status"
    ? { stdout: JSON.stringify({
      ok: true,
      state: "clean",
      path_matches: true,
      signature_matches: true,
      policy_matches: true,
      workspace_signature: "b".repeat(64),
      signature_algorithm: "josh-room-stat-v1",
      capture_policy_sha256: require("./dirty").loadCapturePolicy(root).sha256,
    }) }
    : { stdout: JSON.stringify({ ok: true }) });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);

  await extension.__test__.startDirtyTracking({ subscriptions: [] });

  assert.equal(spawnHarness.calls.filter((call) => call.args[0] === "status").length, 1);
  assert.equal(statusItem.tooltip, "Checking…");
  assert.doesNotMatch(statusItem.text, /Saved/);
  const state = extension.__test__.getRoomStatusForTests();
  assert.equal(state.kind, "unknown");
  assert.equal(Object.isFrozen(state), true);
});

test("a v3 stat baseline reset cannot promote unknown to clean without a verified Save receipt", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-stat-reset-test-"));
  writeStatMarker(root);
  const { vscode, statusItem } = createVscodeMock(root);
  const policySha = require("./dirty").loadCapturePolicy(root).sha256;
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "status") return { stdout: JSON.stringify({
      ok: true,
      state: "clean",
      path_matches: true,
      workspace_path_sha256: sha256Hex(path.resolve(root)),
      workspace_signature: "b".repeat(64),
      signature_algorithm: "josh-room-stat-v1",
      signature_matches: true,
      capture_policy_sha256: policySha,
      policy_matches: true,
    }) };
    return { stdout: JSON.stringify({ ok: true }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  await extension.__test__.startDirtyTracking({ subscriptions: [] });
  await extension.__test__.resetNativeBaseline({});

  assert.equal(extension.__test__.getRoomStatusForTests().kind, "unknown");
  assert.doesNotMatch(statusItem.text, /Saved/);
});

test("dirty tracking marks watcher changes immediately without rescanning each event", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-capture-policy-watcher-"));
  writeMarker(root);
  fs.writeFileSync(path.join(root, ".josh-roomignore"), "generated/cache\n.josh-roomignore\n");
  const { vscode, statusItem, watcherCallbacks } = createVscodeMock(root);
  let liveFingerprint = "a".repeat(64);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "status") {
      const matches = liveFingerprint === "a".repeat(64);
      return { stdout: JSON.stringify({
        ok: true,
        path_matches: true,
        fingerprint_matches: matches,
        state: matches ? "clean" : "changed",
        current_workspace_fingerprint: liveFingerprint,
        saved_workspace_fingerprint: "a".repeat(64),
      }) };
    }
    return { stdout: JSON.stringify({ ok: true }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  await extension.__test__.startDirtyTracking({ subscriptions: [] });
  const cleanState = extension.__test__.getRoomStatusForTests();
  const statusCalls = () => spawnHarness.calls.filter((call) => call.args[0] === "status").length;
  const startupStatusCalls = statusCalls();

  watcherCallbacks[0].didChange({ fsPath: path.join(root, "service", ".venv", "lib", "python", "site.py") });
  watcherCallbacks[0].didChange({ fsPath: path.join(root, "generated", "cache", "build.json") });
  await new Promise(setImmediate);
  assert.equal(statusCalls(), startupStatusCalls);

  watcherCallbacks[0].didChange({ fsPath: path.join(root, "src", "main.py") });
  await new Promise(setImmediate);
  assert.equal(statusCalls(), startupStatusCalls);
  assert.match(statusItem.tooltip, /Changes to save|Unsaved editors|Checking/);
  assert.equal(cleanState.kind, "clean");
  assert.equal(Object.isFrozen(cleanState), true);
  assert.equal(extension.__test__.getRoomStatusForTests().kind, "dirty");

  liveFingerprint = "c".repeat(64);
  fs.writeFileSync(path.join(root, ".josh-roomignore"), "generated/cache\n.josh-roomignore\n# policy changed\n");
  const policyWatcher = watcherCallbacks.find((watcher) => watcher.pattern.pattern === ".josh-roomignore");
  assert.ok(policyWatcher);
  policyWatcher.didChange({ fsPath: path.join(root, ".josh-roomignore") });
  await new Promise(setImmediate);
  assert.equal(statusCalls(), startupStatusCalls);
});

function createNativeSaveFixture(root, { preview, saveResult, onSave, statusResult, agentStatus, sessionInventory, provider = "minio" } = {}) {
  const dimension = {
    id: "backup",
    display_name: "Backup",
    provider,
    encryption_domain_id: "domain-a",
    key_generation: 1,
    encryption_state: "ready",
  };
  const project = {
    id: "demo-room",
    display_name: "Demo Room",
    provider,
    dimension: { ...dimension, rooms: undefined },
    latest: "jat-1",
    snapshots: [{ snapshot_id: "jat-1" }],
  };
  dimension.rooms = [project];
  const { vscode, statusItem, infoCalls, warningCalls, watcherCallbacks, commandCallbacks, progressCalls } = createVscodeMock(root);
  let secretReads = 0;
  const spawnHarness = createSpawnHarness(({ args, options }) => {
    if (args[0] === "auth" && args[1] === "status") return { stdout: JSON.stringify({ ok: true, state: "connected" }) };
    if (args[0] === "workspace" && args[1] === "init") return { stdout: JSON.stringify({ ok: true, state: "created" }) };
    if (args[0] === "workspace-check") return { stdout: JSON.stringify({ ok: true, complete: true, findings: [] }) };
    if (args[0] === "dimensions" && args[1] === "list") {
      return { stdout: JSON.stringify({ ok: true, dimensions: [dimension] }) };
    }
    if (args[0] === "snapshot" && args[1] === "agent-save-status") {
      return { stdout: JSON.stringify(agentStatus || { ok: true, agent_save: { contract_version: 1, mode: "history-only", available: false, profiles: [] } }) };
    }
    if (args[0] === "agents" && args[1] === "inventory") {
      return { stdout: JSON.stringify({ ok: true, session_inventory: sessionInventory }) };
    }
    if (args[0] === "snapshot" && args[1] === "preview") {
      return { stdout: JSON.stringify(preview) };
    }
    if (args[0] === "snapshot" && args[1] === "create") {
      onSave?.(args, { root, project, dimension, vscode });
      const receipt = typeof saveResult === "function" ? saveResult() : saveResult;
      if (receipt?.error === "agent-save-partial") fs.writeFileSync(options.env.JOSH_ROOM_RESULT_FILE, JSON.stringify(receipt));
      return { stdout: JSON.stringify(receipt), code: receipt?.ok === false ? 1 : 0 };
    }
    if (args[0] === "status") {
      return { stdout: JSON.stringify(typeof statusResult === "function" ? statusResult() : statusResult || { ok: false, state: "unknown" }) };
    }
    if (args[0] === "encryption" && args[1] === "status") {
      return { stdout: JSON.stringify({ ok: true, state: "ready" }) };
    }
    throw new Error(`unexpected native save operation: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setExtensionContextForTests({
    subscriptions: [],
    secrets: { get: async (key) => {
      secretReads += 1;
      return key.startsWith("josh-room.encryption.v1:")
        ? JSON.stringify({ identity: "AGE-SECRET-KEY-synthetic" }) : undefined;
    } },
  });
  writeStatMarker(root, { project_id: project.id, display_name: project.display_name });
  vscode.openDialogResponses.push([{ fsPath: root }]);
  vscode.quickPickResponses.push({ label: "Demo Room", project });
  vscode.quickPickResponses.push([]);
  return { vscode, extension, project, dimension, statusItem, infoCalls, warningCalls, watcherCallbacks, commandCallbacks, progressCalls, spawnHarness,
    get secretReads() { return secretReads; } };
}

const nativePreview = (overrides = {}) => ({
  ok: true,
  project_id: "demo-room",
  previous_entry_count: 0,
  current_entry_count: 3,
  scanned_bytes: 12345,
  restic_data_added_bytes: null,
  deleted_paths: [],
  deletion_confirmation_token: null,
  workspace_signature: "b".repeat(64),
  signature_algorithm: "josh-room-stat-v1",
  capture_policy_sha256: "d".repeat(64),
  rcc_capture_pending: true,
  ...overrides,
});

for (const create of [false, true]) for (const known of [true, false]) for (const cancelled of [false, true]) for (const retry of [false, true]) test(`history partial retains workspace baseline; create=${create}; exact retry=${retry}; cancelled=${cancelled}; ledger=${known}`, async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-agent-partial-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const profile = { tool: "codex", profile_ref: "1".repeat(64), scope: "personal", admitted: true };
  const agentPlan = { format: "josh-room.save-agent-plan.v2", attempt_id: "a".repeat(64), workspace_candidate_id: "c".repeat(32),
    target_scope_sha256: "b".repeat(64), workspace_content_sha256: "c".repeat(64),
    capture_policy_sha256: require("./dirty").loadCapturePolicy(root).sha256, workspace_signature: "b".repeat(64),
    reviewed_point: create ? null : { logical_jat_id: "jat-1", binding_sha256: "b".repeat(64), sidecar_sha256: "c".repeat(64) }, digest: "d".repeat(64), entries: [{tool: profile.tool, profile_ref: profile.profile_ref,
      content_sha256: "e".repeat(64), authority_sha256: "f".repeat(64), new_point_capture_id: "2".repeat(64), existing_point: null }] };
  const workspace = { ok: true, status: "already-saved", dimension_id: "backup", encryption_domain_id: "domain-a",
    project_id: create ? "new-room" : "demo-room", snapshot_id: "jat-1", workspace_signature: "b".repeat(64),
    signature_algorithm: "josh-room-stat-v1", capture_policy_sha256: agentPlan.capture_policy_sha256, data_added_bytes: 0 };
  if (create || !known) { workspace.snapshot_id = agentPlan.workspace_candidate_id; workspace.status = "saved"; }
  const agentResult = { workspace_committed: known ? true : null, candidate_point_verified: true, ok: false, attempt_id: agentPlan.attempt_id, entries: [{ tool: "codex", state: "uncertain", data_uploaded: 13 }] };
  const partial = { ok: false, error: "agent-save-partial", attempt_id: agentPlan.attempt_id, candidate_logical_jat_id: workspace.snapshot_id, workspace_result: known ? workspace : null, agent_result: agentResult, cancelled };
  let creates = 0;
  const fixture = createNativeSaveFixture(root, {
    preview: nativePreview({ project_id: workspace.project_id, agent_plan: agentPlan, component_plan_token: "3".repeat(64) }),
    agentStatus: { ok: true, agent_save: { contract_version: 1, mode: "history-only", available: true, profiles: [profile] } },
    onSave: () => { creates += 1; if (create || (!known && creates > 1)) writeStatMarker(root, { project_id: workspace.project_id, snapshot_id: workspace.snapshot_id }); if (cancelled && creates === 1) setImmediate(() => { fixture.progressCalls.at(-1).token.isCancellationRequested = true; }); },
    saveResult: () => creates === 1 ? partial : { ...workspace, agent_result: { ...agentResult, ok: true, entries: [{ tool: "codex", state: "created", data_uploaded: 13 }] } },
  });
  fixture.vscode.quickPickResponses[1] = [{ id: "agent_codex", tool: "codex" }];
  if (create) {
    fs.unlinkSync(path.join(root, ".josh-room.json"));
    fixture.vscode.quickPickResponses[0] = { create: true };
    fixture.vscode.inputBoxResponses.push("New Room");
    fixture.vscode.infoResponses.push("Continue");
  }
  fixture.vscode.quickPickResponses.push({ profile });
  fixture.vscode.infoResponses.push("Save");
  if (retry) fixture.vscode.warningResponses.push("Retry Exact Attempt");
  const subscriptions = [];
  fixture.extension.activate({ extensionPath: root, globalStorageUri: { fsPath: root }, subscriptions,
    secrets: { get: async key => key.startsWith("josh-room.encryption.v1:") ? JSON.stringify({ identity: "AGE-SECRET-KEY-synthetic" }) : undefined } });
  t.after(() => { for (const entry of subscriptions) entry.dispose?.(); });
  assert.equal(await fixture.commandCallbacks.get("joshRoom.saveFolderAs")(), retry ? workspace.status : (known ? "agent-save-partial" : "agent-save-uncertain"));
  assert.equal(fixture.extension.__test__.getRoomStatusForTests().kind, !known && !retry ? "unknown" : "clean");
  const saves = fixture.spawnHarness.calls.filter(call => call.args[0] === "snapshot" && call.args[1] === "create");
  assert.equal(saves.length, retry ? 2 : 1);
  assert.deepEqual(JSON.parse(saves[0].args[saves[0].args.indexOf("--agent-plan") + 1]), agentPlan);
  if (retry) assert.deepEqual(saves[1].args, saves[0].args);
  assert.equal(fixture.spawnHarness.calls.filter(call => call.args[0] === "snapshot" && call.args[1] === "preview").length, 1);
  if (known) assert.ok(fixture.warningCalls.some(([message]) => /Workspace saved; selected agent HISTORY did not finish/.test(message)));
  else {
    assert.ok(fixture.warningCalls.some(([message]) => /Candidate recovery point verified; this attempt's workspace commit is unverified. Agent HISTORY is blocked/.test(message)));
    assert.ok(fixture.warningCalls.every(([message]) => !/Workspace saved|Already saved|0 bytes|0B/i.test(message)));
  }
  assert.ok(fixture.infoCalls.every(([message]) => !/Already saved — 0 bytes/.test(message)));
});

test("scoped candidate without ledger permits only bound exact retry, never baseline adoption", t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-agent-candidate-only-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const { vscode } = createVscodeMock(root);
  const extension = loadExtension(vscode, createSpawnHarness(() => ({})).spawn);
  writeStatMarker(root);
  const plan = { format: "josh-room.save-agent-plan.v2", attempt_id: "a".repeat(64), workspace_candidate_id: "b".repeat(32),
    capture_policy_sha256: require("./dirty").loadCapturePolicy(root).sha256, reviewed_point: { logical_jat_id: "jat-1" } };
  const receipt = { ok: false, error: "agent-save-partial", attempt_id: plan.attempt_id, candidate_logical_jat_id: plan.workspace_candidate_id,
    workspace_result: null, agent_result: { workspace_committed: null, candidate_point_verified: true } };
  const matches = () => extension.__test__.agentPartialMatchesReview(receipt, plan, root, "backup", "demo-room", "domain-a");
  assert.equal(matches(), true);
  assert.equal(extension.__test__.agentPartialMatchesReview(receipt, plan, root, "backup", undefined, "domain-a"), false);
  assert.equal(extension.__test__.agentPartialWorkspace(receipt, root, "backup"), undefined);
  receipt.candidate_logical_jat_id = "c".repeat(32);
  assert.equal(matches(), false);
  receipt.candidate_logical_jat_id = plan.workspace_candidate_id;
  writeStatMarker(root, { project_id: "foreign-room" });
  assert.equal(matches(), false);
  writeStatMarker(root, { snapshot_id: plan.workspace_candidate_id, capture_policy_sha256: "f".repeat(64) });
  assert.equal(matches(), false);
  writeStatMarker(root);
  fs.writeFileSync(path.join(root, ".josh-roomignore"), "changed/\n");
  assert.equal(matches(), false);
});

test("uncorroborated partial cannot mark the workspace saved", t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-agent-partial-binding-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const { vscode } = createVscodeMock(root);
  const extension = loadExtension(vscode, createSpawnHarness(() => ({})).spawn);
  writeStatMarker(root);
  assert.equal(extension.__test__.agentPartialWorkspace({ ok: false, error: "agent-save-partial", workspace_result: {
    ok: true, status: "saved", dimension_id: "backup", project_id: "demo-room", snapshot_id: "different-point",
    workspace_signature: "b".repeat(64), capture_policy_sha256: require("./dirty").loadCapturePolicy(root).sha256,
  } }, root, "backup"), undefined);
});

for (const mismatch of ["domain", "algorithm", "current-policy"]) test(`partial workspace requires full fresh binding: ${mismatch}`, t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-agent-partial-fresh-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const { vscode } = createVscodeMock(root);
  const extension = loadExtension(vscode, createSpawnHarness(() => ({})).spawn);
  writeStatMarker(root);
  const result = { ok: true, status: "saved", dimension_id: "backup", encryption_domain_id: "domain-a",
    project_id: "demo-room", snapshot_id: "jat-1", workspace_signature: "b".repeat(64),
    signature_algorithm: "josh-room-stat-v1", capture_policy_sha256: require("./dirty").loadCapturePolicy(root).sha256 };
  if (mismatch === "domain") result.encryption_domain_id = "different-domain";
  else if (mismatch === "algorithm") result.signature_algorithm = "unknown";
  else fs.writeFileSync(path.join(root, ".josh-roomignore"), "new-exclusion/\n");
  assert.equal(extension.__test__.agentPartialWorkspace({ ok: false, error: "agent-save-partial", workspace_result: result }, root, "backup"), undefined);
});

test('managed inventory keeps real controller results when stdout is suppressed and redacts its workspace log', { skip: process.platform !== 'linux' }, async t => {
  const repository = path.resolve(__dirname, '..');
  const python = path.join(repository, '.venv/bin/python');
  if (!fs.existsSync(python)) { t.skip('repository Python environment unavailable'); return; }
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'josh-room-inventory-receipt-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const home = path.join(root, 'codex');
  fs.mkdirSync(path.join(home, 'sessions'), { recursive: true });
  fs.writeFileSync(path.join(home, 'sessions/one.jsonl'), JSON.stringify({ type: 'session_meta', payload: { id: 'one', cwd: root } }) + '\n');
  const fixture = createVscodeMock(root);
  const harness = createSpawnHarness(({ options }) => {
    const child = require('node:child_process').spawnSync(python, ['-B', '-m', 'josh_room', 'agents', 'inventory', '--workspace', root, '--json'], {
      encoding: 'utf8', env: { HOME: root, CODEX_HOME: home, T3CODE_HOME: path.join(root, 't3'), PYTHONPATH: path.join(repository, 'vscode-extension/runtime/controller'), JOSH_ROOM_RESULT_FILE: options.env.JOSH_ROOM_RESULT_FILE },
    });
    assert.equal(child.status, 0, child.stderr);
    return { stdout: '' };
  });
  const extension = loadExtension(fixture.vscode, harness.spawn).__test__;
  const artifact = 'sha256:' + '0'.repeat(64);
  extension.setRuntimeForTests({ mode: 'managed', controllerArtifact: artifact, command: 'mock-rcc', args: (args, receipt) => ['--artifact', artifact, '--receipt-file', receipt, '--', ...args], env: {} });
  const log = [];
  extension.setOutputChannelForTests({ info: value => log.push(value), warn() {}, error() {}, show() {} });
  const result = await extension.runJoshRoom(['agents', 'inventory', '--workspace', root], root);
  assert.equal(result.session_inventory.tools.codex.exact, 1);
  assert.ok(log.some(value => /START.*agents inventory/.test(value)));
  assert.ok(log.every(value => !value.includes(root)));
});

test('R2 Save explains its known agent-history provider restriction', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'josh-room-inventory-r2-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const fixture = createNativeSaveFixture(root, { provider: 'r2' });
  const original = fixture.vscode.window.showQuickPick;
  let detail;
  fixture.vscode.window.showQuickPick = async (rows, options) => {
    const history = rows.find(row => row.label?.includes('Codex HISTORY'));
    if (history) { detail = history.detail; return undefined; }
    return original(rows, options);
  };
  assert.equal(await fixture.extension.__test__.saveRoom(), 'cancelled');
  assert.match(detail, /requires MinIO/);
  assert.equal(fixture.spawnHarness.calls.some(call => call.args[1] === 'agent-save-status'), false);
});

test("native Save probes ordinary sessions independently without adding a capture selection", async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-session-detection-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const fixture = createNativeSaveFixture(root, {
    preview: nativePreview(), saveResult: { ok: true, status: 'saved', project_id: 'demo-room', snapshot_id: 'jat-2' },
    agentStatus: { ok: true, agent_save: { contract_version: 1, mode: 'history-only', available: false, profiles: [], reason: 'native-room-authority-unavailable' } },
    sessionInventory: { contract_version: 1, tools: { codex: { state: 'complete', exact: 1, descendant: 0 }, t3: { state: 'complete', exact: 0, descendant: 1 } } },
  });
  fixture.vscode.infoResponses.push('Save');
  assert.equal(await fixture.extension.__test__.saveRoom(), 'saved');
  const probe = fixture.spawnHarness.calls.find(call => call.args[0] === 'agents' && call.args[1] === 'inventory');
  assert.deepEqual(probe.args, ['agents', 'inventory', '--workspace', root, '--json']);
  const statusCall = fixture.spawnHarness.calls.find(call => call.args[0] === 'snapshot' && call.args[1] === 'agent-save-status');
  assert.ok(statusCall?.options?.env?.JOSH_ROOM_ENCRYPTION_MATERIAL);
  const saves = fixture.spawnHarness.calls.filter(call => call.args[0] === 'snapshot' && ['preview', 'create'].includes(call.args[1]));
  assert.equal(saves.length, 2);
  assert.ok(saves.every(call => !call.args.includes('--agent-selection')));
});

test('registered Save shows the failed tool grant alongside an admitted tool', async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'josh-room-mixed-admission-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const fixture = createNativeSaveFixture(root, {
    preview: nativePreview(), saveResult: { ok: true, status: 'saved', project_id: 'demo-room', snapshot_id: 'jat-2' },
    agentStatus: { ok: true, agent_save: {
      contract_version: 1, mode: 'history-only', available: true,
      profiles: [{ tool: 'claude', profile_ref: 'b'.repeat(64), scope: 'personal', admitted: true }],
      denials: { codex: 'native-save-profile-changed' },
    } },
    sessionInventory: { contract_version: 1, tools: { codex: { state: 'complete', exact: 1, descendant: 0 } } },
  });
  const original = fixture.vscode.window.showQuickPick;
  let historyRows;
  fixture.vscode.window.showQuickPick = async (rows, options) => {
    if (rows.some(row => row.id === 'agent_claude')) historyRows = rows;
    return original(rows, options);
  };
  const subscriptions = [];
  fixture.extension.activate({ extensionPath: root, globalStorageUri: { fsPath: root }, subscriptions,
    secrets: { get: async key => key.startsWith('josh-room.encryption.v1:') ? JSON.stringify({ identity: 'synthetic-identity' }) : undefined } });
  t.after(() => { for (const entry of subscriptions) entry.dispose?.(); });
  fixture.vscode.infoResponses.push('Save');
  assert.equal(await fixture.commandCallbacks.get('joshRoom.saveFolderAs')(), 'saved');
  const codex = historyRows.find(row => /Codex HISTORY/.test(row.label));
  assert.equal(codex.unavailable, true);
  assert.match(codex.detail, /1 session.*recovery grant changed/);
  assert.equal(historyRows.find(row => row.id === 'agent_claude').picked, false);
  const saves = fixture.spawnHarness.calls.filter(call => call.args[0] === 'snapshot' && ['preview', 'create'].includes(call.args[1]));
  assert.equal(saves.length, 2);
  assert.ok(saves.every(call => !call.args.includes('--agent-selection')));
});

test("native Save previews the Room Store and reports logical, scanned, and Restic bytes separately", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-native-save-preview-"));
  const fixture = createNativeSaveFixture(root, {
    preview: nativePreview(),
    saveResult: {
      ok: true,
      status: "saved",
      project_id: "demo-room",
      snapshot_id: "jat-2",
      current_entry_count: 3,
      scanned_bytes: 12345,
      data_added_bytes: 4096,
      workspace_signature: "c".repeat(64),
      signature_algorithm: "josh-room-stat-v1",
      capture_policy_sha256: require("./dirty").loadCapturePolicy(root).sha256,
    },
  });
  const details = [];
  let shown = false;
  fixture.extension.__test__.setOutputChannelForTests({ appendLine: (line) => details.push(line), info() {}, warn() {}, error() {}, show() { shown = true; } });
  fixture.vscode.infoResponses.push("Save", "Show Details");

  assert.equal(await fixture.extension.__test__.saveRoom(), "saved");

  const snapshotCalls = fixture.spawnHarness.calls.filter((call) => call.args[0] === "snapshot" && !["homebrew-capabilities", "agent-save-status"].includes(call.args[1]));
  assert.deepEqual(snapshotCalls.map((call) => call.args[1]), ["preview", "create"]);
  assert.ok(fixture.infoCalls.some(([message]) => /Initial full capture/.test(message)));
  assert.ok(fixture.infoCalls.some(([message]) => message === "Saved “Demo Room”."));
  assert.match(details.join("\n"), /Logical entries: 3/);
  assert.match(details.join("\n"), /Workspace scan: 12\.1 KB/);
  assert.match(details.join("\n"), /Restic data added: 4\.0 KB/);
  assert.equal(shown, true);
  assert.ok(fixture.infoCalls.some(([message]) => /RCC environment capture runs during Save/.test(message)));
  assert.ok(fixture.infoCalls.every(([message]) => !/ciphertext|Encrypted snapshot/.test(message)));
});

test("native Save fails closed on a malformed Preview receipt before creating a snapshot", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-native-save-invalid-preview-"));
  const fixture = createNativeSaveFixture(root, {
    preview: { ok: true, deleted_paths: [] },
    saveResult: { ok: true, status: "saved" },
  });

  await assert.rejects(fixture.extension.__test__.saveRoom(), /invalid receipt/i);

  assert.equal(fixture.spawnHarness.calls.some((call) => call.args[0] === "snapshot" && call.args[1] === "create"), false);
});

test("native Save trusts the controller's exact already-saved receipt after preview", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-native-save-noop-"));
  const fixture = createNativeSaveFixture(root, {
    preview: nativePreview({ previous_entry_count: 3, restic_data_added_bytes: 0, rcc_capture_pending: false }),
    saveResult: {
      ok: true,
      status: "already-saved",
      project_id: "demo-room",
      snapshot_id: "jat-1",
      scanned_bytes: 12345,
      data_added_bytes: 0,
    },
  });
  fixture.vscode.infoResponses.push("Save", undefined);
  await fixture.extension.__test__.startDirtyTracking({ subscriptions: [] });
  fixture.watcherCallbacks[0].didChange({ fsPath: path.join(root, "src", "changed-before-save.py") });

  assert.equal(await fixture.extension.__test__.saveRoom(), "already-saved");

  assert.equal(fixture.spawnHarness.calls.filter((call) => call.args[0] === "snapshot" && call.args[1] === "create").length, 1);
  assert.ok(fixture.infoCalls.some(([message]) => message === "Already saved — no new backup data"));
});

test("native Save confirms suspicious deletions with the exact preview token", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-native-save-delete-"));
  const preview = nativePreview({
    previous_entry_count: 40,
    deleted_paths: Array.from({ length: 25 }, (_, index) => `deleted-${index}.txt`),
    deletion_confirmation_token: "synthetic-deletion-plan",
  });
  const fixture = createNativeSaveFixture(root, {
    preview,
    saveResult: { ok: true, status: "saved", snapshot_id: "jat-2", data_added_bytes: 10, scanned_bytes: 20 },
  });
  fixture.vscode.warningResponses.push("Confirm Save");

  assert.equal(await fixture.extension.__test__.saveRoom(), "saved");

  const create = fixture.spawnHarness.calls.find((call) => call.args[0] === "snapshot" && call.args[1] === "create");
  assert.equal(create.args[create.args.indexOf("--confirm-deletion") + 1], "synthetic-deletion-plan");
  assert.equal(fixture.warningCalls[0][1].modal, true);
  assert.match(fixture.warningCalls[0][0], /25 deleted entries/);
  assert.match(fixture.warningCalls[0][0], /deleted-0\.txt/);
  assert.match(fixture.warningCalls[0][0], /deleted-24\.txt/);
  assert.match(fixture.warningCalls[0][0], /Demo Room/);
});

for (const externalComponents of [false, true]) test(`repeat Save resolves controller components even with a trusted workspace receipt: ${externalComponents}`, async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-repeat-components-"));
  const fixture = createNativeSaveFixture(root, {
    preview: nativePreview(),
    saveResult: { ok: true, status: "saved", has_external_components: externalComponents },
  });
  fixture.vscode.infoResponses.push("Save", undefined);
  assert.equal(await fixture.extension.__test__.saveRoom(), "saved");
  fixture.vscode.openDialogResponses.push([{ fsPath: root }]);
  fixture.vscode.quickPickResponses.push({ project: fixture.project }, []);
  fixture.vscode.infoResponses.push("Save", undefined);
  assert.equal(await fixture.extension.__test__.saveRoom(), "saved");
  const operations = fixture.spawnHarness.calls.filter(call => call.args[0] === "snapshot" && !["homebrew-capabilities", "agent-save-status"].includes(call.args[1]));
  assert.deepEqual(operations.map(call => call.args[1]), ["preview", "create", "preview", "create"]);
  assert.ok(operations.every(call => call.args.includes("--component-selection")));
});

for (const boundary of ["component choice", "preview confirmation"]) test(`a change during Save ${boundary} still reaches controller create`, async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-selection-race-"));
  const fixture = createNativeSaveFixture(root, { preview: nativePreview(), saveResult: { ok: true, status: "saved" } });
  let changed = false;
  const change = () => { fs.writeFileSync(path.join(root, "changed.txt"), "synthetic change"); changed = true; };
  if (boundary === "component choice") {
    const original = fixture.vscode.window.showQuickPick;
    fixture.vscode.window.showQuickPick = async (items, options) => {
      const result = await original(items, options);
      if (options.title === "What should this recovery point preserve?") change();
      return result;
    };
  } else {
    const original = fixture.vscode.window.showInformationMessage;
    fixture.vscode.window.showInformationMessage = async (...args) => {
      const answer = await original(...args);
      if (args.includes("Save")) change();
      return answer;
    };
  }
  fixture.vscode.infoResponses.push("Save", undefined);
  assert.equal(await fixture.extension.__test__.saveRoom(), "saved");
  assert.equal(changed, true);
  assert.equal(fixture.spawnHarness.calls.filter(call => call.args[1] === "create").length, 1);
});

for (const changeAt of ["before chooser", "during chooser"]) test(`Git object changes ${changeAt} cannot bypass controller Save`, async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-git-selection-"));
  const fixture = createNativeSaveFixture(root, { preview: nativePreview(), saveResult: { ok: true, status: "saved" } });
  const changeGit = () => {
    fs.mkdirSync(path.join(root, ".git", "objects", "ab"), { recursive: true });
    fs.writeFileSync(path.join(root, ".git", "objects", "ab", "local-object"), "synthetic object");
  };
  if (changeAt === "before chooser") changeGit();
  else {
    const original = fixture.vscode.window.showQuickPick;
    fixture.vscode.window.showQuickPick = async (items, options) => {
      const result = await original(items, options);
      if (options.title === "What should this recovery point preserve?") changeGit();
      return result;
    };
  }
  fixture.vscode.infoResponses.push("Save", undefined);
  assert.equal(await fixture.extension.__test__.saveRoom(), "saved");
  assert.deepEqual(fixture.spawnHarness.calls.filter(call => call.args[0] === "snapshot" && !["homebrew-capabilities", "agent-save-status"].includes(call.args[1])).map(call => call.args[1]), ["preview", "create"]);
});

test("changing the selected components reaches controller preview and create with the same plan", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-native-save-mode-change-"));
  const policySha = require("./dirty").loadCapturePolicy(root).sha256;
  const fixture = createNativeSaveFixture(root, {
    preview: nativePreview({ previous_entry_count: 3, rcc_capture_pending: false }),
    saveResult: {
      ok: true,
      status: "saved",
      project_id: "demo-room",
      snapshot_id: "jat-2",
      scanned_bytes: 12345,
      data_added_bytes: 1024,
      dimension_id: "backup",
      encryption_domain_id: "domain-a",
      workspace_signature: "c".repeat(64),
      signature_algorithm: "josh-room-stat-v1",
      capture_policy_sha256: policySha,
    },
    onSave: (_args, { root: saveRoot, project }) => {
      project.latest = "jat-2";
      project.snapshots = [{ snapshot_id: "jat-2" }];
      writeStatMarker(saveRoot, {
        snapshot_id: "jat-2",
        workspace_signature: "c".repeat(64),
        capture_policy_sha256: policySha,
      });
    },
  });
  fixture.vscode.infoResponses.push("Save", undefined);
  assert.equal(await fixture.extension.__test__.saveRoom(), "saved");
  fixture.vscode.openDialogResponses.push([{ fsPath: root }]);
  fixture.vscode.quickPickResponses.push(
    { label: "Demo Room", project: fixture.project },
    [{ id: "hauler_content" }], "All tagged local OCI images",
  );
  fixture.vscode.infoResponses.push("Save", undefined);

  assert.equal(await fixture.extension.__test__.saveRoom(), "saved");

  const creates = fixture.spawnHarness.calls.filter((call) => call.args[0] === "snapshot" && call.args[1] === "create");
  assert.equal(creates.length, 2);
  assert.equal(creates[1].args.includes("--all-images"), true);
  const previews = fixture.spawnHarness.calls.filter(call => call.args[0] === "snapshot" && call.args[1] === "preview");
  const selection = call => JSON.parse(call.args[call.args.indexOf("--component-selection") + 1]);
  assert.deepEqual(selection(previews[1]), selection(creates[1]));
  assert.equal(selection(creates[0]).components.hauler_content, "omit");
  assert.equal(selection(creates[1]).components.hauler_content, "refresh");
});

test("choosing another Room invalidates the trusted Save receipt and preserves destination selection", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-native-save-destination-change-"));
  const policySha = require("./dirty").loadCapturePolicy(root).sha256;
  const fixture = createNativeSaveFixture(root, {
    statusResult: { ok: true, state: "clean", path_matches: true, signature_matches: true,
      policy_matches: true, workspace_signature: "c".repeat(64), signature_algorithm: "josh-room-stat-v1",
      capture_policy_sha256: policySha },
    preview: nativePreview({ previous_entry_count: 3, rcc_capture_pending: false }),
    saveResult: {
      ok: true,
      status: "saved",
      project_id: "demo-room",
      snapshot_id: "jat-2",
      scanned_bytes: 12345,
      data_added_bytes: 1024,
      dimension_id: "backup",
      encryption_domain_id: "domain-a",
      workspace_signature: "c".repeat(64),
      signature_algorithm: "josh-room-stat-v1",
      capture_policy_sha256: policySha,
    },
    onSave: (_args, { root: saveRoot, project }) => {
      project.latest = "jat-2";
      project.snapshots = [{ snapshot_id: "jat-2" }];
      writeStatMarker(saveRoot, {
        snapshot_id: "jat-2",
        workspace_signature: "c".repeat(64),
        capture_policy_sha256: policySha,
      });
    },
  });
  fixture.vscode.infoResponses.push("Save", undefined);
  assert.equal(await fixture.extension.__test__.saveRoom(), "saved");
  fixture.vscode.openDialogResponses.push([{ fsPath: root }]);
  fixture.vscode.quickPickResponses.push(
    { create: true },
    [],
  );
  fixture.vscode.inputBoxResponses.push("Another Room");
  fixture.vscode.infoResponses.push("Continue", "Save", undefined);

  assert.equal(await fixture.extension.__test__.saveRoom(), "saved");

  const creates = fixture.spawnHarness.calls.filter((call) => call.args[0] === "snapshot" && call.args[1] === "create");
  assert.equal(creates.length, 2);
  assert.equal(creates[1].args[2], "Another Room");
});

for (const invalidation of ["workspace edit", "capture policy edit", "Room rebind"]) test(`a ${invalidation} invalidates the no-controller Save receipt`, async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), `josh-room-native-save-${invalidation.replaceAll(" ", "-")}-`));
  const policySha = require("./dirty").loadCapturePolicy(root).sha256;
  const fixture = createNativeSaveFixture(root, {
    preview: nativePreview({ previous_entry_count: 3, rcc_capture_pending: false }),
    saveResult: {
      ok: true,
      status: "saved",
      project_id: "demo-room",
      snapshot_id: "jat-2",
      scanned_bytes: 12345,
      data_added_bytes: 1024,
      dimension_id: "backup",
      encryption_domain_id: "domain-a",
      workspace_signature: "c".repeat(64),
      signature_algorithm: "josh-room-stat-v1",
      capture_policy_sha256: policySha,
    },
    onSave: (_args, { root: saveRoot, project }) => {
      project.latest = "jat-2";
      project.snapshots = [{ snapshot_id: "jat-2" }];
      writeStatMarker(saveRoot, {
        snapshot_id: "jat-2",
        workspace_signature: "c".repeat(64),
        capture_policy_sha256: policySha,
      });
    },
  });
  fixture.vscode.infoResponses.push("Save", undefined);
  await fixture.extension.__test__.startDirtyTracking({ subscriptions: [] });
  assert.equal(await fixture.extension.__test__.saveRoom(), "saved");

  if (invalidation === "workspace edit") {
    fixture.watcherCallbacks[0].didChange({ fsPath: path.join(root, "src", "edited.py") });
  } else if (invalidation === "capture policy edit") {
    fs.writeFileSync(path.join(root, ".josh-roomignore"), "generated/cache\n");
    const watcher = fixture.watcherCallbacks.find((item) => item.pattern.pattern === ".josh-roomignore");
    watcher.didChange({ fsPath: path.join(root, ".josh-roomignore") });
  } else {
    writeStatMarker(root, {
      project_id: "other-room",
      dimension_id: "other-dimension",
      encryption_domain_id: "other-domain",
      snapshot_id: "other-jat",
      workspace_signature: "e".repeat(64),
      capture_policy_sha256: policySha,
    });
    fixture.vscode.warningResponses.push("Replace Latest");
  }
  fixture.vscode.openDialogResponses.push([{ fsPath: root }]);
  fixture.vscode.quickPickResponses.push(
    { label: "Demo Room", project: fixture.project },
    [],
  );
  fixture.vscode.infoResponses.push("Save", undefined);

  assert.equal(await fixture.extension.__test__.saveRoom(), "saved");

  assert.equal(fixture.spawnHarness.calls.filter((call) => call.args[0] === "snapshot" && call.args[1] === "create").length, 2);
});

test("workspace events during native Save keep the new Room marked dirty", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-native-save-race-"));
  const policySha = require("./dirty").loadCapturePolicy(root).sha256;
  const fixture = createNativeSaveFixture(root, {
    preview: nativePreview({ previous_entry_count: 3, rcc_capture_pending: false }),
    saveResult: {
      ok: true,
      status: "saved",
      project_id: "demo-room",
      snapshot_id: "jat-2",
      scanned_bytes: 12345,
      data_added_bytes: 1024,
      dimension_id: "backup",
      encryption_domain_id: "domain-a",
      workspace_signature: "c".repeat(64),
      signature_algorithm: "josh-room-stat-v1",
      capture_policy_sha256: policySha,
    },
    onSave: (_args, { root: saveRoot, vscode }) => {
      fixture.watcherCallbacks[0]?.didChange({ fsPath: path.join(saveRoot, "src", "during-save.py") });
      writeStatMarker(saveRoot, {
        snapshot_id: "jat-2",
        workspace_signature: "c".repeat(64),
        capture_policy_sha256: policySha,
      });
    },
  });
  fixture.vscode.infoResponses.push("Save", undefined);
  await fixture.extension.__test__.startDirtyTracking({ subscriptions: [] });

  assert.equal(await fixture.extension.__test__.saveRoom(), "saved-but-dirty");

  assert.equal(fixture.statusItem.tooltip, "Changes to save");
});

test("invalid or symlinked capture policy fails closed without starting workspace status", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-invalid-capture-policy-"));
  writeMarker(root);
  const target = path.join(root, "private-ignore-target");
  fs.writeFileSync(target, "generated\n");
  fs.symlinkSync(target, path.join(root, ".josh-roomignore"));
  const { vscode, statusItem, watcherCallbacks } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => ({ stdout: JSON.stringify({ ok: true }) }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);

  await extension.__test__.startDirtyTracking({ subscriptions: [] });

  assert.equal(spawnHarness.calls.length, 0);
  assert.match(statusItem.tooltip, /Changes to save|Unsaved editors|Checking/);
  assert.equal(watcherCallbacks.some((watcher) => watcher.pattern.pattern === ".josh-roomignore"), true);
});

test("startup queues workspace changes that happen before the first authoritative status returns", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-race-test-"));
  const changed = path.join(root, "src.txt");
  fs.writeFileSync(changed, "before\n");
  writeMarker(root, { dimension_id: "archive", project_id: "demo-room", display_name: "Demo Room" });
  const { vscode, statusItem, watcherCallbacks } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args, child, calls }) => {
    if (args[0] === "status") {
      const statusCount = spawnHarness.calls.filter((entry) => entry.args[0] === "status").length;
      if (statusCount === 1) {
        child.statusPayload = {
          stdout: JSON.stringify({
            ok: true,
            path_matches: true,
            fingerprint_matches: true,
            state: "clean",
            current_workspace_fingerprint: "a".repeat(64),
            saved_workspace_fingerprint: "a".repeat(64),
          }),
        };
        return { autoClose: false };
      }
      return {
        stdout: JSON.stringify({
          ok: false,
          path_matches: true,
          fingerprint_matches: false,
          state: "changed",
          current_workspace_fingerprint: "b".repeat(64),
          saved_workspace_fingerprint: "a".repeat(64),
        }),
      };
    }
    return { stdout: JSON.stringify({ ok: true }) };
  });

  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  const started = extension.__test__.startDirtyTracking({ subscriptions: [] });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(watcherCallbacks.length > 0, true);
  fs.writeFileSync(changed, "after\n");
  watcherCallbacks[0].didChange({ fsPath: changed });
  const statusCall = spawnHarness.calls.find((entry) => entry.args[0] === "status");
  statusCall.child.closeWith(statusCall.child.statusPayload);
  await started;

  assert.match(statusItem.tooltip, /Changes to save|Unsaved editors|Checking/);
  assert.doesNotMatch(statusItem.text, /Saved/);
});

function catalogResponse() {
  return {
    stdout: JSON.stringify({
      ok: true,
      dimensions: [{
        id: "trusted-dimension",
        display_name: "Trusted Dimension",
        provider: "r2",
        projects: [{
          id: "trusted-room",
          display_name: "Trusted Room",
          snapshots: [
            { snapshot_id: "new-snapshot", created_at: "2026-08-26T12:00:00Z", workspace_fingerprint: "a".repeat(64) },
            { snapshot_id: "old-snapshot", created_at: "2026-08-25T12:00:00Z", workspace_fingerprint: "a".repeat(64) },
          ],
        }],
      }],
    }),
  };
}

function snapshotResponse() {
  return {
    stdout: JSON.stringify({
      ok: true,
      latest: "new-snapshot",
      snapshots: [
        { snapshot_id: "new-snapshot", created_at: "2026-08-26T12:00:00Z" },
        { snapshot_id: "old-snapshot", created_at: "2026-08-25T12:00:00Z" },
      ],
    }),
  };
}

test("Link and Repair use an explicit trusted Dimension, Room, and JAT instead of a stale v2 marker", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-trusted-link-test-"));
  writeMarker(root, {
    dimension_id: "stale-dimension",
    project_id: "stale-room",
    snapshot_id: "stale-snapshot",
    display_name: "Stale Room",
  });
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions") return catalogResponse();
    if (args[0] === "snapshots") return snapshotResponse();
    return { stdout: JSON.stringify({ ok: true }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  vscode.quickPickResponses.push({
    project: { id: "trusted-room", display_name: "Trusted Room", dimension_id: "trusted-dimension", snapshots: [
      { snapshot_id: "new-snapshot", workspace_fingerprint: "a".repeat(64) },
      { snapshot_id: "old-snapshot", workspace_fingerprint: "a".repeat(64) },
    ] },
    snapshot: { snapshot_id: "old-snapshot" },
    snapshotId: "old-snapshot",
    dimension_id: "trusted-dimension",
  });
  await extension.__test__.linkRoom();
  vscode.quickPickResponses.push({
    project: { id: "trusted-room", display_name: "Trusted Room", dimension_id: "trusted-dimension", snapshots: [
      { snapshot_id: "new-snapshot", workspace_fingerprint: "a".repeat(64) },
      { snapshot_id: "old-snapshot", workspace_fingerprint: "a".repeat(64) },
    ] },
    snapshot: { snapshot_id: "new-snapshot" },
    snapshotId: "new-snapshot",
    dimension_id: "trusted-dimension",
  });
  await extension.__test__.repairRoom();

  const operations = spawnHarness.calls.filter((entry) => ["link", "repair"].includes(entry.args[0]));
  assert.equal(operations.length, 2);
  for (const operation of operations) {
    assert.deepEqual(
      [operation.args[operation.args.indexOf("--dimension") + 1], operation.args[operation.args.indexOf("--project") + 1]],
      ["trusted-dimension", "trusted-room"],
    );
    assert.notEqual(operation.args[operation.args.indexOf("--snapshot") + 1], "stale-snapshot");
  }
});

test("Link Existing Folder verifies a legacy JAT in isolation before binding", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-legacy-link-match-test-"));
  const content = path.join(root, "keep.txt");
  fs.writeFileSync(content, "keep this folder unchanged\n");
  const before = fs.readFileSync(content, "utf8");
  const { vscode, statusItem } = createVscodeMock(root);
  let verificationRoot;
  const linkCalls = [];
  const fingerprint = "a".repeat(64);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions") return { stdout: JSON.stringify({ ok: true, dimensions: [{
      id: "archive", display_name: "Archive", provider: "minio", projects: [{
        id: "legacy-room", display_name: "Legacy Room", snapshots: [{
          snapshot_id: "legacy-jat", display_name: "Legacy JAT", workspace_fingerprint: "0".repeat(64),
        }],
      }],
    }] }) };
    if (args[0] === "auth" && args[1] === "status") return { stdout: JSON.stringify({ ok: true, state: "missing" }) };
    if (args[0] === "hydrate") {
      verificationRoot = args[args.indexOf("--destination") + 1];
      return { stdout: JSON.stringify({ ok: true }) };
    }
    if (args[0] === "status") return { stdout: JSON.stringify({
      ok: true, path_matches: true, state: "clean", current_workspace_fingerprint: fingerprint,
    }) };
    if (args[0] === "link") {
      linkCalls.push(args);
      return { stdout: JSON.stringify({ ok: true, workspace_fingerprint: fingerprint }) };
    }
    return { stdout: JSON.stringify({ ok: true }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);

  assert.equal(await extension.__test__.linkRoom({
    kind: "jat",
    project: { id: "legacy-room", display_name: "Legacy Room", dimension_id: "archive" },
    snapshot: { snapshot_id: "legacy-jat" },
    snapshotId: "legacy-jat",
    dimension_id: "archive",
  }), "linked");
  assert.equal(linkCalls.length, 1);
  assert.equal(linkCalls[0][linkCalls[0].indexOf("--workspace-fingerprint") + 1], fingerprint);
  assert.equal(fs.readFileSync(content, "utf8"), before);
  assert.equal(fs.existsSync(verificationRoot), false);
});

test("legacy Link Existing Folder rejects a mismatch without touching the folder", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-legacy-link-mismatch-test-"));
  const content = path.join(root, "keep.txt");
  fs.writeFileSync(content, "keep this folder unchanged\n");
  const before = fs.readFileSync(content, "utf8");
  const { vscode, statusItem, warningCalls } = createVscodeMock(root);
  let verificationRoot;
  let linkCalls = 0;
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions") return { stdout: JSON.stringify({ ok: true, dimensions: [{
      id: "archive", display_name: "Archive", provider: "minio", projects: [{
        id: "legacy-room", display_name: "Legacy Room", snapshots: [{
          snapshot_id: "legacy-jat", display_name: "Legacy JAT", workspace_fingerprint: "0".repeat(64),
        }],
      }],
    }] }) };
    if (args[0] === "auth" && args[1] === "status") return { stdout: JSON.stringify({ ok: true, state: "missing" }) };
    if (args[0] === "hydrate") {
      verificationRoot = args[args.indexOf("--destination") + 1];
      return { stdout: JSON.stringify({ ok: true }) };
    }
    if (args[0] === "status") {
      const workspace = args[args.indexOf("--workspace") + 1];
      return { stdout: JSON.stringify({
        ok: true, path_matches: true, state: "clean",
        current_workspace_fingerprint: workspace === root ? "a".repeat(64) : "b".repeat(64),
      }) };
    }
    if (args[0] === "link") {
      linkCalls += 1;
      return { stdout: JSON.stringify({ ok: true }) };
    }
    return { stdout: JSON.stringify({ ok: true }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);

  assert.equal(await extension.__test__.linkRoom({
    kind: "jat",
    project: { id: "legacy-room", display_name: "Legacy Room", dimension_id: "archive" },
    snapshot: { snapshot_id: "legacy-jat" },
    snapshotId: "legacy-jat",
    dimension_id: "archive",
  }), "mismatch");
  assert.equal(linkCalls, 0);
  assert.equal(fs.readFileSync(content, "utf8"), before);
  assert.equal(fs.existsSync(verificationRoot), false);
  assert.match(warningCalls[0][0], /does not match.*Enter.*save this folder as a new Room/);
  assert.deepEqual(warningCalls[0].slice(1), ["Enter", "Save as New"]);
});

test("clicking a historical JAT and pressing Enter hydrates that exact old snapshot", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-historical-jat-test-"));
  writeMarker(root, { snapshot_id: "new-snapshot" });
  const previousRoot = process.env.JOSH_ROOM_WORKSPACE_ROOT;
  const previousInstance = process.env.JOSH_ROOM_INSTANCE;
  process.env.JOSH_ROOM_WORKSPACE_ROOT = root;
  process.env.JOSH_ROOM_INSTANCE = path.join(root, "state");
  try {
    const { vscode, statusItem, executeCalls } = createVscodeMock(root);
    const spawnHarness = createSpawnHarness(({ args }) => {
      if (args[0] === "dimensions") return catalogResponse();
      if (args[0] === "snapshots") return snapshotResponse();
      if (args[0] === "hydrate") return { stdout: JSON.stringify({ ok: true }) };
      return { stdout: JSON.stringify({ ok: true }) };
    });
    const extension = loadExtension(vscode, spawnHarness.spawn);
    extension.__test__.setStatusItem(statusItem);
    await extension.__test__.enterRoom({
      kind: "jat",
      id: "old-snapshot",
      snapshot: { snapshot_id: "old-snapshot" },
      project: { id: "trusted-room", display_name: "Trusted Room" },
      dimension: { id: "trusted-dimension", display_name: "Trusted Dimension" },
    });

    const hydrate = spawnHarness.calls.find((entry) => entry.args[0] === "hydrate");
    assert.ok(hydrate);
    assert.equal(hydrate.args[hydrate.args.indexOf("--snapshot") + 1], "old-snapshot");
    assert.equal(executeCalls.some(([name]) => name === "vscode.openFolder"), true);
  } finally {
    if (previousRoot === undefined) delete process.env.JOSH_ROOM_WORKSPACE_ROOT;
    else process.env.JOSH_ROOM_WORKSPACE_ROOT = previousRoot;
    if (previousInstance === undefined) delete process.env.JOSH_ROOM_INSTANCE;
    else process.env.JOSH_ROOM_INSTANCE = previousInstance;
  }
});

test("Enter reopens a canonical Room from an unrelated CWD without provider or restore work", async () => {
  const cwd = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-enter-unrelated-cwd-test-"));
  const workspaceRoot = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-enter-canonical-root-test-"));
  const destination = path.join(workspaceRoot, "trusted-room");
  fs.mkdirSync(destination);
  fs.writeFileSync(path.join(destination, "keep.txt"), "keep this materialization\n");
  writeMarker(destination, {
    dimension_id: "trusted-dimension",
    project_id: "trusted-room",
    snapshot_id: "new-snapshot",
    workspace_path_sha256: sha256Hex(destination),
  });
  const previousRoot = process.env.JOSH_ROOM_WORKSPACE_ROOT;
  const previousInstance = process.env.JOSH_ROOM_INSTANCE;
  process.env.JOSH_ROOM_WORKSPACE_ROOT = workspaceRoot;
  process.env.JOSH_ROOM_INSTANCE = path.join(workspaceRoot, "state");
  try {
    const { vscode, statusItem, executeCalls } = createVscodeMock(cwd);
    const spawnHarness = createSpawnHarness(({ args }) => {
      if (args[0] === "dimensions") return catalogResponse();
      if (args[0] === "snapshots") return snapshotResponse();
      if (args[0] === "hydrate") return { stdout: JSON.stringify({ ok: true }) };
      return { stdout: JSON.stringify({ ok: true }) };
    });
    const extension = loadExtension(vscode, spawnHarness.spawn);
    extension.__test__.setStatusItem(statusItem);

    await extension.__test__.enterRoom({
      kind: "jat",
      id: "new-snapshot",
      snapshot_id: "new-snapshot",
      snapshot: { snapshot_id: "new-snapshot" },
      project: { id: "trusted-room", display_name: "Trusted Room" },
      dimension: { id: "trusted-dimension", display_name: "Trusted Dimension" },
    });

    assert.deepEqual(spawnHarness.calls, []);
    assert.deepEqual(executeCalls.find(([name]) => name === "vscode.openFolder"), [
      "vscode.openFolder", { fsPath: destination }, false,
    ]);
  } finally {
    if (previousRoot === undefined) delete process.env.JOSH_ROOM_WORKSPACE_ROOT;
    else process.env.JOSH_ROOM_WORKSPACE_ROOT = previousRoot;
    if (previousInstance === undefined) delete process.env.JOSH_ROOM_INSTANCE;
    else process.env.JOSH_ROOM_INSTANCE = previousInstance;
  }
});

test("clean historical JAT Enter switches the same canonical Room directory atomically", async () => {
  const cwd = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-enter-switch-cwd-test-"));
  const workspaceRoot = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-enter-switch-root-test-"));
  const destination = path.join(workspaceRoot, "trusted-room");
  fs.mkdirSync(destination);
  fs.writeFileSync(path.join(destination, "before.txt"), "before\n");
  writeMarker(destination, {
    dimension_id: "trusted-dimension",
    project_id: "trusted-room",
    snapshot_id: "new-snapshot",
    workspace_path_sha256: sha256Hex(destination),
  });
  const previousRoot = process.env.JOSH_ROOM_WORKSPACE_ROOT;
  const previousInstance = process.env.JOSH_ROOM_INSTANCE;
  process.env.JOSH_ROOM_WORKSPACE_ROOT = workspaceRoot;
  process.env.JOSH_ROOM_INSTANCE = path.join(workspaceRoot, "state");
  try {
    const { vscode, statusItem, warningResponses, warningCalls, executeCalls } = createVscodeMock(cwd);
    warningResponses.push("Switch Recovery Point");
    const spawnHarness = createSpawnHarness(({ args }) => {
      if (args[0] === "status") return { stdout: JSON.stringify({
        ok: true,
        state: "clean",
        path_matches: true,
        fingerprint_matches: true,
      }) };
      if (args[0] === "hydrate") {
        const restored = args[args.indexOf("--destination") + 1];
        fs.mkdirSync(restored, { recursive: true });
        fs.writeFileSync(path.join(restored, "after.txt"), "after\n");
        writeMarker(restored, {
          dimension_id: "trusted-dimension",
          project_id: "trusted-room",
          snapshot_id: "old-snapshot",
          workspace_path_sha256: sha256Hex(restored),
        });
        return { stdout: JSON.stringify({ ok: true, destination: restored, snapshot_id: "old-snapshot" }) };
      }
      return { stdout: JSON.stringify({ ok: true }) };
    });
    const extension = loadExtension(vscode, spawnHarness.spawn);
    extension.__test__.setStatusItem(statusItem);

    await extension.__test__.enterRoom({
      kind: "jat",
      id: "old-snapshot",
      snapshot_id: "old-snapshot",
      snapshot: { snapshot_id: "old-snapshot" },
      project: { id: "trusted-room", display_name: "Trusted Room" },
      dimension: { id: "trusted-dimension", display_name: "Trusted Dimension" },
    });

    const hydrate = spawnHarness.calls.find((entry) => entry.args[0] === "hydrate");
    assert.ok(hydrate);
    assert.notEqual(hydrate.args[hydrate.args.indexOf("--destination") + 1], destination);
    assert.equal(fs.existsSync(path.join(destination, "after.txt")), true);
    assert.equal(fs.existsSync(path.join(destination, "before.txt")), false);
    assert.equal(JSON.parse(fs.readFileSync(path.join(destination, ".josh-room.json"))).snapshot_id, "old-snapshot");
    assert.equal(fs.existsSync(`${destination}.josh-room-backup`), false);
    assert.match(warningCalls[0][0], /Switch this Room to.*old-snapshot/);
    assert.deepEqual(warningCalls[0].slice(-2), [{ modal: true }, "Switch Recovery Point"]);
    assert.deepEqual(executeCalls.find(([name]) => name === "vscode.openFolder"), [
      "vscode.openFolder", { fsPath: destination }, false,
    ]);
  } finally {
    if (previousRoot === undefined) delete process.env.JOSH_ROOM_WORKSPACE_ROOT;
    else process.env.JOSH_ROOM_WORKSPACE_ROOT = previousRoot;
    if (previousInstance === undefined) delete process.env.JOSH_ROOM_INSTANCE;
    else process.env.JOSH_ROOM_INSTANCE = previousInstance;
  }
});

test("clean historical JAT Enter rewrites the promoted marker hash and reuses the final path without rehydrating", async () => {
  const cwd = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-enter-switch-rebind-cwd-test-"));
  const workspaceRoot = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-enter-switch-rebind-root-test-"));
  const destination = path.join(workspaceRoot, "trusted-room");
  const stateRoot = path.join(workspaceRoot, "state");
  fs.mkdirSync(destination);
  fs.writeFileSync(path.join(destination, "before.txt"), "before\n");
  writeMarker(destination, {
    dimension_id: "trusted-dimension",
    project_id: "trusted-room",
    snapshot_id: "new-snapshot",
    workspace_path_sha256: sha256Hex(destination),
  });
  const previousRoot = process.env.JOSH_ROOM_WORKSPACE_ROOT;
  const previousInstance = process.env.JOSH_ROOM_INSTANCE;
  process.env.JOSH_ROOM_WORKSPACE_ROOT = workspaceRoot;
  process.env.JOSH_ROOM_INSTANCE = stateRoot;
  try {
    const first = createVscodeMock(cwd);
    const spawnHarness = createSpawnHarness(({ args }) => {
      if (args[0] === "status") {
        return { stdout: JSON.stringify({
          ok: true,
          state: "clean",
          path_matches: true,
          fingerprint_matches: true,
        }) };
      }
      if (args[0] === "hydrate") {
        const restored = args[args.indexOf("--destination") + 1];
        fs.mkdirSync(restored, { recursive: true });
        fs.writeFileSync(path.join(restored, "after.txt"), "after\n");
        writeMarker(restored, {
          dimension_id: "trusted-dimension",
          project_id: "trusted-room",
          snapshot_id: "old-snapshot",
          workspace_path_sha256: sha256Hex(restored),
        });
        return { stdout: JSON.stringify({ ok: true, destination: restored, snapshot_id: "old-snapshot" }) };
      }
      return { stdout: JSON.stringify({ ok: true }) };
    });
    const extension = loadExtension(first.vscode, spawnHarness.spawn);
    extension.__test__.setStatusItem(first.statusItem);
    first.warningResponses.push("Switch Recovery Point");

    const selected = {
      kind: "jat",
      id: "old-snapshot",
      snapshot_id: "old-snapshot",
      snapshot: { snapshot_id: "old-snapshot" },
      project: {
        id: "trusted-room",
        display_name: "Trusted Room",
        dimension_id: "trusted-dimension",
        dimension: { id: "trusted-dimension", display_name: "Trusted Dimension" },
      },
      dimension: { id: "trusted-dimension", display_name: "Trusted Dimension" },
    };
    await extension.__test__.enterRoom(selected);

    const marker = JSON.parse(fs.readFileSync(path.join(destination, ".josh-room.json"), "utf8"));
    const locator = JSON.parse(fs.readFileSync(path.join(stateRoot, "materializations.json"), "utf8"));
    const statusCall = spawnHarness.calls.find((entry) => entry.args[0] === "status");

    assert.equal(marker.workspace_path_sha256, sha256Hex(destination));
    assert.equal(marker.snapshot_id, "old-snapshot");
    assert.equal(locator.materializations[JSON.stringify(["trusted-dimension", "trusted-room"])], destination);
    assert.equal(statusCall.args[statusCall.args.indexOf("--workspace") + 1], destination);

    const reopened = createVscodeMock(destination);
    const reopenedExtension = loadExtension(reopened.vscode, spawnHarness.spawn);
    reopenedExtension.__test__.setStatusItem(reopened.statusItem);
    const before = spawnHarness.calls.length;
    const reopenedSelected = { ...selected, snapshotId: "old-snapshot" };
    assert.equal(await reopenedExtension.__test__.enterRoom(reopenedSelected), "current");
    assert.equal(spawnHarness.calls.length, before);
    assert.equal(reopened.executeCalls.some(([name]) => name === "vscode.openFolder"), false);
  } finally {
    if (previousRoot === undefined) delete process.env.JOSH_ROOM_WORKSPACE_ROOT;
    else process.env.JOSH_ROOM_WORKSPACE_ROOT = previousRoot;
    if (previousInstance === undefined) delete process.env.JOSH_ROOM_INSTANCE;
    else process.env.JOSH_ROOM_INSTANCE = previousInstance;
  }
});

test("dirty historical JAT Enter offers safe actions without replacing local content", async () => {
  const cwd = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-enter-dirty-cwd-test-"));
  const workspaceRoot = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-enter-dirty-root-test-"));
  const destination = path.join(workspaceRoot, "trusted-room");
  fs.mkdirSync(destination);
  const content = path.join(destination, "unsaved.txt");
  fs.writeFileSync(content, "do not clobber\n");
  writeMarker(destination, {
    dimension_id: "trusted-dimension",
    project_id: "trusted-room",
    snapshot_id: "new-snapshot",
    workspace_path_sha256: sha256Hex(destination),
  });
  const previousRoot = process.env.JOSH_ROOM_WORKSPACE_ROOT;
  const previousInstance = process.env.JOSH_ROOM_INSTANCE;
  process.env.JOSH_ROOM_WORKSPACE_ROOT = workspaceRoot;
  process.env.JOSH_ROOM_INSTANCE = path.join(workspaceRoot, "state");
  try {
    const { vscode, statusItem, warningResponses, warningCalls } = createVscodeMock(cwd);
    warningResponses.push("Cancel");
    const spawnHarness = createSpawnHarness(({ args }) => {
      if (args[0] === "status") return { stdout: JSON.stringify({
        ok: false,
        state: "changed",
        path_matches: true,
        fingerprint_matches: false,
      }) };
      if (args[0] === "hydrate") throw new Error("dirty Room must not hydrate");
      return { stdout: JSON.stringify({ ok: true }) };
    });
    const extension = loadExtension(vscode, spawnHarness.spawn);
    extension.__test__.setStatusItem(statusItem);

    assert.equal(await extension.__test__.enterRoom({
      kind: "jat",
      id: "old-snapshot",
      snapshot_id: "old-snapshot",
      snapshot: { snapshot_id: "old-snapshot" },
      project: { id: "trusted-room", display_name: "Trusted Room" },
      dimension: { id: "trusted-dimension", display_name: "Trusted Dimension" },
    }), "cancelled");
    assert.deepEqual(spawnHarness.calls.map((entry) => entry.args[0]), ["status"]);
    assert.equal(fs.readFileSync(content, "utf8"), "do not clobber\n");
    assert.match(warningCalls[0][0], /Save Current First.*Discard Changes \& Switch.*Cancel/);
    assert.deepEqual(warningCalls[0].slice(-4), [
      { modal: true }, "Save Current First", "Discard Changes & Switch", "Cancel",
    ]);
  } finally {
    if (previousRoot === undefined) delete process.env.JOSH_ROOM_WORKSPACE_ROOT;
    else process.env.JOSH_ROOM_WORKSPACE_ROOT = previousRoot;
    if (previousInstance === undefined) delete process.env.JOSH_ROOM_INSTANCE;
    else process.env.JOSH_ROOM_INSTANCE = previousInstance;
  }
});

test("stale local Room locator entries are repaired from corroborated markers", async () => {
  const cwd = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-enter-stale-index-cwd-test-"));
  const workspaceRoot = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-enter-stale-index-root-test-"));
  const destination = path.join(workspaceRoot, "trusted-room");
  const stateRoot = path.join(workspaceRoot, "state");
  fs.mkdirSync(destination);
  fs.writeFileSync(path.join(destination, "keep.txt"), "keep\n");
  writeMarker(destination, {
    dimension_id: "trusted-dimension",
    project_id: "trusted-room",
    snapshot_id: "new-snapshot",
    workspace_path_sha256: sha256Hex(destination),
  });
  fs.mkdirSync(stateRoot);
  fs.writeFileSync(path.join(stateRoot, "materializations.json"), JSON.stringify({
    format_version: 1,
    materializations: { [JSON.stringify(["trusted-dimension", "trusted-room"])]: path.join(workspaceRoot, "removed-room") },
  }));
  const previousRoot = process.env.JOSH_ROOM_WORKSPACE_ROOT;
  const previousInstance = process.env.JOSH_ROOM_INSTANCE;
  process.env.JOSH_ROOM_WORKSPACE_ROOT = workspaceRoot;
  process.env.JOSH_ROOM_INSTANCE = stateRoot;
  try {
    const { vscode, statusItem, executeCalls } = createVscodeMock(cwd);
    const spawnHarness = createSpawnHarness(() => ({ stdout: JSON.stringify({ ok: true }) }));
    const extension = loadExtension(vscode, spawnHarness.spawn);
    extension.__test__.setStatusItem(statusItem);

    await extension.__test__.enterRoom({
      kind: "jat",
      id: "new-snapshot",
      snapshot_id: "new-snapshot",
      snapshot: { snapshot_id: "new-snapshot" },
      project: { id: "trusted-room", display_name: "Trusted Room" },
      dimension: { id: "trusted-dimension", display_name: "Trusted Dimension" },
    });

    assert.deepEqual(spawnHarness.calls, []);
    assert.deepEqual(executeCalls.find(([name]) => name === "vscode.openFolder"), [
      "vscode.openFolder", { fsPath: destination }, false,
    ]);
    const repaired = JSON.parse(fs.readFileSync(path.join(stateRoot, "materializations.json")));
    assert.equal(repaired.materializations[JSON.stringify(["trusted-dimension", "trusted-room"])], destination);
  } finally {
    if (previousRoot === undefined) delete process.env.JOSH_ROOM_WORKSPACE_ROOT;
    else process.env.JOSH_ROOM_WORKSPACE_ROOT = previousRoot;
    if (previousInstance === undefined) delete process.env.JOSH_ROOM_INSTANCE;
    else process.env.JOSH_ROOM_INSTANCE = previousInstance;
  }
});

test("identical Room IDs in different Dimensions cannot collide on first materialization", async () => {
  const cwd = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-enter-dimension-collision-cwd-test-"));
  const workspaceRoot = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-enter-dimension-collision-root-test-"));
  const existing = path.join(workspaceRoot, "same-room");
  fs.mkdirSync(existing);
  writeMarker(existing, {
    dimension_id: "archive",
    project_id: "same-room",
    snapshot_id: "archive-jat",
    workspace_path_sha256: sha256Hex(existing),
  });
  const previousRoot = process.env.JOSH_ROOM_WORKSPACE_ROOT;
  const previousInstance = process.env.JOSH_ROOM_INSTANCE;
  process.env.JOSH_ROOM_WORKSPACE_ROOT = workspaceRoot;
  process.env.JOSH_ROOM_INSTANCE = path.join(workspaceRoot, "state");
  try {
    const { vscode, statusItem, executeCalls } = createVscodeMock(cwd);
    const spawnHarness = createSpawnHarness(({ args }) => {
      if (args[0] === "hydrate") {
        const destination = args[args.indexOf("--destination") + 1];
        fs.mkdirSync(destination, { recursive: true });
        writeMarker(destination, {
          dimension_id: "backup",
          project_id: "same-room",
          snapshot_id: "backup-jat",
          workspace_path_sha256: sha256Hex(destination),
        });
      }
      return { stdout: JSON.stringify({ ok: true }) };
    });
    const extension = loadExtension(vscode, spawnHarness.spawn);
    extension.__test__.setStatusItem(statusItem);

    await extension.__test__.enterRoom({
      kind: "jat",
      id: "backup-jat",
      snapshot_id: "backup-jat",
      snapshot: { snapshot_id: "backup-jat" },
      project: { id: "same-room", display_name: "Same Room" },
      dimension: { id: "backup", display_name: "Backup", provider: "minio" },
    });

    const hydrate = spawnHarness.calls.find((entry) => entry.args[0] === "hydrate");
    assert.ok(hydrate);
    const destination = hydrate.args[hydrate.args.indexOf("--destination") + 1];
    assert.equal(destination, path.join(workspaceRoot, "backup--same-room"));
    assert.equal(fs.existsSync(existing), true);
    assert.equal(JSON.parse(fs.readFileSync(path.join(existing, ".josh-room.json"))).dimension_id, "archive");
    assert.deepEqual(executeCalls.find(([name]) => name === "vscode.openFolder"), [
      "vscode.openFolder", { fsPath: destination }, false,
    ]);
  } finally {
    if (previousRoot === undefined) delete process.env.JOSH_ROOM_WORKSPACE_ROOT;
    else process.env.JOSH_ROOM_WORKSPACE_ROOT = previousRoot;
    if (previousInstance === undefined) delete process.env.JOSH_ROOM_INSTANCE;
    else process.env.JOSH_ROOM_INSTANCE = previousInstance;
  }
});

test("a v1 marker requires explicit selection for Serve instead of guessing a Dimension", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-v1-serve-test-"));
  fs.writeFileSync(path.join(root, ".josh-room.json"), JSON.stringify({
    format_version: 1,
    project_id: "same-room",
    display_name: "Legacy Room",
  }));
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions") {
      return { stdout: JSON.stringify({ dimensions: [
        { id: "archive", display_name: "Archive", provider: "r2", projects: [{ id: "same-room", display_name: "Legacy Room" }] },
        { id: "backup", display_name: "Backup", provider: "minio", projects: [{ id: "same-room", display_name: "Legacy Room" }] },
      ] }) };
    }
    if (args[0] === "snapshots") return snapshotResponse();
    return { stdout: JSON.stringify({ ok: true }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  assert.equal(extension.__test__.roomLabel({
    id: "same-room", display_name: "Legacy Room", dimension_id: "archive",
  }), "Legacy Room · archive");
  const projects = [
    { id: "same-room", display_name: "Legacy Room", dimension_id: "archive" },
    { id: "same-room", display_name: "Legacy Room", dimension_id: "backup" },
  ];
  vscode.quickPickResponses.push({ project: projects[1] });
  const selected = await extension.__test__.chooseServeProject(projects, {
    format_version: 1,
    project_id: "same-room",
    display_name: "Legacy Room",
  });
  assert.equal(selected.dimension_id, "backup");
});

test("serving a historical JAT preserves its provider, Dimension, Room, and snapshot", async () => {
  for (const provider of ["r2", "minio"]) {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), `josh-room-${provider}-jat-serve-test-`));
    const { vscode, statusItem } = createVscodeMock(root);
    const terminalCalls = [];
    const dimensionId = `${provider}-dimension`;
    const spawnHarness = createSpawnHarness(({ args }) => {
      if (args[0] === "dimensions" && !args.includes("--with-hierarchy")) return { stdout: JSON.stringify({
        ok: true,
        dimensions: [{
          id: dimensionId,
          display_name: provider === "r2" ? "Cloud Archive" : "MinIO Archive",
          provider,
          projects: [{
            id: "room-a",
            display_name: "Room A",
            snapshots: [
              { snapshot_id: "jat-new", created_at: "2026-08-27T00:01:00Z" },
              { snapshot_id: "jat-old", created_at: "2026-08-26T00:01:00Z" },
            ],
          }],
        }],
      }) };
      if (args[0] === "auth" && args[1] === "status") return { stdout: JSON.stringify({ ok: true, state: "connected" }) };
      if (args[0] === "encryption" && args[1] === "status") return { stdout: JSON.stringify({ ok: true, state: "ready" }) };
      if (args[0] === "snapshots") return { stdout: JSON.stringify({
        ok: true,
        latest: "jat-new",
        snapshots: [
          { snapshot_id: "jat-new", created_at: "2026-08-27T00:01:00Z" },
          { snapshot_id: "jat-old", created_at: "2026-08-26T00:01:00Z" },
        ],
      }) };
      throw new Error(`unexpected command: ${args.join(" ")}`);
    });
    const extension = loadExtension(vscode, spawnHarness.spawn);
    extension.__test__.setStatusItem(statusItem);

    const result = await extension.__test__.serveRoom({
      kind: "jat",
      id: "jat-old",
      snapshot_id: "jat-old",
      project: { id: "room-a", display_name: "Room A" },
      dimension: { id: dimensionId, display_name: "Archive", provider },
    }, {
      startRegistry: async (options) => {
        terminalCalls.push(options);
        return "started";
      },
    });

    assert.equal(result, "started");
    assert.equal(terminalCalls.length, 1);
    assert.deepEqual(terminalCalls[0].args, [
      "serve", "room-a", "--snapshot", "jat-old", "--backend", provider, "--dimension", dimensionId,
    ]);
    assert.equal(terminalCalls[0].args.includes("jat-new"), false);
    assert.equal(spawnHarness.calls.filter((entry) => entry.args[0] === "snapshots").length, 1);
  }
});

test("JAT nodes expose the existing Serve Images action in root and template manifests", () => {
  for (const manifest of ["vscode-extension/package.json", "templates/room/vscode-extension/package.json"]) {
    const packageJson = JSON.parse(fs.readFileSync(path.join(__dirname, "..", manifest), "utf8"));
    assert.ok(packageJson.contributes.menus["view/item/context"].some((item) => (
      item.command === "joshRoom.serve"
      && item.when.includes("viewItem == jat")
    )));
  }
});

test("same-named Dimensions produce stable command-palette Room labels", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-same-named-dimensions-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const extension = loadExtension(vscode, createSpawnHarness(() => ({
    stdout: JSON.stringify({ ok: true }),
  })).spawn);
  extension.__test__.setStatusItem(statusItem);
  const rooms = flattenDimensionRooms({
    dimensions: [
      { id: "archive", display_name: "Shared", projects: [{ id: "same-room", display_name: "Same Room" }] },
      { id: "backup", display_name: "Shared", projects: [{ id: "same-room", display_name: "Same Room" }] },
    ],
  });
  const labels = rooms.map((room) => extension.__test__.roomLabel(room));
  assert.deepEqual(labels, ["Same Room · Shared (archive)", "Same Room · Shared (backup)"]);
});

test("status JSON remains consumable when the status child exits with code 2", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-status-exit-test-"));
  const { vscode } = createVscodeMock(root);
  const payload = {
    ok: false,
    state: "changed",
    path_matches: true,
    fingerprint_matches: false,
  };
  const extension = loadExtension(vscode, createSpawnHarness(() => ({
    stdout: JSON.stringify(payload),
    code: 2,
  })).spawn);
  assert.deepEqual(await extension.__test__.runJoshRoom(["status"], root), payload);
});

test("startup seeds dirtyBuffers from an already-open dirty editor", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-open-editor-test-"));
  const changed = path.join(root, "already-open.txt");
  fs.writeFileSync(changed, "saved\n");
  writeMarker(root);
  const { vscode, statusItem } = createVscodeMock(root, [{
    uri: { fsPath: changed },
    isDirty: true,
  }]);
  const extension = loadExtension(vscode, createSpawnHarness(({ args }) => {
    if (args[0] === "status") {
      return { stdout: JSON.stringify({
        ok: true,
        path_matches: true,
        fingerprint_matches: true,
        state: "clean",
        current_workspace_fingerprint: "a".repeat(64),
        saved_workspace_fingerprint: "a".repeat(64),
      }) };
    }
    return { stdout: JSON.stringify({ ok: true }) };
  }).spawn);
  extension.__test__.setStatusItem(statusItem);
  await extension.__test__.startDirtyTracking({ subscriptions: [] });
  assert.match(statusItem.tooltip, /Changes to save|Unsaved editors|Checking/);
});

test("a failed Dimension loader leaves the healthy Dimension usable", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-dimension-loader-test-"));
  const { vscode } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions" && !args.includes("--with-hierarchy")) return { stdout: JSON.stringify({ ok: true, dimensions: [
      { id: "unavailable", display_name: "Unavailable", provider: "r2" },
      { id: "healthy", display_name: "Healthy", provider: "minio" },
    ] }) };
    if (args[0] === "dimensions" && args.includes("--with-hierarchy")
      && args[args.indexOf("--dimension") + 1] === "unavailable") {
      return { stderr: "unavailable", code: 1 };
    }
    if (args[0] === "dimensions" && args.includes("--with-hierarchy")) return { stdout: JSON.stringify({ ok: true,
      dimensions: [{ id: "healthy", display_name: "Healthy", provider: "minio",
        rooms: [{ id: "healthy-room", display_name: "Healthy Room", jats: [] }] }],
    }) };
    return { stdout: JSON.stringify({ ok: true }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(vscode.window.createStatusBarItem());
  const catalog = await extension.__test__.loadCatalog(root, "Loading test catalog");
  assert.deepEqual(catalog.dimensions.map((dimension) => dimension.id), ["unavailable", "healthy"]);
  assert.deepEqual(catalog.projects.map((project) => project.id), ["healthy-room"]);
});

test("Open Room File palette uses one controller call for the picker", async (t) => {
  if (process.platform !== "linux") return t.skip("native Room editing requires Linux");
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-native-picker-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const { vscode, commandCallbacks, quickPickCalls } = createVscodeMock(root);
  let choiceRequests = 0;
  const spawnHarness = createSpawnHarness(({ args, child }) => {
    assert.deepEqual(args, ["room-edit", "foreground", "--json"]);
    child.stdin.write = (line) => {
      assert.deepEqual(JSON.parse(line), { action: "choices" });
      choiceRequests++;
      child.stdout.emit("data", Buffer.from(JSON.stringify({
        ok: true, dimensions: [{ id: "minio", provider: "minio", display_name: "Synthetic MinIO",
          rooms: [{ id: "fixture", display_name: "Synthetic Room", latest: "saved" }] }],
      }) + "\n"));
    };
    child.stdin.end = (line) => {
      assert.deepEqual(JSON.parse(line), { action: "close" });
      child.closeWith();
    };
    return { autoClose: false };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.activate({ extensionPath: root, globalStorageUri: { fsPath: root }, subscriptions: [] });
  assert.equal(await commandCallbacks.get("joshRoom.openRoomFile")(), "cancelled");
  assert.equal(spawnHarness.calls.length, 1);
  assert.match(JSON.stringify(quickPickCalls), /Synthetic Room/);
  assert.equal(await commandCallbacks.get("joshRoom.openRoomFile")({
    id: "fixture", dimension: { id: "minio", provider: "minio" },
  }), "cancelled");
  assert.equal(spawnHarness.calls.length, 2, "each picker owns one managed lease");
  assert.equal(choiceRequests, 1, "the selected sidebar Room bypasses the catalog lookup");
  const rooms = new extension.__test__.HierarchyRoomsProvider();
  await rooms.setCatalog({ dimensions: [{ id: "minio", provider: "minio", display_name: "Synthetic MinIO",
    rooms: [{ id: "fixture", display_name: "Synthetic Room", latest: "saved" }] }] });
  assert.equal(await commandCallbacks.get("joshRoom.openRoomFile")(), "cancelled");
  assert.equal(choiceRequests, 1, "displayed Room rows do not require an extra network discovery");
  assert.match(JSON.stringify(quickPickCalls.at(-1)), /Refresh Room list/);
});

test("a legacy Dimension loader preserves migration state and action", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-legacy-dimension-loader-test-"));
  const { vscode } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions" && !args.includes("--with-hierarchy")) return { stdout: JSON.stringify({ ok: true, dimensions: [
      { id: "legacy", display_name: "Legacy", provider: "minio" },
    ] }) };
    if (args[0] === "dimensions" && args.includes("--with-hierarchy")) return {
      stdout: JSON.stringify({
        ok: false,
        state: "legacy",
        encryption_state: "legacy",
        error_code: "legacy-encryption-migration-required",
        error: "MinIO catalog requires explicit encryption migration",
      }),
      code: 1,
    };
    return { stdout: JSON.stringify({ ok: true }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);

  const catalog = await extension.__test__.loadCatalog(root, "Loading legacy catalog");
  const legacy = catalog.dimensions.find((dimension) => dimension.id === "legacy");

  assert.equal(legacy.state, "legacy");
  assert.equal(legacy.encryption_state, "legacy");
  assert.equal(legacy.load_error.action, "migrate");
});

test("legacy and resumable Dimension errors invoke their native commands", () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-dimension-action-test-"));
  const { vscode } = createVscodeMock(root);
  const extension = loadExtension(vscode, () => { throw new Error("tree-item action must not spawn"); });
  const provider = new extension.__test__.HierarchyRoomsProvider();
  const makeError = (state, action) => provider.getTreeItem({
    kind: "dimension-error",
    label: "Encryption action",
    description: "Synthetic state",
    error: { state, action },
  });

  assert.equal(makeError("legacy", "migrate").command.command, "joshRoom.migrateEncryption");
  assert.equal(makeError("resumable", "resume").command.command, "joshRoom.resumeEncryption");
});

test("a minimal legacy catalog keeps its top-level Rooms in the native loader", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-minimal-catalog-test-"));
  const { vscode } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions") return { stdout: JSON.stringify({
      ok: true,
      dimension_id: "archive",
      dimension_name: "Archive",
      provider: "r2",
      projects: [{ id: "legacy-room", display_name: "Legacy Room" }],
    }) };
    return { stdout: JSON.stringify({ ok: true }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(vscode.window.createStatusBarItem());

  const catalog = await extension.__test__.loadCatalog(root, "Loading minimal catalog");

  assert.deepEqual(catalog.projects.map((project) => project.id), ["legacy-room"]);
  assert.equal(catalog.projects[0].dimension_id, "archive");
});

test("direct handleDrop parses a CRLF text/uri-list folder drop", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-drop-test-"));
  const source = path.join(root, "folder with spaces");
  fs.mkdirSync(source);
  const { vscode } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "snapshot") return { stdout: JSON.stringify({ ok: true }) };
    return { stdout: JSON.stringify({ ok: true }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(vscode.window.createStatusBarItem());
  vscode.inputBoxResponses.push("destination-room");
  const drop = new extension.__test__.RoomDragAndDropController();
  await drop.handleDrop(
    { kind: "dimension", id: "archive", dimension: { id: "archive" } },
    { get(type) {
      return type === "text/uri-list"
        ? { asString: async () => `file://${encodeURI(source)}\r\n\r\n` }
        : undefined;
    } },
  );
  const copy = spawnHarness.calls.find((entry) => entry.args[0] === "snapshot");
  assert.ok(copy);
  assert.equal(copy.args[copy.args.indexOf("--source-folder") + 1], source);
});

test("deleting the active JAT is blocked so its marker cannot remain Saved", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-active-delete-test-"));
  writeMarker(root, { dimension_id: "archive", project_id: "room", snapshot_id: "active" });
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions") return { stdout: JSON.stringify({ ok: true, dimensions: [{
      id: "archive", display_name: "Archive", projects: [{ id: "room", display_name: "Room" }],
    }] }) };
    if (args[0] === "snapshots") return { stdout: JSON.stringify({ latest: "active", snapshots: [{ snapshot_id: "active" }] }) };
    return { stdout: JSON.stringify({ ok: true }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  const result = await extension.__test__.removeSnapshot({
    kind: "jat",
    id: "active",
    project: { id: "room", display_name: "Room" },
    dimension: { id: "archive", display_name: "Archive" },
    snapshot: { snapshot_id: "active" },
  });
  assert.equal(result, "blocked");
  assert.equal(spawnHarness.calls.some((entry) => entry.args[0] === "snapshots" && entry.args[1] === "remove"), false);
  assert.equal(JSON.parse(fs.readFileSync(path.join(root, ".josh-room.json"))).snapshot_id, "active");
});

test("recovery-point handler rejects a stale cross-Dimension row before any mutation", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-stale-delete-target-"));
  const { vscode, statusItem, errorCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions") return { stdout: JSON.stringify({ ok: true, dimensions: [{ id: "archive-a", provider: "r2", projects: [{ id: "same-room", display_name: "Room A", snapshots: [] }] }] }) };
    throw new Error(`unexpected command: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  const result = await extension.__test__.deleteRecoveryPoint({
    project: { id: "same-room", display_name: "Room B", dimension_id: "archive-b", provider: "r2" },
    snapshot_id: "stale-snapshot",
  });
  assert.equal(result, "stale-target");
  assert.equal(spawnHarness.calls.some((entry) => ["rooms", "snapshots"].includes(entry.args[0]) && ["remove"].includes(entry.args[1])), false);
  assert.match(errorCalls[0][0], /no longer present in that Storage/);
});

function createDeletionFixture({ provider = "minio", ids = ["old", "latest"], outcome, reloadFailure = false, material = true } = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-delete-flow-"));
  const mock = createVscodeMock(root);
  const dimension = { id: "delete-dimension", display_name: "Delete Dimension", provider,
    encryption_domain_id: "delete-domain", key_generation: 1 };
  const project = { id: "delete-room", display_name: "Delete Room", latest: ids.at(-1),
    snapshots: ids.map((snapshot_id, i) => ({ snapshot_id, created_at: `2026-10-${20 + i}T00:00:00Z` })) };
  dimension.projects = [project];
  let catalogReads = 0;
  const mutations = [];
  const spawnHarness = createSpawnHarness(({ args, options }) => {
    if (args[0] === "auth") return { stdout: JSON.stringify({ ok: true, state: "connected" }) };
    if (args[0] === "dimensions") {
      if (++catalogReads > 1 && reloadFailure) return { stdout: JSON.stringify({ ok: false, error: "synthetic reload failure" }), code: 1 };
      return { stdout: JSON.stringify({ ok: true, dimensions: [dimension] }) };
    }
    if (args[0] === "encryption") return { stdout: JSON.stringify({ ok: true, encryption_domain_id: "delete-domain", key_generation: 1 }) };
    if (args[0] === "snapshots" && args[1] === "list") return { stdout: JSON.stringify({ ok: true, dimension_id: dimension.id,
      project: project.id, revision: 7, latest: project.latest, snapshots: project.snapshots }) };
    if (["snapshots", "rooms"].includes(args[0]) && args[1] === "remove") {
      mutations.push({ args, hasMaterial: Boolean(options.env.JOSH_ROOM_ENCRYPTION_MATERIAL), recipients: options.env.JOSH_ROOM_SELECTED_RECIPIENTS });
      if (outcome) return { stdout: JSON.stringify(outcome) };
      if (args[0] === "rooms") {
        dimension.projects = [];
        return { stdout: JSON.stringify({ ok: true, project_id: project.id, snapshot_count: ids.length }) };
      }
      const removed = args[3];
      const wasLatest = project.latest === removed;
      project.snapshots = project.snapshots.filter((item) => item.snapshot_id !== removed);
      project.latest = project.snapshots.at(-1)?.snapshot_id || null;
      if (!project.snapshots.length) dimension.projects = [];
      return { stdout: JSON.stringify({ ok: true, status: "removed", project_id: project.id, snapshot_id: removed,
        room_removed: project.snapshots.length === 0, latest_promoted: wasLatest, latest: project.latest }) };
    }
    throw new Error(`unexpected deletion fixture command: ${args.join(" ")}`);
  });
  const extension = loadExtension(mock.vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(mock.statusItem);
  extension.__test__.setExtensionContextForTests({ subscriptions: [], secrets: { get: async (key) => material && key.startsWith("josh-room.encryption.v1:")
    ? JSON.stringify({ identity: "AGE-SECRET-KEY-synthetic", recipients: ["age1synthetic-operational", "age1synthetic-recovery"] }) : undefined } });
  const tree = new extension.__test__.HierarchyRoomsProvider();
  extension.__test__.setRoomsProvider(tree);
  const row = { project, dimension };
  return { ...mock, root, extension, row, tree, mutations, get catalogReads() { return catalogReads; } };
}

for (const provider of ["r2", "minio"]) {
  test(`${provider} Delete Room sends one revision-bound controller operation and reloads authoritatively`, async () => {
    const f = createDeletionFixture({ provider, material: provider === "minio" });
    f.warningResponses.push("Delete Room");
    assert.equal(await f.extension.__test__.deleteRoom(f.row), "removed");
    assert.equal(f.mutations.length, 1);
    const { args, hasMaterial, recipients } = f.mutations[0];
    assert.deepEqual(args.slice(0, 3), ["rooms", "remove", "delete-room"]);
    assert.equal(args[args.indexOf("--dimension") + 1], "delete-dimension");
    assert.equal(args[args.indexOf("--expected-revision") + 1], "7");
    assert.equal(args[args.indexOf("--expected-snapshots") + 1], "old,latest");
    assert.equal(hasMaterial, provider === "minio");
    if (provider === "r2") assert.equal(recipients, undefined);
    assert.match(f.warningCalls[0][0], /delete-room.*delete-dimension.*2 recovery points.*irreversible/);
    assert.ok(f.catalogReads >= 2);
    assert.doesNotMatch(JSON.stringify(f.tree.roots), /delete-room/);
  });
}

for (const [ids, selected, expectedMessage] of [
  [["old", "latest"], "latest", /Latest is now old/],
  [["old", "latest"], "old", /recovery point deleted/i],
  [["only"], "only", /Final recovery point deleted/],
]) {
  test(`scoped recovery-point deletion reloads after deleting ${selected} from ${ids.length} points`, async () => {
    const f = createDeletionFixture({ ids });
    f.warningResponses.push("Delete Recovery Point");
    assert.equal(await f.extension.__test__.deleteRecoveryPoint({ ...f.row, snapshot_id: selected }), "removed");
    assert.equal(f.quickPickCalls.length, 0);
    assert.equal(f.mutations.length, 1);
    assert.deepEqual(f.mutations[0].args.slice(0, 4), ["snapshots", "remove", "delete-room", selected]);
    assert.ok(f.catalogReads >= 2);
    assert.ok(f.infoCalls.some(([message]) => expectedMessage.test(message)));
    assert.doesNotMatch(JSON.stringify(f.tree.roots), new RegExp(`"snapshot_id":"${selected}"`));
  });
}

for (const action of ["deleteRoom", "deleteRecoveryPoint"]) {
  test(`${action} cancellation and active Room binding perform zero mutation`, async () => {
    const f = createDeletionFixture();
    const target = { ...f.row, snapshot_id: action === "deleteRecoveryPoint" ? "latest" : undefined };
    assert.equal(await f.extension.__test__[action](target), "cancelled");
    assert.equal(f.mutations.length, 0);
    writeMarker(f.root, { dimension_id: "delete-dimension", project_id: "delete-room", snapshot_id: "latest" });
    f.warningResponses.push("Delete Room", "Delete Recovery Point");
    assert.equal(await f.extension.__test__[action](target), "blocked");
    assert.equal(f.mutations.length, 0);
  });
  test(`${action} blocks an existing malformed workspace binding`, async () => {
    const f = createDeletionFixture();
    fs.writeFileSync(path.join(f.root, ".josh-room.json"), "{broken");
    f.warningResponses.push("Delete Room", "Delete Recovery Point");
    await assert.rejects(f.extension.__test__[action]({ ...f.row, snapshot_id: "latest" }), /workspace binding.*invalid/i);
    assert.equal(f.mutations.length, 0);
  });
}

for (const action of ["deleteRoom", "deleteRecoveryPoint"]) {
  test(`${action} rechecks an active binding created while confirmation is open`, async () => {
    const f = createDeletionFixture();
    f.vscode.window.showWarningMessage = async () => {
      writeMarker(f.root, { dimension_id: "delete-dimension", project_id: "delete-room", snapshot_id: "latest" });
      return action === "deleteRoom" ? "Delete Room" : "Delete Recovery Point";
    };
    assert.equal(await f.extension.__test__[action]({ ...f.row, snapshot_id: "latest" }), "blocked");
    assert.equal(f.mutations.length, 0);
  });
}

for (const action of ["deleteRoom", "deleteRecoveryPoint"]) {
  test(`${action} lets the controller resolve R2 authority without a MinIO SecretStorage cache`, async () => {
    const f = createDeletionFixture({ provider: "r2", material: false });
    f.warningResponses.push(action === "deleteRoom" ? "Delete Room" : "Delete Recovery Point");
    assert.equal(await f.extension.__test__[action]({ ...f.row, snapshot_id: "latest" }), "removed");
    assert.equal(f.mutations.length, 1);
    assert.equal(f.mutations[0].hasMaterial, false);
    assert.equal(f.mutations[0].recipients, undefined);
    assert.equal(f.mutations[0].args[f.mutations[0].args.indexOf("--dimension") + 1], "delete-dimension");
    assert.ok(f.catalogReads >= 2);
  });
  test(`${action} propagates controller R2 authorization rejection without changing inventory`, async () => {
    const f = createDeletionFixture({ provider: "r2", material: false,
      outcome: { ok: false, error: "R2 authorization required", error_code: "r2-authorization-required" } });
    f.warningResponses.push(action === "deleteRoom" ? "Delete Room" : "Delete Recovery Point");
    await assert.rejects(f.extension.__test__[action]({ ...f.row, snapshot_id: "latest" }), /R2 authorization required/);
    assert.equal(f.row.project.snapshots.length, 2);
    assert.equal(f.catalogReads, 1);
    assert.equal(f.infoCalls.length, 0);
  });
}

test("an explicit recovery point missing from the fresh inventory never mutates", async () => {
  const f = createDeletionFixture();
  f.warningResponses.push("Delete Recovery Point");
  assert.equal(await f.extension.__test__.deleteRecoveryPoint({ ...f.row, snapshot_id: "stale" }), "stale-target");
  assert.equal(f.mutations.length, 0);
});

for (const provider of ["r2", "minio"]) {
  test(`${provider} deletion rechecks the active binding after asynchronous credential or material handoff`, async () => {
    const f = createDeletionFixture({ provider });
    let confirmed = false;
    f.vscode.window.showWarningMessage = async () => { confirmed = true; return "Delete Room"; };
    f.extension.__test__.setExtensionContextForTests({ subscriptions: [], secrets: { get: async (key) => {
      if (confirmed) writeMarker(f.root, { dimension_id: "delete-dimension", project_id: "delete-room", snapshot_id: "latest" });
      return key.startsWith("josh-room.encryption.v1:")
        ? JSON.stringify({ identity: "AGE-SECRET-KEY-synthetic", recipients: ["age1synthetic-operational", "age1synthetic-recovery"] }) : undefined;
    } } });
    await assert.rejects(f.extension.__test__.deleteRoom(f.row), /active Room/);
    assert.equal(f.mutations.length, 0);
  });
}

test("committed deletion reload failure never repeats or reports the mutation as failed", async () => {
  const f = createDeletionFixture({ reloadFailure: true });
  f.warningResponses.push("Delete Room");
  assert.equal(await f.extension.__test__.deleteRoom(f.row), "removed");
  assert.equal(f.mutations.length, 1);
  assert.ok(f.errorCalls.some(([message]) => /deletion committed.*refresh failed.*Refresh/.test(message)));
});

for (const receipt of [
  { ok: true, status: "catalog-reference-remains", reconciliation_required: true },
  { ok: true, status: "unexpected-controller-status" },
]) {
  test(`deletion does not report success for ${receipt.status}`, async () => {
    const f = createDeletionFixture({ outcome: receipt });
    f.warningResponses.push("Delete Room");
    assert.equal(await f.extension.__test__.deleteRoom(f.row), "incomplete");
    assert.equal(f.infoCalls.length, 0);
    assert.equal(f.mutations.length, 1);
  });
}

test("committed cleanup-pending receipt stays distinct and reloads the changed catalog", async () => {
  const f = createDeletionFixture({ outcome: { ok: true, status: "cleanup-pending", reconciliation_required: true } });
  f.warningResponses.push("Delete Room");
  assert.equal(await f.extension.__test__.deleteRoom(f.row), "cleanup-pending");
  assert.ok(f.catalogReads >= 2);
  assert.equal(f.infoCalls.length, 0);
  assert.match(f.warningCalls.at(-1)[0], /committed.*cleanup remains pending/);
});

for (const action of ["deleteRoom", "deleteRecoveryPoint"]) {
  for (const cleanupPending of [false, true]) {
    test(`${action} reloads while its ${cleanupPending ? "cleanup warning" : "success notification"} is unresolved`, async () => {
      const f = createDeletionFixture({ outcome: cleanupPending
        ? { ok: true, status: "cleanup-pending", reconciliation_required: true } : undefined });
      let dismissNotification;
      const notification = new Promise(resolve => { dismissNotification = resolve; });
      let shown = false;
      f.vscode.window.showInformationMessage = () => { shown = true; return notification; };
      f.vscode.window.showWarningMessage = (...args) => {
        if (args[1]?.modal) return Promise.resolve(action === "deleteRoom" ? "Delete Room" : "Delete Recovery Point");
        shown = true;
        return notification;
      };
      const operation = f.extension.__test__[action]({ ...f.row, snapshot_id: "latest" });
      try {
        for (let attempt = 0; attempt < 100 && f.catalogReads < 2; attempt++) {
          await new Promise(resolve => setTimeout(resolve, 10));
        }
        assert.equal(shown, true);
        assert.equal(f.mutations.length, 1);
        assert.ok(f.catalogReads >= 2, "catalog reload must not wait for notification dismissal");
      } finally {
        dismissNotification();
        await operation;
      }
    });
  }
}

test("fresh configured R2 shows Connect Cloudflare without probing an empty catalog", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-r2-connect-state-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions") return { stdout: JSON.stringify({
      ok: true,
      dimensions: [{ id: "r2", display_name: "Default", provider: "r2" }],
    }) };
    if (args[0] === "auth" && args[1] === "status") return { stdout: JSON.stringify({
      ok: true, state: "missing",
    }) };
    throw new Error(`unexpected command: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);

  const catalog = await extension.__test__.loadCatalog(root, "Loading storage");
  const tree = buildProviderTree(catalog);
  const connection = tree[0].children[0];
  const dimension = connection.children[0];
  const treeProvider = new extension.__test__.HierarchyRoomsProvider();
  const connectionItem = treeProvider.getTreeItem(connection);

  assert.equal(tree[0].label, "Cloudflare R2");
  assert.equal(dimension.label, "Default");
  assert.equal(connection.label, "Provider Connection");
  assert.equal(connection.description, "Connect Cloudflare");
  assert.equal(connectionItem.command.command, "joshRoom.connectStorage");
  assert.equal(spawnHarness.calls.some((entry) => entry.args[0] === "projects"), false);
});

test("expired R2 Save authorization retains readable rooms but requires reconnect", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-r2-expiry-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions") return { stdout: JSON.stringify({
      ok: true, dimensions: [{ id: "r2", display_name: "Default", provider: "r2",
        rooms: [{ id: "synthetic-room", display_name: "Synthetic Room", jats: [] }] }],
    }) };
    if (args[0] === "auth") return { stdout: JSON.stringify({
      ok: true, r2_state: "connected", r2_room_store_state: "expired",
    }) };
    throw new Error(`unexpected command: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  const catalog = await extension.__test__.loadCatalog(root, "Loading storage");
  assert.equal(catalog.auth_state, "expired");
  assert.equal(catalog.dimensions[0].connection_state, "connected");
  assert.equal(catalog.projects[0].id, "synthetic-room");
});

test("MinIO-only storage does not probe or synthesize Cloudflare R2", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-minio-only-catalog-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions") return { stdout: JSON.stringify({
      ok: true,
      dimensions: [{ id: "backup", display_name: "Backup", provider: "minio", rooms: [] }],
    }) };
    throw new Error(`unexpected command: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);

  const catalog = await extension.__test__.loadCatalog(root, "Loading storage");
  const providers = buildProviderTree(catalog);

  assert.deepEqual(providers.map((provider) => provider.provider), ["minio"]);
  assert.equal(spawnHarness.calls.some((entry) => entry.args[0] === "auth"), false);
});

test("MinIO connection without a Dimension does not synthesize Cloudflare R2", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-minio-connection-only-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions") return { stdout: JSON.stringify({ ok: true, dimensions: [] }) };
    if (args[0] === "provider" && args[1] === "connection" && args[2] === "list") {
      return { stdout: JSON.stringify({ ok: true, connections: [{
        id: "home-minio",
        provider: "minio",
        display_name: "Home MinIO",
        endpoint: "https://minio.example.invalid:9000",
        credential_profile: "home-profile",
        region: "us-east-1",
        auth_state: "configured",
      }] }) };
    }
    throw new Error(`unexpected command: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);

  const catalog = await extension.__test__.loadCatalog(root, "Loading storage");
  const providers = buildProviderTree(catalog);

  assert.deepEqual(providers.map((provider) => provider.provider), ["minio"]);
  assert.equal(spawnHarness.calls.some((entry) => entry.args[0] === "auth"), false);
});

test("connection metadata failure does not synthesize Cloudflare R2", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-connection-failure-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions") return { stdout: JSON.stringify({ ok: true, dimensions: [] }) };
    if (args[0] === "provider" && args[1] === "connection" && args[2] === "list") {
      return { stdout: JSON.stringify({ ok: false, error: "connection metadata unavailable" }), code: 2 };
    }
    throw new Error(`unexpected command: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);

  const catalog = await extension.__test__.loadCatalog(root, "Loading storage");

  assert.deepEqual(buildProviderTree(catalog), []);
  assert.equal(spawnHarness.calls.some((entry) => entry.args[0] === "auth"), false);
});

test("encryption-only authorization does not mark a configured R2 Dimension connected", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-encryption-only-auth-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions") return { stdout: JSON.stringify({
      ok: true,
      dimensions: [
        { id: "backup", display_name: "Backup", provider: "minio", rooms: [] },
        { id: "r2", display_name: "Cloudflare R2", provider: "r2" },
      ],
    }) };
    if (args[0] === "auth" && args[1] === "status") return { stdout: JSON.stringify({
      ok: true,
      state: "connected",
      encryption_state: "connected",
      r2_state: "missing",
      capabilities: ["encryption"],
    }) };
    throw new Error(`unexpected command: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);

  const catalog = await extension.__test__.loadCatalog(root, "Loading storage");
  const r2 = buildProviderTree(catalog).find((provider) => provider.provider === "r2");
  const connection = r2.children[0];

  assert.equal(connection.state, "missing");
  assert.equal(connection.label, "Provider Connection");
  assert.equal(connection.description, "Connect Cloudflare");
  assert.equal(connection.children.length, 1);
  assert.deepEqual(connection.children[0].children, []);
  assert.equal(spawnHarness.calls.some((entry) => entry.args.includes("--with-hierarchy") && entry.args.includes("r2")), false);
});

test("disconnected MinIO storage stays disconnected and does not load hierarchy until reconnect", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-minio-disconnected-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions" && args.includes("--with-hierarchy")) {
      throw new Error("disconnected MinIO must not load hierarchy");
    }
    if (args[0] === "dimensions") return { stdout: JSON.stringify({
      ok: true,
      dimensions: [{
        id: "rooms-a",
        display_name: "Rooms A",
        provider: "minio",
        connection_id: "home-minio",
        connection_state: "connected",
        bucket: "rooms-a",
      }],
      connections: [{
        id: "home-minio",
        display_name: "Home MinIO",
        provider: "minio",
        endpoint: "https://minio.example.invalid:9000",
        auth_state: "disconnected",
      }],
    }) };
    if (args[0] === "provider" && args[1] === "connection" && args[2] === "list") return { stdout: JSON.stringify({
      ok: true,
      connections: [{
        id: "home-minio",
        display_name: "Home MinIO",
        provider: "minio",
        endpoint: "https://minio.example.invalid:9000",
        auth_state: "disconnected",
      }],
    }) };
    if (args[0] === "auth" && args[1] === "status") return { stdout: JSON.stringify({ ok: true, state: "missing" }) };
    return { stdout: JSON.stringify({ ok: true }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);

  const catalog = await extension.__test__.loadCatalog(root, "Loading storage");
  const tree = buildProviderTree(catalog);
  const minioProvider = tree.find((provider) => provider.provider === "minio");
  const connection = minioProvider.children[0];
  const dimension = connection.children[0];
  const treeItem = new extension.__test__.HierarchyRoomsProvider().getTreeItem(connection);

  assert.equal(spawnHarness.calls.some((entry) => entry.args[0] === "dimensions" && entry.args.includes("--with-hierarchy")), false);
  assert.equal(connection.label, "Home MinIO");
  assert.equal(connection.description, "Reconnect");
  assert.equal(connection.state, "disconnected");
  assert.equal(treeItem.command.command, "joshRoom.reconnectStorage");
  assert.equal(dimension.children.length, 0);
});

test("Add Storage uses Cloudflare OAuth and then the shared explicit bucket workflow", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-add-storage-r2-test-"));
  const { vscode, statusItem, inputBoxCalls, openExternalCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions") return { stdout: JSON.stringify({
      ok: true,
      dimensions: [{ id: "r2", display_name: "Default", provider: "r2" }],
    }) };
    if (args[0] === "auth" && args[1] === "status") return { stdout: JSON.stringify({ ok: true, state: "missing" }) };
    if (args[0] === "auth" && args[1] === "start") return { stdout: JSON.stringify({
      ok: true,
      session_id: "session-1",
      authorization_url: "https://dash.cloudflare.example/oauth",
    }) };
    if (args[0] === "auth" && args[1] === "wait") return { stdout: JSON.stringify({ ok: true, status: "authorized" }) };
    if (args[0] === "provider" && args[1] === "bucket" && args[2] === "list") return { stdout: JSON.stringify({ ok: true, provider: "r2", endpoint: "https://r2.example", credential_profile: "oauth-runtime", buckets: ["existing-r2"] }) };
    if (args[0] === "provider" && args[1] === "bucket" && args[2] === "create") return { stdout: JSON.stringify({ ok: true, provider: "r2", bucket: "josh-room-r2", created: true }) };
    if (args[0] === "provider" && args[1] === "bucket" && args[2] === "check") return { stdout: JSON.stringify({ ok: true, provider: "r2", bucket: "josh-room-r2", accessible: true }) };
    if (args[0] === "dimensions" && args[1] === "add") return { stdout: JSON.stringify({ ok: true }) };
    throw new Error(`unexpected command: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  vscode.quickPickResponses.push(
    { label: "Cloudflare R2", provider: "r2" },
    { label: "$(add) Create new bucket… (recommended: josh-room)", create: true, bucket: "josh-room" },
  );
  vscode.inputBoxResponses.push("josh-room-r2");

  assert.equal(await extension.__test__.addStorage(), "added");
  assert.equal(inputBoxCalls.length, 1);
  assert.deepEqual(openExternalCalls.map((uri) => uri.value), ["https://dash.cloudflare.example/oauth"]);
  assert.equal(spawnHarness.calls.some((entry) => entry.args[0] === "dimensions" && entry.args[1] === "add"), true);
  assert.equal(spawnHarness.calls.some((entry) => entry.args[0] === "auth" && entry.args[1] === "start"), true);
});

test("Cloudflare connect delegates polling to one long-lived wait command", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-r2-single-wait-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  let waitCalls = 0;
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "auth" && args[1] === "start") return { stdout: JSON.stringify({
      ok: true,
      session_id: "session-single-wait",
      authorization_url: "https://dash.cloudflare.example/oauth-single-wait",
    }) };
    if (args[0] === "auth" && args[1] === "wait") {
      waitCalls += 1;
      return { stdout: JSON.stringify({ ok: true, status: waitCalls === 1 ? "pending" : "authorized" }) };
    }
    throw new Error(`unexpected command: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);

  await assert.rejects(
    extension.__test__.connectCloudflare(
      { kind: "connection", state: "missing", dimension: { id: "r2", provider: "r2" } },
      { pollIntervalMs: 0 },
    ),
    /Cloudflare authorization pending/,
  );
  assert.equal(waitCalls, 1);
});

test("Cloudflare authorization refreshes the hierarchy and loads Rooms and JATs", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-r2-authorized-test-"));
  const { vscode, statusItem, openExternalCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "auth" && args[1] === "start") return { stdout: JSON.stringify({
      ok: true,
      session_id: "session-2",
      authorization_url: "https://dash.cloudflare.example/oauth-2",
    }) };
    if (args[0] === "auth" && args[1] === "wait") return { stdout: JSON.stringify({ ok: true, status: "authorized" }) };
    if (args[0] === "dimensions" && args.includes("--with-hierarchy")) return { stdout: JSON.stringify({
      ok: true,
      dimensions: [{ id: "r2", display_name: "Default", provider: "r2", rooms: [{
        id: "room-a", display_name: "Room A", jats: [{ snapshot_id: "jat-a", display_name: "JAT A" }],
      }] }],
    }) };
    if (args[0] === "dimensions") return { stdout: JSON.stringify({
      ok: true,
      dimensions: [{ id: "r2", display_name: "Default", provider: "r2" }],
    }) };
    if (args[0] === "auth" && args[1] === "status") return { stdout: JSON.stringify({ ok: true, state: "connected" }) };
    if (args[0] === "projects") return { stdout: JSON.stringify({
      ok: true,
      dimension_id: "r2",
      projects: [{ id: "room-a", display_name: "Room A" }],
    }) };
    if (args[0] === "snapshots") return { stdout: JSON.stringify({
      ok: true,
      dimension_id: "r2",
      latest: "jat-a",
      snapshots: [{ snapshot_id: "jat-a", display_name: "JAT A" }],
    }) };
    throw new Error(`unexpected command: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  const provider = new extension.__test__.HierarchyRoomsProvider();
  extension.__test__.setRoomsProvider(provider);

  let dismissSuccess;
  vscode.window.showInformationMessage = () => new Promise(resolve => { dismissSuccess = resolve; });
  const connecting = extension.__test__.connectCloudflare(
    { kind: "connection", state: "missing", dimension: { id: "r2", provider: "r2" } },
    { pollIntervalMs: 0 },
  );
  let timeout;
  try {
    assert.equal(await Promise.race([
      connecting,
      new Promise(resolve => { timeout = setTimeout(() => resolve("still-connecting"), 1000); }),
    ]), "connected");
  } finally {
    clearTimeout(timeout);
    dismissSuccess?.();
    await connecting;
  }
  const storage = provider.roots[0];
  assert.equal(storage.label, "Default");
  assert.equal(storage.description, "R2");
  assert.equal(provider.getTreeItem(storage).command, undefined);
  assert.equal(storage.children[0].label, "Room A");
  assert.equal(openExternalCalls[0].value, "https://dash.cloudflare.example/oauth-2");
  assert.equal(spawnHarness.calls.some((entry) => entry.args[0] === "projects"), false);
});

test("expired Cloudflare authority offers Reconnect Cloudflare instead of an empty Room", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-r2-expired-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions") return { stdout: JSON.stringify({
      ok: true,
      dimensions: [{ id: "r2", display_name: "Default", provider: "r2" }],
    }) };
    if (args[0] === "auth" && args[1] === "status") return { stdout: JSON.stringify({ ok: true, state: "expired" }) };
    throw new Error(`unexpected command: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  const catalog = await extension.__test__.loadCatalog(root, "Loading storage");
  const connection = buildProviderTree(catalog)[0].children[0];
  const treeItem = new extension.__test__.HierarchyRoomsProvider().getTreeItem(connection);

  assert.equal(connection.label, "Provider Connection");
  assert.equal(connection.description, "Reconnect Cloudflare");
  assert.equal(treeItem.command.command, "joshRoom.reconnectStorage");
  assert.equal(spawnHarness.calls.some((entry) => entry.args[0] === "projects"), false);
});

test("unavailable Cloudflare authority status fails closed without probing R2", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-r2-status-error-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions") return { stdout: JSON.stringify({
      ok: true,
      dimensions: [{ id: "r2", display_name: "Default", provider: "r2" }],
    }) };
    if (args[0] === "auth" && args[1] === "status") return {
      stdout: JSON.stringify({ ok: false, error: "auth status unavailable" }),
      code: 1,
    };
    throw new Error(`unexpected command: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);

  const catalog = await extension.__test__.loadCatalog(root, "Loading storage");
  const connection = buildProviderTree(catalog)[0].children[0];

  assert.equal(connection.label, "Provider Connection");
  assert.equal(connection.description, "Connect Cloudflare");
  assert.equal(spawnHarness.calls.some((entry) => entry.args[0] === "projects"), false);
});

test("R2 disconnect logs out the local OAuth session instead of treating the endpoint as a connection id", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-r2-logout-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "auth" && args[1] === "logout") return { stdout: JSON.stringify({ ok: true, status: "logged_out", logged_out: true }) };
    throw new Error(`unexpected command: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  let refreshes = 0;
  extension.__test__.setRoomsProvider({ reload: async () => { refreshes += 1; } });

  assert.equal(await extension.__test__.disconnectStorage({
    id: "https://r2.example.invalid",
    provider: "r2",
    connection: { id: "https://r2.example.invalid", provider: "r2" },
    dimension: { id: "r2", provider: "r2" },
  }), "disconnected");
  assert.deepEqual(spawnHarness.calls[0].args, ["auth", "logout", "--purpose", "r2", "--json"]);
  assert.equal(refreshes, 1);
});

test("warm controller calls use operation progress without repeating preparation messaging", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-controller-preparation-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => ({ stdout: JSON.stringify({ ok: true, dimensions: [] }) }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  const events = [];

  await extension.__test__.runJoshRoom(["dimensions", "list"], root, undefined, { event: (event) => events.push(event) });
  assert.equal(events.some((event) => /Preparing Josh Room controller environment/.test(event.message)), false);
  assert.equal(events.some((event) => /Starting Josh Room controller/.test(event.message)), true);
});

test("RCC stdout and stderr stream live with sanitized popup/output lines", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-rcc-stream-test-"));
  const { vscode, statusItem, logLines } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => ({ autoClose: false }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setOutputChannelForTests({ appendLine: (line) => logLines.push(line), info() {}, warn() {}, error() {}, show() {} });
  const events = [];
  const operation = extension.__test__.runJoshRoom(["dimensions", "list"], root, undefined, { event: (event) => events.push(event) });
  await new Promise((resolve) => setImmediate(resolve));
  const child = spawnHarness.calls[0].child;
  child.stdout.emit("data", Buffer.from(JSON.stringify({ ok: true, dimensions: [{ id: "private-catalog-data" }] })));
  child.stderr.emit("data", Buffer.from("RCC materializing controller\nBearer super-secret-token\n"));
  child.closeWith();
  await operation;

  assert.equal(logLines.some((line) => /RCC materializing controller/.test(line)), true);
  assert.equal(logLines.some((line) => /super-secret-token/.test(line)), false);
  assert.equal(logLines.some((line) => /^\d{4}-\d{2}-\d{2}T/.test(line)), true);
  assert.equal(events.some((event) => /RCC materializing controller/.test(event.message)), true);
  assert.equal(logLines.some((line) => /private-catalog-data/.test(line)), false);
});

test("fresh activation gates all storage calls behind runtime readiness", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-activation-gate-test-"));
  const { vscode, treeViewCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    throw new Error(`storage command started before runtime readiness: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  let release;
  extension.__test__.setRuntimeReadinessForTests(new Promise((resolve) => { release = resolve; }));
  extension.__test__.setRuntimeForTests({ command: "/private/rcc", args: (args) => [...args, "--json"], env: {}, jatRoot: root });
  const context = { extensionPath: root, globalStorageUri: { fsPath: root }, subscriptions: [], secrets: { get: async () => undefined } };

  extension.activate(context);
  await new Promise((resolve) => setImmediate(resolve));
  const roomsView = treeViewCalls.find((view) => view.id === "joshRoom.rooms").options.treeDataProvider;
  const pending = roomsView.getChildren();
  assert.deepEqual(pending, []);
  assert.deepEqual(spawnHarness.calls, []);
  release({});
  await new Promise((resolve) => setImmediate(resolve));
});

test("fresh activation exposes an actionable idle runtime load without starting storage or runtime", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-idle-runtime-load-test-"));
  const { vscode, statusItem, commandCallbacks, treeViewCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => {
    throw new Error("activation must not invoke the controller");
  });
  let secretReads = 0;
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setRuntimeReadinessForTests(new Promise(() => {}));
  extension.activate({
    extensionPath: root,
    globalStorageUri: { fsPath: root },
    subscriptions: [],
    secrets: { get: async () => { secretReads += 1; return undefined; } },
  });

  assert.equal(spawnHarness.calls.length, 0);
  assert.equal(secretReads, 0);
  const provider = treeViewCalls.find((view) => view.id === "joshRoom.rooms").options.treeDataProvider;
  assert.deepEqual(provider.getChildren(), []);
  assert.equal(typeof commandCallbacks.get("joshRoom.prepare"), "function");
});

test("registered prepare action starts once, reports sanitized runtime progress and publishes the loaded tree", async (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-prepare-action-"));
  const { vscode, commandCallbacks, treeViewCalls, progressReports, logLines, progressCalls } = createVscodeMock(root);
  vscode.window.createOutputChannel().info = line => logLines.push(line);
  let catalogReads = 0;
  const spawnHarness = createSpawnHarness(({ args }) => {
    assert.deepEqual(args.slice(args.indexOf("--") + 1), ["python", "-m", "josh_room", "dimensions", "list", "--json"]);
    catalogReads += 1;
    return { stdout: JSON.stringify({ ok: true, connections: [], dimensions: [{ id: "minio-bucket", provider: "minio", projects: catalogReads > 1 ? [{ id: "new-room", display_name: "New Room", snapshots: [{ snapshot_id: "new-jat" }] }] : [] }] }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  let release;
  const pending = new Promise((resolve) => { release = resolve; });
  const acquisition = stubRuntimeAcquisition(t, extension, () => pending);
  activateTestExtension(extension, root, vscode);
  const provider = treeViewCalls[0].options.treeDataProvider;
  assert.equal(acquisition.starts, 0);
  assert.deepEqual(provider.getChildren(), []);
  const command = "joshRoom.prepare";
  const first = commandCallbacks.get(command)();
  const second = commandCallbacks.get(command)();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(acquisition.starts, 1);
  assert.equal(spawnHarness.calls.length, 0);
  assert.deepEqual(provider.getChildren(), []);
  assert.equal(progressCalls.length, 1);
  assert.deepEqual(progressCalls[0].options.location, { viewId: "joshRoom.rooms" });
  assert.deepEqual(treeViewCalls.map(call => call.id), ["joshRoom.rooms", "joshRoom.jatTools"]);
  assert.doesNotMatch(JSON.stringify(progressReports), /Downloading RCC|RCC importing environment/);
  assert.match(JSON.stringify(logLines), /Downloading RCC/);
  assert.match(JSON.stringify(logLines), /RCC importing environment/);
  assert.doesNotMatch(JSON.stringify([progressReports, logLines]), /synthetic-private-result|synthetic-|runtime-token/);
  release();
  await Promise.all([first, second]);
  assert.equal(spawnHarness.calls.length, 1);
  assert.equal(provider.getChildren()[0].id, "minio-bucket");
  assert.equal(provider.state, "ready");
  await commandCallbacks.get("joshRoom.refresh")();
  assert.equal(spawnHarness.calls.length, 2);
  const room = provider.getChildren()[0].children[0];
  assert.equal(room.id, "new-room");
  assert.equal(room.children[0].id, "new-jat");
  await commandCallbacks.get("joshRoom.prepare")();
  assert.equal(acquisition.starts, 1);
  assert.equal(spawnHarness.calls.length, 3);
});

test("runtime failure and cancellation expose real retry actions without starting catalog commands", async (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-prepare-retry-"));
  const { vscode, commandCallbacks, treeViewCalls, progressCalls } = createVscodeMock(root);
  const extras = withWindowExtras(vscode);
  const spawnHarness = createSpawnHarness(() => ({ stdout: JSON.stringify({ ok: true, connections: [], dimensions: [{ id: "bucket", provider: "minio", projects: [] }] }) }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  let cancelObserved = false;
  stubRuntimeAcquisition(t, extension, async (options, starts) => {
    if (starts === 1) throw new Error("synthetic acquisition failure");
    if (starts === 2) await new Promise((_resolve, reject) => {
      options.cancellationToken?.onCancellationRequested(() => {
        cancelObserved = true;
        reject(Object.assign(new Error("cancelled"), { code: "ABORT_ERR" }));
      });
    });
  });
  activateTestExtension(extension, root, vscode);
  const prepare = commandCallbacks.get("joshRoom.prepare");
  assert.equal(typeof prepare, "function");
  assert.equal(await prepare(), "failed");
  const provider = treeViewCalls[0].options.treeDataProvider;
  assert.deepEqual(provider.getChildren(), []);
  assert.equal(provider.viewState, "failed");
  const cancelled = prepare();
  await new Promise((resolve) => setImmediate(resolve));
  progressCalls.at(-1).token.cancel();
  assert.equal(await cancelled, "cancelled");
  assert.equal(cancelObserved, true);
  assert.deepEqual(provider.getChildren(), []);
  assert.equal(provider.viewState, "cancelled");
  assert.equal(spawnHarness.calls.length, 0);
  assert.equal(extras.errorCalls.length, 1);
  await prepare();
  assert.equal(provider.getChildren()[0].id, "bucket");
});

test("cancelling one runtime consumer preserves preparation needed by another", async (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-shared-runtime-"));
  const { vscode, progressCalls, progressReports, logLines } = createVscodeMock(root);
  vscode.window.createOutputChannel().info = line => logLines.push(line);
  const spawnHarness = createSpawnHarness(() => ({ stdout: JSON.stringify({ ok: true }) }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  let release;
  const pending = new Promise((resolve) => { release = resolve; });
  let sharedToken;
  const acquisition = stubRuntimeAcquisition(t, extension, (options) => { sharedToken = options.cancellationToken; return pending; });
  activateTestExtension(extension, root, vscode);
  const first = extension.__test__.runOperation("First load", ["dimensions", "list"], root);
  const rejection = assert.rejects(first, { code: "ABORT_ERR" });
  await new Promise((resolve) => setImmediate(resolve));
  const second = extension.__test__.runOperation("Second load", ["dimensions", "list"], root);
  await new Promise((resolve) => setImmediate(resolve));
  progressCalls[0].token.cancel();
  assert.equal(sharedToken?.isCancellationRequested, false);
  release();
  await Promise.all([rejection, second]);
  assert.equal(acquisition.starts, 1);
  assert.equal(spawnHarness.calls.length, 1);
  assert.doesNotMatch(JSON.stringify(progressReports), /Importing controller Environment Artifact/);
  assert.match(JSON.stringify(logLines), /Importing controller Environment Artifact/);
});

test("cancelling one JAT consumer preserves preparation and progress for another", async (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-shared-jat-"));
  const { vscode, progressCalls, progressReports, logLines } = createVscodeMock(root);
  vscode.window.createOutputChannel().info = line => logLines.push(line);
  const spawnHarness = createSpawnHarness(() => ({ stdout: JSON.stringify({ ok: true }) }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  stubRuntimeAcquisition(t, extension);
  const runtime = require("./runtime");
  const original = runtime.ensureJatRuntime;
  t.after(() => { runtime.ensureJatRuntime = original; });
  let release;
  const pending = new Promise((resolve) => { release = resolve; });
  let sharedToken;
  let starts = 0;
  runtime.ensureJatRuntime = async (_context, _manifest, _rcc, options) => {
    starts += 1;
    sharedToken = options.cancellationToken;
    options.onProgress({ message: "Importing JAT runtime" });
    await pending;
    return { artifact: "sha256:" + "c".repeat(64), jatRoot: path.join(root, "jat") };
  };
  activateTestExtension(extension, root, vscode);
  const first = extension.__test__.runOperation("First JAT", ["doctor"], root);
  const rejection = assert.rejects(first, { code: "ABORT_ERR" });
  await new Promise((resolve) => setImmediate(resolve));
  const second = extension.__test__.runOperation("Second JAT", ["doctor"], root);
  await new Promise((resolve) => setImmediate(resolve));
  progressCalls[0].token.cancel();
  const cancelledSharedWork = sharedToken.isCancellationRequested;
  release();
  await Promise.all([rejection, second]);
  assert.equal(cancelledSharedWork, false);
  assert.equal(starts, 1);
  assert.equal(spawnHarness.calls.length, 1);
  assert.doesNotMatch(JSON.stringify(progressReports), /Importing JAT runtime/);
  assert.ok(logLines.filter(line => /Importing JAT runtime/.test(line)).length >= 2);
});

test("runtime acquisition failures redact stderr in logs, progress and native errors", async (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-runtime-error-redaction-"));
  const { vscode, commandCallbacks, logLines, progressReports, statusItem } = createVscodeMock(root);
  const extras = withWindowExtras(vscode);
  const extension = loadExtension(vscode, () => { throw new Error("controller must not start"); });
  stubRuntimeAcquisition(t, extension, () => { throw new Error("RCC failed: Bearer synthetic-runtime-leak\npassword=synthetic-password-leak"); });
  activateTestExtension(extension, root, vscode);
  assert.equal(await commandCallbacks.get("joshRoom.prepare")(), "failed");
  assert.equal(extras.errorCalls.length, 1);
  const visible = JSON.stringify({ logLines, progressReports, errors: extras.errorCalls, tooltip: statusItem.tooltip });
  assert.doesNotMatch(visible, /synthetic-runtime-leak|synthetic-password-leak/);
  assert.match(visible, /RCC failed/);
});

test("prepare in an untrusted workspace does not resolve runtime or read secrets", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-prepare-trust-"));
  const { vscode, commandCallbacks } = createVscodeMock(root);
  const extras = withWindowExtras(vscode);
  vscode.workspace.isTrusted = false;
  const extension = loadExtension(vscode, () => { throw new Error("untrusted controller access"); });
  extension.activate({ extensionPath: root, globalStorageUri: { fsPath: root }, subscriptions: [], secrets: { get() { throw new Error("untrusted secret access"); } } });
  const prepare = commandCallbacks.get("joshRoom.prepare");
  assert.equal(typeof prepare, "function");
  assert.equal(await prepare(), "failed");
  assert.match(JSON.stringify(extras.errorCalls), /Workspace Trust/);
});

test("local fallback prompt requires explicit Build Locally and supports Show Logs then Cancel", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-fallback-prompt-test-"));
  const { vscode, warningResponses, outputChannel } = createVscodeMock(root);
  const extension = loadExtension(vscode, () => { throw new Error("not expected"); });
  extension.__test__.setOutputChannelForTests(outputChannel);
  warningResponses.push("Show Logs", "Cancel");

  const error = new Error("environment is incompatible");
  error.fallbackReason = "environment-compatibility";
  const result = await extension.__test__.chooseLocalFallback(error);
  assert.equal(result, "cancelled");
  assert.equal(outputChannel.shown, true);
});

test("one explicit fallback builds from verified JAT source and uses the same artifact for both commands", async t => {
  const { context, root, jatRoot, state, artifact, extension, spawnHarness } = await createLocalFallbackFixture(t);
  assert.equal(state.controller, state.jat);
  assert.equal(state.controller.artifact, artifact);
  assert.equal(managedRuntime.readLocalFallbackRecord(context).jat_artifact_digest, artifact);
  for (const args of [["status"], ["jat", "build"]]) {
    const result = await extension.__test__.runJoshRoom(args, root);
    assert.equal(result.operation, args[0]);
    const call = spawnHarness.calls.at(-1);
    assert.ok(call.args.includes("--no-build"));
    assert.equal(call.args[call.args.indexOf("--artifact") + 1], artifact);
    assert.equal(call.options.env.JOSH_ROOM_JAT_ARTIFACT, artifact);
    assert.equal(call.options.env.JOSH_ROOM_CONTROLLER_ARTIFACT, artifact);
    assert.equal(call.options.env.JOSH_ROOM_EXTENSION_MODE, "1");
    assert.equal(call.options.env.RCC_HOLOTREE_MODE, "private");
  }
  const builds = spawnHarness.calls.filter(call => call.args[1] === "publish");
  assert.equal(builds.length, 1);
  assert.ok(builds[0].args.includes(path.join(jatRoot, "robot.yaml")));
});

test("warm local fallback verifies the same JAT artifact before reuse", async t => {
  const { context, manifest, rcc, error, controllerRoot, artifact, spawnHarness, extension } = await createLocalFallbackFixture(t);
  const before = spawnHarness.calls.length;
  const state = await extension.__test__.localRuntimeState(context, manifest, rcc, error, { event() {} }, controllerRoot);
  assert.equal(state.jat.artifact, artifact);
  const calls = spawnHarness.calls.slice(before);
  assert.equal(calls.length, 1);
  assert.deepEqual(calls[0].args.slice(0, 5), ["--no-build", "env", "exec", "--artifact", artifact]);
});

test("local fallback forwards credential input through RCC stdin without argv secrets", async (t) => {
  const { root, spawnHarness, extension } = await createLocalFallbackFixture(t);
  const payload = JSON.stringify({ "access-key-id": "fixture-access", "secret-access-key": "fixture-secret" });
  await extension.__test__.runJoshRoom(["provider", "connection", "create"], root, undefined, undefined, payload);
  const operation = spawnHarness.calls.at(-1);
  assert.ok(operation.args.includes("--inherit-streams"));
  assert.equal(operation.child.stdinPayload, payload);
  assert.doesNotMatch(operation.args.join(" "), /fixture-access|fixture-secret/);
});

test("failed shared fallback verification writes no ready marker", async t => {
  await createLocalFallbackFixture(t, { fail: true });
});

test("portable runtime retry clears only the scoped fallback marker", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-fallback-clear-test-"));
  const { vscode } = createVscodeMock(root);
  const extension = loadExtension(vscode, () => { throw new Error("not expected"); });
  extension.__test__.setExtensionContextForTests({ globalStorageUri: { fsPath: root }, secrets: { get: async () => undefined } });
  const marker = path.join(root, "runtime", "local-fallback.json");
  fs.mkdirSync(path.dirname(marker), { recursive: true });
  fs.writeFileSync(marker, "scoped marker");

  assert.equal(await extension.__test__.clearLocalFallback(), "portable-runtime-retry");
  assert.equal(fs.existsSync(marker), false);
});

test("canceling MinIO connection reuse does not prompt for replacement credentials", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-storage-cancel-"));
  const { vscode, statusItem, inputBoxCalls, quickPickCalls } = createVscodeMock(root);
  const connection = { id: "fixture", display_name: "MinIO", provider: "minio", endpoint: "https://fixture.invalid" };
  const spawnHarness = createSpawnHarness(() => ({ stdout: JSON.stringify({ ok: true, connections: [connection] }) }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  vscode.quickPickResponses.push({ provider: "minio" }, undefined);
  assert.equal(await extension.__test__.addStorage(), "cancelled");
  assert.equal(inputBoxCalls.length, 0);
  const choice = quickPickCalls.at(-1).items[0];
  assert.equal(choice.description, "fixture");
  assert.equal(choice.detail, "https://fixture.invalid");
});

test("MinIO Add Storage asks for concrete settings without invoking Cloudflare OAuth", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-add-storage-minio-test-"));
  const { vscode, statusItem, inputBoxCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "provider" && args[1] === "connection" && args[2] === "list") return { stdout: JSON.stringify({ ok: true, connections: [] }) };
    if (args[0] === "provider" && args[1] === "connection" && args[2] === "create") return { stdout: JSON.stringify({ ok: true, connection: { id: "home", provider: "minio" } }) };
    if (args[0] === "provider" && args[1] === "bucket" && args[2] === "list") return { stdout: JSON.stringify({ ok: true, buckets: ["rooms"] }) };
    if (args[0] === "provider" && args[1] === "bucket" && args[2] === "check") return { stdout: JSON.stringify({ ok: true, accessible: true }) };
    if (args[0] === "dimensions" && args[1] === "add") return { stdout: JSON.stringify({ ok: true }) };
    throw new Error(`unexpected command: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  vscode.quickPickResponses.push({ label: "MinIO", provider: "minio" });
  vscode.quickPickResponses.push({ label: "rooms", bucket: "rooms" });
  vscode.inputBoxResponses.push("https://minio.example", "access-synthetic", "secret-synthetic");

  assert.equal(await extension.__test__.addStorage(), "added");
  assert.deepEqual(inputBoxCalls.map((options) => options.prompt), [
    "Endpoint URL",
    "Access key",
    "Secret key",
  ]);
  assert.equal(inputBoxCalls[1].password, true);
  assert.equal(inputBoxCalls[2].password, true);
  assert.equal(spawnHarness.calls.some((entry) => entry.args[0] === "auth"), false);
  assert.match(String(spawnHarness.calls.find((entry) => entry.args[0] === "provider" && entry.args[2] === "create").child.stdinPayload), /access-synthetic/);
  assert.doesNotMatch(spawnHarness.calls.find((entry) => entry.args[0] === "provider" && entry.args[2] === "create").args.join(" "), /access-synthetic|secret-synthetic/);
  const addCall = spawnHarness.calls.find((entry) => entry.args[0] === "dimensions" && entry.args[1] === "add");
  assert.ok(addCall);
  assert.equal(addCall.args[addCall.args.indexOf("--connection") + 1], "home");
});

test("S3 Add Storage requires an explicit bucket and keeps credentials in the private handoff", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-add-storage-s3-test-"));
  const { vscode, statusItem, inputBoxCalls } = createVscodeMock(root);
  const values = new Map();
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "provider" && args[1] === "connection" && args[2] === "list") return { stdout: JSON.stringify({ ok: true, connections: [] }) };
    if (args[0] === "provider" && args[1] === "connection" && args[2] === "create") return { stdout: JSON.stringify({ ok: true, connection: { id: "s3-home", provider: "s3", region: "eu-west-1", credential_profile: "s3-profile" } }) };
    if (args[0] === "provider" && args[1] === "bucket" && args[2] === "check") return { stdout: JSON.stringify({ ok: true, accessible: true }) };
    if (args[0] === "dimensions" && args[1] === "add") return { stdout: JSON.stringify({ ok: true }) };
    throw new Error(`unexpected S3 command: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setExtensionContextForTests({ secrets: {
    get: async (key) => values.get(key),
    store: async (key, value) => values.set(key, value),
  } });
  vscode.quickPickResponses.push({ label: "Amazon S3 / S3-compatible", provider: "s3" }, { label: "Path-style", pathStyle: true });
  vscode.inputBoxResponses.push("Synthetic account", "eu-west-1", "https://objects.example.invalid", "synthetic-room", "synthetic-access", "synthetic-secret", "synthetic-session");

  assert.equal(await extension.__test__.addStorage(), "added");
  assert.deepEqual(inputBoxCalls.map((options) => options.prompt), [
    "Connection name", "Region", "Custom HTTPS endpoint (leave blank for Amazon S3)", "Existing bucket name", "Access key", "Secret key", "Session token (optional)",
  ]);
  assert.equal(inputBoxCalls[2].validateInput("http://127.0.0.1:9000"), "Use an HTTPS endpoint. S3 endpoints do not allow HTTP, including loopback.");
  const create = spawnHarness.calls.find((entry) => entry.args[0] === "provider" && entry.args[1] === "connection" && entry.args[2] === "create");
  assert.ok(create.args.includes("--region"));
  assert.equal(create.args[create.args.indexOf("--region") + 1], "eu-west-1");
  assert.equal(create.args[create.args.indexOf("--endpoint") + 1], "https://objects.example.invalid");
  assert.ok(create.args.includes("--path-style"));
  assert.match(String(create.child.stdinPayload), /synthetic-session/);
  assert.equal(JSON.parse(create.child.stdinPayload).display_name, "Synthetic account");
  assert.doesNotMatch(create.args.join(" "), /synthetic-access|synthetic-secret|synthetic-session/);
  assert.equal(spawnHarness.calls.some((entry) => entry.args[0] === "provider" && entry.args[1] === "bucket" && entry.args[2] === "list"), false);
  const check = spawnHarness.calls.find((entry) => entry.args[0] === "provider" && entry.args[1] === "bucket" && entry.args[2] === "check");
  assert.equal(check.args[check.args.indexOf("--bucket") + 1], "synthetic-room");
  const add = spawnHarness.calls.find((entry) => entry.args[0] === "dimensions" && entry.args[1] === "add");
  assert.ok(add.args.includes("--provider") && add.args[add.args.indexOf("--provider") + 1] === "s3");
  assert.ok(add.args.includes("--connection") && add.args[add.args.indexOf("--connection") + 1] === "s3-home");
  assert.equal(add.args[add.args.indexOf("--bucket") + 1], "synthetic-room");
  assert.deepEqual(JSON.parse(values.get("josh-room.credentials.v1")).profiles["s3-profile"], {
    "access-key-id": "synthetic-access", "secret-access-key": "synthetic-secret", "session-token": "synthetic-session",
  });
  assert.equal(spawnHarness.calls.some((entry) => entry.args[0] === "auth"), false);
});

test("S3 Add Storage reuses a local connection and asks for one explicit bucket", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-reuse-s3-test-"));
  const { vscode, statusItem, quickPickCalls, inputBoxCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "provider" && args[1] === "connection" && args[2] === "list") return { stdout: JSON.stringify({ ok: true, connections: [
      { id: "s3-home", provider: "s3", region: "eu-north-1", endpoint: "https://objects.example.invalid" },
      { id: "minio-home", provider: "minio", endpoint: "https://minio.example.invalid" },
    ] }) };
    if (args[0] === "provider" && args[1] === "bucket" && args[2] === "check") return { stdout: JSON.stringify({ ok: true, accessible: true }) };
    if (args[0] === "dimensions" && args[1] === "add") return { stdout: JSON.stringify({ ok: true }) };
    throw new Error(`unexpected S3 reuse command: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  vscode.quickPickResponses.push(
    { label: "Amazon S3 / S3-compatible", provider: "s3" },
    { connection: { id: "s3-home", provider: "s3", region: "eu-north-1", endpoint: "https://objects.example.invalid" } },
  );
  vscode.inputBoxResponses.push("existing-room-bucket");
  assert.equal(await extension.__test__.addStorage(), "added");
  assert.deepEqual(quickPickCalls[1].items.map((item) => item.connection?.id || item.label), ["s3-home", "$(add) New S3 Connection…"]);
  assert.deepEqual(inputBoxCalls.map((options) => options.prompt), ["Existing bucket name"]);
  assert.equal(spawnHarness.calls.some((entry) => entry.args[2] === "create"), false);
  assert.equal(spawnHarness.calls.some((entry) => entry.args[1] === "bucket" && entry.args[2] === "list"), false);
  const add = spawnHarness.calls.find((entry) => entry.args[0] === "dimensions" && entry.args[1] === "add");
  assert.equal(add.args[add.args.indexOf("--connection") + 1], "s3-home");
  assert.equal(add.args[add.args.indexOf("--bucket") + 1], "existing-room-bucket");
});

test("S3 reconnect preserves its region and path style and refreshes the session credential privately", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-reconnect-s3-test-"));
  const { vscode, statusItem, inputBoxCalls } = createVscodeMock(root);
  const values = new Map();
  const spawnHarness = createSpawnHarness(({ args }) => {
    assert.equal(args[0], "provider");
    assert.equal(args[2], "reconnect");
    return { stdout: JSON.stringify({ ok: true, connection: "s3-home" }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setExtensionContextForTests({ secrets: {
    get: async (key) => values.get(key),
    store: async (key, value) => values.set(key, value),
  } });
  vscode.inputBoxResponses.push("ap-southeast-2", "https://objects.example.invalid", "new-access", "new-secret", "new-session");
  vscode.quickPickResponses.push({ label: "Path-style", pathStyle: true });
  assert.equal(await extension.__test__.editConnection({ provider: "s3", connection: {
    id: "s3-home", provider: "s3", region: "us-east-1", endpoint: "https://old.example.invalid", path_style: false,
    credential_profile: "s3-profile",
  } }, { reconnect: true }), "connected");
  assert.deepEqual(inputBoxCalls.map((options) => options.prompt), [
    "Region", "Custom HTTPS endpoint (leave blank for Amazon S3)", "Access key", "Secret key", "Session token (optional)",
  ]);
  const call = spawnHarness.calls[0];
  assert.equal(call.args[call.args.indexOf("--region") + 1], "ap-southeast-2");
  assert.equal(call.args[call.args.indexOf("--endpoint") + 1], "https://objects.example.invalid");
  assert.ok(call.args.includes("--path-style"));
  assert.doesNotMatch(call.args.join(" "), /new-access|new-secret|new-session/);
  assert.match(String(call.child.stdinPayload), /new-session/);
  assert.deepEqual(JSON.parse(values.get("josh-room.credentials.v1")).profiles["s3-profile"], {
    "access-key-id": "new-access", "secret-access-key": "new-secret", "session-token": "new-session",
  });
});

for (const action of ["add", "edit", "reconnect"]) {
  test(`explicit MinIO ${action} replaces the synthetic R2 cache with authoritative storage`, async () => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-storage-reload-"));
    const { vscode, treeViewCalls, commandCallbacks, inputBoxResponses, quickPickResponses } = createVscodeMock(root);
    const connection = { id: "synthetic-connection", provider: "minio", endpoint: "https://minio.example.invalid" };
    let reloads = 0;
    const spawnHarness = createSpawnHarness(({ args }) => {
      if (args[0] === "dimensions" && args[1] === "list") {
        reloads += 1;
        return { stdout: JSON.stringify({ ok: true, connections: [connection], dimensions: [{ id: "minio-synthetic-connection-rooms", connection_id: connection.id, provider: "minio", projects: [] }] }) };
      }
      if (args[0] === "provider" && args[1] === "connection") return { stdout: JSON.stringify({ ok: true, connections: [], connection }) };
      if (args[0] === "provider" && args[1] === "bucket") return { stdout: JSON.stringify({ ok: true, buckets: ["rooms"], accessible: true }) };
      if (args[0] === "dimensions" && args[1] === "add") return { stdout: JSON.stringify({ ok: true }) };
      throw new Error("No Cloudflare command is expected");
    });
    const extension = loadExtension(vscode, spawnHarness.spawn);
    activateTestExtension(extension, root, vscode);
    const provider = treeViewCalls[0].options.treeDataProvider;
    await provider.setCatalog({ dimensions: [{ id: "r2", provider: "r2", synthetic: true }] });
    inputBoxResponses.push(connection.endpoint, "synthetic-access", "synthetic-secret");
    quickPickResponses.push({ provider: "minio" }, { bucket: "rooms" });
    await commandCallbacks.get(action === "add" ? "joshRoom.addStorage" : action === "edit" ? "joshRoom.editConnection" : "joshRoom.reconnectStorage")(connection);
    assert.equal(reloads, 1);
    assert.deepEqual(provider.getChildren().map(node => node.id), ["minio-synthetic-connection-rooms"]);
  });
}

test("registry error nodes route storage actions to connections and encryption actions to Dimensions", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-action-routing-"));
  const { vscode, treeViewCalls, commandCallbacks } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    assert.equal(args[0], "encryption");
    assert.equal(args[args.indexOf("--dimension") + 1], "selected-bucket");
    return { stdout: JSON.stringify({ ok: true, state: "legacy", status: "committed" }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  activateTestExtension(extension, root, vscode);
  const provider = treeViewCalls[0].options.treeDataProvider;
  for (const [action, command, target] of [
    ["edit", "joshRoom.editConnection", "storage-connection"],
    ["reconnect", "joshRoom.reconnectStorage", "storage-connection"],
    ["authorize", "joshRoom.connectEncryption", "selected-bucket"],
    ["migrate", "joshRoom.migrateEncryption", "selected-bucket"],
    ["resume", "joshRoom.resumeEncryption", "selected-bucket"],
    ["retry", "joshRoom.prepare", undefined],
  ]) {
    const catalog = { connections: [{ id: "storage-connection", provider: "minio", endpoint: "https://minio.example.invalid" }], dimensions: [{ id: "selected-bucket", provider: "minio", connection_id: "storage-connection", load_error: { action, label: "Retry synthetic error" } }] };
    const node = buildProviderTree(catalog)[0].children[0].children[0].children[0];
    assert.equal(node.kind, "dimension-error");
    assert.notEqual(node.dimension.id, node.connection.id);
    const treeItem = provider.getTreeItem(node);
    assert.equal(treeItem.command.command, command);
    assert.equal(treeItem.command.arguments?.[0]?.id, target);
    if (action === "migrate") await commandCallbacks.get(command)(...treeItem.command.arguments);
  }
  assert.equal(spawnHarness.calls[0].args[1], "status");
});

test("structured controller failures retain meaningful nested messages, codes and state with redaction", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-structured-error-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => ({ code: 1, stdout: JSON.stringify({ ok: false, error: {
    code: "legacy-source-identity-required", state: "legacy", message: { message: "Import the old source identity. token=synthetic-error-secret" },
    credentials: { value: "never-render-this" },
  } }) }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  await assert.rejects(extension.__test__.runJoshRoom(["encryption", "migrate", "--dimension", "bucket"], root), (error) => {
    assert.match(error.message, /Import the old source identity/);
    assert.match(error.message, /legacy-source-identity-required/);
    assert.match(error.message, /legacy/);
    assert.doesNotMatch(error.message, /\[object Object\]|synthetic-error-secret|never-render-this/);
    assert.equal(error.result.error.code, "legacy-source-identity-required");
    assert.equal(error.result.error.state, "legacy");
    return true;
  });
});

test("MinIO Add Storage offers an existing connection and a new connection when one reusable connection exists", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-add-storage-minio-reuse-test-"));
  const { vscode, statusItem, quickPickCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "provider" && args[1] === "connection" && args[2] === "list") {
      return { stdout: JSON.stringify({ ok: true, connections: [{
        id: "home-minio",
        display_name: "Home MinIO",
        provider: "minio",
        endpoint: "https://minio.example.invalid:9000",
      }] }) };
    }
    if (args[0] === "provider" && args[1] === "bucket" && args[2] === "list") {
      return { stdout: JSON.stringify({ ok: true, buckets: ["rooms"] }) };
    }
    if (args[0] === "provider" && args[1] === "bucket" && args[2] === "check") {
      return { stdout: JSON.stringify({ ok: true, accessible: true }) };
    }
    if (args[0] === "dimensions" && args[1] === "add") return { stdout: JSON.stringify({ ok: true }) };
    return { stdout: JSON.stringify({ ok: true }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  vscode.quickPickResponses.push(
    { label: "MinIO", provider: "minio" },
    {
      label: "Home MinIO",
      connection: {
        id: "home-minio",
        display_name: "Home MinIO",
        provider: "minio",
        endpoint: "https://minio.example.invalid:9000",
      },
    },
    { label: "rooms", bucket: "rooms" },
  );

  assert.equal(await extension.__test__.addStorage(), "added");
  assert.equal(quickPickCalls.length, 3);
  assert.deepEqual(quickPickCalls[1].items.map((item) => item.label), [
    "Home MinIO",
    "$(add) New MinIO Connection…",
  ]);
});

test("MinIO Add Storage never auto-selects a singleton existing bucket and recommends a new Josh Room bucket", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-add-storage-minio-singleton-test-"));
  const { vscode, statusItem, quickPickCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "provider" && args[1] === "connection" && args[2] === "list") return { stdout: JSON.stringify({ ok: true, connections: [] }) };
    if (args[0] === "provider" && args[1] === "connection" && args[2] === "create") return { stdout: JSON.stringify({ ok: true, connection: { id: "home", provider: "minio", credential_profile: "home-profile" } }) };
    if (args[0] === "provider" && args[1] === "bucket" && args[2] === "list") return { stdout: JSON.stringify({ ok: true, buckets: ["fizzy-production"] }) };
    if (args[0] === "provider" && args[1] === "bucket" && args[2] === "create") return { stdout: JSON.stringify({ ok: true, bucket: "josh-room", created: true }) };
    if (args[0] === "provider" && args[1] === "bucket" && args[2] === "check") return { stdout: JSON.stringify({ ok: true, accessible: true }) };
    if (args[0] === "dimensions" && args[1] === "add") return { stdout: JSON.stringify({ ok: true }) };
    throw new Error(`unexpected command: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  vscode.quickPickResponses.push(
    { label: "MinIO", provider: "minio" },
    { label: "$(add) Create new bucket… (recommended: josh-room)", create: true, bucket: "josh-room", recommended: true },
  );
  vscode.inputBoxResponses.push("http://minio.example.invalid:9000", "synthetic-access", "synthetic-secret", "josh-room");

  assert.equal(await extension.__test__.addStorage(), "added");
  assert.equal(quickPickCalls[1].items[0].create, true);
  assert.equal(quickPickCalls[1].items[0].bucket, "josh-room");
  const createCall = spawnHarness.calls.find((entry) => entry.args[0] === "provider" && entry.args[1] === "bucket" && entry.args[2] === "create");
  assert.equal(createCall.args[createCall.args.indexOf("--bucket") + 1], "josh-room");
  const addCall = spawnHarness.calls.find((entry) => entry.args[0] === "dimensions" && entry.args[1] === "add");
  assert.equal(addCall.args.includes("fizzy-production"), false);
  assert.equal(addCall.args.includes("josh-room"), true);
});

test("root extension storage commands parse through the actual Python CLI contract", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-extension-cli-contract-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "provider" && args[1] === "connection" && args[2] === "list") {
      return { stdout: JSON.stringify({ ok: true, connections: [] }) };
    }
    if (args[0] === "provider" && args[1] === "connection" && args[2] === "create") {
      return { stdout: JSON.stringify({ ok: true, connection: { id: "synthetic-minio", provider: "minio" } }) };
    }
    if (args[0] === "provider" && args[1] === "bucket" && args[2] === "list") {
      return { stdout: JSON.stringify({ ok: true, buckets: ["synthetic-room"] }) };
    }
    if (args[0] === "provider" && args[1] === "bucket" && args[2] === "check") {
      return { stdout: JSON.stringify({ ok: true, accessible: true }) };
    }
    if (args[0] === "dimensions" && args[1] === "add") return { stdout: JSON.stringify({ ok: true }) };
    throw new Error(`unexpected command: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  vscode.quickPickResponses.push(
    { label: "MinIO", provider: "minio" },
    { label: "synthetic-room", bucket: "synthetic-room" },
  );
  vscode.inputBoxResponses.push("https://minio.example.invalid:9000", "synthetic-access", "synthetic-secret");

  assert.equal(await extension.__test__.addStorage(), "added");
  const vectors = spawnHarness.calls.map((entry) => entry.args);
  const python = process.env.JOSH_ROOM_TEST_PYTHON || path.join(__dirname, "..", ".venv", "bin", "python");
  const parser = spawnSync(fs.existsSync(python) ? python : "python3", ["-c", [
    "import json, sys",
    "from josh_room.cli import build_parser",
    "for argv in json.load(sys.stdin): build_parser().parse_args(argv)",
  ].join("\n")], {
    cwd: path.join(__dirname, ".."),
    env: { ...process.env, PYTHONPATH: path.join(__dirname, "..", "src") },
    input: JSON.stringify(vectors),
    encoding: "utf8",
  });
  assert.equal(parser.status, 0, `Python CLI rejected root extension vectors: ${parser.stderr}`);
});

test("native storage commands are understandable, distinct, and omit Use Dimension", () => {
  const packageJson = JSON.parse(fs.readFileSync(path.join(__dirname, "package.json"), "utf8"));
  const commands = packageJson.contributes.commands;
  const byId = new Map(commands.map((command) => [command.command, command]));
  assert.equal(byId.has("joshRoom.addDimension"), false);
  assert.equal(byId.has("joshRoom.openDimension"), false);
  assert.equal(byId.get("joshRoom.addStorage").title, "Connect Storage…");
  assert.equal(byId.get("joshRoom.addStorage").icon, "$(cloud)");
  assert.equal(byId.get("joshRoom.save").icon, "$(save-as)");
  assert.equal(byId.get("joshRoom.refresh").icon, "$(refresh)");
  assert.equal(new Set([byId.get("joshRoom.addStorage").icon, byId.get("joshRoom.save").icon, byId.get("joshRoom.refresh").icon]).size, 3);
  const extension = fs.readFileSync(path.join(__dirname, "extension.js"), "utf8");
  assert.doesNotMatch(extension, /Use Dimension|Open Dimension|Add Dimension|Edit non-secret/);
  assert.match(extension, /vscode\.env\.openExternal\(vscode\.Uri\.parse\(authorizationUrl\)\)/);
  assert.doesNotMatch(extension, /webbrowser\.open/);
});

test("synthetic Default Cloudflare storage does not expose editable settings", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-synthetic-settings-test-"));
  const { vscode, statusItem, inputBoxCalls, infoCalls } = createVscodeMock(root);
  const extension = loadExtension(vscode, createSpawnHarness(() => ({
    stdout: JSON.stringify({ ok: true }),
  })).spawn);
  extension.__test__.setStatusItem(statusItem);

  const catalog = buildProviderTree({
    dimensions: [{
      id: "r2",
      display_name: "Default",
      provider: "r2",
      synthetic: true,
      connection_state: "missing",
      projects: [],
    }],
  });
  const dimension = catalog[0].children[0].children[0];
  const treeItem = new extension.__test__.HierarchyRoomsProvider().getTreeItem(dimension);

  assert.equal(treeItem.contextValue, "dimension-synthetic");
  assert.equal(await extension.__test__.editStorageSettings(dimension), "cancelled");
  assert.equal(inputBoxCalls.length, 0);
  assert.match(infoCalls[0][0], /managed by OAuth/);
});

test("editStorageSettings uses the actual reusable connection instead of the Dimension id", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-edit-storage-settings-test-"));
  const { vscode, statusItem, inputBoxCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "provider" && args[1] === "connection" && args[2] === "update") {
      return { stdout: JSON.stringify({ ok: true, connection: { id: "home-minio", provider: "minio" } }) };
    }
    return { stdout: JSON.stringify({ ok: true }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  const tree = buildProviderTree({
    connections: [{
      id: "home-minio",
      display_name: "Home MinIO",
      provider: "minio",
      endpoint: "https://minio.example.invalid:9000",
    }],
    dimensions: [{
      id: "rooms-a",
      display_name: "Rooms A",
      provider: "minio",
      connection_id: "home-minio",
      endpoint: "https://wrong.example.invalid:9000",
      bucket: "rooms-a",
      projects: [],
    }],
  });
  const dimension = tree[0].children[0].children[0];
  vscode.inputBoxResponses.push("https://minio.example.invalid:9000", "access-synthetic", "secret-synthetic");

  assert.equal(await extension.__test__.editStorageSettings(dimension), "updated");
  assert.equal(inputBoxCalls[0].value, "https://minio.example.invalid:9000");
  const updateCall = spawnHarness.calls.find((entry) => entry.args[0] === "provider" && entry.args[1] === "connection" && entry.args[2] === "update");
  assert.ok(updateCall);
  assert.equal(updateCall.args[updateCall.args.indexOf("--connection") + 1], "home-minio");
});

test("generic MinIO bucket-list failures surface instead of falling back to manual entry", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-minio-bucket-list-error-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "provider" && args[1] === "connection" && args[2] === "list") {
      return { stdout: JSON.stringify({ ok: true, connections: [{
        id: "home-minio",
        display_name: "Home MinIO",
        provider: "minio",
        endpoint: "https://minio.example.invalid:9000",
      }] }) };
    }
    if (args[0] === "provider" && args[1] === "bucket" && args[2] === "list") {
      throw new Error("backend unavailable");
    }
    if (args[0] === "dimensions" && args[1] === "add") return { stdout: JSON.stringify({ ok: true }) };
    return { stdout: JSON.stringify({ ok: true }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  vscode.quickPickResponses.push({ label: "MinIO", provider: "minio" });
  vscode.quickPickResponses.push({
    label: "Home MinIO",
    connection: {
      id: "home-minio",
      display_name: "Home MinIO",
      provider: "minio",
      endpoint: "https://minio.example.invalid:9000",
    },
  });

  await assert.rejects(extension.__test__.addStorage(), /backend unavailable/);
  assert.equal(spawnHarness.calls.some((entry) => entry.args[0] === "provider" && entry.args[1] === "bucket" && entry.args[2] === "check"), false);
});

test("cancelling Cloudflare OAuth stops its child and a later Connect starts cleanly", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-r2-cancel-test-"));
  const { vscode, statusItem, progressCalls } = createVscodeMock(root);
  let authStarts = 0;
  let authPolls = 0;
  const authCancels = [];
  const spawnHarness = createSpawnHarness(({ args, child }) => {
    if (args[0] === "auth" && args[1] === "start") {
      authStarts += 1;
      return { stdout: JSON.stringify({
        ok: true,
        session_id: `session-${authStarts}`,
        authorization_url: `https://dash.cloudflare.example/oauth-${authStarts}`,
      }) };
    }
    if (args[0] === "auth" && args[1] === "wait") {
      authPolls += 1;
      if (authPolls === 1) {
        setImmediate(() => progressCalls.at(-1).token.cancel());
        return { autoClose: false };
      }
      return { stdout: JSON.stringify({ ok: true, status: "authorized" }) };
    }
    if (args[0] === "auth" && args[1] === "cancel") {
      authCancels.push(args[2]);
      return { stdout: JSON.stringify({ ok: true, status: "canceled" }) };
    }
    if (args[0] === "dimensions" && args.includes("--with-hierarchy")) return { stdout: JSON.stringify({
      ok: true,
      dimensions: [{ id: "r2", display_name: "Default", provider: "r2", rooms: [{
        id: "room-a", display_name: "Room A", jats: [{ snapshot_id: "jat-a", display_name: "JAT A" }],
      }] }],
    }) };
    if (args[0] === "dimensions") return { stdout: JSON.stringify({
      ok: true,
      dimensions: [{ id: "r2", display_name: "Default", provider: "r2" }],
    }) };
    if (args[0] === "auth" && args[1] === "status") return { stdout: JSON.stringify({ ok: true, state: "connected" }) };
    if (args[0] === "projects") return { stdout: JSON.stringify({
      ok: true,
      dimension_id: "r2",
      projects: [{ id: "room-a", display_name: "Room A" }],
    }) };
    if (args[0] === "snapshots") return { stdout: JSON.stringify({
      ok: true,
      dimension_id: "r2",
      latest: "jat-a",
      snapshots: [{ snapshot_id: "jat-a", display_name: "JAT A" }],
    }) };
    throw new Error(`unexpected command: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  const provider = new extension.__test__.HierarchyRoomsProvider();
  extension.__test__.setRoomsProvider(provider);
  const dimension = { id: "r2", provider: "r2" };

  const cancelled = await extension.__test__.connectCloudflare(
    { kind: "connection", state: "missing", dimension },
    { pollIntervalMs: 0 },
  );
  assert.equal(cancelled, "cancelled");
  assert.equal(authPolls, 1);
  assert.equal(spawnHarness.calls[1].child.killed, "SIGTERM");
  assert.deepEqual(authCancels, ["session-1"]);
  assert.equal(progressCalls.some((entry) => entry.options.cancellable === true), true);

  const relaunched = loadExtension(vscode, spawnHarness.spawn);
  relaunched.__test__.setStatusItem(statusItem);
  const relaunchedProvider = new relaunched.__test__.HierarchyRoomsProvider();
  relaunched.__test__.setRoomsProvider(relaunchedProvider);
  assert.equal(await relaunched.__test__.connectCloudflare(
    { kind: "connection", state: "missing", dimension },
    { pollIntervalMs: 0 },
  ), "connected");
  assert.equal(authStarts, 2);
  assert.equal(authPolls, 2);
  assert.equal(relaunchedProvider.roots[0].children[0].label, "Room A");
  assert.equal(spawnHarness.calls.filter((entry) => entry.args[0] === "dimensions").length > 0, true);
});

test("native loading reads each Dimension hierarchy once without Room snapshot N+1", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-hierarchy-read-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const hierarchyCalls = [];
  const forbiddenCalls = [];
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions" && args.includes("--with-hierarchy")) {
      const id = args[args.indexOf("--dimension") + 1];
      hierarchyCalls.push(id);
      return { stdout: JSON.stringify({ ok: true, dimensions: [{
        id,
        display_name: id,
        provider: "minio",
        connection_id: "home-minio",
        bucket: id,
        rooms: [{
          id: `${id}-room`,
          display_name: `${id} Room`,
          latest: `${id}-jat-2`,
          jats: [
            { snapshot_id: `${id}-jat-1`, display_name: `${id} JAT 1` },
            { snapshot_id: `${id}-jat-2`, display_name: `${id} JAT 2` },
          ],
        }],
      }] }) };
    }
    if (args[0] === "dimensions") return { stdout: JSON.stringify({ ok: true, dimensions: [
      { id: "development", display_name: "Development", provider: "minio", connection_id: "home-minio", bucket: "development" },
      { id: "experiments", display_name: "Experiments", provider: "minio", connection_id: "home-minio", bucket: "experiments" },
    ] }) };
    if (args[0] === "provider" && args[1] === "connection") {
      return { stdout: JSON.stringify({ ok: true, connections: [{
        id: "home-minio", display_name: "Homelab", provider: "minio", endpoint: "https://minio.example.invalid",
      }] }) };
    }
    if (args[0] === "auth" && args[1] === "status") return { stdout: JSON.stringify({ ok: true, state: "missing" }) };
    if (args[0] === "projects" || args[0] === "snapshots") {
      forbiddenCalls.push(args);
      return { stderr: "N+1 catalog call forbidden", code: 1 };
    }
    return { stdout: JSON.stringify({ ok: true }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);

  const catalog = await extension.__test__.loadCatalog(root, "Loading hierarchy");

  assert.deepEqual(hierarchyCalls.sort(), ["development", "experiments"]);
  assert.deepEqual(forbiddenCalls, []);
  assert.deepEqual(catalog.projects.map((project) => project.id).sort(), [
    "development-room", "experiments-room",
  ]);
  assert.deepEqual(catalog.projects.flatMap((project) => (project.jats || project.snapshots || []).map((snapshot) => snapshot.snapshot_id)).sort(), [
    "development-jat-1", "development-jat-2", "experiments-jat-1", "experiments-jat-2",
  ]);
});

test("native loading keeps a failed Dimension visibly failed instead of empty", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-dimension-error-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions" && args.includes("--with-hierarchy")
      && args[args.indexOf("--dimension") + 1] === "broken") {
      return { stdout: JSON.stringify({
        ok: false,
        error: "MinIO bucket is unavailable",
        error_code: "bucket-access-denied",
        dimension_id: "broken",
      }), code: 1 };
    }
    if (args[0] === "dimensions" && !args.includes("--with-hierarchy")) return { stdout: JSON.stringify({ ok: true, dimensions: [
      { id: "broken", display_name: "Broken bucket", provider: "minio", connection_id: "home-minio", bucket: "broken" },
      { id: "healthy", display_name: "Healthy bucket", provider: "minio", connection_id: "home-minio", bucket: "healthy" },
    ] }) };
    if (args[0] === "provider" && args[1] === "connection") return { stdout: JSON.stringify({ ok: true, connections: [
      { id: "home-minio", display_name: "Homelab", provider: "minio", endpoint: "https://minio.example.invalid" },
    ] }) };
    if (args[0] === "auth" && args[1] === "status") return { stdout: JSON.stringify({ ok: true, state: "missing" }) };
    if (args[0] === "dimensions" && args.includes("--with-hierarchy")) return { stdout: JSON.stringify({ ok: true, dimensions: [{
      id: "healthy", display_name: "Healthy bucket", provider: "minio", connection_id: "home-minio", bucket: "healthy",
      rooms: [{ id: "healthy-room", display_name: "Healthy Room", jats: [] }],
    }] }) };
    return { stdout: JSON.stringify({ ok: true }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);

  const catalog = await extension.__test__.loadCatalog(root, "Loading error states");
  const tree = buildProviderTree(catalog);
  const dimensions = tree[0].children[0].children;
  const broken = dimensions.find((item) => item.id === "broken");
  const healthy = dimensions.find((item) => item.id === "healthy");
  assert.equal(broken.state, "error");
  assert.match(broken.children[0].label, /Bucket access denied|Could not load/);
  assert.equal(healthy.children[0].label, "Healthy Room");
});

// ---------------------------------------------------------------------------
// JAT capability-capsule workflows (Pack / Inspect / Extract / Restore /
// Serve / Export / Copy)
// ---------------------------------------------------------------------------

const JAT_COMMAND_IDS = [
  "joshRoom.jatBuild",
  "joshRoom.jatInspect",
  "joshRoom.jatExtract",
  "joshRoom.jatRestore",
  "joshRoom.jatServe",
  "joshRoom.jatExport",
  "joshRoom.jatCopy",
];

const ROOM_STORE_UI_COMMAND_IDS = [
  "joshRoom.inspectLogicalSnapshot",
  "joshRoom.exportPortableJat",
  "joshRoom.extractLogicalSnapshot",
  "joshRoom.verifyRoomStore",
  "joshRoom.optimizeRoomStore",
  "joshRoom.reconcileRoomStore",
];

function createLogicalSnapshotFixture(root, { results = {} } = {}) {
  const snapshotId = "a".repeat(64);
  const dimension = {
    id: "backup",
    display_name: "Backup",
    provider: "minio",
    encryption_domain_id: "domain-a",
    key_generation: 1,
    encryption_state: "ready",
  };
  const project = {
    id: "demo-room",
    display_name: "Demo Room",
    latest: snapshotId,
    snapshots: [{ snapshot_id: snapshotId, display_name: "Latest", payload_kind: "room-store-v1" }],
  };
  dimension.rooms = [project];
  const { vscode, statusItem, infoCalls, warningCalls, quickPickCalls, progressCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions" && args[1] === "list") {
      return { stdout: JSON.stringify({ ok: true, dimensions: [dimension] }) };
    }
    if (args[0] === "encryption" && args[1] === "status") {
      return { stdout: JSON.stringify({ ok: true, state: "ready", ...dimension }) };
    }
    if (args[0] === "room-store" && args[1] === "verify") {
      return { stdout: JSON.stringify(results.verify || { ok: true, status: "verified", read_data: false }) };
    }
    if (args[0] === "room-store" && args[1] === "optimize") {
      return { stdout: JSON.stringify(results.optimize?.[args.includes("--confirm") ? "confirmed" : "plan"]
        || { ok: true, operation: "prune", status: args.includes("--confirm") ? "completed" : "planned", dry_run: !args.includes("--confirm") }) };
    }
    if (args[0] === "room-store" && args[1] === "reconcile") {
      return { stdout: JSON.stringify(results.reconcile || {
        ok: true,
        catalog_referenced: [],
        descriptor_referenced: [],
        restic_only_orphans: [],
        missing_from_restic: [],
        component_only: [],
        legacy_objects: [],
        destructive_cleanup_performed: false,
      }) };
    }
    if (args[0] === "snapshot" && args[1] === "inspect") {
      return { stdout: JSON.stringify(results.inspect || {
        ok: true,
        logical_jat_id: snapshotId,
        logical_bytes: 2048,
        data_added_bytes: 512,
        components: { hauler_content: { references: ["registry.example.test/demo/app:1.0"] } },
      }) };
    }
    if (args[0] === "snapshot" && args[1] === "export") {
      return { stdout: JSON.stringify(results.export || {
        ok: true,
        logical_jat_id: snapshotId,
        status: "exported",
        output_size: 4096,
        output_sha256: "b".repeat(64),
        workspace_entry_count: 5,
        verified_components: ["hauler_content"],
      }) };
    }
    if (args[0] === "snapshot" && args[1] === "extract") {
      return { stdout: JSON.stringify(results.extract || { ok: true, destination: args[args.indexOf("--destination") + 1] }) };
    }
    if (args[0] === "snapshots" && args[1] === "list") {
      return { stdout: JSON.stringify({ ok: true, latest: snapshotId, snapshots: project.snapshots }) };
    }
    throw new Error(`unexpected logical snapshot operation: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setExtensionContextForTests({ secrets: {
    get: async (key) => key.startsWith("josh-room.encryption.v1:")
      ? JSON.stringify({ identity: "AGE-SECRET-KEY-synthetic" }) : undefined,
  } });
  const jat = {
    kind: "jat",
    id: snapshotId,
    snapshot_id: snapshotId,
    snapshot: project.snapshots[0],
    project,
    dimension,
  };
  return { vscode, extension, statusItem, infoCalls, warningCalls, quickPickCalls, progressCalls,
    spawnHarness, dimension, project, jat, snapshotId };
}

function withWindowExtras(vscode) {
  const saveDialogCalls = [];
  const saveDialogResponses = [];
  const errorCalls = [];
  const errorResponses = [];
  vscode.window.showSaveDialog = async (options) => {
    saveDialogCalls.push(options);
    return saveDialogResponses.shift();
  };
  vscode.window.showErrorMessage = async (...args) => {
    errorCalls.push(args);
    return errorResponses.shift();
  };
  return { saveDialogCalls, saveDialogResponses, errorCalls, errorResponses };
}

function withClipboardRecorder(vscode) {
  const writes = [];
  const originalWrite = vscode.env.clipboard.writeText;
  vscode.env.clipboard.writeText = async (value) => {
    writes.push(value);
    return originalWrite(value);
  };
  return writes;
}

function demoInventory() {
  return [
    {
      reference: "registry.example.test:5000/demo/app:1.0",
      type: "image",
      platform: "linux/amd64",
      size: 1048576,
      digest: "sha256:" + "d".repeat(64),
    },
    { reference: "files/app-settings", type: "files" },
  ];
}

test("JAT Tools rows expose the seven capability-capsule commands in order", () => {
  const { vscode } = createVscodeMock(os.tmpdir());
  const extension = loadExtension(vscode, () => { throw new Error("spawn must not run"); });
  const provider = new extension.__test__.JatToolsProvider();
  const rows = provider.getChildren();

  assert.equal(rows.length, 7);
  assert.deepEqual(rows.map((row) => row.label), [
    "Pack Folder into JAT",
    "Inspect JAT",
    "Extract from JAT",
    "Restore Workspace",
    "Serve JAT…",
    "Export Images…",
    "Copy / Seed…",
  ]);
  assert.deepEqual(rows.map((row) => row.description), [
    "Build",
    "Inventory",
    "One reference",
    "Restore",
    "Auto · Files · Registry · Both",
    "All images in one containerd archive",
    "registry · dir",
  ]);
  assert.deepEqual(rows.map((row) => row.command), JAT_COMMAND_IDS);
  for (const row of rows) {
    const treeItem = provider.getTreeItem(row);
    assert.equal(treeItem.label, row.label);
    assert.equal(treeItem.description, row.description);
    assert.equal(treeItem.iconPath.id, row.icon);
    assert.deepEqual(treeItem.command, { command: row.command, title: row.label });
    assert.equal(treeItem.collapsibleState, vscode.TreeItemCollapsibleState.None);
  }
  for (const handler of ["jatBuild", "jatInspect", "jatExtract", "jatServe", "jatExport", "jatCopy"]) {
    assert.equal(typeof extension.__test__[handler], "function", handler);
  }
});

test("activation registers every JAT capability command", () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-jat-registration-test-"));
  const { vscode, statusItem, commandCallbacks } = createVscodeMock(root);
  const extension = loadExtension(vscode, () => { throw new Error("spawn must not run"); });
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setRuntimeReadinessForTests(new Promise(() => {}));
  extension.activate({
    extensionPath: root,
    globalStorageUri: { fsPath: root },
    subscriptions: [],
    secrets: { get: async () => undefined },
  });

  for (const id of JAT_COMMAND_IDS) {
    assert.equal(typeof commandCallbacks.get(id), "function", id);
  }
});

test("agent session status is registered lazily and never claims native continuation", () => {
  const { vscode, statusItem, commandCallbacks } = createVscodeMock(__dirname);
  const extension = loadExtension(vscode, () => { throw new Error("activation must not spawn"); });
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setRuntimeReadinessForTests(new Promise(() => {}));
  extension.activate({ extensionPath: __dirname, globalStorageUri: { fsPath: __dirname }, subscriptions: [], secrets: { get: async () => { throw new Error("activation must not read secrets"); } } });
  assert.equal(typeof commandCallbacks.get("joshRoom.agentSessionsStatus"), "function");
  const summary = extension.__test__.agentSessionsSummary({ providers: {
    t3: { capture: "blocked" }, codex: { capture: "history-only" }, claude: { capture: "blocked" },
  } });
  assert.match(summary, /T3 Code: blocked/);
  assert.match(summary, /Codex CLI: history-only/);
  assert.match(summary, /Claude Code: blocked/);
  assert.match(summary, /Native continuation is unverified/);
  assert.match(summary, /Save and Enter do not include agent state/);
});

test("native logical JAT and Dimension lifecycle commands are contributed and registered", () => {
  for (const manifestPath of ["vscode-extension/package.json", "templates/room/vscode-extension/package.json"]) {
    const manifest = JSON.parse(fs.readFileSync(path.join(__dirname, "..", manifestPath), "utf8"));
    const commands = manifest.contributes.commands.map((command) => command.command);
    for (const id of ROOM_STORE_UI_COMMAND_IDS) assert.ok(commands.includes(id), id);
    const contexts = manifest.contributes.menus["view/item/context"];
    assert.ok(contexts.some((item) => item.command === "joshRoom.inspectLogicalSnapshot" && item.when.includes("logical-jat")));
    assert.ok(contexts.some(item => item.submenu === "joshRoom.export" && item.when.includes("logical-jat")));
    assert.deepEqual(manifest.contributes.menus["joshRoom.export"].map(item => item.command),
      ["joshRoom.exportPortableJat", "joshRoom.extractLogicalSnapshot", "joshRoom.serveLogicalSnapshot"]);
    assert.ok(contexts.some(item => item.submenu === "joshRoom.maintenance" && item.when.includes("dimension")));
    assert.deepEqual(manifest.contributes.menus["joshRoom.maintenance"].map(item => item.command),
      ["joshRoom.verifyRoomStore", "joshRoom.optimizeRoomStore", "joshRoom.reconcileRoomStore"]);
  }
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-lifecycle-command-registration-"));
  const { vscode, statusItem, commandCallbacks } = createVscodeMock(root);
  const extension = loadExtension(vscode, () => { throw new Error("spawn must not run"); });
  extension.__test__.setStatusItem(statusItem);
  extension.activate({ extensionPath: root, globalStorageUri: { fsPath: root }, subscriptions: [], secrets: { get: async () => undefined } });
  for (const id of ROOM_STORE_UI_COMMAND_IDS) assert.equal(typeof commandCallbacks.get(id), "function", id);
});

test("logical JAT rows have separate action context from local portable JATs", () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-logical-context-test-"));
  const { vscode } = createVscodeMock(root);
  const extension = loadExtension(vscode, () => { throw new Error("spawn must not run"); });
  const provider = new extension.__test__.HierarchyRoomsProvider();
  const logical = provider.getTreeItem({
    kind: "jat",
    id: "logical-jat",
    label: "Logical JAT",
    snapshot: { payload_kind: "room-store-v1" },
  });
  const portable = provider.getTreeItem({ kind: "jat", id: "portable-jat", label: "Portable JAT", snapshot: {} });

  assert.equal(logical.contextValue, "logical-jat");
  assert.equal(portable.contextValue, "jat");
});

test("logical snapshot Inspect uses the selected Dimension and keeps inspection metadata-only", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-logical-inspect-test-"));
  const fixture = createLogicalSnapshotFixture(root);

  assert.equal(await fixture.extension.__test__.inspectLogicalSnapshot(fixture.jat), "inspected");

  const inspect = fixture.spawnHarness.calls.find((call) => call.args[0] === "snapshot" && call.args[1] === "inspect");
  assert.ok(inspect);
  assert.equal(inspect.args[2], "demo-room");
  assert.equal(inspect.args[inspect.args.indexOf("--snapshot") + 1], fixture.snapshotId);
  assert.equal(inspect.args[inspect.args.indexOf("--dimension") + 1], "backup");
  assert.equal(fixture.spawnHarness.calls.some((call) => call.args[0] === "snapshot" && call.args[1] === "export"), false);
  assert.ok(fixture.infoCalls.some(([message]) => /2\.0 KB/.test(message)));
});

test("portable JAT export requires an explicit output path and reports verified output", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-logical-export-test-"));
  const fixture = createLogicalSnapshotFixture(root);
  const extras = withWindowExtras(fixture.vscode);
  const output = path.join(root, "portable.haul.tar.zst");
  extras.saveDialogResponses.push({ fsPath: output });

  assert.equal(await fixture.extension.__test__.exportPortableJat(fixture.jat), "exported");

  assert.equal(extras.saveDialogCalls.length, 1);
  const exported = fixture.spawnHarness.calls.find((call) => call.args[0] === "snapshot" && call.args[1] === "export");
  assert.ok(exported);
  assert.equal(exported.args[exported.args.indexOf("--output") + 1], output);
  assert.equal(exported.args[exported.args.indexOf("--snapshot") + 1], fixture.snapshotId);
  assert.ok(fixture.progressCalls.some((call) => call.options.cancellable === true && /Exporting/.test(call.options.title)));
  assert.match(fixture.infoCalls.at(-1)[0], /4\.0 KB/);
  assert.match(fixture.infoCalls.at(-1)[0], /Verified components: hauler_content/);
});

test("logical snapshot Extract selects a descriptor reference and creates a new destination", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-logical-extract-test-"));
  const fixture = createLogicalSnapshotFixture(root);
  fixture.vscode.quickPickResponses.push({ reference: "registry.example.test/demo/app:1.0" });
  fixture.vscode.openDialogResponses.push([{ fsPath: root }]);
  fixture.vscode.inputBoxResponses.push("extracted");

  assert.equal(await fixture.extension.__test__.extractLogicalSnapshot(fixture.jat), "extracted");

  const inspect = fixture.spawnHarness.calls.find((call) => call.args[0] === "snapshot" && call.args[1] === "inspect");
  const extract = fixture.spawnHarness.calls.find((call) => call.args[0] === "snapshot" && call.args[1] === "extract");
  assert.ok(inspect);
  assert.ok(extract);
  assert.equal(extract.args[3], "registry.example.test/demo/app:1.0");
  assert.equal(extract.args[extract.args.indexOf("--destination") + 1], path.join(root, "extracted"));
});

test("Room Serve routes a logical JAT through the explicit snapshot Serve contract", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-logical-serve-test-"));
  const fixture = createLogicalSnapshotFixture(root);
  const terminals = [];
  fixture.vscode.quickPickResponses.push({ label: "Registry", mode: "registry" });

  assert.equal(await fixture.extension.__test__.serveRoom(fixture.jat, {
    startRegistry: async (options) => {
      terminals.push(options);
      return "started";
    },
  }), "started");

  assert.equal(terminals.length, 1);
  assert.deepEqual(terminals[0].args, [
    "snapshot", "serve", "demo-room", "--snapshot", fixture.snapshotId, "--mode", "registry", "--dimension", "backup",
  ]);
});

test("Room Store Verify uses an explicit scope and Optimize never prunes without confirmation", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-lifecycle-test-"));
  const fixture = createLogicalSnapshotFixture(root);
  const dimension = { ...fixture.dimension, dimension: fixture.dimension };
  fixture.vscode.quickPickResponses.push({ label: "Repository metadata", scope: "metadata" });
  assert.equal(await fixture.extension.__test__.verifyRoomStore(dimension), "verified");
  const verifyArgs = fixture.spawnHarness.calls.find((call) => call.args[0] === "room-store" && call.args[1] === "verify").args;
  assert.deepEqual(verifyArgs.slice(0, 4), ["room-store", "verify", "--dimension", "backup"]);
  assert.equal(verifyArgs.includes("--read-data"), false);

  fixture.vscode.quickPickResponses.push({ label: "Read a sample", scope: "subset" });
  fixture.vscode.inputBoxResponses.push("5%");
  assert.equal(await fixture.extension.__test__.verifyRoomStore(dimension), "verified");
  const sampleArgs = fixture.spawnHarness.calls
    .filter((call) => call.args[0] === "room-store" && call.args[1] === "verify")[1].args;
  assert.equal(sampleArgs[sampleArgs.indexOf("--read-data-subset") + 1], "5%");

  fixture.vscode.quickPickResponses.push({ label: "Read all data", scope: "all" });
  fixture.vscode.warningResponses.push("Cancel");

  assert.equal(await fixture.extension.__test__.verifyRoomStore(dimension), "cancelled");
  assert.equal(fixture.spawnHarness.calls.filter((call) => call.args[0] === "room-store" && call.args[1] === "verify").length, 2);

  assert.equal(await fixture.extension.__test__.optimizeRoomStore(dimension), "planned");
  const optimizeCalls = fixture.spawnHarness.calls.filter((call) => call.args[0] === "room-store" && call.args[1] === "optimize");
  assert.equal(optimizeCalls.length, 1);
  assert.equal(optimizeCalls[0].args.includes("--confirm"), false);
});

test("S3 Room Store operations route through the native encryption handoff", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-s3-room-store-route-test-"));
  const fixture = createLogicalSnapshotFixture(root);
  const dimension = { ...fixture.dimension, id: "s3-backup", provider: "s3" };
  const identity = "AGE-SECRET-KEY-synthetic-s3\n";
  const secrets = new Map([[fixture.extension.__test__.encryptionSecretKey("domain-a", 1), JSON.stringify({ identity, encryption_domain_id: "domain-a" })]]);
  fixture.extension.__test__.setExtensionContextForTests({ secrets: { get: async (key) => secrets.get(key) } });
  fixture.vscode.quickPickResponses.push({ label: "Repository metadata", scope: "metadata" });

  assert.equal(await fixture.extension.__test__.verifyRoomStore(dimension), "verified");
  const verify = fixture.spawnHarness.calls.find((call) => call.args[0] === "room-store" && call.args[1] === "verify");
  assert.ok(verify);
  assert.equal(verify.args[verify.args.indexOf("--dimension") + 1], "s3-backup");
  assert.equal(verify.options.env.JOSH_ROOM_SELECTED_DOMAIN, "domain-a");
  assert.equal(fixture.spawnHarness.calls.some((call) => call.args[0] === "encryption" && call.args[1] === "status"), false);
  assert.equal(fs.existsSync(verify.options.env.JOSH_ROOM_ENCRYPTION_MATERIAL), false);
});

test("confirmed Room Store Optimize runs dry-run first, then requires an explicit destructive action", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-optimize-confirm-test-"));
  const fixture = createLogicalSnapshotFixture(root);
  const dimension = { ...fixture.dimension, dimension: fixture.dimension };
  fixture.vscode.warningResponses.push("Optimize and prune");

  assert.equal(await fixture.extension.__test__.optimizeRoomStore(dimension), "optimized");

  const calls = fixture.spawnHarness.calls.filter((call) => call.args[0] === "room-store" && call.args[1] === "optimize");
  assert.equal(calls.length, 2);
  assert.equal(calls[0].args.includes("--confirm"), false);
  assert.equal(calls[1].args.includes("--confirm"), true);
  assert.match(fixture.warningCalls[0][0], /permanently remove/i);
});

test("Room Store Reconcile reports reachability without requesting cleanup", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-reconcile-test-"));
  const fixture = createLogicalSnapshotFixture(root, {
    results: { reconcile: { ok: true, restic_only_orphans: ["orphan"], missing_from_restic: [], destructive_cleanup_performed: false } },
  });

  assert.equal(await fixture.extension.__test__.reconcileRoomStore(fixture.dimension), "reconciled");

  const reconcile = fixture.spawnHarness.calls.find((call) => call.args[0] === "room-store" && call.args[1] === "reconcile");
  assert.ok(reconcile);
  assert.equal(reconcile.args.includes("--confirm"), false);
  assert.ok(fixture.infoCalls.some(([message]) => /Restic-only orphans: 1/.test(message)));
  assert.match(fixture.infoCalls.at(-1)[0], /No cleanup was performed/);
});

test("registered JAT commands wrap controller failures into the error message UX", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-jat-register-error-test-"));
  const { vscode, statusItem, commandCallbacks } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => ({
    stdout: JSON.stringify({ ok: false, error: "boom" }),
  }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  const extras = withWindowExtras(vscode);
  extension.__test__.setRuntimeReadinessForTests(new Promise(() => {}));
  extension.activate({
    extensionPath: root,
    globalStorageUri: { fsPath: root },
    subscriptions: [],
    secrets: { get: async () => undefined },
  });
  vscode.openDialogResponses.push([{ fsPath: path.join(root, "capsule.haul.tar.zst") }]);

  assert.equal(await commandCallbacks.get("joshRoom.jatInspect")(), "failed");
  assert.deepEqual(spawnHarness.calls[0].args.slice(0, 4), ["jat", "inspect", "--haul", path.join(root, "capsule.haul.tar.zst")]);
  assert.deepEqual(extras.errorCalls, [["boom", "Show Logs"]]);
});

test("Pack Folder into JAT forwards every advanced capture input to the build controller", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-jat-build-advanced-test-"));
  const source = path.join(root, "demo-room");
  fs.mkdirSync(source);
  const output = path.join(root, "demo-room.haul.tar.zst");
  const imagesList = path.join(source, "images.txt");
  const manifest = path.join(source, "hauler-manifest.yaml");
  const { vscode, statusItem, quickPickCalls, openDialogCalls, inputBoxCalls, warningCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => ({
    stdout: JSON.stringify({ ok: true, payload_path: output, payload_size: 4096, sha256: "c".repeat(64) }),
  }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  const extras = withWindowExtras(vscode);
  extras.saveDialogResponses.push({ fsPath: output });
  vscode.openDialogResponses.push(
    [{ fsPath: source }],
    [{ fsPath: imagesList }],
    [{ fsPath: manifest }],
  );
  vscode.quickPickResponses.push(
    { label: "Workspace only", allImages: false },
    [{ id: "imagesFile" }, { id: "manifests" }, { id: "chunk" }, { id: "slim" }],
  );
  vscode.inputBoxResponses.push(" 500M ");
  vscode.warningResponses.push("Keep full extras");

  assert.equal(await extension.__test__.jatBuild(), "built");

  assert.deepEqual(quickPickCalls[0].items.map((item) => item.label), [
    "Workspace only",
    "Workspace + all tagged local OCI images",
  ]);
  assert.equal(quickPickCalls[1].options.canPickMany, true);
  assert.equal(quickPickCalls[1].options.title, "Advanced capture inputs");
  assert.match(warningCalls[0][0], /Slim build excludes cosign signatures/);
  assert.deepEqual(warningCalls[0].slice(1), [{ modal: true }, "Use slim build", "Keep full extras"]);
  const buildCall = spawnHarness.calls.at(-1);
  assert.deepEqual(buildCall.args, [
    "jat", "build", "--source", source, "--output", output,
    "--images-file", imagesList,
    "--hauler-manifest", manifest,
    "--chunk-size", "500M",
    "--json",
  ]);
  assert.equal(buildCall.args.includes("--exclude-extras"), false);
  assert.equal(buildCall.args.includes("--all-images"), false);
  assert.equal(inputBoxCalls[0].validateInput("500M"), undefined);
  assert.match(String(inputBoxCalls[0].validateInput("1Mi")), /positive byte count/);
  assert.deepEqual(extras.errorCalls, []);
});

test("Pack Folder into JAT slim confirmation excludes referrer extras", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-jat-build-slim-test-"));
  const source = path.join(root, "demo-room");
  fs.mkdirSync(source);
  const output = path.join(root, "demo-room.haul.tar.zst");
  const imagesList = path.join(source, "images.txt");
  const { vscode, statusItem, infoCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => ({
    stdout: JSON.stringify({ ok: true, payload_path: output, payload_size: 4096, sha256: "c".repeat(64) }),
  }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  const extras = withWindowExtras(vscode);
  extras.saveDialogResponses.push({ fsPath: output });
  vscode.openDialogResponses.push([{ fsPath: source }], [{ fsPath: imagesList }]);
  vscode.quickPickResponses.push(
    { label: "Workspace only", allImages: false },
    [{ id: "imagesFile" }, { id: "slim" }],
  );
  vscode.warningResponses.push("Use slim build");

  assert.equal(await extension.__test__.jatBuild(), "built");

  const buildCall = spawnHarness.calls.at(-1);
  assert.deepEqual(buildCall.args.slice(0, 8), [
    "jat", "build", "--source", source, "--output", output,
    "--images-file", imagesList,
  ]);
  assert.equal(buildCall.args.includes("--exclude-extras"), true);
  assert.match(infoCalls[0][0], new RegExp(output.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
});

test("Pack Folder into JAT Esc on advanced inputs keeps the simple one-click pack", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-jat-build-simple-test-"));
  const source = path.join(root, "demo-room");
  fs.mkdirSync(source);
  const output = path.join(root, "demo-room.haul.tar.zst");
  const { vscode, statusItem, quickPickCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => ({
    stdout: JSON.stringify({ ok: true, payload_path: output, payload_size: 4096, sha256: "c".repeat(64) }),
  }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  const extras = withWindowExtras(vscode);
  extras.saveDialogResponses.push({ fsPath: output });
  vscode.openDialogResponses.push([{ fsPath: source }]);
  vscode.quickPickResponses.push({ label: "Workspace only", allImages: false }, undefined);

  assert.equal(await extension.__test__.jatBuild(), "built");

  assert.equal(quickPickCalls.length, 2);
  assert.deepEqual(spawnHarness.calls.at(-1).args, [
    "jat", "build", "--source", source, "--output", output, "--json",
  ]);
});

test("Inspect JAT renders the inventory QuickPick and copies the selected reference", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-jat-inspect-test-"));
  const haul = path.join(root, "capsule.haul.tar.zst");
  const inventory = demoInventory();
  const { vscode, statusItem, quickPickCalls, infoCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => ({
    stdout: JSON.stringify({
      ok: true,
      inventory,
      anchors: { images: true, files: true, charts: false },
    }),
  }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  const clipboardWrites = withClipboardRecorder(vscode);
  vscode.openDialogResponses.push([{ fsPath: haul }]);
  vscode.quickPickResponses.push({ entry: inventory[0] });
  vscode.infoResponses.push("Copy Stored Reference");

  assert.equal(await extension.__test__.jatInspect(), "inspected");

  const inspectCall = spawnHarness.calls[0];
  assert.deepEqual(inspectCall.args.slice(0, 4), ["jat", "inspect", "--haul", haul]);
  assert.equal(inspectCall.args.at(-1), "--json");
  const pick = quickPickCalls.at(-1);
  assert.deepEqual(pick.items.map((item) => item.label), [
    "$(package) app:1.0",
    "$(file) app-settings",
  ]);
  assert.deepEqual(pick.items.map((item) => item.description), [
    "image · linux/amd64 · 1.0 MB",
    "files",
  ]);
  assert.match(pick.options.title, /2 references/);
  assert.match(pick.options.placeHolder, /JAT anchors: images, files/);
  assert.match(infoCalls[0][0], /registry\.example\.test:5000\/demo\/app:1\.0/);
  assert.deepEqual(infoCalls[0].slice(1), ["Copy Stored Reference", "Extract…"]);
  assert.deepEqual(clipboardWrites, ["registry.example.test:5000/demo/app:1.0"]);
  assert.equal(infoCalls.at(-1)[0], "Copied registry.example.test:5000/demo/app:1.0.");
});

test("Inspect JAT surfaces controller failures to the caller", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-jat-inspect-error-test-"));
  const haul = path.join(root, "capsule.haul.tar.zst");
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => ({
    stdout: JSON.stringify({ ok: false, error: "boom" }),
  }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  vscode.openDialogResponses.push([{ fsPath: haul }]);

  await assert.rejects(extension.__test__.jatInspect(), (error) => {
    assert.equal(error.message, "boom");
    assert.deepEqual(error.result, { ok: false, error: "boom" });
    return true;
  });
  assert.deepEqual(spawnHarness.calls[0].args.slice(0, 4), ["jat", "inspect", "--haul", haul]);
});

test("Extract from JAT inspects once and extracts the chosen reference", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-jat-extract-test-"));
  const haul = path.join(root, "capsule.haul.tar.zst");
  const parent = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-jat-extract-parent-"));
  const inventory = demoInventory();
  const destination = path.join(parent, "demo-extract");
  const { vscode, statusItem, inputBoxCalls, infoCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "jat" && args[1] === "inspect") {
      return { stdout: JSON.stringify({ ok: true, inventory }) };
    }
    return {
      stdout: JSON.stringify({
        ok: true,
        payload_path: path.join(destination, "app"),
        payload_size: 2048,
        sha256: "b".repeat(64),
      }),
    };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  vscode.openDialogResponses.push([{ fsPath: haul }], [{ fsPath: parent }]);
  vscode.quickPickResponses.push({ entry: inventory[0] });
  vscode.inputBoxResponses.push("demo-extract");

  assert.equal(await extension.__test__.jatExtract(), "extracted");
  assert.equal(inputBoxCalls.at(-1).value, "extract-app-1-0");
  assert.equal(fs.existsSync(destination), false);

  assert.equal(spawnHarness.calls.length, 2);
  assert.deepEqual(spawnHarness.calls[0].args.slice(0, 4), ["jat", "inspect", "--haul", haul]);
  assert.deepEqual(spawnHarness.calls[1].args, [
    "jat", "extract", "--haul", haul,
    "--reference", "registry.example.test:5000/demo/app:1.0",
    "--destination", destination,
    "--json",
  ]);
  assert.match(infoCalls[0][0], /Extracted registry\.example\.test:5000\/demo\/app:1\.0 to/);
  assert.match(infoCalls[0][0], new RegExp(path.join(destination, "app").replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
});

test("Extract from JAT with a preselected reference skips the inspect spawn", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-jat-extract-preselected-test-"));
  const haul = path.join(root, "capsule.haul.tar.zst");
  const parent = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-jat-extract-preselected-parent-"));
  const reference = "registry.example.test:5000/demo/app:1.0";
  const destination = path.join(parent, "demo-extract");
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => ({ stdout: JSON.stringify({ ok: true }) }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  vscode.openDialogResponses.push([{ fsPath: parent }]);
  vscode.inputBoxResponses.push("demo-extract");

  assert.equal(await extension.__test__.jatExtract({ haul, reference }), "extracted");

  assert.equal(spawnHarness.calls.length, 1);
  assert.deepEqual(spawnHarness.calls[0].args, [
    "jat", "extract", "--haul", haul,
    "--reference", reference,
    "--destination", destination,
    "--json",
  ]);
});

test("Export Images writes the containerd archive and reports the payload receipt", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-jat-export-test-"));
  const haul = path.join(root, "capsule.haul.tar.zst");
  const output = path.join(root, "capsule-images.tar");
  const { vscode, statusItem, infoCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => ({
    stdout: JSON.stringify({
      ok: true,
      payloads: [{ path: output, size: 1048576, sha256: "a".repeat(64) }],
    }),
  }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  const extras = withWindowExtras(vscode);
  extras.saveDialogResponses.push({ fsPath: output });
  vscode.openDialogResponses.push([{ fsPath: haul }]);

  assert.equal(await extension.__test__.jatExport(), "exported");

  assert.deepEqual(spawnHarness.calls[0].args, [
    "jat", "export", "--haul", haul, "--output", output, "--json",
  ]);
  assert.match(infoCalls[0][0], /Exported containerd archive/);
  assert.ok(infoCalls[0][0].includes(output));
  assert.ok(infoCalls[0][0].includes("a".repeat(16)));
});

test("Copy / Seed pushes a haul to a credential-free registry target", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-jat-copy-registry-test-"));
  const haul = path.join(root, "capsule.haul.tar.zst");
  const target = "registry://registry.example.test:5000";
  const { vscode, statusItem, quickPickCalls, inputBoxCalls, infoCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => ({
    stdout: JSON.stringify({
      ok: true,
      transfer: { destination: target, transport: "registry" },
    }),
  }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  vscode.openDialogResponses.push([{ fsPath: haul }]);
  vscode.quickPickResponses.push({ label: "Registry", scheme: "registry://" });
  vscode.inputBoxResponses.push(target);

  assert.equal(await extension.__test__.jatCopy(), "copied");

  assert.deepEqual(spawnHarness.calls[0].args, [
    "jat", "copy", "--haul", haul, "--to", target, "--json",
  ]);
  assert.deepEqual(quickPickCalls.at(-1).items.map((item) => item.label), ["Registry", "Directory"]);
  assert.equal(inputBoxCalls[0].placeHolder, "registry://registry.example.test:5000");
  assert.equal(inputBoxCalls[0].validateInput(target), undefined);
  assert.match(String(inputBoxCalls[0].validateInput("registry://user:token@host")), /credentials/);
  assert.match(String(inputBoxCalls[0].validateInput("registry://host?x=1")), /credentials/);
  assert.match(infoCalls[0][0], /Seeded registry:\/\/registry\.example\.test:5000 \(registry\)/);
});

test("Copy / Seed projects a haul into a local directory target", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-jat-copy-dir-test-"));
  const haul = path.join(root, "capsule.haul.tar.zst");
  const seedDirectory = path.join(root, "seed");
  fs.mkdirSync(seedDirectory);
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => ({ stdout: JSON.stringify({ ok: true }) }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  vscode.openDialogResponses.push([{ fsPath: haul }], [{ fsPath: seedDirectory }]);
  vscode.quickPickResponses.push({ label: "Directory", scheme: "dir://" });

  assert.equal(await extension.__test__.jatCopy(), "copied");

  assert.deepEqual(spawnHarness.calls[0].args, [
    "jat", "copy", "--haul", haul, "--to", `dir://${seedDirectory}`, "--json",
  ]);
});

test("Serve JAT offers the four projection modes and launches the mode-specific terminal", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-jat-serve-test-"));
  const haul = path.join(root, "capsule.haul.tar.zst");
  const { vscode, statusItem, quickPickCalls, infoCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => { throw new Error("serve must not spawn a controller"); });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);

  assert.deepEqual(extension.__test__.JAT_SERVE_MODES.map((item) => item.label), [
    "Auto", "Files", "Registry", "Files + Registry",
  ]);
  assert.deepEqual(extension.__test__.JAT_SERVE_MODES.map((item) => item.mode), [
    "auto", "files", "registry", "both",
  ]);
  assert.deepEqual(extension.__test__.JAT_SERVE_MODES.map((item) => item.description), [
    "JAT chooses the projection. Files may be served on all network interfaces.",
    "Serve file downloads on all network interfaces",
    "OCI images and charts on localhost",
    "Serve files on all network interfaces and the registry on localhost",
  ]);

  vscode.openDialogResponses.push([{ fsPath: haul }]);
  vscode.quickPickResponses.push(extension.__test__.JAT_SERVE_MODES[1]);

  assert.equal(await extension.__test__.jatServe(), "started");
  assert.equal(quickPickCalls.at(-1).items, extension.__test__.JAT_SERVE_MODES);
  assert.match(infoCalls[0][0], /serving files at/);
  assert.deepEqual(spawnHarness.calls, []);

  const launch = extension.__test__.buildTerminalLaunch(
    { command: "/test/managed-rcc", args: (args) => [...args, "--json"] },
    ["jat", "serve", "--haul", haul, "--mode", "both"],
    { JOSH_ROOM_EXTENSION_MODE: "1" },
    "linux",
  );
  assert.match(launch.command, /--mode/);
  assert.match(launch.command, /both/);
  assert.match(launch.command, /'jat' 'serve' '--haul'/);
});

test("Auto serve reports the registry when JAT starts the registry projection", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-jat-auto-registry-test-"));
  const haul = path.join(root, "mixed.capsule.tar.zst");
  const { vscode, statusItem, infoCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => { throw new Error("serve must not spawn a controller"); });
  const extension = loadExtension(vscode, spawnHarness.spawn, {
    waitForServeStartup: async () => syntheticServeEndpoints("registry"),
    probeRegistry: async () => ({ repositories: ["demo/app"] }),
    waitForFileserver: async () => { throw new Error("fileserver must not win when the registry is up"); },
  });
  extension.__test__.setStatusItem(statusItem);

  vscode.openDialogResponses.push([{ fsPath: haul }]);
  vscode.quickPickResponses.push(extension.__test__.JAT_SERVE_MODES[0]);

  assert.equal(await extension.__test__.jatServe(), "started");
  assert.match(infoCalls[0][0], /Hauler registry is ready/);
});

test("Auto serve follows the fileserver when JAT resolves a files-only capsule", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-jat-auto-files-test-"));
  const haul = path.join(root, "files-only.capsule.tar.zst");
  const { vscode, statusItem, infoCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => { throw new Error("serve must not spawn a controller"); });
  const extension = loadExtension(vscode, spawnHarness.spawn, {
    // A files-only capsule never opens port 5000; the wait must not hang on it.
    waitForServeStartup: async () => syntheticServeEndpoints("files"),
  });
  extension.__test__.setStatusItem(statusItem);

  vscode.openDialogResponses.push([{ fsPath: haul }]);
  vscode.quickPickResponses.push(extension.__test__.JAT_SERVE_MODES[0]);

  assert.equal(await extension.__test__.jatServe(), "started");
  assert.match(infoCalls[0][0], /serving files at/);
  assert.match(infoCalls[0][0], /127\.0\.0\.1:41257/);
});

test("Auto serve fails when no JAT serve endpoint becomes ready", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-jat-auto-fail-test-"));
  const haul = path.join(root, "capsule.tar.zst");
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => { throw new Error("serve must not spawn a controller"); });
  const extension = loadExtension(vscode, spawnHarness.spawn, {
    waitForServeStartup: async () => { throw new Error("fileserver down"); },
  });
  extension.__test__.setStatusItem(statusItem);
  const extras = withWindowExtras(vscode);

  vscode.openDialogResponses.push([{ fsPath: haul }]);
  vscode.quickPickResponses.push(extension.__test__.JAT_SERVE_MODES[0]);

  assert.equal(await extension.__test__.jatServe(), "failed");
  assert.match(extras.errorCalls[0][0], /JAT serve failed to start/);
  assert.match(extras.errorCalls[0][0], /fileserver down/);
});

test("JAT serve failure redacts structured progress material from every error sink", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-jat-progress-failure-redaction-test-"));
  const haul = path.join(root, "capsule.tar.zst");
  const { vscode, statusItem, logLines, progressReports } = createVscodeMock(root);
  const identity = "AGE-SECRET-KEY-1Qserve-progress-private-material";
  const recipient = "age1qyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqs3290gq";
  const extras = withWindowExtras(vscode);
  vscode.window.createTerminal = ({ env }) => ({
    show() {},
    sendText() {
      fs.writeFileSync(env.JOSH_ROOM_PROGRESS_FILE, JSON.stringify({
        format_version: 1,
        stage: "encrypt",
        percent: 42,
        message: `Serving ${identity} for ${recipient}`,
      }) + "\n");
    },
    dispose() {},
  });
  const extension = loadExtension(vscode, () => { throw new Error("serve must not spawn a controller"); }, {
    waitForServeStartup: async () => {
      await new Promise((resolve) => setTimeout(resolve, 180));
      throw new Error("fileserver down");
    },
  });
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setOutputChannelForTests({ appendLine: (line) => logLines.push(line), info: (line) => logLines.push(line), warn: (line) => logLines.push(line), error: (line) => logLines.push(line), show() {} });

  vscode.openDialogResponses.push([{ fsPath: haul }]);
  vscode.quickPickResponses.push(extension.__test__.JAT_SERVE_MODES[0]);

  assert.equal(await extension.__test__.jatServe(), "failed");
  const sinks = [extras.errorCalls, statusItem, logLines, progressReports];
  assert.equal(sinks.some((sink) => JSON.stringify(sink).includes(identity)), false);
  assert.equal(sinks.some((sink) => JSON.stringify(sink).includes(recipient)), false);
  assert.equal(progressReports.some((report) => report.message === "Encrypting"), true);
  assert.match(JSON.stringify(logLines), /\[REDACTED AGE IDENTITY\]/);
});

test("cancelling a JAT operation kills the spawned controller child", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-jat-cancel-test-"));
  const haul = path.join(root, "capsule.haul.tar.zst");
  const { vscode, statusItem, progressCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => {
    setImmediate(() => progressCalls.at(-1).token.cancel());
    return { autoClose: false };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  vscode.openDialogResponses.push([{ fsPath: haul }]);

  await assert.rejects(extension.__test__.jatInspect(), /cancelled/);

  assert.deepEqual(spawnHarness.calls[0].args.slice(0, 4), ["jat", "inspect", "--haul", haul]);
  assert.equal(spawnHarness.calls[0].child.killed, "SIGTERM");
});

test("JAT chunk size validation accepts hauler byte counts with optional units", () => {
  const { vscode } = createVscodeMock(os.tmpdir());
  const extension = loadExtension(vscode, () => { throw new Error("spawn must not run"); });
  const accepts = extension.__test__.isHaulerChunkSize;
  for (const value of ["500M", "1G", "500MB", "1024", "512k", "2T", "2TB", " 500M "]) {
    assert.equal(accepts(value), true, value);
  }
  for (const value of ["1B", "1Mi", "-5", "abc", "", "0M", "1.5G", undefined]) {
    assert.equal(accepts(value), false, String(value));
  }
});

test("copy target validation rejects credentials, queries, fragments, and whitespace", () => {
  const { vscode } = createVscodeMock(os.tmpdir());
  const extension = loadExtension(vscode, () => { throw new Error("spawn must not run"); });
  const accepts = extension.__test__.isSafeCopyTarget;
  assert.equal(accepts("registry://registry.example.test:5000", "registry://"), true);
  assert.equal(accepts("registry://registry.example.test:5000/team/app", "registry://"), true);
  assert.equal(accepts("dir:///tmp/seed-room", "dir://"), true);
  assert.equal(accepts("registry://user:token@registry.example.test:5000", "registry://"), false);
  assert.equal(accepts("registry://registry.example.test:5000?ns=team", "registry://"), false);
  assert.equal(accepts("registry://registry.example.test:5000#frag", "registry://"), false);
  assert.equal(accepts("dir://C:/x y", "dir://"), false);
  assert.equal(accepts("registry://", "registry://"), false);
  assert.equal(accepts("https://registry.example.test:5000", "registry://"), false);
});

test("resultPayloads prefers controller payloads and falls back to receipts", () => {
  const { vscode } = createVscodeMock(os.tmpdir());
  const extension = loadExtension(vscode, () => { throw new Error("spawn must not run"); });
  const payloads = extension.__test__.resultPayloads;
  const preferred = [{ path: "chunk-000.tar.zst", size: 1, sha256: "a".repeat(64) }];
  assert.equal(payloads({ payloads: preferred, payload_path: "fallback" }, "fallback"), preferred);
  assert.deepEqual(payloads({ payload_path: "out.tar.zst", payload_size: 2048, sha256: "b".repeat(64) }, "fallback"), [
    { path: "out.tar.zst", size: 2048, sha256: "b".repeat(64) },
  ]);
  assert.deepEqual(payloads({}, "destination"), [{ path: "destination" }]);
  assert.deepEqual(payloads({}), []);
  assert.deepEqual(payloads(undefined, undefined), []);
});

test("inventory quick pick items skip reference-less entries and compose descriptions", () => {
  const { vscode } = createVscodeMock(os.tmpdir());
  const extension = loadExtension(vscode, () => { throw new Error("spawn must not run"); });
  const items = extension.__test__.inventoryQuickPickItems;
  const entry = {
    reference: "registry.example.test:5000/demo/app:1.0",
    type: "image",
    platform: "linux/amd64",
    size: 1048576,
  };
  const mapped = items([entry, {}, { reference: "" }, { reference: 42 }, null]);
  assert.equal(mapped.length, 1);
  assert.equal(mapped[0].label, "$(package) app:1.0");
  assert.equal(mapped[0].description, "image · linux/amd64 · 1.0 MB");
  assert.equal(mapped[0].entry, entry);
  assert.deepEqual(items(undefined), []);
  assert.deepEqual(items("not-a-list"), []);
});

test("MinIO encryption initialization is native and never opens Cloudflare", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-native-encryption-test-"));
  const { vscode, statusItem, openExternalCalls } = createVscodeMock(root);
  const recovery = path.join(root, "recovery.identity");
  fs.writeFileSync(recovery, "AGE-SECRET-KEY-recovery\n", { mode: 0o600 });
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "encryption" && args[1] === "initialize") {
      return { stdout: JSON.stringify({
        ok: true, state: "ready", encryption_domain_id: "domain-a", key_generation: 1,
        encryption_material: "AGE-SECRET-KEY-operational\n",
      }) };
    }
    throw new Error(`unexpected command: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  const values = new Map();
  extension.__test__.setExtensionContextForTests({ secrets: {
    get: async (key) => values.get(key),
    store: async (key, value) => values.set(key, value),
  } });
  vscode.quickPickResponses.push({ label: "Import Existing Recovery Key", action: "import" });
  vscode.openDialogResponses.push([{ fsPath: recovery }]);

  assert.equal(await extension.__test__.connectEncryption({
    dimension: { id: "backup", provider: "minio" },
  }), "initialized");
  assert.deepEqual(openExternalCalls, []);
  const initializeArgs = spawnHarness.calls[0].args;
  assert.deepEqual(initializeArgs.slice(0, 6), [
    "encryption", "initialize", "--dimension", "backup", "--recovery-handoff", recovery,
  ]);
  assert.ok(initializeArgs.includes("--material-handoff"));
  assert.equal(initializeArgs.at(-1), "--json");
  assert.equal(fs.existsSync(recovery), true);
});

test("new MinIO encryption backs up a created recovery identity before initialization", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-recovery-create-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const extras = withWindowExtras(vscode);
  const values = new Map();
  const backup = path.join(path.dirname(root), `josh-room-recovery-${process.pid}-${Date.now()}.identity`);
  const generated = "AGE-SECRET-KEY-generated\n";
  const calls = [];
  const spawnHarness = createSpawnHarness(({ args }) => {
    calls.push(args);
    if (args[0] === "encryption" && args[1] === "recovery" && args[2] === "generate") {
      const output = args[args.indexOf("--output") + 1];
      fs.writeFileSync(output, generated, { mode: 0o600 });
      return { stdout: JSON.stringify({ ok: true, state: "generated" }) };
    }
    if (args[0] === "encryption" && args[1] === "initialize") {
      return { stdout: JSON.stringify({ ok: true, state: "ready", encryption_domain_id: "domain-a", key_generation: 1 }) };
    }
    throw new Error(`unexpected command: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setExtensionContextForTests({ secrets: {
    get: async (key) => values.get(key),
    store: async (key, value) => values.set(key, value),
  } });
  vscode.quickPickResponses.push({ label: "Create Recovery Key", action: "create" });
  extras.saveDialogResponses.push({ fsPath: backup });
  vscode.infoResponses.push("Continue");

  assert.equal(await extension.__test__.connectEncryption({ dimension: { id: "backup", provider: "minio" } }), "initialized");
  assert.equal(calls[0][0], "encryption");
  assert.deepEqual(calls[0].slice(0, 4), ["encryption", "recovery", "generate", "--output"]);
  assert.equal(calls[1][0], "encryption");
  assert.equal(calls[1][1], "initialize");
  assert.equal(fs.readFileSync(backup, "utf8"), generated);
  assert.equal(values.get(extension.__test__.installationRecoverySecretKey()), generated);
  assert.equal(values.get(extension.__test__.recoverySecretKey("domain-a")), generated);
});

test("MinIO initialization hands operational material to SecretStorage and cleans the handoff", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-operational-handoff-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const recovery = path.join(root, "recovery.identity");
  fs.writeFileSync(recovery, "AGE-SECRET-KEY-recovery\n", { mode: 0o600 });
  const values = new Map();
  let operationalHandoff;
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "encryption" && args[1] === "initialize") {
      const index = args.indexOf("--material-handoff");
      assert.ok(index >= 0);
      operationalHandoff = args[index + 1];
      fs.writeFileSync(operationalHandoff, "AGE-SECRET-KEY-operational\n", { mode: 0o600 });
      return { stdout: JSON.stringify({ ok: true, state: "ready", encryption_domain_id: "domain-a", key_generation: 1 }) };
    }
    throw new Error(`unexpected command: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setExtensionContextForTests({ secrets: {
    get: async (key) => values.get(key),
    store: async (key, value) => values.set(key, value),
  } });

  assert.equal(await extension.__test__.connectEncryption({
    dimension: { id: "backup", provider: "minio" },
  }, { recoveryHandoff: recovery }), "initialized");
  assert.equal(JSON.parse(values.get(extension.__test__.encryptionSecretKey("domain-a", 1))).identity, "AGE-SECRET-KEY-operational\n");
  assert.equal(fs.existsSync(operationalHandoff), false);
});

for (const [kind, provider, cached, loaded] of [
  ["child", "minio", true, false], ["child", "s3", false, false], ["catalog", "minio", false, false],
  ["catalog", "r2", false, false], ["child", "minio", true, true], ["catalog", "s3", false, true],
  ["child", "minio", true, "disconnected"], ["child", "s3", true, "stale"],
]) {
  const state = loaded === true ? "loaded" : loaded || "cold";
  test(`bound ${kind} Save uses the selected ${provider} Dimension with ${state} metadata`, async (t) => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-bound-save-"));
    t.after(() => fs.rmSync(root, { recursive: true, force: true }));
    writeStatMarker(root);
    const file = path.join(root, ".josh-room.json");
    const marker = { ...JSON.parse(fs.readFileSync(file)), format_version: 4, composition_namespace: "1".repeat(32) };
    fs.writeFileSync(file, JSON.stringify(marker));
    if (kind === "child") fs.writeFileSync(path.join(root, ".josh-room-split.json"), "{}");
    const { vscode, statusItem } = createVscodeMock(root);
    vscode.window.showQuickPick = async items => items[0];
    vscode.window.showWarningMessage = async (_message, _options, action) => action;
    const calls = [], handoffs = [];
    const plan = kind === "child" ? "plan-child-save" : "plan-whole-catalog-save";
    const save = kind === "child" ? "save-child" : "save-whole-catalog";
    const approval = "f".repeat(64);
    let pending;
    const harness = createSpawnHarness(({ args, options }) => {
      calls.push(args[1]);
      assert.equal(args[args.indexOf("--dimension") + 1], "backup");
      assert.equal(options.cwd, path.join(__dirname, "runtime", "controller"));
      const response = body => ({ stdout: JSON.stringify({ ok: true, ...body }) });
      if (args[0] === "encryption") {
        return response({ dimension_id: "backup", provider, ...(provider === "r2" ? { state: "legacy-cloudflare" }
          : { state: "ready", encryption_domain_id: "domain-a", key_generation: 7 }) });
      }
      const handoff = options.env.JOSH_ROOM_ENCRYPTION_MATERIAL;
      assert.equal(Boolean(handoff), cached);
      if (handoff) handoffs.push(handoff);
      if (args[1] === plan) return response({ changed: true, approval_sha256: approval, snapshot_id: "jat-2",
        request: { plan: { capture_mode: "full-repository" } } });
      assert.equal(args[1], save);
      assert.equal(args[args.indexOf("--approve") + 1], approval);
      assert.equal(pending.operationId, args[args.indexOf("--operation-id") + 1]);
      return response({ status: "saved", marker_verified: true, snapshot_id: "jat-2" });
    });
    const extension = loadExtension(vscode, harness.spawn);
    extension.__test__.setStatusItem(statusItem);
    extension.__test__.setExtensionContextForTests({
      subscriptions: [], workspaceState: { get: () => pending, update: async (_, value) => { pending = value; } },
      secrets: { get: async key => cached && key === extension.__test__.encryptionSecretKey("domain-a", 7)
        ? JSON.stringify({ identity: "synthetic-only" }) : undefined },
    });
    if (loaded) {
      const tree = new extension.__test__.HierarchyRoomsProvider();
      await tree.setCatalog({ dimensions: [{ id: "unused", provider: "r2", connection_state: "disconnected" },
        { id: "backup", provider, catalog_complete: true, encryption_state: "ready",
          connection_state: loaded === "disconnected" ? "disconnected" : "connected",
          encryption_domain_id: loaded === "stale" ? "other-domain" : "domain-a", key_generation: 7, rooms: [] }] });
    }
    assert.equal((await extension.__test__.saveRoom({ current: true })).status, "saved");
    assert.deepEqual(calls, loaded === true ? [plan, save] : ["status", plan, save]);
    assert.equal(pending, undefined);
    assert.equal(new Set(handoffs).size, cached ? 2 : 0);
    assert.ok(handoffs.every(name => !fs.existsSync(name)));
  });
}

test("bound Save rejects mismatched status before reading a cached identity or planning", async (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-save-domain-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  writeStatMarker(root);
  const file = path.join(root, ".josh-room.json");
  fs.writeFileSync(file, JSON.stringify({ ...JSON.parse(fs.readFileSync(file)),
    format_version: 4, composition_namespace: "1".repeat(32) }));
  const { vscode } = createVscodeMock(root);
  const statuses = [{ dimension_id: "other" }, { encryption_domain_id: "other" }, { key_generation: 0 },
    { provider: "unknown" }, { state: "uninitialized" }];
  const harness = createSpawnHarness(({ args }) => {
    assert.deepEqual(args.slice(0, 4), ["encryption", "status", "--dimension", "backup"]);
    return { stdout: JSON.stringify({ ok: true, provider: "minio", dimension_id: "backup",
      state: "ready", encryption_domain_id: "domain-a", key_generation: 1, ...statuses.shift() }) };
  });
  const extension = loadExtension(vscode, harness.spawn);
  extension.__test__.setExtensionContextForTests({
    workspaceState: { get: () => undefined, update: () => assert.fail("unexpected ticket") },
    secrets: { get: async key => { assert.equal(key, "josh-room.credentials.v1"); } },
  });
  for (let n = statuses.length; n; n--) {
    await assert.rejects(extension.__test__.saveRoom({ current: true }), /Dimension/);
  }
  assert.deepEqual(statuses, []);
});

test("selected encryption material uses a private bounded handoff and cleans up on every exit", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-encryption-handoff-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const values = new Map([[
    "josh-room.encryption.v1:domain-a:7",
    JSON.stringify({ identity: "AGE-SECRET-KEY-operational\n", recipient: "age1operational" }),
  ]]);
  const storageChanges = new vscode.EventEmitter();
  const secrets = {
    get: async (key) => values.get(key),
    store: async (key, value) => values.set(key, value),
    onDidChange: storageChanges.event,
  };
  const observations = [];
  const spawnHarness = createSpawnHarness(({ args, options }) => {
    const handoff = options.env.JOSH_ROOM_ENCRYPTION_MATERIAL;
    observations.push({ args, handoff, mode: fs.statSync(handoff).mode & 0o777, value: fs.readFileSync(handoff, "utf8") });
    return { stdout: JSON.stringify({ ok: true }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setExtensionContextForTests({ secrets });
  const dimension = { id: "backup", provider: "minio", encryption_domain_id: "domain-a", key_generation: 7 };

  await extension.__test__.runSelectedEncryption(["projects", "list"], root, dimension);
  assert.equal(observations.length, 1);
  assert.equal(observations[0].mode, 0o600);
  assert.equal(observations[0].value, "AGE-SECRET-KEY-operational\n");
  assert.equal(fs.existsSync(observations[0].handoff), false);
  assert.equal(process.env.JOSH_ROOM_ENCRYPTION_MATERIAL, undefined);
});

test("Windows handoff fails before material or controller execution without native ACL authority", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-native-acl-denial-"));
  const platform = Object.getOwnPropertyDescriptor(process, "platform");
  const previousTemp = process.env.TMPDIR;
  const previousSystem = process.env.SystemRoot;
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => assert.fail("controller must not receive unsafe material"));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setExtensionContextForTests({ secrets: { get: async () => undefined } });
  try {
    process.env.TMPDIR = root;
    delete process.env.SystemRoot;
    Object.defineProperty(process, "platform", { value: "win32", configurable: true });
    await assert.rejects(extension.__test__.runSelectedEncryption(["projects", "list"], root,
      { id: "synthetic", provider: "minio" }, { encryptionMaterial: { identity: "synthetic-private-material" } }), /ACL helper unavailable/);
    assert.deepEqual(fs.readdirSync(root), []);
  } finally {
    Object.defineProperty(process, "platform", platform);
    if (previousTemp === undefined) delete process.env.TMPDIR; else process.env.TMPDIR = previousTemp;
    if (previousSystem === undefined) delete process.env.SystemRoot; else process.env.SystemRoot = previousSystem;
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test("selected encryption handoff is removed after failure, cancellation, and timeout", async (t) => {
  // A real spawned child keeps Node alive while the unref'ed timeout runs.
  const childHandle = setInterval(() => {}, 1000);
  t.after(() => clearInterval(childHandle));
  const cases = [
    { name: "failure", response: { stdout: JSON.stringify({ ok: false, error: "synthetic failure" }), code: 2 } },
    { name: "cancellation", response: { autoClose: false }, cancel: true },
    { name: "timeout", response: { autoClose: false }, timeoutMs: 1 },
  ];
  for (const scenario of cases) {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), `josh-room-handoff-${scenario.name}-`));
    const { vscode, statusItem, progressCalls } = createVscodeMock(root);
    const observed = [];
    const spawnHarness = createSpawnHarness(({ options }) => {
      const handoff = options.env.JOSH_ROOM_ENCRYPTION_MATERIAL;
      observed.push(handoff);
      return scenario.response;
    });
    const extension = loadExtension(vscode, spawnHarness.spawn);
    extension.__test__.setStatusItem(statusItem);
    const operation = extension.__test__.runOperation("Reading encrypted Room…", ["projects", "list"], root, {
      encryptionMaterial: { identity: "AGE-SECRET-KEY-operational\n" },
      ...(scenario.timeoutMs ? { timeoutMs: scenario.timeoutMs } : {}),
    });
    if (scenario.cancel) {
      await new Promise((resolve) => setImmediate(resolve));
      progressCalls.at(-1).token.cancel();
    }
    await assert.rejects(operation);
    assert.equal(observed.length, 1);
    assert.equal(fs.existsSync(observed[0]), false, scenario.name);
  }
});

test("Workspace Trust blocks executable, recovery, and workspace-reading actions", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-untrusted-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  vscode.workspace.isTrusted = false;
  const spawnHarness = createSpawnHarness(() => ({ stdout: JSON.stringify({ ok: true }) }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  const actions = [
    () => extension.__test__.saveRoom(),
    () => extension.__test__.enterRoom({ id: "room", dimension: { id: "backup", provider: "minio" } }),
    () => extension.__test__.serveRoom({ id: "room", dimension: { id: "backup", provider: "minio" } }),
    () => extension.__test__.linkRoom(),
    () => extension.__test__.repairRoom(),
    () => extension.__test__.checkWorkspace(),
    () => extension.__test__.exportRecovery({ id: "backup", provider: "minio" }),
  ];
  for (const action of actions) await assert.rejects(action, /Workspace Trust/);
  assert.equal(spawnHarness.calls.length, 0);
});

test("activation and refresh register native encryption actions without implicit storage or auth reads", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-lazy-activation-test-"));
  const { vscode, statusItem, commandCallbacks } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => {
    throw new Error("activation must not invoke the controller");
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setRuntimeReadinessForTests(new Promise(() => {}));
  extension.activate({ extensionPath: root, globalStorageUri: { fsPath: root }, subscriptions: [], secrets: { get: async () => undefined } });
  assert.equal(spawnHarness.calls.length, 0);
  for (const command of ["joshRoom.initializeEncryption", "joshRoom.migrateEncryption", "joshRoom.resumeEncryption", "joshRoom.exportRecovery", "joshRoom.importRecovery"]) {
    assert.equal(typeof commandCallbacks.get(command), "function", command);
  }
});

test("SecretStorage changes invalidate the native Dimension tree", () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-secret-invalidation-test-"));
  const { vscode, statusItem, treeViewCalls } = createVscodeMock(root);
  const storageChanges = new vscode.EventEmitter();
  const extension = loadExtension(vscode, () => { throw new Error("storage must not be read"); });
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setRuntimeReadinessForTests(new Promise(() => {}));
  extension.activate({
    extensionPath: root,
    globalStorageUri: { fsPath: root },
    subscriptions: [],
    secrets: { get: async () => undefined, onDidChange: storageChanges.event },
  });
  const provider = treeViewCalls.find((view) => view.id === "joshRoom.rooms").options.treeDataProvider;
  provider.roots = [{ kind: "dimension", id: "backup" }];
  storageChanges.fire({ key: "josh-room.encryption.v1:domain-a:7" });
  assert.equal(provider.roots, undefined);
});

test("legacy migration retrieves the broker-managed source without R2 routing or manual export", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-legacy-broker-"));
  const { vscode, statusItem, quickPickResponses, quickPickCalls, openDialogCalls, openExternalCalls, warningCalls, logLines } = createVscodeMock(root);
  const calls = [];
  let sourceHandoff;
  const spawnHarness = createSpawnHarness(({ args }) => {
    calls.push(args);
    if (args[0] === "encryption" && args[1] === "status") return { stdout: JSON.stringify({ ok: true, state: "legacy" }) };
    if (args[0] === "auth" && args[1] === "start") return { stdout: JSON.stringify({ ok: true, purpose: "encryption", session_id: "synthetic-legacy-session", authorization_url: "https://broker.example.invalid/authorize" }) };
    if (args[0] === "auth" && args[1] === "wait") {
      sourceHandoff = args[args.indexOf("--legacy-source-handoff") + 1];
      fs.writeFileSync(sourceHandoff, "AGE-SECRET-KEY-synthetic-broker-source\n", { mode: 0o600, flag: "wx" });
      return { stdout: JSON.stringify({ ok: true, status: "authorized", purpose: "encryption" }) };
    }
    if (args[0] === "encryption" && args[1] === "migrate") return { stdout: JSON.stringify({ ok: true, status: "planned", read_only: true, requires_confirmation: true, source_catalog_etag: "synthetic-broker-preview-v1" }) };
    throw new Error("unexpected synthetic broker operation");
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setOutputChannelForTests({ info: (line) => logLines.push(line), error: (line) => logLines.push(line), warn: (line) => logLines.push(line), show() {} });
  extension.__test__.setExtensionContextForTests({ secrets: {
    get: async (key) => key === "josh-room.recovery.v1" ? "AGE-SECRET-KEY-synthetic-destination-recovery\n" : undefined,
    store: async () => { throw new Error("cancelled preview must not persist a source identity"); },
  } });
  quickPickResponses.push({ source: "broker" });
  assert.equal(await extension.__test__.migrateEncryption({ id: "selected-minio", provider: "minio" }), "cancelled");
  assert.ok(calls.some((args) => args[0] === "auth" && args[1] === "wait"));
  assert.ok(quickPickCalls[0].items.some((item) => item.source === "file"));
  assert.equal(openExternalCalls.length, 1);
  assert.equal(openDialogCalls.length, 0);
  for (const args of calls.filter((args) => args[0] === "auth")) {
    assert.equal(args[args.indexOf("--purpose") + 1], "encryption");
    assert.equal(args.includes("--dimension"), false);
  }
  const plan = calls.find((args) => args[0] === "encryption" && args[1] === "migrate");
  assert.equal(plan[plan.indexOf("--dimension") + 1], "selected-minio");
  assert.equal(plan[plan.indexOf("--source-identity") + 1], sourceHandoff);
  assert.notEqual(plan[plan.indexOf("--recovery-handoff") + 1], sourceHandoff);
  assert.equal(fs.existsSync(sourceHandoff), false);
  assert.equal(fs.existsSync(plan[plan.indexOf("--recovery-handoff") + 1]), false);
  assert.equal(warningCalls.length, 1);
  assert.equal(calls.some((args) => args[0] === "encryption" && args[1] === "resume"), false);
  assert.doesNotMatch(logLines.join("\n"), /AGE-SECRET-KEY|josh-room-legacy-source-/);
});

for (const consent of [false, true]) {
  test(`pre-purpose legacy broker requires explicit R2-source consent: ${consent}`, async () => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-pre-purpose-broker-"));
    const { vscode, statusItem, quickPickResponses, openDialogCalls, openExternalCalls, warningCalls } = createVscodeMock(root);
    let starts = 0;
    let handoff;
    const spawnHarness = createSpawnHarness(({ args }) => {
      if (args[0] === "encryption" && args[1] === "status") return { stdout: JSON.stringify({ ok: true, state: "legacy", encryption_domain_id: "synthetic-domain" }) };
      if (args[0] === "auth" && args[1] === "start") {
        starts += 1;
        return { stdout: JSON.stringify({ ok: true, session_id: `synthetic-${starts}`,
          authorization_url: `https://dash.cloudflare.com/oauth2/auth?scope=workers-r2.read+workers-r2.write&state=synthetic-${starts}` }) };
      }
      if (args[0] === "auth" && args[1] === "cancel") return { stdout: JSON.stringify({ ok: true, status: "canceled" }) };
      if (args[0] === "auth" && args[1] === "wait") {
        handoff = args[args.indexOf("--legacy-source-handoff") + 1];
        fs.writeFileSync(handoff, "AGE-SECRET-KEY-synthetic-broker-source\n", { mode: 0o600, flag: "wx" });
        return { stdout: JSON.stringify({ ok: true, status: "authorized", purpose: "r2" }) };
      }
      if (args[0] === "encryption" && args[1] === "migrate") return { stdout: JSON.stringify({ ok: true,
        status: "planned", read_only: true, requires_confirmation: true, source_catalog_etag: "synthetic-preview" }) };
      throw new Error("Unexpected legacy broker operation");
    });
    const extension = loadExtension(vscode, spawnHarness.spawn);
    extension.__test__.setStatusItem(statusItem);
    quickPickResponses.push({ source: "broker" });
    if (consent) vscode.warningResponses.push("Authorize Legacy Broker");
    assert.equal(await extension.__test__.migrateEncryption({ id: "selected-minio", provider: "minio" }), "cancelled");
    assert.match(warningCalls[0][0], /R2 read\/write/);
    assert.equal(warningCalls[0][1].modal, true);
    const authCalls = spawnHarness.calls.filter((call) => call.args[0] === "auth");
    assert.ok(authCalls.every((call) => !call.args.includes("--dimension")));
    assert.ok(authCalls.filter((call) => call.args[1] === "cancel").every((call) => call.args.includes("--preserve-runtime-session")));
    assert.equal(openDialogCalls.length, 0);
    if (consent) {
      assert.equal(starts, 2);
      const wait = authCalls.find((call) => call.args[1] === "wait").args;
      assert.equal(wait[wait.indexOf("--purpose") + 1], "r2");
      assert.ok(wait.includes("--legacy-r2-source"));
      assert.equal(openExternalCalls.length, 1);
      assert.equal(fs.existsSync(handoff), false);
      assert.equal(warningCalls.length, 2);
      const plan = spawnHarness.calls.find((call) => call.args[0] === "encryption" && call.args[1] === "migrate").args;
      assert.equal(plan[plan.indexOf("--dimension") + 1], "selected-minio");
    } else {
      assert.equal(starts, 1);
      assert.equal(openExternalCalls.length, 0);
      assert.equal(authCalls.some((call) => call.args[1] === "wait"), false);
    }
  });
}

for (const outcome of ["unsupported", "invalid-metadata", "denied", "cancelled"]) {
  test(`legacy broker ${outcome} flow never plans and preserves existing R2 session`, async () => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-legacy-broker-exit-"));
    const { vscode, statusItem, quickPickResponses, openDialogCalls, openExternalCalls } = createVscodeMock(root);
    let sourceHandoff;
    const spawnHarness = createSpawnHarness(({ args }) => {
      if (args[0] === "encryption" && args[1] === "status") return { stdout: JSON.stringify({ ok: true, state: "legacy", encryption_domain_id: "synthetic-domain" }) };
      if (args[0] === "auth" && args[1] === "start") return { stdout: JSON.stringify({ ok: true,
        purpose: outcome === "invalid-metadata" ? undefined : outcome === "unsupported" ? "r2" : "encryption",
        ...(outcome === "invalid-metadata" ? { invalid_metadata: true } : {}),
        session_id: "synthetic-legacy-session", authorization_url: "https://broker.example.invalid/authorize?scope=workers-r2.read+workers-r2.write" }) };
      if (args[0] === "auth" && args[1] === "wait") {
        sourceHandoff = args[args.indexOf("--legacy-source-handoff") + 1];
        return { stdout: JSON.stringify({ ok: true, status: "denied" }) };
      }
      if (args[0] === "auth" && args[1] === "cancel") return { stdout: JSON.stringify({ ok: true, status: "canceled" }) };
      throw new Error("unexpected synthetic broker operation");
    });
    if (outcome === "cancelled") vscode.env.openExternal = async () => { throw Object.assign(new Error("cancelled"), { code: "ABORT_ERR" }); };
    const extension = loadExtension(vscode, spawnHarness.spawn);
    extension.__test__.setStatusItem(statusItem);
    quickPickResponses.push({ source: "broker" });
    const operation = extension.__test__.migrateEncryption({ id: "selected-minio", provider: "minio" });
    if (outcome === "cancelled") assert.equal(await operation, "cancelled");
    else await assert.rejects(operation, outcome === "invalid-metadata" ? /invalid protocol metadata/ : outcome === "unsupported" ? /encryption-only/ : /denied/);
    const cancel = spawnHarness.calls.find((call) => call.args[0] === "auth" && call.args[1] === "cancel");
    assert.ok(cancel);
    assert.ok(cancel.args.includes("--preserve-runtime-session"));
    assert.equal(spawnHarness.calls.some((call) => call.args[0] === "encryption" && call.args[1] !== "status"), false);
    assert.equal(openDialogCalls.length, 0);
    if (["unsupported", "invalid-metadata"].includes(outcome)) assert.equal(openExternalCalls.length, 0);
    if (sourceHandoff) assert.equal(fs.existsSync(path.dirname(sourceHandoff)), false);
  });
}

test("migration uses one modal plan confirmation, native progress, and output logs", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-migration-ux-test-"));
  const { vscode, statusItem, warningCalls, progressCalls, logLines, openDialogResponses } = createVscodeMock(root);
  const extras = withWindowExtras(vscode);
  const values = new Map([[
    "josh-room.encryption.v1:domain-a:7",
    JSON.stringify({ identity: "AGE-SECRET-KEY-operational\n" }),
  ]]);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "encryption" && args[1] === "status") return { stdout: JSON.stringify({ ok: true, state: "ready", encryption_domain_id: "domain-a", key_generation: 7 }) };
    if (args[0] === "encryption" && args[1] === "migrate") return { stdout: JSON.stringify(args.includes("--source-identity")
      ? { ok: true, status: "planned", read_only: true, requires_confirmation: true, source_catalog_etag: "synthetic-preview-v1", mappings: 2 }
      : { ok: false, error_code: "legacy-source-identity-required", error: "Old source identity required" }) };
    if (args[0] === "encryption" && args[1] === "resume") return { stdout: JSON.stringify({ ok: true, status: "committed" }) };
    throw new Error(`unexpected command: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setOutputChannelForTests({ appendLine: (line) => logLines.push(line), info: (line) => logLines.push(line), warn() {}, error() {}, show() {} });
  extension.__test__.setExtensionContextForTests({ secrets: {
    get: async (key) => values.get(key),
    store: async (key, value) => values.set(key, value),
  } });
  vscode.warningResponses.push("Migrate");
  const source = path.join(root, "synthetic-source.identity");
  fs.writeFileSync(source, "AGE-SECRET-KEY-synthetic-source\n", { mode: 0o600 });
  openDialogResponses.push([{ fsPath: source }]);
  vscode.quickPickResponses.push({ source: "file" });
  assert.equal(await extension.__test__.migrateEncryption({
    id: "backup", provider: "minio", encryption_domain_id: "domain-a", key_generation: 7,
  }), "committed");
  assert.equal(warningCalls.length, 1);
  assert.equal(warningCalls[0][1].modal, true);
  assert.ok(progressCalls.some((call) => /Planning MinIO/.test(call.options.title)));
  assert.ok(progressCalls.some((call) => /Migrating MinIO/.test(call.options.title)));
  assert.ok(logLines.some((line) => /START|DONE/.test(line)));
  assert.equal(extras.errorCalls.length, 0);
});

test("migration imports separate bounded source and recovery handoffs before planning and cleans them after confirmation", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-migration-prerequisites-"));
  const { vscode, statusItem, openDialogResponses, openDialogCalls, quickPickResponses, warningCalls, logLines } = createVscodeMock(root);
  const source = path.join(root, "synthetic-source.identity");
  const recovery = path.join(root, "synthetic-recovery.identity");
  fs.writeFileSync(source, "AGE-SECRET-KEY-synthetic-source\n", { mode: 0o600 });
  fs.writeFileSync(recovery, "AGE-SECRET-KEY-synthetic-recovery\n", { mode: 0o600 });
  const observed = [];
  const spawnHarness = createSpawnHarness(({ args, options }) => {
    if (args[1] === "status") return { stdout: JSON.stringify({ ok: true, state: "legacy" }) };
    const oldKey = args[args.indexOf("--source-identity") + 1];
    const recoveryKey = args[args.indexOf("--recovery-handoff") + 1];
    assert.equal(args[args.indexOf("--dimension") + 1], "synthetic-dimension");
    assert.notEqual(oldKey, source);
    assert.notEqual(recoveryKey, recovery);
    assert.notEqual(oldKey, recoveryKey);
    assert.equal(fs.readFileSync(oldKey, "utf8"), "AGE-SECRET-KEY-synthetic-source\n");
    assert.equal(fs.readFileSync(recoveryKey, "utf8"), "AGE-SECRET-KEY-synthetic-recovery\n");
    assert.equal(fs.statSync(oldKey).mode & 0o777, 0o600);
    assert.equal(fs.statSync(recoveryKey).mode & 0o777, 0o600);
    assert.equal(options.env.JOSH_ROOM_ENCRYPTION_MATERIAL, undefined);
    observed.push([oldKey, recoveryKey]);
    if (args[1] === "migrate") {
      assert.equal(warningCalls.length, 0);
      return { stdout: JSON.stringify({ ok: true, status: "planned", read_only: true, requires_confirmation: true, source_catalog_etag: "synthetic-preview-v1", room_count: 2, snapshot_count: 3, object_count: 2, total_bytes: 4096, temporary_disk_bytes: 6144 }) };
    }
    assert.equal(args[1], "resume");
    assert.equal(warningCalls.length, 1);
    return { stdout: JSON.stringify({ ok: true, status: "committed" }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setOutputChannelForTests({ info: (line) => logLines.push(line), warn() {}, error() {}, show() {}, appendLine: (line) => logLines.push(line) });
  extension.__test__.setExtensionContextForTests({ secrets: { get: async () => undefined, store: async () => {} } });
  openDialogResponses.push([{ fsPath: source }], [{ fsPath: recovery }]);
  quickPickResponses.push({ source: "file" }, { action: "import" });
  vscode.warningResponses.push("Migrate");
  assert.equal(await extension.__test__.migrateEncryption({ id: "synthetic-dimension", provider: "minio" }), "committed");
  assert.match(openDialogCalls[0].title, /old|source/i);
  assert.match(openDialogCalls[1].title, /recovery/i);
  assert.match(warningCalls[0][0], /2.*Room/);
  assert.match(warningCalls[0][0], /3.*JAT/);
  assert.equal(observed.length, 2);
  const executionArgs = spawnHarness.calls.find((call) => call.args[1] === "resume").args;
  assert.equal(executionArgs[executionArgs.indexOf("--expected-catalog-etag") + 1], "synthetic-preview-v1");
  for (const handoff of observed.flat()) assert.equal(fs.existsSync(handoff), false);
  assert.doesNotMatch(logLines.join("\n"), /AGE-SECRET|synthetic-source.identity|synthetic-recovery.identity/);
  assert.equal(fs.existsSync(source), true);
  assert.equal(fs.existsSync(recovery), true);
});

for (const stage of ["source", "recovery", "confirmation", "failure"]) {
  test(`migration ${stage} exit does not execute cutover and removes source handoff`, async () => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-migration-cancel-"));
    const { vscode, statusItem, openDialogResponses, quickPickResponses } = createVscodeMock(root);
    const source = path.join(root, "synthetic-source.identity");
    fs.writeFileSync(source, "AGE-SECRET-KEY-synthetic-source\n", { mode: 0o600 });
    let handoff;
    const spawnHarness = createSpawnHarness(({ args }) => {
      if (args[1] === "status") return { stdout: JSON.stringify({ ok: true, state: "legacy" }) };
      assert.equal(args[1], "migrate");
      assert.ok(args.includes("--source-identity"));
      handoff = args[args.indexOf("--source-identity") + 1];
      assert.equal(fs.readFileSync(handoff, "utf8"), "AGE-SECRET-KEY-synthetic-source\n");
      return { stdout: JSON.stringify(stage === "failure" ? { ok: false, error: { code: "invalid-source", message: "Import the correct old source identity" } } : { ok: true, status: "planned", read_only: true, requires_confirmation: true, source_catalog_etag: "synthetic-preview-v1" }) };
    });
    const extension = loadExtension(vscode, spawnHarness.spawn);
    extension.__test__.setStatusItem(statusItem);
    extension.__test__.setExtensionContextForTests({ secrets: { get: async (key) => key === "josh-room.recovery.v1" && ["confirmation", "failure"].includes(stage) ? "AGE-SECRET-KEY-synthetic-recovery\n" : undefined } });
    quickPickResponses.push({ source: "file" });
    if (stage !== "source") openDialogResponses.push([{ fsPath: source }]);
    if (stage === "recovery") quickPickResponses.push(undefined);
    const operation = extension.__test__.migrateEncryption({ id: "synthetic-dimension", provider: "minio" });
    if (stage === "failure") await assert.rejects(operation, /correct old source identity/);
    else assert.equal(await operation, "cancelled");
    assert.equal(spawnHarness.calls.length, ["source", "recovery"].includes(stage) ? 1 : 2);
    if (handoff) assert.equal(fs.existsSync(handoff), false);
    assert.equal(fs.existsSync(source), true);
  });
}

for (const invalid of [{ read_only: false }, { requires_confirmation: false }, { source_catalog_etag: undefined }]) {
  test(`migration rejects an unsafe preview contract: ${JSON.stringify(invalid)}`, async () => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-invalid-preview-"));
    const { vscode, statusItem, openDialogResponses, warningCalls } = createVscodeMock(root);
    const source = path.join(root, "synthetic-source.identity");
    fs.writeFileSync(source, "AGE-SECRET-KEY-synthetic-source\n", { mode: 0o600 });
    const spawnHarness = createSpawnHarness(({ args }) => ({ stdout: JSON.stringify(args[1] === "status"
      ? { ok: true, state: "legacy", encryption_domain_id: "synthetic-domain" }
      : { ok: true, status: "planned", read_only: true, requires_confirmation: true, source_catalog_etag: "synthetic-preview-v1", ...invalid }) }));
    const extension = loadExtension(vscode, spawnHarness.spawn);
    extension.__test__.setStatusItem(statusItem);
    openDialogResponses.push([{ fsPath: source }]);
    vscode.quickPickResponses.push({ source: "file" });
    await assert.rejects(extension.__test__.migrateEncryption({ id: "synthetic-dimension", provider: "minio" }), /read-only.*preview/i);
    assert.equal(warningCalls.length, 0);
    assert.equal(spawnHarness.calls.some((call) => call.args[1] === "resume"), false);
    const handoff = spawnHarness.calls[1].args;
    assert.equal(fs.existsSync(handoff[handoff.indexOf("--source-identity") + 1]), false);
  });
}

for (const valid of [true, false]) {
  test(`Dimension adoption preview discloses and binds the physical catalog: ${valid}`, async () => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-adoption-preview-"));
    const { vscode, statusItem, openDialogResponses, warningCalls } = createVscodeMock(root);
    const source = path.join(root, "source.identity");
    fs.writeFileSync(source, "AGE-SECRET-KEY-synthetic-source\n", { mode: 0o600 });
    const spawnHarness = createSpawnHarness(({ args }) => ({ stdout: JSON.stringify(args[1] === "status"
      ? { ok: true, state: "legacy", encryption_domain_id: "synthetic-domain" }
      : args[1] === "migrate" ? {
        ok: true, status: "planned", read_only: true, requires_confirmation: true,
        source_catalog_etag: "synthetic-etag", dimension_adoption_required: true,
        source_dimension: "historic-dimension", destination_dimension: "selected-minio",
        source_bucket: "synthetic-bucket", destination_bucket: "synthetic-bucket",
        source_endpoint_authority: "127.0.0.1:9000",
        destination_endpoint_authority: "127.0.0.1:9000",
        source_storage_binding: valid ? "a".repeat(64) : undefined,
      } : { ok: true, status: "committed" }) }));
    const extension = loadExtension(vscode, spawnHarness.spawn);
    extension.__test__.setStatusItem(statusItem);
    vscode.quickPickResponses.push({ source: "file" });
    openDialogResponses.push([{ fsPath: source }]);
    vscode.warningResponses.push("Migrate");
    const operation = extension.__test__.migrateEncryption({ id: "selected-minio", provider: "minio" });
    if (!valid) {
      await assert.rejects(operation, /adoption.*binding/i);
      assert.equal(warningCalls.length, 0);
      assert.equal(spawnHarness.calls.some((call) => call.args[1] === "resume"), false);
    } else {
      assert.equal(await operation, "committed");
      assert.match(warningCalls[0][0], /historic-dimension/);
      assert.match(warningCalls[0][0], /selected-minio/);
      assert.match(warningCalls[0][0], /synthetic-bucket/);
      assert.match(warningCalls[0][0], /127\.0\.0\.1:9000/);
      const args = spawnHarness.calls.find((call) => call.args[1] === "resume").args;
      assert.equal(args[args.indexOf("--expected-source-binding") + 1], "a".repeat(64));
    }
  });
}

test("committed migration resume needs no old identity or confirmation", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-committed-resume-"));
  const { vscode, statusItem, openDialogCalls, warningCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => ({ stdout: JSON.stringify(args[1] === "status"
    ? { ok: true, state: "ready", encryption_domain_id: "synthetic-domain" }
    : { ok: true, status: "committed", read_only: true, requires_confirmation: false }) }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  assert.equal(await extension.__test__.resumeEncryption({ id: "synthetic-dimension", provider: "minio" }), "committed");
  assert.equal(openDialogCalls.length, 0);
  assert.equal(warningCalls.length, 0);
  assert.equal(spawnHarness.calls.length, 2);
});

test("recovery export uses only the native save dialog", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-recovery-export-test-"));
  const { vscode, statusItem, openExternalCalls } = createVscodeMock(root);
  const extras = withWindowExtras(vscode);
  const values = new Map();
  const spawnHarness = createSpawnHarness(() => { throw new Error("recovery export must not spawn a controller"); });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setExtensionContextForTests({ secrets: {
    get: async (key) => values.get(key),
    store: async (key, value) => values.set(key, value),
  } });
  values.set(extension.__test__.recoverySecretKey("domain-a"), "AGE-SECRET-KEY-recovery\n");
  const output = path.join(path.dirname(root), `josh-room-recovery-${process.pid}-${Date.now()}.txt`);
  extras.saveDialogResponses.push({ fsPath: output });
  assert.equal(await extension.__test__.exportRecovery({ id: "backup", provider: "minio", encryption_domain_id: "domain-a" }), "exported");
  assert.equal(openExternalCalls.length, 0);
  assert.equal(extras.saveDialogCalls.length, 1);
  assert.equal(fs.readFileSync(output, "utf8"), "AGE-SECRET-KEY-recovery\n");
  assert.equal(spawnHarness.calls.length, 0);
});

test("recovery export never overwrites an existing destination", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-recovery-no-overwrite-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const extras = withWindowExtras(vscode);
  const values = new Map();
  const output = path.join(path.dirname(root), `josh-room-recovery-existing-${process.pid}-${Date.now()}.txt`);
  fs.writeFileSync(output, "keep existing backup\n");
  const extension = loadExtension(vscode, () => { throw new Error("recovery export must not spawn a controller"); });
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setExtensionContextForTests({ secrets: {
    get: async (key) => values.get(key),
    store: async (key, value) => values.set(key, value),
  } });
  values.set(extension.__test__.recoverySecretKey("domain-a"), "AGE-SECRET-KEY-recovery\n");
  extras.saveDialogResponses.push({ fsPath: output });

  await assert.rejects(
    extension.__test__.exportRecovery({ id: "backup", provider: "minio", encryption_domain_id: "domain-a" }),
    /exists|overwrite|already/i,
  );
  assert.equal(fs.readFileSync(output, "utf8"), "keep existing backup\n");
});

test("recovery export rejects a symlinked destination parent inside the workspace", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-recovery-symlink-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const extras = withWindowExtras(vscode);
  const values = new Map();
  const linkedParent = path.join(path.dirname(root), `josh-room-recovery-link-${process.pid}-${Date.now()}`);
  fs.symlinkSync(root, linkedParent, "dir");
  const output = path.join(linkedParent, "recovery.txt");
  const extension = loadExtension(vscode, () => { throw new Error("recovery export must not spawn a controller"); });
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setExtensionContextForTests({ secrets: {
    get: async (key) => values.get(key),
    store: async (key, value) => values.set(key, value),
  } });
  values.set(extension.__test__.recoverySecretKey("domain-a"), "AGE-SECRET-KEY-recovery\n");
  extras.saveDialogResponses.push({ fsPath: output });

  await assert.rejects(
    extension.__test__.exportRecovery({ id: "backup", provider: "minio", encryption_domain_id: "domain-a" }),
    /workspace|symlink/i,
  );
  assert.equal(fs.existsSync(path.join(root, "recovery.txt")), false);
});

test("tree refresh uses last-known metadata without controller, auth, or storage reads", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-refresh-metadata-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => {
    throw new Error("tree refresh must not invoke the controller");
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setExtensionContextForTests({ secrets: { get: async () => undefined } });
  extension.__test__.setRuntimeReadinessForTests(Promise.resolve({}));
  const provider = new extension.__test__.HierarchyRoomsProvider();
  provider.roots = [{ kind: "dimension", id: "backup" }];
  await provider.refresh();
  assert.equal(spawnHarness.calls.length, 0);
  assert.deepEqual(provider.roots, [{ kind: "dimension", id: "backup" }]);
});

test("timeout removes the encryption handoff before a non-closing child exits", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-timeout-cleanup-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  let handoff;
  const spawnHarness = createSpawnHarness(({ options }) => {
    handoff = options.env.JOSH_ROOM_ENCRYPTION_MATERIAL;
    return { autoClose: false };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  const operation = extension.__test__.runOperation("Timeout encrypted operation…", ["projects", "list"], root, {
    timeoutMs: 100,
    encryptionMaterial: { identity: "AGE-SECRET-KEY-operational\n" },
  });
  await new Promise((resolve) => setImmediate(resolve));
  spawnHarness.calls[0].child.kill = () => {};
  await new Promise((resolve) => setTimeout(resolve, 125));
  assert.equal(fs.existsSync(handoff), false);
  operation.catch(() => {});
  void operation;
});

test("failed MinIO serve disposes the terminal and removes its encryption handoff", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-serve-failure-cleanup-test-"));
  const { vscode, statusItem } = createVscodeMock(root);
  withWindowExtras(vscode);
  const values = new Map([[
    "josh-room.encryption.v1:domain-a:7",
    JSON.stringify({ identity: "AGE-SECRET-KEY-operational\n" }),
  ]]);
  let handoff;
  let disposed = false;
  vscode.window.createTerminal = ({ env }) => {
    handoff = env.JOSH_ROOM_ENCRYPTION_MATERIAL;
    return { show() {}, sendText() { throw new Error("synthetic serve failure"); }, dispose() { disposed = true; } };
  };
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions") return { stdout: JSON.stringify({ ok: true, dimensions: [{
      id: "backup", display_name: "Backup", provider: "minio", encryption_domain_id: "domain-a", key_generation: 7,
      projects: [{ id: "room", display_name: "Room", snapshots: [{ snapshot_id: "jat-1" }] }],
    }] }) };
    if (args[0] === "encryption" && args[1] === "status") return { stdout: JSON.stringify({ ok: true, state: "ready", encryption_domain_id: "domain-a", key_generation: 7 }) };
    if (args[0] === "snapshots") return { stdout: JSON.stringify({ ok: true, latest: "jat-1", snapshots: [{ snapshot_id: "jat-1" }] }) };
    throw new Error(`unexpected command: ${args.join(" ")}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setExtensionContextForTests({ secrets: {
    get: async (key) => values.get(key),
  } });
  assert.equal(await extension.__test__.serveRoom({
    id: "jat-1", snapshot_id: "jat-1", project: { id: "room", display_name: "Room" },
    dimension: { id: "backup", provider: "minio", encryption_domain_id: "domain-a", key_generation: 7 },
  }), "failed");
  assert.equal(disposed, true);
  assert.equal(fs.existsSync(handoff), false);
});

test("MinIO connection editing checks Workspace Trust before credential prompts", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-connection-trust-test-"));
  const { vscode, statusItem, inputBoxCalls } = createVscodeMock(root);
  vscode.workspace.isTrusted = false;
  const extension = loadExtension(vscode, () => { throw new Error("untrusted connection must not spawn"); });
  extension.__test__.setStatusItem(statusItem);
  await assert.rejects(
    extension.__test__.editConnection({ id: "home", provider: "minio", endpoint: "https://minio.example.invalid" }),
    /Workspace Trust/,
  );
  assert.equal(inputBoxCalls.length, 0);
});

test("bare age identities are redacted from controller diagnostics", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-age-redaction-test-"));
  const { vscode, statusItem, logLines } = createVscodeMock(root);
  const secret = ["AGE", "SECRET", "KEY", crypto.randomBytes(20).toString("hex")].join("-");
  const spawnHarness = createSpawnHarness(() => ({ autoClose: false }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setOutputChannelForTests({ appendLine: (line) => logLines.push(line), info() {}, warn() {}, error() {}, show() {} });
  const recipient = "age1qyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqs3290gq";
  const operation = extension.__test__.runJoshRoom(["projects", "list"], root);
  await new Promise((resolve) => setImmediate(resolve));
  const child = spawnHarness.calls[0].child;
  child.stderr.emit("data", Buffer.from(`${secret}\n${recipient}\n`));
  child.closeWith({ stdout: JSON.stringify({ ok: true }) });
  await operation;
  assert.equal(logLines.some((line) => line.includes(secret)), false);
  assert.equal(logLines.some((line) => line.includes(recipient)), false);
});

test("failed RCC receipts extract nested errors instead of stringifying compatibility metadata", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-structured-rcc-receipt-"));
  const { vscode, statusItem, logLines } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    fs.writeFileSync(args[args.indexOf("--receipt-file") + 1], JSON.stringify({
      exitCode: 1, compatibility: { supported: true },
      error: { code: "process-failed", message: "Synthetic permission denied: Bearer synthetic-receipt-token" },
    }));
    return { code: 1, stdout: "" };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setOutputChannelForTests({ info() {}, error: (line) => logLines.push(line), show() {} });
  extension.__test__.setRuntimeForTests({ command: "/test/rcc", args: (args, receipt) => [...args, "--receipt-file", receipt], env: {} });
  await assert.rejects(extension.__test__.runOperation("Loading synthetic bucket", ["dimensions", "list"], root), (error) => {
    assert.match(error.message, /Synthetic permission denied/);
    assert.doesNotMatch(error.message, /\[object Object\]|synthetic-receipt-token/);
    assert.equal(error.receipt_exit_status, 1);
    return true;
  });
  assert.doesNotMatch(logLines.join("\n"), /\[object Object\]|synthetic-receipt-token/);
});

test("receipt failures redact private age material and do not retain the raw receipt", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-receipt-redaction-test-"));
  const { vscode, statusItem, logLines } = createVscodeMock(root);
  const identity = "AGE-SECRET-KEY-1Qreceipt-private-material";
  const recipient = "age1qyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqs3290gq";
  const spawnHarness = createSpawnHarness(({ args }) => {
    const receipt = args[args.indexOf("--receipt-file") + 1];
    fs.writeFileSync(receipt, JSON.stringify({ exitCode: 1, compatibility: `${identity} ${recipient}` }));
    return { code: 0, stdout: "" };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setOutputChannelForTests({ appendLine: (line) => logLines.push(line), info() {}, warn() {}, error: (line) => logLines.push(line), show() {} });
  extension.__test__.setRuntimeForTests({
    command: "/test/rcc",
    args: (args, receipt) => [...args, "--receipt-file", receipt],
    env: {},
    jatRoot: root,
  });

  await assert.rejects(extension.__test__.runJoshRoom(["projects", "list"], root), (error) => {
    assert.doesNotMatch(error.message, new RegExp(identity));
    assert.doesNotMatch(error.message, new RegExp(recipient));
    assert.equal(error.receipt, undefined);
    assert.doesNotMatch(JSON.stringify(error), new RegExp(identity));
    assert.doesNotMatch(JSON.stringify(error), new RegExp(recipient));
    return true;
  });
  assert.equal(logLines.some((line) => line.includes(identity) || line.includes(recipient)), false);
});

test("JAT stdout and stderr log lines redact private age material before output", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-jat-redaction-test-"));
  fs.mkdirSync(path.join(root, "output"));
  const { vscode, statusItem, logLines } = createVscodeMock(root);
  const identity = "AGE-SECRET-KEY-1Qjat-private-material";
  const recipient = "age1qyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqs3290gq";
  const spawnHarness = createSpawnHarness(({ child }) => {
    fs.writeFileSync(path.join(root, "output", "stdout.log"), `${identity}\n`);
    fs.writeFileSync(path.join(root, "output", "stderr.log"), `${recipient}\n`);
    setTimeout(() => child.closeWith({ stdout: JSON.stringify({ ok: true }) }), 150);
    return { autoClose: false };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setOutputChannelForTests({ appendLine() {}, info: (line) => logLines.push(line), warn: (line) => logLines.push(line), error() {}, show() {} });
  extension.__test__.setRuntimeForTests({ command: "/test/rcc", args: (args) => [...args, "--json"], env: {}, jatRoot: root });

  await extension.__test__.runJoshRoom(["hydrate", "room"], root);
  assert.equal(logLines.some((line) => line.includes(identity) || line.includes(recipient)), false);
});

test("structured progress events redact private age material before every visual sink", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-progress-redaction-test-"));
  const { vscode, statusItem, logLines, progressReports } = createVscodeMock(root);
  const identity = "AGE-SECRET-KEY-1Qprogress-private-material";
  const recipient = "age1qyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqs3290gq";
  const spawnHarness = createSpawnHarness(({ options, child }) => {
    fs.writeFileSync(options.env.JOSH_ROOM_PROGRESS_FILE, JSON.stringify({
      format_version: 1,
      stage: "encrypt",
      percent: 42,
      message: `Encrypting ${identity} for ${recipient}`,
    }) + "\n");
    setTimeout(() => child.closeWith({ stdout: JSON.stringify({ ok: true }) }), 60);
    return { autoClose: false };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setOutputChannelForTests({ appendLine: (line) => logLines.push(line), info: (line) => logLines.push(line), warn() {}, error() {}, show() {} });

  await extension.__test__.runOperation("Loading progress", ["projects", "list"], root);

  const sinks = [progressReports, statusItem, logLines];
  assert.equal(sinks.some((sink) => JSON.stringify(sink).includes(identity)), false);
  assert.equal(sinks.some((sink) => JSON.stringify(sink).includes(recipient)), false);
  assert.ok(progressReports.some(report => report.message === "Encrypting"));
  assert.doesNotMatch(JSON.stringify(progressReports), /REDACTED AGE/);
  assert.match(JSON.stringify(logLines), /\[REDACTED AGE IDENTITY\]/);
  assert.match(JSON.stringify(logLines), /\[REDACTED AGE RECIPIENT\]/);
});

test("non-JSON controller failures sanitize bounded stdout and stderr before rethrowing", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-non-json-redaction-test-"));
  const { vscode, statusItem, logLines } = createVscodeMock(root);
  const identity = "AGE-SECRET-KEY-1Qnon-json-private-material";
  const recipient = "age1qyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqs3290gq";
  const spawnHarness = createSpawnHarness(() => ({
    code: 7,
    stdout: `controller failed ${identity} ${recipient}\n`,
    stderr: `fatal ${recipient} ${identity}\n`,
  }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setOutputChannelForTests({ appendLine: (line) => logLines.push(line), info() {}, warn() {}, error: (line) => logLines.push(line), show() {} });

  await assert.rejects(extension.__test__.runJoshRoom(["projects", "list"], root), (error) => {
    assert.doesNotMatch(error.message, new RegExp(identity));
    assert.doesNotMatch(error.message, new RegExp(recipient));
    assert.doesNotMatch(error.stdout, new RegExp(identity));
    assert.doesNotMatch(error.stdout, new RegExp(recipient));
    assert.doesNotMatch(error.stderr, new RegExp(identity));
    assert.doesNotMatch(error.stderr, new RegExp(recipient));
    assert.doesNotMatch(JSON.stringify(error), new RegExp(identity));
    assert.doesNotMatch(JSON.stringify(error), new RegExp(recipient));
    return true;
  });
  assert.equal(logLines.some((line) => line.includes(identity) || line.includes(recipient)), false);
});

test("new Room initialization targets selected source and offers explicit source-only for healthy repositories", async (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "room-init-review-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const source = path.join(root, "selected"); fs.mkdirSync(source);
  const { vscode, statusItem, infoCalls, warningCalls } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args, options }) => {
    assert.equal(options.cwd, source);
    assert.equal(args[args.indexOf("--workspace") + 1], source);
    if (args[1] === "init") {
      assert.equal(args[args.indexOf("--editor") + 1], "vscode");
      assert.deepEqual(args.filter((arg, index) => args[index - 1] === "--editor-file"), ["tasks.json", "launch.json", "extensions.json", "settings.json"]);
      return { stdout: JSON.stringify({ ok: true, state: "created", capture_mode: "full-repository", policy_edit_sha256: "a".repeat(64), onboarding: { artifacts: { "AGENTS.md": "created" }, omitted: {} } }) };
    }
    assert.equal(args[1], "exclude");
    assert.ok(args.includes("--source-only"));
    assert.equal(args[args.indexOf("--expected-token") + 1], "a".repeat(64));
    return { stdout: JSON.stringify({ ok: true }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn); extension.__test__.setStatusItem(statusItem);
  vscode.infoResponses.push("Use source-only"); vscode.warningResponses.push("Use source-only");
  assert.equal(await extension.__test__.initializeRoomExclusions(source), true);
  assert.ok(infoCalls[0].includes("Edit exclusions"));
  assert.match(warningCalls[0][0], /Git history and staging state will not be backed up/);
  assert.equal(spawnHarness.calls.length, 2);
});

for (const { forceCreate, decision } of [
  { forceCreate: true, decision: "Save" },
  { forceCreate: false, decision: "Cancel" },
]) test(`New Room partial onboarding runs the real CLI before preview (${forceCreate ? "forceCreate" : "picker"}, ${decision})`, async (t) => {
  const python = process.env.JOSH_ROOM_TEST_PYTHON || path.join(__dirname, "..", ".venv",
    process.platform === "win32" ? "Scripts/python.exe" : "bin/python");
  if (!fs.existsSync(python)) return t.skip("Python project runtime unavailable; set JOSH_ROOM_TEST_PYTHON");
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "room-onboarding-flow-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const active = path.join(root, "active"), source = path.join(root, "selected");
  fs.mkdirSync(active); fs.mkdirSync(source);
  fs.writeFileSync(path.join(source, "package.json"), JSON.stringify({ scripts: { test: "never-execute-this" } }));
  for (let index = 0; index < 33; index += 1) {
    fs.mkdirSync(path.join(source, `repo-${String(index).padStart(2, "0")}`, ".git"), { recursive: true });
  }
  const dimension = { id: "backup", display_name: "Synthetic Backup", provider: "minio", rooms: [] };
  const { vscode, statusItem, quickPickCalls, infoCalls } = createVscodeMock(active);
  let guideAtPreview;
  const spawnHarness = createSpawnHarness(({ args, options }) => {
    if (args[0] === "dimensions" || args[0] === "projects") return { stdout: JSON.stringify({ ok: true, dimensions: [dimension] }) };
    if (args[0] === "auth" || args[0] === "encryption") return { stdout: JSON.stringify({ ok: true, state: "ready" }) };
    if (args[0] === "status") return { stdout: JSON.stringify({ ok: false, state: "unknown" }) };
    assert.equal(options.cwd, source);
    if (args[0] === "workspace" && args[1] === "init") {
      const initialized = spawnSync(python, ["-m", "josh_room", ...args], {
        cwd: path.join(__dirname, ".."), encoding: "utf8",
        env: { ...process.env, JOSH_ROOM_CONFIG_DIR: path.join(root, "private-config") },
      });
      assert.equal(initialized.status, 0, initialized.stderr);
      const result = JSON.parse(initialized.stdout);
      assert.equal(result.onboarding.discovery.complete, false);
      assert.equal(result.onboarding.discovery.observed.components_admitted, 32);
      assert.ok(result.onboarding.discovery.omissions.some(item => item.code === "project-cap"));
      return { stdout: initialized.stdout };
    }
    assert.ok(fs.existsSync(path.join(source, "AGENTS.md")));
    assert.ok(fs.existsSync(path.join(source, ".vscode", "tasks.json")));
    if (args[0] === "workspace-check") return { stdout: JSON.stringify({ ok: true, complete: true, findings: [] }) };
    if (args[0] === "snapshot" && args[1] === "preview") {
      assert.ok(infoCalls.some(call => /discovery is partial.*Discovery limits and evidence/.test(call[0])
        && call.includes("Continue")));
      fs.appendFileSync(path.join(source, "AGENTS.md"), "\nUser edit retained after preview.\n");
      guideAtPreview = fs.readFileSync(path.join(source, "AGENTS.md"), "utf8");
      return { stdout: JSON.stringify(nativePreview()) };
    }
    assert.equal(args[0], "snapshot"); assert.equal(args[1], "create");
    return { stdout: JSON.stringify({ ok: true, status: "saved", project_id: "synthetic-room",
      snapshot_id: "synthetic-1", data_added_bytes: 42, scanned_bytes: 12345 }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setSelectedDimensionId(undefined);
  vscode.openDialogResponses.push([{ fsPath: source }]);
  vscode.inputBoxResponses.push("Synthetic Room");
  if (!forceCreate) vscode.quickPickResponses.push({ create: true });
  vscode.quickPickResponses.push([]);
  vscode.infoResponses.push("Continue", decision);
  assert.equal(await extension.__test__.saveRoom({ forceCreate }), decision === "Save" ? "saved" : "cancelled");
  const operations = spawnHarness.calls.map(({ args }) => args.slice(0, 2).join(" "));
  assert.ok(operations.indexOf("workspace init") < operations.indexOf("workspace-check --workspace"));
  assert.ok(operations.indexOf("workspace-check --workspace") < operations.indexOf("snapshot preview"));
  if (decision === "Save") assert.ok(operations.indexOf("snapshot preview") < operations.indexOf("snapshot create"));
  else assert.ok(!operations.includes("snapshot create"));
  assert.equal(fs.readFileSync(path.join(source, "AGENTS.md"), "utf8"), guideAtPreview);
  assert.ok(!fs.existsSync(path.join(active, "AGENTS.md")));
  assert.ok(!fs.existsSync(path.join(active, ".vscode")));
  if (forceCreate) assert.ok(quickPickCalls.every(({ options }) => options.title !== "Josh: Save Room"));
});

test("New Room settings can disable editor files while keeping onboarding enabled", async (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "room-init-none-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const source = path.join(root, "selected"); fs.mkdirSync(source);
  const { vscode, statusItem } = createVscodeMock(root, [], {
    "joshRoom.onboarding.editor": "none",
    "joshRoom.onboarding.files": [],
  });
  const spawnHarness = createSpawnHarness(({ args, options }) => {
    assert.equal(options.cwd, source);
    assert.equal(args[1], "init");
    assert.equal(args[args.indexOf("--workspace") + 1], source);
    assert.equal(args[args.indexOf("--editor") + 1], "none");
    assert.ok(args.includes("--no-editor-files"));
    return { stdout: JSON.stringify({ ok: true, state: "created", onboarding: { artifacts: { "AGENTS.md": "created" }, omitted: {} } }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn); extension.__test__.setStatusItem(statusItem);
  vscode.infoResponses.push("Continue");
  assert.equal(await extension.__test__.initializeRoomExclusions(source), true);
  assert.equal(spawnHarness.calls.length, 1);
});

for (const decision of ["Apply and rescan", "Cancel"]) test(`worktree exclusion review is explicit and ${decision}`, async (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "room-scan-review-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const source = path.join(root, "selected"); fs.mkdirSync(source);
  const { vscode, statusItem, quickPickCalls, warningCalls } = createVscodeMock(root);
  let scans = 0;
  const spawnHarness = createSpawnHarness(({ args }) => {
    assert.equal(args[args.indexOf("--workspace") + 1], source);
    if (args[0] === "workspace-check") {
      scans += 1;
      return { stdout: JSON.stringify(scans > 1 ? { ok: true, complete: true, findings: [] } : {
        ok: false, complete: true, capture_mode: "full-repository", policy_edit_sha256: "b".repeat(64),
        findings: ["worktrees/one", "worktrees/two"].map((relative) => ({ code: "git-storage", paths: [`${relative}/.git`], message: "linked worktrees unsupported", exclusion_candidate: relative })),
      }), code: scans > 1 ? 0 : 1 };
    }
    assert.equal(args[1], "exclude");
    assert.deepEqual(args.filter((arg, index) => args[index - 1] === "--rule"), ["worktrees/two"]);
    assert.ok(!args.includes("--source-only"));
    return { stdout: JSON.stringify({ ok: true }) };
  });
  const extension = loadExtension(vscode, spawnHarness.spawn); extension.__test__.setStatusItem(statusItem);
  vscode.warningResponses.push("Review exclusions", decision);
  vscode.quickPickResponses.push([{ label: "worktrees/two" }]);
  assert.equal(await extension.__test__.reviewWorkspaceBeforeSave(source), decision !== "Cancel");
  assert.equal(quickPickCalls[0].options.canPickMany, true);
  assert.ok(quickPickCalls[0].items.every((item) => item.picked === false));
  assert.match(warningCalls[1][0], /worktrees\/two\/\*\*/);
  assert.equal(scans, decision === "Cancel" ? 1 : 2);
  assert.equal(spawnHarness.calls.some(({ args }) => args[1] === "exclude"), decision !== "Cancel");
});

test("incomplete scan never continues even when a malformed result claims ok", async (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "room-scan-incomplete-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => ({ stdout: JSON.stringify({ ok: true, complete: false, findings: [], stop_reason: "time-limit" }) }));
  const extension = loadExtension(vscode, spawnHarness.spawn); extension.__test__.setStatusItem(statusItem);
  vscode.warningResponses.push("Cancel");
  assert.equal(await extension.__test__.reviewWorkspaceBeforeSave(root), false);
  assert.equal(spawnHarness.calls.length, 1);
});


test("exported native activation registers the contributed workspace scan", () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-scan-registration-"));
  const { vscode, commandCallbacks } = createVscodeMock(root);
  const extension = loadExtension(vscode, () => { throw new Error("activation must stay read-only"); });
  extension.__test__.setRuntimeReadinessForTests(new Promise(() => {}));
  extension.activate({ extensionPath: root, globalStorageUri: { fsPath: root }, subscriptions: [], secrets: { get: async () => undefined } });
  assert.ok(extensionPackageJson.contributes.commands.some((command) => command.command === "joshRoom.checkWorkspace"));
  assert.equal(typeof commandCallbacks.get("joshRoom.checkWorkspace"), "function");
});

test("GUI controller spawn merges Windows Path into one canonical PATH", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-windows-path-"));
  const { vscode } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(() => ({ stdout: JSON.stringify({ ok: true }) }));
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setRuntimeForTests({
    command: "/test/rcc", args: args => args,
    env: { PATH: "C:\\managed;C:\\Windows\\System32" }, jatRoot: root,
  });
  const previousEnv = process.env;
  const platformDescriptor = Object.getOwnPropertyDescriptor(process, "platform");
  try {
    process.env = { ...previousEnv, Path: "C:\\Windows\\System32" };
    delete process.env.PATH;
    Object.defineProperty(process, "platform", { value: "win32", configurable: true });
    await extension.__test__.runJoshRoom(["status"], root);
    const environment = spawnHarness.calls[0].options.env;
    assert.deepEqual(Object.keys(environment).filter(key => key.toLowerCase() === "path"), ["PATH"]);
    assert.equal(environment.PATH, "C:\\managed;C:\\Windows\\System32");
  } finally {
    process.env = previousEnv;
    Object.defineProperty(process, "platform", platformDescriptor);
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test("current Room and recovery points expose current, latest and open state", () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-tree-state-"));
  writeMarker(root, { snapshot_id: "old" });
  const { vscode, statusItem } = createVscodeMock(root);
  const extension = loadExtension(vscode, () => { throw new Error("spawn must not run"); });
  extension.__test__.setStatusItem(statusItem);
  const provider = new extension.__test__.HierarchyRoomsProvider();
  const tree = buildProviderTree({ dimensions: [{ id: "archive", provider: "r2", projects: [{
    id: "demo-room", display_name: "Demo Room", latest: "new", snapshots: [
      { snapshot_id: "new", created_at: "2026-10-01T12:00:00Z", payload_kind: "room-store-v1" },
      { snapshot_id: "old", created_at: "2026-09-01T12:00:00Z" },
    ],
  }] }] });
  const room = tree[0].children[0].children[0].children[0];
  const roomItem = provider.getTreeItem(room);
  assert.match(roomItem.description, /Current/);
  assert.match(roomItem.description, /unknown/i);
  assert.equal(roomItem.contextValue, "current-room");
  const newest = provider.getTreeItem(room.children[0]);
  const open = provider.getTreeItem(room.children[1]);
  assert.match(newest.description, /Latest/);
  assert.match(open.description, /Open/);
  assert.match(newest.label, /2026/);
  assert.match(open.tooltip, /old/);
  assert.match(open.tooltip, /Portable/);
  assert.match(roomItem.tooltip, /Current · Status unknown/);
  assert.match(roomItem.accessibilityInformation.label, /Demo Room · Current · Status unknown/);
});

test("recovery tree identities distinguish Rooms sharing a snapshot ID and retain full labels", () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-tree-identities-"));
  try {
    const { vscode } = createVscodeMock(root);
    const extension = loadExtension(vscode, () => { throw new Error("spawn must not run"); });
    const provider = new extension.__test__.HierarchyRoomsProvider();
    const tree = buildProviderTree({ dimensions: [{
      id: "archive", provider: "r2", display_name: "Long archive Dimension label",
      projects: ["room-a", "room-b"].map(id => ({
        id, display_name: "Same Room name", latest: "shared-snapshot",
        snapshots: [{ snapshot_id: "shared-snapshot", created_at: "2026-10-01T12:00:00Z" }],
      })),
    }] });
    const dimension = tree[0].children[0].children[0];
    const rooms = dimension.children;
    const points = rooms.map(room => provider.getTreeItem(room.children[0]));
    assert.notEqual(points[0].id, points[1].id);
    assert.equal(points[0].id, provider.getTreeItem(rooms[0].children[0]).id);
    assert.match(provider.getTreeItem(dimension).tooltip, /Long archive Dimension label/);
    for (const [index, point] of points.entries()) {
      assert.match(point.tooltip, /Same Room name/);
      assert.ok(point.tooltip.includes(rooms[index].id));
      assert.match(point.tooltip, /shared-snapshot/);
      assert.match(point.accessibilityInformation.label, /Latest/);
      assert.equal(point.command.arguments[0], rooms[index].children[0]);
    }
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test("Room actions keep Save and Enter inline and recovery actions contextual", () => {
  const manifest = require("./package.json");
  const menus = manifest.contributes.menus["view/item/context"];
  assert.ok(menus.some((item) => item.command === "joshRoom.save" && item.when.includes("open-(room|catalog)-workspace") && item.group.startsWith("inline")));
  for (const command of ["joshRoom.link", "joshRoom.repair", "joshRoom.serve"]) {
    assert.ok(menus.filter((item) => item.command === command && item.when.includes("viewItem == room")).every((item) => !item.group.startsWith("inline")), command);
  }
  assert.ok(!menus.some(item => /joshRoom\.(remove|delete)/.test(item.command || "") && item.group.startsWith("inline")));
  assert.ok(manifest.contributes.commands.some((item) => item.command === "joshRoom.saveFolderAs"));
});

test("Save Current Room resolves the bound Room without folder or Room pickers", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-save-current-"));
  const fixture = createNativeSaveFixture(root, { preview: nativePreview(), saveResult: { ok: true, status: "already-saved" } });
  fixture.vscode.openDialogResponses.length = 0;
  fixture.vscode.quickPickResponses.splice(0, 1);
  fixture.vscode.infoResponses.push("Save");
  assert.equal(await fixture.extension.__test__.saveRoom({ current: true }), "already-saved");
  const preview = fixture.spawnHarness.calls.find((call) => call.args[0] === "snapshot" && call.args[1] === "preview");
  assert.ok(preview);
  assert.equal(preview.args[2], "Demo Room");
  assert.equal(preview.args[preview.args.indexOf("--dimension") + 1], "backup");
});

test("Save does not report a clean Room when an editor buffer is still dirty", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-dirty-buffer-save-"));
  const fixture = createNativeSaveFixture(root, {
    preview: nativePreview(),
    saveResult: { ok: true, status: "already-saved", project_id: "demo-room", snapshot_id: "jat-1" },
  });
  fixture.vscode.workspace.textDocuments.push({ uri: { fsPath: path.join(root, "draft.txt"), scheme: "file" }, isDirty: true });
  await fixture.extension.__test__.startDirtyTracking({ subscriptions: [] });
  fixture.vscode.infoResponses.push("Save");
  await fixture.extension.__test__.saveRoom();
  assert.notEqual(fixture.extension.__test__.getRoomStatusForTests().kind, "clean");
  assert.ok(fixture.warningCalls.some(([message]) => /editor/i.test(message)));
});

for (const provider of ["r2", "minio"]) {
  for (const scenario of [
    { excluded: false, result: "saved-but-dirty", state: "saved-but-still-dirty" },
    { excluded: true, result: "saved", state: "clean" },
  ]) {
    test(`${provider} native Save respects capture exclusions for restored dirty buffers: ${scenario.excluded}`, async () => {
      const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-restored-buffer-"));
      if (scenario.excluded) fs.writeFileSync(path.join(root, ".josh-roomignore"), "draft.txt\n");
      const policySha = require("./dirty").loadCapturePolicy(root).sha256;
      const fixture = createNativeSaveFixture(root, {
        provider,
        preview: nativePreview({ capture_policy_sha256: policySha }),
        saveResult: {
          ok: true, status: "saved", project_id: "demo-room", snapshot_id: "jat-2", dimension_id: "backup",
          encryption_domain_id: "domain-a", workspace_signature: "c".repeat(64),
          signature_algorithm: "josh-room-stat-v1", capture_policy_sha256: policySha,
        },
        onSave: () => writeStatMarker(root, {
          snapshot_id: "jat-2", workspace_signature: "c".repeat(64), capture_policy_sha256: policySha,
        }),
      });
      fixture.vscode.workspace.textDocuments.push({
        uri: { fsPath: path.join(root, "draft.txt"), scheme: "file" }, isDirty: true,
      });
      fixture.extension.activate({
        extensionPath: root, globalStorageUri: { fsPath: root }, subscriptions: [],
        secrets: { get: async (key) => key.startsWith("josh-room.encryption.v1:")
          ? JSON.stringify({ identity: "AGE-SECRET-KEY-synthetic" }) : undefined },
      });
      assert.equal(fixture.spawnHarness.calls.length, 0);
      fixture.vscode.infoResponses.push("Save");
      assert.equal(await fixture.extension.__test__.saveRoom(), scenario.result);
      assert.equal(fixture.extension.__test__.getRoomStatusForTests().kind, scenario.state);
      assert.equal(fixture.warningCalls.some(([message]) => /unsaved editor changes remain/i.test(message)), !scenario.excluded);
    });
  }
}

test("R2 native Save previews the selected capture scope and respects a no-op receipt", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-r2-native-save-"));
  const fixture = createNativeSaveFixture(root, { provider: "r2", preview: nativePreview(), saveResult: { ok: true, status: "already-saved" } });
  fixture.vscode.quickPickResponses.splice(1, 1, [{ id: "hauler_content" }], "All tagged local OCI images");
  fixture.vscode.infoResponses.push("Save");
  assert.equal(await fixture.extension.__test__.saveRoom(), "already-saved");
  const calls = fixture.spawnHarness.calls.filter((call) => call.args[0] === "snapshot" && !["homebrew-capabilities", "agent-save-status"].includes(call.args[1]));
  assert.deepEqual(calls.map((call) => call.args[1]), ["preview", "create"]);
  assert.ok(calls.every((call) => call.args.includes("--all-images")));
});

test("logical JAT inspection opens logs when requested", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-inspect-logs-"));
  const fixture = createLogicalSnapshotFixture(root);
  let shown = false;
  fixture.extension.__test__.setOutputChannelForTests({ appendLine() {}, info() {}, warn() {}, error() {}, show() { shown = true; } });
  fixture.vscode.infoResponses.push("Show Logs");
  await fixture.extension.__test__.inspectLogicalSnapshot(fixture.jat);
  assert.equal(shown, true);
});

test("contextless disconnect asks for a connection and cancellation does not log out", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-disconnect-pick-"));
  const { vscode, statusItem } = createVscodeMock(root);
  const spawnHarness = createSpawnHarness(({ args }) => {
    if (args[0] === "dimensions") return { stdout: JSON.stringify({ ok: true, dimensions: [{ id: "backup", provider: "minio", connection_id: "home", projects: [] }], connections: [{ id: "home", display_name: "Home", provider: "minio" }] }) };
    throw new Error(`unexpected operation ${args[0]}`);
  });
  const extension = loadExtension(vscode, spawnHarness.spawn);
  extension.__test__.setStatusItem(statusItem);
  assert.equal(await extension.__test__.disconnectStorage(), "cancelled");
  assert.equal(spawnHarness.calls.some((call) => call.args[0] === "auth" && call.args[1] === "logout"), false);
});

test("ready native encryption recovery actions are provider-scoped to MinIO and S3, never R2", () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-recovery-menu-"));
  const { vscode } = createVscodeMock(root);
  const extension = loadExtension(vscode, () => { throw new Error("spawn must not run"); });
  const provider = new extension.__test__.HierarchyRoomsProvider();
  const minio = provider.getTreeItem({ kind: "dimension", id: "a", provider: "minio", encryption_state: "ready", dimension: { id: "a", provider: "minio" } });
  const s3 = provider.getTreeItem({ kind: "dimension", id: "s3", provider: "s3", encryption_state: "ready", dimension: { id: "s3", provider: "s3" } });
  const r2 = provider.getTreeItem({ kind: "dimension", id: "b", provider: "r2", encryption_state: "ready", dimension: { id: "b", provider: "r2" } });
  const action = require("./package.json").contributes.menus["view/item/context"].find((item) => item.command === "joshRoom.exportRecovery");
  assert.equal(minio.contextValue, "dimension-minio-ready");
  assert.equal(s3.contextValue, "dimension-s3-ready");
  assert.equal(r2.contextValue, "dimension-ready");
  assert.match(action.when, /dimension-minio-ready/);
  assert.match(action.when, /dimension-s3-ready/);
  assert.doesNotMatch(require("./package.json").contributes.commands.find((command) => command.command === "joshRoom.initializeEncryption").title, /MinIO/);
});

test("Save Current Room offers component customization on every Save", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-save-scope-"));
  const fixture = createNativeSaveFixture(root, { preview: nativePreview(), saveResult: { ok: true, status: "saved" } });
  fixture.vscode.infoResponses.push("Save", undefined, "Save", undefined);
  assert.equal(await fixture.extension.__test__.saveRoom(), "saved");
  fixture.vscode.quickPickResponses.push([]);
  assert.equal(await fixture.extension.__test__.saveRoom({ current: true }), "saved");
  const creates = fixture.spawnHarness.calls.filter((call) => call.args[0] === "snapshot" && call.args[1] === "create");
  assert.equal(creates.length, 2);
  assert.ok(creates.every((call) => !call.args.includes("--all-images")));
});

test("Save Current Room rejects a marker bound to a different folder", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-save-wrong-binding-"));
  const fixture = createNativeSaveFixture(root, { preview: nativePreview(), saveResult: { ok: true, status: "saved" } });
  writeMarker(root, { dimension_id: "backup", workspace_path_sha256: "a".repeat(64) });
  await assert.rejects(fixture.extension.__test__.saveRoom({ current: true }), /not bound to this folder/);
  assert.equal(fixture.spawnHarness.calls.some((call) => call.args[0] === "snapshot"), false);
});

test("a symlinked Room keeps a trusted binding through activation tracking and Save Current Room", async () => {
  const real = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-save-symlink-real-")));
  const link = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-save-symlink-")), "room");
  fs.symlinkSync(real, link, "junction");
  const policySha = require("./dirty").loadCapturePolicy(real).sha256;
  const fixture = createNativeSaveFixture(link, {
    preview: nativePreview(),
    saveResult: { ok: true, status: "already-saved" },
    // The controller reports the Path.resolve() hash of the real folder.
    statusResult: { ok: true, state: "changed", path_matches: true, signature_matches: false, policy_matches: true,
      workspace_path_sha256: sha256Hex(real), workspace_signature: "c".repeat(64),
      signature_algorithm: "josh-room-stat-v1", capture_policy_sha256: policySha },
  });
  writeStatMarker(real, { project_id: "demo-room", display_name: "Demo Room" });
  await fixture.extension.__test__.startDirtyTracking({ subscriptions: [] });
  // A trusted binding reports the change; an untrusted one would fall back to unknown.
  assert.equal(fixture.extension.__test__.getRoomStatusForTests().kind, "dirty");
  assert.doesNotMatch(String(fixture.statusItem.tooltip), /not trusted/);
  fixture.vscode.openDialogResponses.length = 0;
  fixture.vscode.quickPickResponses.splice(0, 1);
  fixture.vscode.infoResponses.push("Save");
  assert.equal(await fixture.extension.__test__.saveRoom({ current: true }), "already-saved");
  assert.ok(fixture.spawnHarness.calls.some((call) => call.args[0] === "snapshot" && call.args[1] === "create"));
});

test("R2 native Save of the open folder ignores controller marker writes and tracks later changes", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-r2-save-tracking-"));
  const policySha = require("./dirty").loadCapturePolicy(root).sha256;
  const markerTemp = { fsPath: path.join(root, ".josh-room.kqo_fyrj") };
  const workspaceWatcher = () => fixture.watcherCallbacks.find((item) => item.pattern.pattern === "**/*");
  const fixture = createNativeSaveFixture(root, {
    provider: "r2",
    preview: nativePreview({ previous_entry_count: 3, rcc_capture_pending: false }),
    saveResult: {
      ok: true, status: "saved", project_id: "demo-room", snapshot_id: "jat-2", dimension_id: "backup",
      encryption_domain_id: "domain-a", workspace_signature: "c".repeat(64),
      signature_algorithm: "josh-room-stat-v1", capture_policy_sha256: policySha,
    },
    onSave: (_args, { root: saveRoot }) => {
      // The controller writes the marker through a root-level mkstemp file.
      workspaceWatcher().didCreate(markerTemp);
      writeStatMarker(saveRoot, { snapshot_id: "jat-2", workspace_signature: "c".repeat(64), capture_policy_sha256: policySha });
      workspaceWatcher().didDelete(markerTemp);
    },
  });
  fixture.vscode.infoResponses.push("Save", undefined);
  assert.equal(await fixture.extension.__test__.saveRoom(), "saved");
  // VS Code may deliver the same events after Save returns.
  await workspaceWatcher().didCreate(markerTemp);
  await workspaceWatcher().didDelete(markerTemp);
  assert.equal(fixture.extension.__test__.getRoomStatusForTests().kind, "clean");
  await workspaceWatcher().didCreate({ fsPath: path.join(root, "src", "from-terminal.py") });
  assert.equal(fixture.extension.__test__.getRoomStatusForTests().kind, "dirty");
});

test("composition native inventory protocol keeps chosen source and credentials offline", async (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "composition-session-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const mock = createVscodeMock(root);
  mock.openDialogResponses.push([{ fsPath: root }]);
  mock.quickPickResponses.push({ action: "review" }, { action: "finish" });
  const harness = createSpawnHarness(({ args, options, child }) => {
    assert.equal(args[0], "composition");
    assert.equal(args[1], "inventory");
    assert.equal(options.cwd, path.join(__dirname, "runtime", "controller"));
    assert.equal(options.env.JOSH_ROOM_PROVIDER_CREDENTIALS, undefined);
    child.stdin.write = (line) => {
      const request = JSON.parse(line);
      const result = request.action === "page"
        ? { ok: true, status: "complete", directories_indexed: 10000, candidates: [], next: null }
        : { ok: true, status: "complete", directories_indexed: 10000 };
      setImmediate(() => child.stdout.emit("data", Buffer.from(JSON.stringify(result) + "\n")));
    };
    child.stdin.end = () => setImmediate(() => child.closeWith({ stdout: JSON.stringify({ ok: true }) }));
    return { autoClose: false };
  });
  const extension = loadExtension(mock.vscode, harness.spawn);
  extension.__test__.setStatusItem(mock.statusItem);
  extension.__test__.setExtensionContextForTests({ secrets: { get: async () => { throw new Error("unexpected secret read"); } } });
  assert.equal(await extension.__test__.splitWorkspace(), "preview-only");
  assert.equal(harness.calls.length, 1);
  assert.ok(mock.quickPickCalls[0].items.length <= 56);
});

test("composition cancel and Workspace Trust gates do not start controller work", async () => {
  const mock = createVscodeMock(os.tmpdir());
  const harness = createSpawnHarness(() => { throw new Error("controller must not run"); });
  const extension = loadExtension(mock.vscode, harness.spawn);
  assert.equal(await extension.__test__.splitWorkspace(), "cancelled");
  mock.vscode.workspace.isTrusted = false;
  await assert.rejects(extension.__test__.splitWorkspace(), /Workspace Trust/);
  assert.equal(harness.calls.length, 0);
});

for (const name of [".josh-room-composition.json", ".josh-room-split.json"]) {
  test(`composition admission blocks native Save before runtime and provider work: ${name}`, async (t) => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), "composition-admission-"));
    t.after(() => fs.rmSync(root, { recursive: true, force: true }));
    fs.writeFileSync(path.join(root, name), "synthetic-sensitive-sentinel");
    fs.writeFileSync(path.join(root, ".josh-roomignore"), `${name}/**\n`);
    const mock = createVscodeMock(root);
    mock.openDialogResponses.push([{ fsPath: root }]);
    const harness = createSpawnHarness(() => { throw new Error("no controller or provider work allowed"); });
    const extension = loadExtension(mock.vscode, harness.spawn);
    await assert.rejects(extension.__test__.saveRoom({ forceCreate: true }), /Composed Save is blocked/);
    assert.equal(harness.calls.length, 0);
    assert.equal(fs.readFileSync(path.join(root, name), "utf8"), "synthetic-sensitive-sentinel");
    assert.equal(mock.quickPickCalls.length, 0);
  });
}

test("Room and Logical JAT serve commands expose honest content/fileserver labels in root and template manifests", () => {
  for (const manifestPath of ["vscode-extension/package.json", "templates/room/vscode-extension/package.json"]) {
    const manifest = JSON.parse(fs.readFileSync(path.join(__dirname, "..", manifestPath), "utf8"));
    const commandsById = new Map(manifest.contributes.commands.map((cmd) => [cmd.command, cmd]));
    assert.equal(commandsById.get("joshRoom.serve")?.title, "Serve Room Content…");
    assert.equal(commandsById.get("joshRoom.serveLogicalSnapshot")?.title, "Serve Recovery Point…");
    assert.ok(manifest.activationEvents.includes("onCommand:joshRoom.serveLogicalSnapshot"));
    assert.equal(
      manifest.contributes.commands.some((cmd) => /Serve Room Images/i.test(cmd.title)),
      false,
      `${manifestPath} must not keep misleading Serve Room Images label`,
    );
    const contexts = manifest.contributes.menus["view/item/context"];
    assert.ok(contexts.some((item) => item.command === "joshRoom.serve" && item.when.includes("viewItem == room")));
    assert.ok(contexts.some(item => item.submenu === "joshRoom.export" && item.when.includes("logical-jat")));
    assert.ok(manifest.contributes.menus["joshRoom.export"].some(item => item.command === "joshRoom.serveLogicalSnapshot"));
  }
});

test("Serve this Logical JAT command reuses serveRoom for files/both modes and enforces Workspace Trust", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-serve-logical-ux-"));
  try {
    const regMock = createVscodeMock(root);
    const regExt = loadExtension(regMock.vscode, () => { throw new Error("spawn must not run on activate"); });
    regExt.__test__.setStatusItem(regMock.statusItem);
    regExt.activate({
      extensionPath: root,
      globalStorageUri: { fsPath: root },
      subscriptions: [],
      secrets: { get: async () => undefined },
    });
    assert.equal(typeof regMock.commandCallbacks.get("joshRoom.serveLogicalSnapshot"), "function");

    const fixture = createLogicalSnapshotFixture(root);
    const { vscode } = fixture;
    const terminals = [];

    for (const chosenMode of ["files", "registry", "both", "auto"]) {
      terminals.length = 0;
      const modeItem = fixture.extension.__test__.JAT_SERVE_MODES.find((item) => item.mode === chosenMode);
      vscode.quickPickResponses.push(modeItem);
      const outcome = await fixture.extension.__test__.serveRoom(fixture.jat, {
        startRegistry: async (options) => {
          terminals.push(options);
          return "started";
        },
      });
      assert.equal(outcome, "started");
      assert.equal(terminals.length, 1);
      assert.equal(terminals[0].mode, chosenMode);
      assert.deepEqual(terminals[0].args, [
        "snapshot", "serve", "demo-room", "--snapshot", fixture.snapshotId, "--mode", chosenMode, "--dimension", "backup",
      ]);
      assert.match(fixture.quickPickCalls.at(-1).options.placeHolder, /ports selected by JAT/);
    }

    // Untrusted workspace must be blocked before any controller call
    vscode.workspace.isTrusted = false;
    const callsBefore = fixture.spawnHarness.calls.length;
    await assert.rejects(
      fixture.extension.__test__.serveRoom(fixture.jat),
      /Workspace Trust/,
    );
    assert.equal(fixture.spawnHarness.calls.length, callsBefore);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test("Fileserver notification copies the reported endpoint and updates its dynamic port", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-fileserver-copy-"));
  try {
    const haul = path.join(root, "files.capsule.tar.zst");
    const { vscode, statusItem, infoCalls } = createVscodeMock(root);
    const copied = [];
    vscode.env = { clipboard: { writeText: async (text) => { copied.push(text); } } };
    vscode.infoResponses.push("Copy Fileserver URL");
    const extension = loadExtension(vscode, () => { throw new Error("serve must not spawn a controller"); });
    extension.__test__.setStatusItem(statusItem);
    vscode.openDialogResponses.push([{ fsPath: haul }]);
    vscode.quickPickResponses.push(extension.__test__.JAT_SERVE_MODES[1]);

    assert.equal(await extension.__test__.jatServe(), "started");
    assert.ok(infoCalls[0].includes("Copy Fileserver URL"));
    assert.deepEqual(copied, ["http://127.0.0.1:41257"]);
    assert.match(statusItem.text, /Files :41257/);
    assert.match(statusItem.text, /all interfaces/);
    assert.match(infoCalls[0][0], /listening on all interfaces/);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test("artifact Serve wording distinguishes all-interface files from loopback registry and optional loopback files", async (t) => {
  for (const [mode, bind, scope] of [["both", "all-interfaces", "all interfaces"], ["files", "loopback", "localhost only"]]) {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-serve-scope-"));
    t.after(() => fs.rmSync(root, { recursive: true, force: true }));
    const { vscode, statusItem, infoCalls } = createVscodeMock(root);
    const endpoints = { ...syntheticServeEndpoints(mode), fileserver_bind: bind };
    const extension = loadExtension(vscode, () => { throw new Error("no direct spawn"); }, {
      waitForServeStartup: async () => endpoints,
    });
    extension.__test__.setStatusItem(statusItem);
    vscode.openDialogResponses.push([{ fsPath: path.join(root, "demo.haul") }]);
    vscode.quickPickResponses.push(extension.__test__.JAT_SERVE_MODES.find((item) => item.mode === mode));
    assert.equal(await extension.__test__.jatServe(), "started");
    assert.ok(statusItem.text.includes(scope));
    assert.ok(infoCalls[0][0].includes(`listening on ${scope}`));
    if (mode === "both") {
      assert.match(infoCalls[0][0], /registry listening on localhost only/);
      assert.match(infoCalls[0][0], /http:\/\/127\.0\.0\.1:41257/);
      assert.match(statusItem.text, /Registry :41258/);
    }
  }
});

test("Serve reports controller export failure without waiting for a startup endpoint", async (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-serve-exit-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const { vscode, statusItem, errorCalls } = createVscodeMock(root);
  let launch;
  vscode.window.createTerminal = ({ env }) => ({
    show() {},
    sendText(command) {
      launch = command;
      fs.writeFileSync(env.JOSH_ROOM_RESULT_FILE, JSON.stringify({
        ok: false, error: "portable-export-failed", diagnostic: "portable export requires more free disk space",
      }));
    },
    dispose() {},
  });
  const extension = loadExtension(vscode, () => { throw new Error("no direct spawn"); }, {
    waitForServeStartup: require("./registry").waitForServeStartup,
  });
  extension.__test__.setStatusItem(statusItem);
  vscode.openDialogResponses.push([{ fsPath: path.join(root, "demo.haul") }]);
  vscode.quickPickResponses.push(extension.__test__.JAT_SERVE_MODES[1]);
  const began = Date.now();
  assert.equal(await extension.__test__.jatServe(), "failed");
  assert.ok(Date.now() - began < 1000);
  assert.match(errorCalls[0][0], /more free disk space/);
  assert.ok(launch.includes("--fileserver-port") && launch.includes("--registry-port") && launch.includes("--startup-file"));
});

test("Serve terminal wrapper preserves Windows quoting and writes a completion marker", () => {
  const { vscode } = createVscodeMock(os.tmpdir());
  const extension = loadExtension(vscode, () => { throw new Error("no spawn"); });
  const launch = extension.__test__.buildServeTerminalLaunch(
    { command: "C:\\Program Files\\RCC\\rcc.exe", args: () => ["a'b", "$literal"] },
    [], {}, "receipt.json", "C:\\private\\command-exit.txt", "win32",
  );
  assert.equal(launch.shellPath, "powershell.exe");
  assert.match(launch.command, /^& 'powershell.exe'/);
  assert.ok(launch.command.includes("a''''b"));
  assert.ok(launch.command.includes("$literal"));
  assert.match(launch.command, /WriteAllText.*command-exit.txt/);
});

test("fallback Serve detects command exit without receipts or shell integration", { skip: process.platform === "win32" }, async (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-serve-fallback-exit-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const { vscode, statusItem, errorCalls } = createVscodeMock(root);
  let options;
  vscode.window.createTerminal = (value) => {
    options = value;
    return {
      show() {},
      sendText(command) {
        const child = require("node:child_process").spawnSync(options.shellPath, ["-c", command], { timeout: 5000 });
        assert.equal(child.status, 7);
        assert.equal(fs.readFileSync(path.join(path.dirname(options.env.JOSH_ROOM_RESULT_FILE), "command-exit.txt"), "utf8").trim(), "7");
      },
      dispose() {},
    };
  };
  const extension = loadExtension(vscode, () => { throw new Error("no direct spawn"); }, {
    waitForServeStartup: require("./registry").waitForServeStartup,
  });
  extension.__test__.setStatusItem(statusItem);
  extension.__test__.setRuntimeForTests({
    command: process.execPath, args: () => ["-e", "process.exit(7)"], env: {}, jatRoot: root,
  });
  vscode.openDialogResponses.push([{ fsPath: path.join(root, "demo.haul") }]);
  vscode.quickPickResponses.push(extension.__test__.JAT_SERVE_MODES[1]);
  const began = Date.now();
  assert.equal(await extension.__test__.jatServe(), "failed");
  assert.ok(Date.now() - began < 1000);
  assert.match(errorCalls[0][0], /command exited before readiness/);
});

test("Serve interruption writes completion before returning to an open interactive shell", { skip: process.platform !== "linux" }, (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-serve-interrupt-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const { vscode } = createVscodeMock(root);
  const extension = loadExtension(vscode, () => { throw new Error("no spawn"); });
  const started = path.join(root, "started");
  const completion = path.join(root, "command-exit.txt");
  const launch = extension.__test__.buildServeTerminalLaunch({
    command: process.execPath,
    args: () => ["-e", `require('fs').writeFileSync(${JSON.stringify(started)}, 'ready'); setInterval(() => {}, 1000)`],
  }, [], {}, "receipt.json", completion);
  const script = `
import os, pty, signal, sys, time
pid, master = pty.fork()
if pid == 0:
    os.execv('/bin/sh', ['/bin/sh', '-i'])
def await_file(path):
    end = time.monotonic() + 3
    while not os.path.exists(path):
        if time.monotonic() > end:
            raise AssertionError('interactive Serve completion timed out')
        time.sleep(.02)
try:
    os.write(master, (sys.argv[1] + '\\n').encode())
    await_file(sys.argv[2])
    os.write(master, b'\\x03')
    await_file(sys.argv[3])
finally:
    foreground = os.tcgetpgrp(master)
    for group in set([foreground, pid]):
        if group > 0:
            try: os.killpg(group, signal.SIGKILL)
            except ProcessLookupError: pass
    os.waitpid(pid, 0)
    os.close(master)
`;
  require("node:child_process").execFileSync("python3", ["-c", script, launch.command, started, completion], { timeout: 8000 });
  assert.ok(fs.existsSync(completion));
});

function agentSessionsFixture({ profiles, sessions, discoveryOverrides } = {}) {
  const fixture = createVscodeMock(__dirname);
  const scope = { id: "demo-room", dimension_id: "synthetic-dimension" };
  const profile = { profile_ref: "a".repeat(64), scope: "personal", tools: ["codex"], state: "configured" };
  const session = {
    provider_session_id: "11111111-1111-4111-8111-111111111111", tool: "codex", cwd_matches: true,
    native_resume_verified: false,
    t3_import: { state: "requires-verified-owned-server", new_t3_thread_id: null, original_t3_identity_restored: false },
    preview: "private-transcript-sentinel", profile_root: "/private/profile-root-sentinel",
  };
  const spawnHarness = createSpawnHarness(({ args }) => {
    assert.equal(args[0], "agents");
    if (args[1] === "room-status") return { stdout: JSON.stringify({
      ok: true, state: "room-status", profiles: profiles || [profile],
      capabilities: { providers: { t3: { capture: "blocked" }, codex: { capture: "history-only" }, claude: { capture: "history-only" } } },
      native_resume_verified: false, original_t3_identity_restored: false,
    }) };
    if (args[1] === "discover") return { stdout: JSON.stringify({
      ok: true, state: "history-discovered", tool: "codex", scope: "personal", sessions: sessions || [session],
      native_resume_verified: false, original_t3_identity_restored: false, ...discoveryOverrides,
    }) };
    throw new Error("Unexpected agent operation");
  });
  const extension = loadExtension(fixture.vscode, spawnHarness.spawn);
  extension.__test__.setRuntimeForTests({ command: "/synthetic/controller", args: (args) => args, env: {} });
  extension.__test__.setExtensionContextForTests({ secrets: { get: async () => { throw new Error("agents must not read extension credentials"); } } });
  return { ...fixture, extension, spawnHarness, scope, profile, session };
}

test("Room Agent Sessions requires explicit Room context without runtime or catalog reads", async () => {
  const fixture = agentSessionsFixture();
  assert.equal(await fixture.extension.__test__.agentSessionsStatus(), "unavailable");
  assert.deepEqual(fixture.spawnHarness.calls, []);
  assert.match(fixture.infoCalls[0][0], /Choose a Room in Josh Rooms/);
});

test("Room Agent Sessions status is scoped, read-only, and does not discover after dismissal", async () => {
  const fixture = agentSessionsFixture();
  assert.equal(await fixture.extension.__test__.agentSessionsStatus({ project: fixture.scope }), "inspected");
  assert.equal(fixture.spawnHarness.calls.length, 1);
  const call = fixture.spawnHarness.calls[0];
  assert.deepEqual(call.args, ["agents", "room-status", "--dimension", "synthetic-dimension", "--room", "demo-room", "--workspace", __dirname, "--json"]);
  assert.equal(call.options.env.JOSH_ROOM_PROVIDER_CREDENTIALS, undefined);
  assert.match(fixture.infoCalls[0][0], /Original T3 app-thread restoration is unavailable/);
  assert.match(fixture.infoCalls[0][0], /Save and Enter do not include agent state/);
  assert.deepEqual(fixture.quickPickCalls, []);
});

test("Room Agent Sessions discovers native identities without private roots, previews, or imports", async () => {
  const fixture = agentSessionsFixture();
  fixture.infoResponses.push("Discover native history");
  fixture.quickPickResponses.push({ provider_session_id: fixture.session.provider_session_id });
  assert.equal(await fixture.extension.__test__.agentSessionsStatus(fixture.scope), "discovered");
  assert.equal(fixture.spawnHarness.calls.length, 2);
  const discovery = fixture.spawnHarness.calls[1];
  assert.deepEqual(discovery.args, ["agents", "discover", "--dimension", "synthetic-dimension", "--room", "demo-room", "--workspace", __dirname, "--profile-ref", "a".repeat(64), "--tool", "codex", "--json"]);
  assert.equal(discovery.options.env.JOSH_ROOM_PROVIDER_CREDENTIALS, undefined);
  const visible = JSON.stringify([fixture.infoCalls, fixture.quickPickCalls, fixture.logLines]);
  assert.doesNotMatch(visible, /private-transcript-sentinel|private\/profile-root-sentinel|--profile-root/);
  assert.match(fixture.infoCalls.at(-1)[0], /No T3 import was performed/);
  assert.match(fixture.infoCalls.at(-1)[0], /new T3 app-thread ID/);
  assert.match(fixture.infoCalls.at(-1)[0], /does not restore the original T3 identity/);
  assert.match(fixture.infoCalls.at(-1)[0], /Native continuation is unverified/);
  assert.equal(fixture.spawnHarness.calls.some((call) => call.args.some((arg) => /import|resume|turn|catalog/.test(arg))), false);
});

test("Room Agent Sessions uses opaque profile choices and cancels before discovery", async () => {
  const profile = { profile_ref: "a".repeat(64), scope: "personal", tools: ["codex"], state: "configured" };
  const fixture = agentSessionsFixture({ profiles: [profile, { ...profile, profile_ref: "b".repeat(64), scope: "work", profile_root: "/private/never-display" }] });
  fixture.infoResponses.push("Discover native history");
  assert.equal(await fixture.extension.__test__.agentSessionsStatus(fixture.scope), "cancelled");
  assert.equal(fixture.spawnHarness.calls.length, 1);
  assert.deepEqual(fixture.quickPickCalls[0].items.map((item) => item.label), ["personal profile aaaaaaaa", "work profile bbbbbbbb"]);
  assert.doesNotMatch(JSON.stringify(fixture.quickPickCalls), /private\/never-display/);
});

test("Room Agent Sessions chooses only an authorized tool and refuses busy profiles", async () => {
  const profile = { profile_ref: "a".repeat(64), scope: "personal", tools: ["codex", "claude"], state: "configured" };
  const fixture = agentSessionsFixture({ profiles: [profile] });
  fixture.infoResponses.push("Discover native history");
  assert.equal(await fixture.extension.__test__.agentSessionsStatus(fixture.scope), "cancelled");
  assert.equal(fixture.spawnHarness.calls.length, 1);
  assert.deepEqual(fixture.quickPickCalls[0].items.map((item) => item.label), ["Codex CLI", "Claude Code"]);
  const busy = agentSessionsFixture({ profiles: [{ ...profile, state: "busy" }] });
  assert.equal(await busy.extension.__test__.agentSessionsStatus(busy.scope), "inspected");
  assert.equal(busy.infoCalls[0].includes("Discover native history"), false);
  assert.match(busy.infoCalls[0][0], /Busy or unavailable profiles/);
});

test("Room Agent Sessions passes the chosen opaque profile and rejects continuation claims", async () => {
  const profile = { profile_ref: "a".repeat(64), scope: "personal", tools: ["codex"], state: "configured" };
  const fixture = agentSessionsFixture({ profiles: [profile, { ...profile, profile_ref: "b".repeat(64) }] });
  fixture.infoResponses.push("Discover native history");
  fixture.quickPickResponses.push({ profile_ref: "b".repeat(64) });
  assert.equal(await fixture.extension.__test__.agentSessionsStatus(fixture.scope), "discovered");
  const args = fixture.spawnHarness.calls[1].args;
  assert.equal(args[args.indexOf("--profile-ref") + 1], "b".repeat(64));
  const unsupported = agentSessionsFixture({ discoveryOverrides: { native_resume_verified: true } });
  unsupported.infoResponses.push("Discover native history");
  await assert.rejects(unsupported.extension.__test__.agentSessionsStatus(unsupported.scope), /unsupported history receipt/);
  assert.deepEqual(unsupported.quickPickCalls, []);
});

function agentRecoveryFixture({ profiles, receiptOverrides, sessions, captures, statusOverrides,
  captureOverrides, verifyOverrides, restoreOverrides } = {}) {
  const mock = createVscodeMock(__dirname);
  const profile = { profile_ref: "a".repeat(64), scope: "personal", state: "configured",
    tools: ["codex"], room_reference_allowed: true, profile_root: "/private/never-show" };
  const session = { provider_session_id: "11111111-1111-4111-8111-111111111111",
    tool: "codex", cwd_matches: true, preview: "private-history-never-show" };
  const point = "older-recovery-point";
  const project = { id: "demo-room", dimension_id: "backup", latest: "newer-recovery-point",
    snapshots: [{ snapshot_id: point, payload_kind: "room-store-v1" }] };
  const row = { project, snapshot: project.snapshots[0], snapshot_id: point };
  const receipt = { ok: true, history_only: true, native_resume_verified: false,
    original_t3_identity_restored: false, ...receiptOverrides };
  const capture = { profile: "personal", tool: "codex", scope: "personal", created_at: "2026-11-22T12:34:56+00:00",
    capture_id: "c".repeat(64), content_sha256: "d".repeat(64), legacy: false, capture_closed: false };
  const harness = createSpawnHarness(({ args }) => {
    assert.equal(args[0], "agents", "agent recovery must not load catalog through the VSIX credential path");
    if (args[1] === "room-status") return { stdout: JSON.stringify({ ok: true, profiles: profiles || [profile] }) };
    if (args[1] === "recovery-status") return { stdout: JSON.stringify({ ...receipt,
      state: "history-reference", contract_version: 2, format: "josh-room.agent-references.v2",
      entries: captures || [capture], ...statusOverrides }) };
    if (args[1] === "recovery-capture") return { stdout: JSON.stringify({ ...receipt, state: "history-reference",
      capture_id: capture.capture_id, created: true, noop: false, data_uploaded: 128, ...captureOverrides }) };
    if (args[1] === "recovery-verify") return { stdout: JSON.stringify({ ...receipt, sessions: sessions || [session],
      capture_id: args[args.indexOf("--capture-id") + 1], ...verifyOverrides }) };
    if (args[1] === "recovery-restore") return { stdout: JSON.stringify({ ...receipt, state: "history-materialized",
      capture_id: args[args.indexOf("--capture-id") + 1], ...restoreOverrides }) };
    throw new Error("Unexpected agent recovery operation");
  });
  const extension = loadExtension(mock.vscode, harness.spawn);
  extension.__test__.setRuntimeForTests({ command: "/synthetic/controller", args: (args) => args, env: {} });
  extension.__test__.setExtensionContextForTests({ secrets: { get: async () => {
    throw new Error("agent recovery must not copy VSIX credentials");
  } } });
  return { ...mock, extension, harness, profile, session, row, point, receipt, capture };
}

test("agent recovery commands are registered lazily on logical JAT rows", () => {
  const mock = createVscodeMock(__dirname);
  const extension = loadExtension(mock.vscode, () => { throw new Error("activation must not spawn"); });
  extension.__test__.setStatusItem(mock.statusItem);
  extension.__test__.setRuntimeReadinessForTests(new Promise(() => {}));
  extension.activate({ extensionPath: __dirname, globalStorageUri: { fsPath: __dirname }, subscriptions: [],
    secrets: { get: async () => { throw new Error("activation must not read secrets"); } } });
  for (const id of ["joshRoom.agentRecoveryStatus", "joshRoom.captureAgentRecovery", "joshRoom.restoreAgentRecovery"]) {
    assert.equal(typeof mock.commandCallbacks.get(id), "function");
    assert.ok(extensionPackageJson.activationEvents.includes(`onCommand:${id}`));
    assert.ok(extensionPackageJson.contributes.menus["view/item/context"]
      .some(entry => entry.submenu === "joshRoom.agentHistory" && entry.when.includes("logical-jat")));
    assert.ok(extensionPackageJson.contributes.menus["joshRoom.agentHistory"].some(entry => entry.command === id));
  }
});

test("agent recovery requires an explicit logical history row without catalog fallback", async () => {
  const fixture = agentRecoveryFixture();
  for (const item of [undefined, fixture.row.project, { ...fixture.row, snapshot_id: "latest" },
    { ...fixture.row, snapshot: { payload_kind: "legacy-jat-hauler-v1" } }]) {
    assert.equal(await fixture.extension.__test__.agentRecoveryStatus(item), "unavailable");
  }
  assert.deepEqual(fixture.harness.calls, []);
  assert.deepEqual(fixture.quickPickCalls, []);
});

test("agent recovery status binds the selected older point and stays metadata-only", async () => {
  const fixture = agentRecoveryFixture();
  assert.equal(await fixture.extension.__test__.agentRecoveryStatus(fixture.row), "inspected");
  assert.deepEqual(fixture.harness.calls[0].args, ["agents", "recovery-status", "--dimension", "backup",
    "--room", "demo-room", "--snapshot", fixture.point, "--json"]);
  assert.match(fixture.infoCalls[0][0], /History only/);
  assert.match(fixture.infoCalls[0][0], /continuation.*unverified/);
  assert.match(fixture.infoCalls[0][0], /Save and Enter do not include agent state/);
  assert.match(fixture.infoCalls[0][0], /Codex · 2026-11-22T12:34:56\+00:00 · c{12}…/);
  assert.deepEqual(fixture.quickPickCalls, []);
});

test("agent recovery absent and filtered-empty references cannot restore a capture", async () => {
  for (const statusOverrides of [{ state: "reference-absent", format: null, entries: [] }, { entries: [] }]) {
    const fixture = agentRecoveryFixture({ statusOverrides });
    assert.equal(await fixture.extension.__test__.restoreAgentRecovery(fixture.row), "unavailable");
    assert.deepEqual(fixture.harness.calls.map((call) => call.args[1]), ["room-status", "recovery-status"]);
    assert.deepEqual(fixture.quickPickCalls, []);
  }
});

test("agent recovery capture requires explicit reference opt-in before mutation", async () => {
  for (const changed of [{ room_reference_allowed: false }, { scope: "work" }, { state: "busy" }]) {
    const profile = { profile_ref: "a".repeat(64), scope: "personal", state: "configured",
      tools: ["codex"], room_reference_allowed: true, ...changed };
    const fixture = agentRecoveryFixture({ profiles: [profile] });
    assert.equal(await fixture.extension.__test__.captureAgentRecovery(fixture.row), "cancelled");
    assert.deepEqual(fixture.harness.calls.map((call) => call.args[1]), ["room-status"]);
    assert.match(fixture.infoCalls[0][0], /explicit Room history-reference permission/);
  }
});

test("agent recovery capture sends only an opaque profile selector after confirmation", async () => {
  const fixture = agentRecoveryFixture();
  fixture.infoResponses.push("Capture History Reference");
  assert.equal(await fixture.extension.__test__.captureAgentRecovery(fixture.row), "captured");
  assert.deepEqual(fixture.harness.calls[1].args, ["agents", "recovery-capture", "--dimension", "backup",
    "--room", "demo-room", "--snapshot", fixture.point, "--workspace", __dirname,
    "--profile-ref", fixture.profile.profile_ref, "--tool", "codex", "--json"]);
  assert.equal(fixture.harness.calls[1].options.env.JOSH_ROOM_PROVIDER_CREDENTIALS, undefined);
  assert.doesNotMatch(JSON.stringify([fixture.harness.calls.map((call) => call.args), fixture.infoCalls]), /private\/never-show/);
  const cancelled = agentRecoveryFixture();
  assert.equal(await cancelled.extension.__test__.captureAgentRecovery(cancelled.row), "cancelled");
  assert.equal(cancelled.harness.calls.length, 1);
});

test("agent recovery restore verifies the selected history then restores only its chosen UUID", async () => {
  const fixture = agentRecoveryFixture();
  fixture.quickPickResponses.push({ provider_session_id: fixture.session.provider_session_id });
  fixture.warningResponses.push("Restore Native History");
  assert.equal(await fixture.extension.__test__.restoreAgentRecovery(fixture.row), "restored");
  assert.deepEqual(fixture.harness.calls.map((call) => call.args[1]), ["room-status", "recovery-status", "recovery-verify", "recovery-restore"]);
  assert.deepEqual(fixture.harness.calls[1].args, ["agents", "recovery-status", "--dimension", "backup",
    "--room", "demo-room", "--snapshot", fixture.point, "--workspace", __dirname,
    "--profile-ref", fixture.profile.profile_ref, "--tool", "codex", "--json"]);
  for (const call of fixture.harness.calls.slice(2)) {
    assert.equal(call.args[call.args.indexOf("--capture-id") + 1], fixture.capture.capture_id);
  }
  const args = fixture.harness.calls[3].args;
  assert.equal(args[args.indexOf("--snapshot") + 1], fixture.point);
  assert.equal(args[args.indexOf("--session-id") + 1], fixture.session.provider_session_id);
  assert.match(fixture.warningCalls[0][0], /Existing files will not be overwritten/);
  assert.match(fixture.warningCalls[0][0], /does not resume a model/);
  assert.doesNotMatch(JSON.stringify([fixture.quickPickCalls, fixture.infoCalls, fixture.warningCalls]), /private-history-never-show|private\/never-show/);
});

test("agent recovery restore cancellation and unsupported receipts never materialize", async () => {
  const cancelled = agentRecoveryFixture();
  assert.equal(await cancelled.extension.__test__.restoreAgentRecovery(cancelled.row), "cancelled");
  assert.equal(cancelled.harness.calls.length, 3);
  const denied = agentRecoveryFixture();
  denied.quickPickResponses.push({ provider_session_id: denied.session.provider_session_id });
  assert.equal(await denied.extension.__test__.restoreAgentRecovery(denied.row), "cancelled");
  assert.equal(denied.harness.calls.length, 3);
  const unsupported = agentRecoveryFixture({ receiptOverrides: { native_resume_verified: true } });
  await assert.rejects(unsupported.extension.__test__.restoreAgentRecovery(unsupported.row), /unsupported history receipt/);
  assert.equal(unsupported.harness.calls.length, 2);
  assert.deepEqual(unsupported.quickPickCalls, []);
});

test("agent recovery rejects forged profile and session picker values", async () => {
  const profile = { profile_ref: "a".repeat(64), scope: "personal", state: "configured",
    tools: ["codex"], room_reference_allowed: true };
  const profiles = agentRecoveryFixture({ profiles: [profile, { ...profile, profile_ref: "b".repeat(64) }] });
  profiles.quickPickResponses.push({ profile_ref: "c".repeat(64) });
  await assert.rejects(profiles.extension.__test__.captureAgentRecovery(profiles.row), /currently authorized/);
  assert.equal(profiles.harness.calls.length, 1);
  const session = agentRecoveryFixture();
  session.quickPickResponses.push({ provider_session_id: "22222222-2222-4222-8222-222222222222" });
  await assert.rejects(session.extension.__test__.restoreAgentRecovery(session.row), /verified native session/);
  assert.equal(session.harness.calls.length, 3);
});

test("agent recovery explicitly selects among immutable captures before choosing a native UUID", async () => {
  const first = agentRecoveryFixture().capture;
  const second = { ...first, capture_id: "e".repeat(64), created_at: "2026-11-22T13:34:56.123456Z" };
  const fixture = agentRecoveryFixture({ captures: [first, second] });
  fixture.quickPickResponses.push({ capture_id: first.capture_id }, { provider_session_id: fixture.session.provider_session_id });
  fixture.warningResponses.push("Restore Native History");
  assert.equal(await fixture.extension.__test__.restoreAgentRecovery(fixture.row), "restored");
  assert.deepEqual(fixture.quickPickCalls[0].items.map((entry) => entry.capture_id), [first.capture_id, second.capture_id]);
  assert.match(fixture.quickPickCalls[0].options.placeHolder, /no latest capture/);
  for (const call of fixture.harness.calls.slice(2)) {
    assert.equal(call.args[call.args.indexOf("--capture-id") + 1], first.capture_id);
  }
  assert.equal(fixture.quickPickCalls[1].items[0].provider_session_id, fixture.session.provider_session_id);
});

test("agent recovery selects a single legacy capture by its stable explicit ID", async () => {
  const capture = { ...agentRecoveryFixture().capture, legacy: true, content_sha256: null };
  const fixture = agentRecoveryFixture({ captures: [capture], statusOverrides: { format: "josh-room.agent-references.v1" } });
  fixture.quickPickResponses.push({ provider_session_id: fixture.session.provider_session_id });
  fixture.warningResponses.push("Restore Native History");
  assert.equal(await fixture.extension.__test__.restoreAgentRecovery(fixture.row), "restored");
  assert.equal(fixture.quickPickCalls.length, 1);
  for (const call of fixture.harness.calls.slice(2)) {
    assert.equal(call.args[call.args.indexOf("--capture-id") + 1], capture.capture_id);
  }
});

test("agent recovery capture-picker cancellation and stale selection stop before verification", async () => {
  const first = agentRecoveryFixture().capture;
  const captures = [first, { ...first, capture_id: "e".repeat(64) }];
  const cancelled = agentRecoveryFixture({ captures });
  assert.equal(await cancelled.extension.__test__.restoreAgentRecovery(cancelled.row), "cancelled");
  assert.deepEqual(cancelled.harness.calls.map((call) => call.args[1]), ["room-status", "recovery-status"]);
  const stale = agentRecoveryFixture({ captures });
  stale.quickPickResponses.push({ capture_id: "f".repeat(64) });
  await assert.rejects(stale.extension.__test__.restoreAgentRecovery(stale.row), /currently retained/);
  assert.equal(stale.harness.calls.length, 2);
  assert.deepEqual(stale.warningCalls, []);
});

test("agent recovery rejects unknown contracts and malformed capture metadata before any picker", async () => {
  const capture = agentRecoveryFixture().capture;
  for (const statusOverrides of [{ contract_version: 1 }, { contract_version: 3 }, { contract_version: undefined },
    { format: "josh-room.agent-references.v3" }, { original_t3_identity_restored: undefined }]) {
    const fixture = agentRecoveryFixture({ statusOverrides });
    await assert.rejects(fixture.extension.__test__.restoreAgentRecovery(fixture.row), /unsupported reference status/);
    assert.equal(fixture.harness.calls.length, 2);
    assert.deepEqual(fixture.quickPickCalls, []);
  }
  for (const changed of [{ capture_id: "not-an-id" }, { capture_id: [capture.capture_id] },
    { content_sha256: [capture.content_sha256] }, { content_sha256: null }, { legacy: true },
    { created_at: "2026-02-30T12:34:56Z" }, { created_at: "2026-11-22T12:34:56" },
    { created_at: [capture.created_at] }, { capture_closed: "false" }, { tool: "claude" },
    { scope: "work" }, { profile: "/private/profile" }, { profile: ["personal"] }]) {
    const fixture = agentRecoveryFixture({ captures: [{ ...capture, ...changed }] });
    await assert.rejects(fixture.extension.__test__.restoreAgentRecovery(fixture.row), /unsupported capture history/);
    assert.equal(fixture.harness.calls.length, 2);
    assert.deepEqual(fixture.quickPickCalls, []);
  }
  const duplicate = agentRecoveryFixture({ captures: [capture, capture] });
  await assert.rejects(duplicate.extension.__test__.restoreAgentRecovery(duplicate.row), /unsupported capture history/);
});

test("agent recovery rejects mismatched verification or materialization capture identities", async () => {
  const mismatch = agentRecoveryFixture({ verifyOverrides: { capture_id: "f".repeat(64) } });
  await assert.rejects(mismatch.extension.__test__.restoreAgentRecovery(mismatch.row), /different capture identity/);
  assert.equal(mismatch.harness.calls.length, 3);
  assert.deepEqual(mismatch.quickPickCalls, []);
  const missing = agentRecoveryFixture({ verifyOverrides: { capture_id: undefined } });
  await assert.rejects(missing.extension.__test__.restoreAgentRecovery(missing.row), /different capture identity/);
  const restore = agentRecoveryFixture({ restoreOverrides: { capture_id: "f".repeat(64) } });
  restore.quickPickResponses.push({ provider_session_id: restore.session.provider_session_id });
  restore.warningResponses.push("Restore Native History");
  await assert.rejects(restore.extension.__test__.restoreAgentRecovery(restore.row), /different capture identity/);
  assert.equal(restore.infoCalls.length, 0);
});

test("agent recovery reports unchanged capture as already retained without an upload", async () => {
  const fixture = agentRecoveryFixture({ captureOverrides: { noop: true, created: false, data_uploaded: 0 } });
  fixture.infoResponses.push("Capture History Reference");
  assert.equal(await fixture.extension.__test__.captureAgentRecovery(fixture.row), "captured");
  assert.match(fixture.infoCalls[1][0], /already retained/);
  assert.match(fixture.infoCalls[1][0], /No new data was uploaded/);
  for (const captureOverrides of [{ noop: true }, { noop: true, created: false, data_uploaded: 128 },
    { noop: true, created: false, data_uploaded: false }]) {
    const contradictory = agentRecoveryFixture({ captureOverrides });
    contradictory.infoResponses.push("Capture History Reference");
    await assert.rejects(contradictory.extension.__test__.captureAgentRecovery(contradictory.row), /unsupported no-op receipt/);
  }
});

test("recovery text stays pipe-only and absent from runtime files logs and progress", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-text-transport-"));
  try {
    const fixture = createVscodeMock(root);
    const content = "synthetic preview\n  indentation\n";
    const payload = Buffer.from(content).toString("base64");
    const result = { ok: true, text_preview: { state: "available", encoding: "base64-utf8", data: payload } };
    const spawnHarness = createSpawnHarness(({ options }) => {
      assert.equal(options.env.JOSH_ROOM_RESULT_FILE, undefined);
      return { stdout: JSON.stringify(result) };
    });
    const extension = loadExtension(fixture.vscode, spawnHarness.spawn);
    extension.__test__.setStatusItem(fixture.statusItem);
    extension.__test__.setOutputChannelForTests({
      info: line => fixture.logLines.push(line), warn: line => fixture.logLines.push(line),
      error: line => fixture.logLines.push(line), appendLine: line => fixture.logLines.push(line),
    });
    assert.deepEqual(await extension.__test__.runJoshRoom(["recovery", "inspect", "room", "--include-text"], root), result);
    assert.doesNotMatch(JSON.stringify([fixture.logLines, fixture.progressReports]), new RegExp(payload));
    assert.ok(!JSON.stringify(fixture.logLines).includes(content));
    assert.deepEqual(fs.readdirSync(root), []);
  } finally { fs.rmSync(root, { recursive: true, force: true }); }
});

test("legacy catalog disambiguates labels and copies only the selected repository name", async () => {
  const { vscode, quickPickCalls, infoCalls } = createVscodeMock(os.tmpdir());
  const extension = loadExtension(vscode);
  const writes = withClipboardRecorder(vscode);
  const names = ["library/tool", "nested/team/api", "other/api"];
  vscode.quickPickResponses.push({ name: names[1] });
  vscode.infoResponses.push("Copy Repository Name");
  await extension.__test__.showCatalogRepositories(names);
  assert.deepEqual(quickPickCalls[0].items.map(item => item.label), [
    "$(package) tool", "$(package) nested/team/api", "$(package) other/api",
  ]);
  assert.deepEqual(infoCalls[0].slice(1), ["Copy Repository Name"]);
  assert.deepEqual(writes, [names[1]]);
});

test("a mapped pull expires between image selection and clipboard copy", async () => {
  const { vscode, quickPickCalls } = createVscodeMock(os.tmpdir());
  const writes = withClipboardRecorder(vscode);
  const extension = loadExtension(vscode);
  const digest = "sha256:" + "b".repeat(64);
  const image = { stored_reference: "docker.io/library/tool:v1", display_label: "tool:v1", digest,
    pull_reference: "127.0.0.1:43211/library/tool@" + digest };
  const serve = { image_mapping: { schema_version: 1, images: [image] }, session_id: "unique",
    registry_bind: "loopback", registry_url: "http://127.0.0.1:43211" };
  vscode.quickPickResponses.push({ image }, { label: "Copy Pull Command" });
  let alive = true;
  await extension.__test__.showMappedImages(serve, () => { const previous = alive; alive = false; return previous; });
  assert.ok(quickPickCalls[1].items.some(item => item.label === "Copy Pull Command"));
  assert.deepEqual(writes, []);
});

test("expired, replaced or absent startup receipt disables the installed session's pull action", () => {
  const { vscode } = createVscodeMock(os.tmpdir());
  const { sessionIsActive } = loadExtension(vscode).__test__;
  const registry = require("./registry");
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "serve-session-"));
  try {
    const file = path.join(dir, "active.json");
    const receipt = { schema_version: 1, state: "ready", operation: "serve", pid: process.pid, session_id: "first",
      serve: { mode: "registry", registry_bind: "loopback", registry_url: "http://127.0.0.1:42345", fileserver_url: null, fileserver_bind: null } };
    fs.writeFileSync(file, JSON.stringify(receipt));
    const selected = registry.validateServeStartup(receipt);
    assert.equal(sessionIsActive(file, selected, () => false), true);
    assert.equal(sessionIsActive(file, selected, () => true), false);
    fs.writeFileSync(file, JSON.stringify({ ...receipt, session_id: "replaced" }));
    assert.equal(sessionIsActive(file, selected, () => false), false);
    fs.unlinkSync(file);
    assert.equal(sessionIsActive(file, selected, () => false), false);
  } finally { fs.rmSync(dir, { recursive: true, force: true }); }
});

test("Serve passes a private startup path and offers the active mapping or catalog fallback", async (t) => {
  for (const mapped of [true, false]) {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), "room-jat-mapping-"));
    t.after(() => fs.rmSync(root, { recursive: true, force: true }));
    fs.mkdirSync(path.join(root, "src/jat"), { recursive: true });
    fs.writeFileSync(path.join(root, "src/jat/cli.py"), "--startup-file");
    const { vscode, statusItem } = createVscodeMock(root);
    const writes = withClipboardRecorder(vscode);
    const digest = "sha256:" + "c".repeat(64);
    const registry = "http://127.0.0.1:45218";
    const name = "fixture/team/test";
    const image = { stored_reference: "example.test/base:v1", source_reference: "example.test/base:v1",
      display_label: "base:v1", digest, pull_reference: "127.0.0.1:45218/" + name + "@" + digest };
    let closed;
    let terminal;
    let startupPath;
    vscode.window.onDidCloseTerminal = (fn) => { closed = fn; return { dispose() {} }; };
    vscode.window.createTerminal = ({ env }) => {
      terminal = { show() {}, dispose() {}, sendText() {
        assert.equal(fs.statSync(path.dirname(startupPath)).mode & 0o077, 0);
        fs.writeFileSync(startupPath, JSON.stringify({
          schema_version: 1, operation: "serve", state: "ready", pid: process.pid, session_id: "owned",
          serve: { mode: "registry", registry_bind: "loopback", registry_url: registry,
            fileserver_url: null, fileserver_bind: null,
            ...(mapped ? { image_mapping: { schema_version: 1, images: [image] } } : {}) },
        }));
      } };
      return terminal;
    };
    const extension = loadExtension(vscode, undefined, {
      waitForServeStartup: require("./registry").waitForServeStartup,
      probeRegistry: async (url) => { assert.equal(url, registry); return { repositories: [name] }; },
    });
    extension.__test__.setRuntimeForTests({ command: "rcc", args: args => {
      startupPath = args[args.indexOf("--startup-file") + 1];
      assert.equal(args[args.indexOf("--fileserver-port") + 1], "0");
      assert.equal(args[args.indexOf("--registry-port") + 1], "0");
      return args;
    }, env: {}, jatRoot: root });
    extension.__test__.setStatusItem(statusItem);
    vscode.openDialogResponses.push([{ fsPath: path.join(root, "test.haul") }]);
    vscode.quickPickResponses.push({ mode: "registry" }, mapped ? { image } : { name }, { label: "Copy Pull Command" });
    vscode.infoResponses.push("Show Images", "Copy Repository Name");
    try {
      assert.equal(await extension.__test__.jatServe(), "started");
      assert.deepEqual(writes, [mapped ? "docker pull " + image.pull_reference : name]);
    } finally { closed?.(terminal); }
  }
});

test("3D launcher uses selected open Room root without Save or hydration", async t => {
  const base = fs.mkdtempSync(path.join(os.tmpdir(), "room-3d-command-"));
  t.after(() => fs.rmSync(base, { recursive: true, force: true }));
  const roots = ["one", "two"].map(name => { const root = path.join(base, name); fs.mkdirSync(root); writeMarker(root, { dimension_id: name }); return root; });
  const { vscode } = createVscodeMock(roots[0]);
  vscode.env = {};
  vscode.workspace.isTrusted = true;
  vscode.workspace.workspaceFolders = roots.map(root => ({ uri: { scheme: "file", fsPath: root } }));
  const extension = loadExtension(vscode, () => { throw new Error("Save/hydration must not run"); });
  extension.__test__.setRuntimeForTests(undefined);
  extension.__test__.setExtensionContextForTests({ extensionPath: base, globalStorageUri: { fsPath: base }, extension: { packageJSON: extensionPackageJson } });
  extension.__test__.setRuntimeReadinessForTests(Promise.resolve({
    rcc: { executable: "/test/managed-rcc" }, controller: { artifact: "sha256:" + "a".repeat(64) },
    controllerRoot: "/test/bundled-controller", mode: "managed",
  }));
  let launched;
  await extension.__test__.exploreRoom3D({ kind: "room", project: { id: "demo-room" }, dimension: { id: "two" } }, {
    launch: async options => { launched = options; return { active: false, dispose() {} }; },
  });
  assert.equal(launched.cwd, roots[1]);
  assert.equal(launched.runtime.command, "/test/managed-rcc");
  assert.equal(launched.runtime.env.JOSH_ROOM_PROVIDER_CREDENTIALS, undefined);
  await assert.rejects(extension.__test__.exploreRoom3D({ kind: "jat", project: { id: "demo-room" }, dimension: { id: "two" } }), /Open the entered Room/);
  vscode.env.remoteName = "dev-container";
  await assert.rejects(extension.__test__.exploreRoom3D(), /privately forward Room View/);
  vscode.env.remoteName = undefined;
  vscode.workspace.isTrusted = false;
  await assert.rejects(extension.__test__.exploreRoom3D(), /Workspace Trust/);
});

function roomViewCommandFixture(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "room-view-lifecycle-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  writeMarker(root);
  const { vscode, statusItem } = createVscodeMock(root);
  vscode.env = {}; vscode.UIKind = { Web: 2 };
  vscode.workspace.isTrusted = true;
  vscode.workspace.workspaceFolders = [{ uri: { scheme: "file", fsPath: root } }];
  vscode.CancellationTokenSource = class {
    constructor() {
      const events = new EventEmitter();
      this.token = { isCancellationRequested: false, onCancellationRequested: cb => {
        events.on("cancel", cb); return { dispose: () => events.off("cancel", cb) };
      } };
      this.cancel = () => { this.token.isCancellationRequested = true; events.emit("cancel"); };
    }
    dispose() {}
  };
  const extension = loadExtension(vscode, () => { throw new Error("unexpected controller operation"); });
  extension.__test__.setStatusItem(statusItem);
  return { root, vscode, statusItem, extension, item: { kind: "room", project: { id: "demo-room" }, dimension: { id: "archive" } } };
}

test("Room View removes ambient identity/cloud env and resets cold-start status", async t => {
  const { extension, item, statusItem } = roomViewCommandFixture(t);
  const names = ["JOSH_ROOM_IDENTITY", "JOSH_ROOM_RUNTIME_CREDENTIALS", "AWS_ACCESS_KEY_ID", "CLOUDFLARE_API_TOKEN"];
  const prior = names.map(name => process.env[name]);
  t.after(() => names.forEach((name, index) => { if (prior[index] === undefined) delete process.env[name]; else process.env[name] = prior[index]; }));
  names.forEach(name => { process.env[name] = "synthetic"; });
  await extension.__test__.exploreRoom3D(item, { launch: async options => {
    for (const name of names) assert.equal(options.runtime.env[name], undefined);
    statusItem.text = "$(sync~spin) Josh Room";
    return { active: false, async dispose() {} };
  } });
  assert.doesNotMatch(statusItem.text, /sync~spin/);
});

test("deactivate waits for in-flight launch and closes a session returned after cancellation", async t => {
  const { extension, item } = roomViewCommandFixture(t);
  let release;
  let started;
  const entered = new Promise(resolve => { started = resolve; });
  let disposed = false;
  const launch = extension.__test__.exploreRoom3D(item, { launch: async () => {
    started(); await new Promise(resolve => { release = resolve; });
    return { active: true, async dispose() { disposed = true; } };
  } });
  await entered;
  let stopFinished = false;
  const stop = extension.deactivate().then(() => { stopFinished = true; });
  await Promise.resolve(); assert.equal(stopFinished, false);
  release();
  await assert.rejects(launch, /cancelled/i);
  await stop;
  assert.equal(disposed, true);
});

test("Room View blocks web and unknown trust before runtime or workspace reads", async t => {
  const { extension, vscode } = roomViewCommandFixture(t);
  vscode.workspace.isTrusted = undefined;
  await assert.rejects(extension.__test__.exploreRoom3D(), /Workspace Trust/);
  vscode.workspace.isTrusted = true;
  vscode.env.uiKind = 2;
  await assert.rejects(extension.__test__.exploreRoom3D(), /VS Code for the web/);
});

test("Room View palette selects explicitly and concurrent launch is rejected", async t => {
  const { extension, vscode, root } = roomViewCommandFixture(t);
  const target = require("./room-view-target").roomViewTargets(vscode.workspace.workspaceFolders)[0];
  vscode.quickPickResponses.push(target);
  let release;
  let entered;
  const ready = new Promise(resolve => { entered = resolve; });
  const operation = extension.__test__.exploreRoom3D(undefined, { launch: async options => {
    assert.equal(options.cwd, root); entered(); await new Promise(resolve => { release = resolve; });
    return { active: false, async dispose() {} };
  } });
  await ready;
  await assert.rejects(extension.__test__.exploreRoom3D(), /already starting/);
  release(); await operation;
});

test("Room View repeats require explicit replacement, and public command ignores DI arguments", async t => {
  const fixture = roomViewCommandFixture(t);
  const { extension, vscode, item, root } = fixture;
  let stops = 0;
  let launches = 0;
  const options = { launch: async () => { launches += 1; return { active: true, async dispose() { stops += 1; } }; } };
  await extension.__test__.exploreRoom3D(item, options);
  await extension.__test__.exploreRoom3D(item, options);
  assert.equal(launches, 1); assert.equal(stops, 0);
  vscode.warningResponses.push("Stop and explore");
  await extension.__test__.exploreRoom3D(item, options);
  assert.equal(launches, 2); assert.equal(stops, 1);
  await extension.deactivate(); assert.equal(stops, 2);
  const callbacks = new Map();
  vscode.commands.registerCommand = (name, callback) => { callbacks.set(name, callback); return { dispose() {} }; };
  activateTestExtension(extension, root, vscode);
  vscode.workspace.isTrusted = undefined;
  let injected = false;
  await callbacks.get("joshRoom.explore3D")(item, { launch: () => { injected = true; } });
  assert.equal(injected, false);
});

test("review regression: deactivate invalidates the open picker", async t => {
  const { extension, vscode } = roomViewCommandFixture(t);
  const [target] = require("./room-view-target").roomViewTargets(vscode.workspace.workspaceFolders);
  const picker = Promise.withResolvers();
  vscode.window.showQuickPick = () => picker.promise;
  let launches = 0;
  const operation = extension.__test__.exploreRoom3D(undefined, {
    launch: async () => { launches++; return { active: true, dispose() {} }; },
  });
  await extension.deactivate();
  picker.resolve(target);
  await operation.catch(() => {});
  await extension.deactivate();
  assert.equal(launches, 0);
});

test("review regression: viewer excludes ambient MinIO credentials", async t => {
  const { extension, item } = roomViewCommandFixture(t);
  const previous = process.env.MINIO_ROOT_PASSWORD;
  process.env.MINIO_ROOT_PASSWORD = "synthetic";
  t.after(() => { if (previous === undefined) delete process.env.MINIO_ROOT_PASSWORD; else process.env.MINIO_ROOT_PASSWORD = previous; });
  await extension.__test__.exploreRoom3D(item, { launch: async ({ runtime }) => {
    assert.equal(Object.hasOwn(runtime.env, "MINIO_ROOT_PASSWORD"), false);
    return { active: false, dispose() {} };
  } });
});

test("Stop releases a pending picker so an explicit Room can launch immediately", async t => {
  const { extension, vscode, item } = roomViewCommandFixture(t);
  const [target] = require("./room-view-target").roomViewTargets(vscode.workspace.workspaceFolders);
  const picker = Promise.withResolvers();
  vscode.window.showQuickPick = () => picker.promise;
  let launches = 0;
  const options = { launch: async () => { launches++; return { active: true, dispose() {} }; } };
  const old = extension.__test__.exploreRoom3D(undefined, options);
  await extension.__test__.stopRoomView();
  await extension.__test__.exploreRoom3D(item, options);
  picker.resolve(target); await old.catch(() => {});
  assert.equal(launches, 1);
  await extension.deactivate();
});

test("Room selection refuses an encryption-domain switch before the picker returns", async t => {
  const { extension, vscode, root } = roomViewCommandFixture(t);
  writeStatMarker(root, { dimension_id: "archive", encryption_domain_id: "domain-one" });
  const [target] = require("./room-view-target").roomViewTargets(vscode.workspace.workspaceFolders);
  vscode.window.showQuickPick = async () => {
    writeStatMarker(root, { dimension_id: "archive", encryption_domain_id: "domain-two" });
    return target;
  };
  let launched = false;
  await assert.rejects(extension.__test__.exploreRoom3D(undefined, { launch: async () => { launched = true; } }), /binding changed/);
  assert.equal(launched, false);
});

for (const [command, provider, readiness, expected] of [
  ["joshRoom.saveCatalog", "minio", "ready", "saved"],
  ["joshRoom.new", "s3", "ready", "saved"],
  ["joshRoom.new", "r2", "connected", "saved"],
  ["joshRoom.saveCatalog", "minio", "uninitialized", "cancelled"],
  ["joshRoom.saveCatalog", "s3", "legacy", "failed"],
  ["joshRoom.saveCatalog", "minio", "domain-mismatch", "failed"],
  ["joshRoom.saveCatalog", "r2", "expired", "cancelled"],
]) test(`registered ${command} checks only its selected ${provider} destination (${readiness})`, async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-catalog-"));
  fs.mkdirSync(path.join(root, "a"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const fixture = createVscodeMock(root);
  const { vscode } = fixture;
  const domain = "00000000-0000-4000-8000-000000000001";
  const dimension = { id: "fixture", display_name: "Example", provider, connection_id: "storage" };
  if (readiness === "domain-mismatch") dimension.encryption_domain_id = "00000000-0000-4000-8000-000000000002";
  const operations = [];
  const harness = createSpawnHarness(({ args, options, child }) => {
    const result = body => ({ stdout: JSON.stringify({ ok: true, ...body }) });
    assert.notEqual(args[1], "inventory", "Catalog review uses the capture plan");
    if (args[0] === "dimensions") {
      assert.deepEqual(args, ["dimensions", "list", "--json"]);
      return result({ dimensions: [dimension] });
    }
    assert.equal(args[args.indexOf("--dimension") + 1], "fixture");
    if (args[0] === "auth") {
      assert.equal(provider, "r2"); assert.equal(args[1], "status");
      return result({ dimension_id: dimension.id, r2_room_store_state: readiness });
    }
    if (args[0] === "encryption") {
      assert.notEqual(provider, "r2"); assert.equal(args[1], "status");
      return result({ dimension_id: dimension.id, provider, state: readiness === "domain-mismatch" ? "ready" : readiness,
        encryption_domain_id: ["domain-mismatch", "ready"].includes(readiness) ? domain : undefined, key_generation: 1 });
    }
    assert.equal(args[0], "composition");
    assert.ok(args.includes("--preserve-content"));
    assert.ok(!args.includes("--root-files-only"));
    assert.deepEqual(args.flatMap((value, index) => value === "--assign" ? [args[index + 1]] : []), [".=parent"]);
    assert.ok(args.includes("--parent-name=Synthetic Projects"));
    operations.push(args[1]);
    assert.ok(!args.includes("--expected-domain"));
    assert.equal(Boolean(options.env.JOSH_ROOM_ENCRYPTION_MATERIAL), provider === "minio");
    if (args[1] === "capture-plan") {
      return result({ approval_sha256: "verified", request: { destination_binding: {
        dimension_id: dimension.id, provider, connection_id: dimension.connection_id, encryption_domain_id: domain,
        physical_bucket: provider + ":https://storage.example.invalid:fixture",
      }, preserve_content: true, capture_mode: "full-repository", child_evidence: {},
      assignments: [{ path: ".", outcome: "parent" }] } });
    }
    assert.equal(args[args.indexOf("--approve") + 1], "verified");
    return result({ status: "saved", parent_snapshot_id: "parent", namespace: args[args.indexOf("--namespace") + 1],
      parent_room_id: args[args.indexOf("--parent-room") + 1] });
  });
  const extension = loadExtension(vscode, harness.spawn);
  extension.activate({ extensionPath: root, globalStorageUri: { fsPath: root }, subscriptions: [],
    secrets: { get: async key => provider === "minio" && key.startsWith("josh-room.encryption.v1:")
      ? JSON.stringify({ identity: "synthetic-identity" }) : undefined } });
  vscode.window.showInputBox = options => {
    assert.equal(options.title, "Name the Catalog");
    return "Synthetic Projects";
  };
  if (command === "joshRoom.new") fixture.quickPickResponses.push({ id: "catalog" });
  fixture.quickPickResponses.push({ dimension });
  fixture.openDialogResponses.push([{ fsPath: root }]);
  if (expected === "saved") {
    vscode.QuickPickItemKind = { Separator: -1 };
    vscode.window.createQuickPick = () => {
      let accept, hide;
      return {
        onDidAccept(callback) { accept = callback; },
        onDidHide(callback) { hide = callback; },
        show() {
          queueMicrotask(() => {
            this.selectedItems = this.items.filter(item => item.action === "Save catalog");
            accept();
          });
        },
        hide() { hide(); },
        dispose() {},
      };
    };
  }
  const response = await fixture.commandCallbacks.get(command)();
  assert.equal(response?.status || response, expected, JSON.stringify(fixture.errorCalls));
  assert.deepEqual(operations, expected === "saved" ? ["capture-plan", "save"] : []);
  if (readiness === "legacy") assert.match(fixture.errorCalls[0][0], /Migrate Encryption/);
  if (readiness === "domain-mismatch") assert.match(fixture.errorCalls[0][0], /configured encryption domain/i);
});

test("Catalog preview and Save hand off SecretStorage provider credentials while local discovery stays offline", async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-catalog-credentials-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const { vscode } = createVscodeMock(root);
  const handoffs = [];
  let reads = 0;
  const stored = { profiles: { fixture: { "access-key-id": "synthetic-id", "secret-access-key": "synthetic-secret" } } };
  const harness = createSpawnHarness(({ args, options }) => {
    const filename = options.env.JOSH_ROOM_PROVIDER_CREDENTIALS;
    if (["capture-plan", "save"].includes(args[1])) {
      assert.ok(filename, "selected provider credentials missing at controller spawn");
      assert.equal(fs.statSync(filename).mode & 0o777, 0o600);
      assert.deepEqual(JSON.parse(fs.readFileSync(filename, "utf8")), stored);
      assert.equal(args.includes("synthetic-secret"), false);
      handoffs.push(filename);
    } else assert.equal(filename, undefined);
    return { stdout: JSON.stringify({ ok: true }) };
  });
  const extension = loadExtension(vscode, harness.spawn);
  extension.__test__.setExtensionContextForTests({ secrets: { get: async key => {
    assert.equal(key, "josh-room.credentials.v1"); reads++; return JSON.stringify(stored);
  } } });
  for (const action of ["inventory", "plan", "reconcile"]) {
    await extension.__test__.runJoshRoom(["composition", action], root);
  }
  assert.equal(reads, 0);
  for (const action of ["capture-plan", "save"]) {
    await extension.__test__.runJoshRoom(["composition", action, "--dimension", "fixture"], root);
    assert.equal(fs.existsSync(handoffs.at(-1)), false);
  }
  assert.equal(reads, 2);
});

test("registered Catalog restore submits the selected exact pin and only opens a verified parent", async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-catalog-restore-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const fixture = createVscodeMock(root);
  const { vscode, executeCalls } = fixture;
  const namespace = "1".repeat(32);
  const dimension = { id: "fixture", provider: "minio", encryption_domain_id: "00000000-0000-4000-8000-000000000001" };
  const target = path.join(root, "new-parent");
  let calls = 0;
  let verified = false;
  const harness = createSpawnHarness(({ args }) => {
    if (args[0] === "encryption") {
      return { stdout: JSON.stringify({ ok: true, ...dimension, key_generation: 1 }) };
    }
    assert.deepEqual(args, ["composition", "restore-parent", "--dimension", "fixture", "--namespace", namespace,
      "--parent-room", "parent", "--parent-snapshot", "jat-older", "--destination", target, "--json"]);
    calls++;
    return { stdout: JSON.stringify({ ok: true, marker_verified: verified, namespace, unit: "parent",
      room_id: "parent", snapshot_id: "jat-older" }) };
  });
  const extension = loadExtension(vscode, harness.spawn);
  extension.activate({ extensionPath: root, globalStorageUri: { fsPath: root }, subscriptions: [],
    secrets: { get: async key => key.startsWith("josh-room.encryption.v1:") ? JSON.stringify({ identity: "synthetic" }) : undefined } });
  const restore = fixture.commandCallbacks.get("joshRoom.restoreCatalog");
  const point = { kind: "catalog-point", dimension, catalog: { namespace, parent_room_id: "parent", display_name: "Synthetic Catalog" },
    point: { snapshot_id: "jat-older", children: ["a", "b"] } };
  vscode.window.showSaveDialog = async () => assert.fail("scope cancellation must stop before choosing a destination");
  vscode.window.showQuickPick = async () => undefined;
  assert.equal(await restore(point), "cancelled");
  vscode.window.showQuickPick = async (rows, options) => {
    assert.equal(options.canPickMany, true);
    assert.deepEqual(rows.map(row => row.label), ["a", "b"]);
    return [];
  };
  vscode.window.showSaveDialog = async options => {
    assert.equal(options.defaultUri.fsPath, path.join(root, "Synthetic Catalog"));
    return undefined;
  };
  assert.equal(await restore(point), "cancelled");
  const parent = { ...point, kind: "catalog-parent", children: [point] };
  vscode.window.showQuickPick = async (rows, options) => options.canPickMany ? rows : rows[0];
  assert.equal(await restore(parent), "cancelled");
  vscode.window.showQuickPick = async () => [];
  assert.equal(calls, 0);
  vscode.window.showSaveDialog = async () => ({ scheme: "file", fsPath: root });
  assert.equal(await restore(point), "failed");
  assert.equal(calls, 0);
  vscode.window.showSaveDialog = async () => ({ scheme: "file", fsPath: target });
  assert.equal(await restore(point), "failed");
  assert.equal(calls, 1, JSON.stringify(fixture.errorCalls));
  assert.equal(executeCalls.filter(call => call[0] === "vscode.openFolder").length, 0);
  verified = true;
  vscode.window.showInformationMessage = async (message, open, stay) => {
    assert.match(message, /Synthetic Catalog.*Open the folder in VS Code/);
    assert.equal(open, "Open Folder");
    return stay;
  };
  assert.equal((await restore(point)).snapshot_id, "jat-older");
  assert.equal(executeCalls.filter(call => call[0] === "vscode.openFolder").length, 0);
  vscode.window.showInformationMessage = async (_, open) => open;
  assert.equal((await restore(point)).snapshot_id, "jat-older");
  assert.equal(calls, 3);
  assert.equal(executeCalls.filter(call => call[0] === "vscode.openFolder").length, 1);
  const provider = new extension.__test__.HierarchyRoomsProvider();
  const childRow = { ...point, kind: "catalog-child-room", label: "a", child: "a",
    room: { room_id: "child" }, children: [{ kind: "catalog-child-point" }] };
  const item = provider.getTreeItem(childRow);
  assert.equal(item.command.title, "Enter Child Room");
  vscode.window.showQuickPick = async () => assert.fail("direct child entry skips the scope picker");
  vscode.window.showSaveDialog = async (options) => {
    assert.equal(options.title, "Choose a restore folder for a");
    assert.equal(options.defaultUri.fsPath, path.join(root, "a"));
    return undefined;
  };
  assert.equal(await restore(...item.command.arguments), "cancelled");
  vscode.window.showQuickPick = async () => [];
  vscode.window.showSaveDialog = async options => {
    assert.equal(options.defaultUri.fsPath, path.join(root, "_CON.repo - child"));
    return undefined;
  };
  assert.equal(await restore({ ...point, catalog: { ...point.catalog, display_name: "CON.repo / child" } }), "cancelled");
});

test("opening an exact Catalog parent only offers restoration once and makes no storage calls", async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-catalog-open-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const { vscode } = createVscodeMock(root);
  vscode.workspace.isTrusted = true;
  const calls = [];
  vscode.window.showInformationMessage = async (...args) => { calls.push(args); };
  const extension = loadExtension(vscode, () => assert.fail("startup must not start the controller"));
  fs.writeFileSync(path.join(root, ".josh-room.json"), JSON.stringify({
    format_version: 4, project_id: "parent", display_name: "Synthetic Catalog", snapshot_id: "jat-parent",
    dimension_id: "synthetic", composition_namespace: "1".repeat(32), encryption_domain_id: "domain",
    workspace_signature: "0".repeat(64), capture_policy_sha256: "0".repeat(64),
    signature_algorithm: "josh-room-stat-v1", workspace_path_sha256: crypto.createHash("sha256").update(fs.realpathSync(root)).digest("hex"),
  }));
  fs.mkdirSync(path.join(root, "b"));
  fs.writeFileSync(path.join(root, ".josh-room-composition.json"), JSON.stringify({ children: [{ path: "a" }, { path: "b" }] }));
  const provider = new extension.__test__.HierarchyRoomsProvider();
  const [current] = provider.getChildren();
  assert.equal(current.label, "Synthetic Catalog");
  assert.equal(current.description, "Checking…");
  const children = provider.getChildren(current);
  assert.deepEqual(children.map(row => row.label), ["a", "b"]);
  assert.equal(provider.getTreeItem(current).contextValue, "open-catalog-workspace");
  assert.equal(provider.getTreeItem(current).collapsibleState, vscode.TreeItemCollapsibleState.Expanded);
  assert.deepEqual(children.find(row => row.label === "a").command.arguments, ["a"]);
  assert.equal(children.find(row => row.label === "b").description, "Folder occupied");
  assert.equal(children.find(row => row.label === "b").command, undefined);
  const state = new Map();
  const context = { globalState: { get: key => state.get(key), update: async (key, value) => state.set(key, value) } };
  await extension.__test__.offerCatalogChildOnOpen(context);
  await extension.__test__.offerCatalogChildOnOpen(context);
  assert.deepEqual(calls, [["This Catalog has child Rooms available to restore.", "Choose child Rooms"]]);
});

test("Rooms shows workspace actions for the current binding and saved tools on their own rows", async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-workspace-actions-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const { vscode, executeCalls } = createVscodeMock(root);
  vscode.workspace.isTrusted = true;
  const extension = loadExtension(vscode, () => assert.fail("local action visibility must not start the controller"));
  const provider = new extension.__test__.HierarchyRoomsProvider();
  const markerFile = path.join(root, ".josh-room.json");
  const marker = {
    format_version: 3, project_id: "room", display_name: "Synthetic Room", snapshot_id: "jat-point",
    dimension_id: "synthetic", encryption_domain_id: "domain", workspace_signature: "0".repeat(64),
    capture_policy_sha256: "0".repeat(64), signature_algorithm: "josh-room-stat-v1",
    workspace_path_sha256: crypto.createHash("sha256").update(fs.realpathSync(root)).digest("hex"),
  };
  const assertWorkspace = async (kind, expectedRows) => {
    await provider.setCatalog({ dimensions: [] });
    const context = executeCalls.filter(call => call[0] === "setContext" && call[1] === "joshRoom.workspaceKind").at(-1);
    assert.equal(context[2], kind);
    const row = provider.getChildren().find(item => item.kind === "open-workspace");
    assert.deepEqual(row?.children.map(item => item.label) || [], expectedRows);
  };
  await assertWorkspace("folder", []);
  fs.writeFileSync(markerFile, JSON.stringify(marker));
  await assertWorkspace("room", []);
  fs.writeFileSync(markerFile, JSON.stringify({ ...marker, format_version: 4, composition_namespace: "1".repeat(32) }));
  fs.writeFileSync(path.join(root, ".josh-room-composition.json"), JSON.stringify({ children: [{ path: "missing" }] }));
  await assertWorkspace("catalog", ["missing"]);
  fs.rmSync(path.join(root, ".josh-room-composition.json"));
  fs.writeFileSync(path.join(root, ".josh-room-split.json"), "{}");
  await assertWorkspace("child", []);
  const title = require("./package.json").contributes.menus["view/title"];
  assert.ok(!title.some(item => ["joshRoom.save", "joshRoom.saveCatalog", "joshRoom.restoreCatalog"].includes(item.command)));
});

test("Rooms marks edits on the Catalog root or the exact restored child row", async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-catalog-dirty-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const { vscode } = createVscodeMock(root);
  vscode.workspace.isTrusted = true;
  vscode.ThemeColor = class { constructor(id) { this.id = id; } };
  let created;
  vscode.workspace.onDidCreateFiles = callback => { created = callback; return { dispose() {} }; };
  const extension = loadExtension(vscode, () => assert.fail("workspace change indicators are local"));
  const marker = {
    format_version: 4, project_id: "parent", display_name: "Synthetic Catalog", snapshot_id: "jat-parent",
    dimension_id: "synthetic", composition_namespace: "1".repeat(32), encryption_domain_id: "domain",
    workspace_signature: "0".repeat(64), capture_policy_sha256: "0".repeat(64),
    signature_algorithm: "josh-room-stat-v1", workspace_path_sha256: crypto.createHash("sha256").update(fs.realpathSync(root)).digest("hex"),
  };
  fs.writeFileSync(path.join(root, ".josh-room.json"), JSON.stringify(marker));
  const childRoot = path.join(root, "child");
  fs.mkdirSync(childRoot);
  fs.writeFileSync(path.join(childRoot, ".josh-room.json"), JSON.stringify({
    ...marker, project_id: "child", snapshot_id: "jat-child",
    workspace_path_sha256: crypto.createHash("sha256").update(fs.realpathSync(childRoot)).digest("hex"),
  }));
  fs.writeFileSync(path.join(root, ".josh-room-composition.json"), JSON.stringify({
    children: [{ path: "child", room_id: "child", snapshot_id: "jat-child" }],
  }));
  fs.writeFileSync(path.join(root, ".josh-roomignore"), "ignored.txt\n");
  extension.activate({ extensionPath: root, globalStorageUri: { fsPath: root }, subscriptions: [] });
  const provider = new extension.__test__.HierarchyRoomsProvider();
  extension.__test__.setRoomsProvider(provider);
  const item = () => provider.getTreeItem(provider.getChildren()[0]);
  const childItem = () => provider.getTreeItem(provider.getChildren()[0].children.find(row => row.kind === "workspace-child"));
  const uri = name => ({ scheme: "file", fsPath: path.join(root, name) });
  created({ files: [uri("ignored.txt"), uri("child/.josh-room.json")] });
  assert.doesNotMatch(childItem().description, /Changes to save/);
  created({ files: [uri("child/note.txt")] });
  assert.doesNotMatch(item().description, /Changes to save/);
  assert.match(childItem().description, /Changes to save/);
  assert.equal(childItem().iconPath.id, "circle-filled");
  created({ files: [uri("root-edit.txt")] });
  assert.match(item().description, /Changes to save/);
  assert.equal(item().iconPath.id, "circle-filled");
});

test("Catalog sidebar deletion shows dependencies and applies only the previewed approved target", async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-catalog-delete-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const fixture = createVscodeMock(root);
  const { vscode } = fixture;
  const namespace = "1".repeat(32);
  const dimension = { id: "fixture", provider: "minio", encryption_domain_id: "00000000-0000-4000-8000-000000000001" };
  const target = { kind: "recovery-point", room: "child", snapshot: "jat-exact" };
  const approval = "b".repeat(64);
  const expected = ["--dimension", dimension.id, "--namespace", namespace, "--kind", target.kind,
    "--room", target.room, "--snapshot", target.snapshot];
  const operations = [];
  let canApply = false;
  const harness = createSpawnHarness(({ args }) => {
    if (args[0] === "encryption") return { stdout: JSON.stringify({ ok: true, ...dimension, key_generation: 1 }) };
    if (args[0] !== "composition") return { stdout: JSON.stringify({ ok: true, dimensions: [] }) };
    operations.push(args[1]);
    if (args[1] === "retirement-preview") {
      assert.deepEqual(args.slice(2), [...expected, "--json"]);
      return { stdout: JSON.stringify({ ok: true, can_apply: canApply, approval_sha256: approval, physical_deletion: false,
        plan: { namespace, binding: { dimension_id: dimension.id }, target, blockers: [{ reason: "retained-parent-pin" }] } }) };
    }
    assert.deepEqual(args.slice(2), [...expected, "--approve", approval, "--json"]);
    return { stdout: JSON.stringify({ ok: true, status: "retired", namespace, target, physical_deletion: false }) };
  });
  const extension = loadExtension(vscode, harness.spawn);
  extension.activate({ extensionPath: root, globalStorageUri: { fsPath: root }, subscriptions: [],
    secrets: { get: async key => key.startsWith("josh-room.encryption.v1:") ? JSON.stringify({ identity: "synthetic" }) : undefined } });
  const remove = fixture.commandCallbacks.get("joshRoom.deleteCatalogItem");
  const item = { kind: "catalog-child-point", dimension, catalog: { namespace, parent_room_id: "parent" },
    point: { snapshot_id: target.snapshot }, room: { room_id: target.room }, label: "Synthetic point" };
  vscode.window.showWarningMessage = async message => assert.match(message, /still pins/);
  assert.equal(await remove(item), "blocked");
  canApply = true;
  vscode.window.showWarningMessage = async () => undefined;
  assert.equal(await remove(item), "cancelled");
  vscode.window.showWarningMessage = async (_, options, action) => {
    assert.match(options.detail, /Encrypted payloads remain/);
    return action;
  };
  assert.equal((await remove(item)).status, "retired");
  assert.deepEqual(operations, ["retirement-preview", "retirement-preview", "retirement-preview", "retire"]);
});

test("Delete Catalog confirms a whole Catalog once and updates the sidebar without reloading storage", async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-catalog-safe-delete-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const fixture = createVscodeMock(root);
  const { vscode } = fixture;
  const namespace = "1".repeat(32);
  const dimension = { id: "fixture", provider: "minio", encryption_domain_id: "00000000-0000-4000-8000-000000000001" };
  const approval = "b".repeat(64);
  const counts = { recovery_point_count: 3, child_room_count: 2 };
  const operations = [];
  const harness = createSpawnHarness(({ args }) => {
    if (args[0] === "encryption") return { stdout: JSON.stringify({ ok: true, ...dimension, key_generation: 1 }) };
    assert.equal(args[0], "composition");
    operations.push(args[1]);
    if (args[1] === "retirement-batch-preview") {
      return { stdout: JSON.stringify({ ok: true, can_apply: true, approval_sha256: approval, physical_deletion: false,
        plan: { format: "composition-retirement-batch-v1", namespace, binding: { dimension_id: dimension.id }, ...counts } }) };
    }
    assert.deepEqual(args.slice(-3), ["--approve", approval, "--json"]);
    return { stdout: JSON.stringify({ ok: true, status: "retired", namespace, physical_deletion: false, ...counts }) };
  });
  const extension = loadExtension(vscode, harness.spawn);
  extension.activate({ extensionPath: root, globalStorageUri: { fsPath: root }, subscriptions: [],
    secrets: { get: async key => key.startsWith("josh-room.encryption.v1:") ? JSON.stringify({ identity: "synthetic" }) : undefined } });
  const provider = new extension.__test__.HierarchyRoomsProvider();
  const catalog = { namespace, parent_room_id: "parent", display_name: "Synthetic Catalog", child_rooms: [], recovery_points: [] };
  const other = { ...catalog, namespace: "2".repeat(32), display_name: "Other Catalog" };
  await provider.setCatalog({ dimensions: [{ ...dimension, catalogs: [catalog, other] }] });
  provider.reload = () => assert.fail("verified Catalog deletion must update the cached sidebar");
  extension.__test__.setRoomsProvider(provider);
  const parentRows = () => provider.roots[0].children;
  let confirmations = 0;
  vscode.window.showWarningMessage = async (message, options, action) => {
    confirmations += 1;
    assert.equal(message, "Delete Catalog “Synthetic Catalog”?");
    assert.match(options.detail, /3 Recovery Points and 2 Child Rooms/);
    return confirmations === 2 ? action : undefined;
  };
  const remove = fixture.commandCallbacks.get("joshRoom.manageCatalogDeletion");
  assert.equal(await remove(parentRows().find(row => row.label === "Synthetic Catalog")), "cancelled");
  assert.equal(parentRows().length, 2);
  assert.equal((await remove(parentRows().find(row => row.label === "Synthetic Catalog"))).status, "retired");
  assert.equal(confirmations, 2);
  assert.deepEqual(operations, ["retirement-batch-preview", "retirement-batch-preview", "retire-batch"]);
  assert.deepEqual(parentRows().map(row => row.label), ["Other Catalog"]);
});

test("retiring one parent reloads shared Child Room pins and fences child deletion on reload failure", async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-pin-refresh-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const fixture = createVscodeMock(root);
  const { vscode } = fixture;
  vscode.workspace.isTrusted = true;
  const extension = loadExtension(vscode, () => assert.fail("a child deletion needs authoritative pins before controller access"));
  extension.activate({ extensionPath: root, globalStorageUri: { fsPath: root }, subscriptions: [] });
  const provider = new extension.__test__.HierarchyRoomsProvider();
  extension.__test__.setRoomsProvider(provider);
  const id = "fixture";
  const namespace = "1".repeat(32);
  const dimension = { id, provider: "minio" };
  const pinned = { room_id: "child", snapshot_id: "jat-child", pinned: true, created_at: "2026-01-01T00:00:00Z" };
  const catalog = { namespace, parent_room_id: "parent", display_name: "Catalog", child_rooms: [{ room_id: "child", path: "child" }],
    child_recovery_points: [pinned], recovery_points: [
      { snapshot_id: "jat-first", child_count: 1, children: ["child"], created_at: "2026-01-01T00:00:00Z" },
      { snapshot_id: "jat-second", child_count: 1, children: ["child"], created_at: "2026-01-02T00:00:00Z" },
    ] };
  const data = catalogs => ({ dimensions: [{ ...dimension, catalogs }] });
  const childPoint = () => provider.roots[0].children
    .find(row => row.kind === "catalog-parent").children.find(row => row.kind === "catalog-child-room").children[0];
  await provider.setCatalog(data([catalog]));
  let calls = 0;
  provider.reload = async () => {
    calls++;
    if (calls > 1) throw new Error("synthetic unavailable");
    await provider.setCatalog(data([{ ...catalog, recovery_points: [catalog.recovery_points[1]] }]), { authoritative: true });
  };
  await provider.applyCatalogDeletion(id, namespace, { kind: "recovery-point", room: "parent", snapshot: "jat-first" });
  assert.equal(calls, 1);
  assert.equal(childPoint().point.pinned, true);
  assert.equal(provider.catalogPinsPending(id, namespace), false);
  await provider.applyCatalogDeletion(id, namespace, { kind: "recovery-point", room: "parent", snapshot: "jat-second" });
  assert.equal(calls, 2);
  assert.equal(childPoint().point.pinned, true);
  assert.equal(provider.getTreeItem(childPoint()).contextValue, "catalog-child-point-pins-unverified");
  assert.equal(await fixture.commandCallbacks.get("joshRoom.deleteCatalogItem")(childPoint()), "blocked");
});

test("Delete Catalog offers to discard an interrupted Save when blocked by pending reservations and claims", async t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "josh-room-catalog-abort-delete-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const fixture = createVscodeMock(root);
  const { vscode } = fixture;
  const namespace = "1".repeat(32);
  const dimension = { id: "fixture", provider: "minio", encryption_domain_id: "00000000-0000-4000-8000-000000000001" };
  const abortApproval = "a".repeat(64);
  const deleteApproval = "b".repeat(64);
  const counts = { recovery_point_count: 2, child_room_count: 1 };
  let aborted = false;
  const operations = [];
  const harness = createSpawnHarness(({ args }) => {
    if (args[0] === "encryption") return { stdout: JSON.stringify({ ok: true, ...dimension, key_generation: 1 }) };
    assert.equal(args[0], "composition");
    operations.push(args[1]);
    if (args[1] === "retirement-batch-preview") {
      return { stdout: JSON.stringify({
        ok: true, can_apply: aborted, approval_sha256: deleteApproval, physical_deletion: false,
        plan: {
          format: "composition-retirement-batch-v1", namespace, binding: { dimension_id: dimension.id }, ...counts,
          blockers: aborted ? [] : [
            { reason: "incomplete-reservation" },
            { reason: "incomplete-reservation" },
            { reason: "incomplete-capture-claim" },
          ],
        },
      }) };
    }
    if (args[1] === "abort-save-preview") {
      return { stdout: JSON.stringify({
        ok: true, status: "approval-required", can_apply: true, approval_sha256: abortApproval,
        plan: { format: "composition-abort-plan-v1", action: "abort-pending-save", namespace },
      }) };
    }
    if (args[1] === "abort-save") {
      assert.deepEqual(args.slice(-3), ["--approve", abortApproval, "--json"]);
      aborted = true;
      return { stdout: JSON.stringify({ ok: true, status: "aborted", namespace }) };
    }
    assert.equal(args[1], "retire-batch");
    assert.deepEqual(args.slice(-3), ["--approve", deleteApproval, "--json"]);
    return { stdout: JSON.stringify({ ok: true, status: "retired", namespace, physical_deletion: false, ...counts }) };
  });
  const extension = loadExtension(vscode, harness.spawn);
  extension.activate({ extensionPath: root, globalStorageUri: { fsPath: root }, subscriptions: [],
    secrets: { get: async key => key.startsWith("josh-room.encryption.v1:") ? JSON.stringify({ identity: "synthetic" }) : undefined } });
  const provider = new extension.__test__.HierarchyRoomsProvider();
  const catalog = { namespace, parent_room_id: "parent", display_name: "Interrupted Catalog", child_rooms: [], recovery_points: [] };
  await provider.setCatalog({ dimensions: [{ ...dimension, catalogs: [catalog] }] });
  extension.__test__.setRoomsProvider(provider);
  const prompts = [];
  vscode.window.showWarningMessage = async (message, _options, action) => {
    prompts.push(message);
    return action;
  };
  const remove = fixture.commandCallbacks.get("joshRoom.manageCatalogDeletion");
  const result = await remove(provider.roots[0].children[0]);
  assert.equal(result.status, "retired");
  assert.deepEqual(operations, [
    "retirement-batch-preview",
    "abort-save-preview",
    "abort-save",
    "retirement-batch-preview",
    "retire-batch",
  ]);
  assert.match(prompts[0], /interrupted and did not finish/);
  assert.equal(prompts[1], "Delete Catalog “Interrupted Catalog”?");
});
