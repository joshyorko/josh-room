"use strict";

const assert = require("node:assert/strict");
const { test } = require("node:test");
const { createRoomDrafts, SCHEME } = require("./room-drafts");

const snapshot = "a".repeat(32);
const binding = () => ({ project: "synthetic", dimension: "synthetic-minio", snapshot: "latest" });

function fixture(request, consent = "Open Room File") {
  const notices = [];
  let document;
  let provider;
  const vscode = {
    EventEmitter: class { dispose() {} },
    FileType: { File: 1 },
    FileSystemError: { FileNotFound: () => new Error("missing"), NoPermissions: Error, Unavailable: Error },
    Uri: { from: value => ({ ...value, toString: () => `${value.scheme}://${value.authority}${value.path}` }) },
    workspace: {
      textDocuments: [],
      async openTextDocument(uri) {
        document = { uri, isDirty: false, async save() {
          try { await provider.writeFile(uri, this.content); } catch (_error) { return false; }
          this.isDirty = false;
          return true;
        } };
        this.textDocuments.push(document);
        return document;
      },
    },
    window: {
      showWarningMessage: async (title, options) => {
        assert.match(title, /encrypted Room file/);
        assert.match(options.detail, /plaintext editor recovery backups/);
        return consent;
      },
      showQuickPick: async () => "Enter a relative path",
      showInputBox: async () => "entry.txt",
      showTextDocument: async (doc) => { vscode.window.activeTextEditor = { document: doc }; },
      showInformationMessage: async (text) => { notices.push(text); },
    },
  };
  const drafts = createRoomDrafts(vscode, request);
  provider = drafts.provider;
  return { drafts, notices, document: () => document, documents: vscode.workspace.textDocuments };
}

test("native draft saves only after a pinned remote commit and keeps dirty state on rejection", async () => {
  let rejectWrite = true;
  const f = fixture(async (action, selected, body) => {
    assert.equal(body.path, "entry.txt");
    if (action === "open") return { snapshot_id: snapshot, version: "opened", text_b64: "YmFzZQo=" };
    assert.equal(action, "commit");
    assert.equal(selected.snapshot, snapshot);
    assert.equal(body.version, "opened");
    assert.equal(Buffer.from(body.text_b64, "base64").toString(), "edited\n");
    if (rejectWrite) throw new Error("Another writer changed this Room edit object");
    return { snapshot_id: snapshot, version: "committed" };
  });
  assert.equal(await f.drafts.open(binding()), "opened");
  const document = f.document();
  assert.equal(document.uri.scheme, SCHEME);
  assert.equal(Buffer.from(f.drafts.provider.readFile(document.uri)).toString(), "base\n");
  document.isDirty = true;
  document.content = Buffer.from("edited\n");
  await assert.rejects(f.drafts.saveActive(), /still unsaved/);
  assert.equal(document.isDirty, true);
  assert.deepEqual(f.notices, []);
  rejectWrite = false;
  assert.equal(await f.drafts.saveActive(), "saved");
  assert.equal(document.isDirty, false);
  assert.deepEqual(f.notices, ["Encrypted draft saved to Room storage"]);
});

test("declining editor backup exposure does not load any Room text", async () => {
  const f = fixture(() => assert.fail("controller called"), "");
  assert.equal(await f.drafts.open(binding()), "cancelled");
  assert.equal(f.document(), undefined);
});

test("selection waits for explicit display", async () => {
  const f = fixture(() => assert.fail("opened a separate controller"));
  const selected = await f.drafts.select(binding(), (action, _binding, body) => {
    assert.equal(action, "open");
    assert.deepEqual(body, { path: "entry.txt" });
    return { snapshot_id: snapshot, version: "opened", text_b64: "YmFzZQo=" };
  });
  assert.equal(f.document(), undefined);
  assert.equal(await f.drafts.show(selected), "opened");
  assert.equal(Buffer.from(f.drafts.provider.readFile(f.document().uri)).toString(), "base\n");
});

test("first durable save waits for its managed receipt without starting another controller", async () => {
  const f = fixture(() => assert.fail("a second controller was launched"));
  const receipt = Promise.withResolvers();
  const sent = Promise.withResolvers();
  const shown = await f.drafts.openWithLease(async handle => {
    await handle(async frame => {
      if (frame.action === "open") {
        return { snapshot_id: snapshot, version: "opened", text_b64: "YmFzZQo=" };
      }
      assert.equal(frame.action, "commit");
      assert.equal(frame.snapshot, snapshot);
      assert.equal(frame.body.version, "opened");
      sent.resolve();
      return { snapshot_id: snapshot, version: "saved" };
    });
    await receipt.promise;
  }, read => f.drafts.select(binding(), (action, _point, body) => read({ action, body })));
  assert.equal(shown, "opened");
  const doc = f.document();
  doc.content = Buffer.from("new text");
  doc.isDirty = true;
  const saved = f.drafts.saveActive();
  await sent.promise;
  assert.equal(doc.isDirty, true);
  assert.deepEqual(f.notices, []);
  receipt.resolve();
  assert.equal(await saved, "saved");
  assert.equal(doc.isDirty, false);
});

test("a missing final receipt leaves the draft dirty and never retries the write", async () => {
  const f = fixture(() => assert.fail("write retried after its outcome became uncertain"));
  await f.drafts.openWithLease(async handle => {
    await handle(async frame => ({
      snapshot_id: snapshot, version: frame.action === "open" ? "opened" : "saved", text_b64: "YmFzZQo=",
    }));
    throw new Error("RCC receipt missing");
  }, read => f.drafts.select(binding(), (action, _point, body) => read({ action, body })));
  const doc = f.document();
  doc.content = Buffer.from("new text");
  doc.isDirty = true;
  await assert.rejects(f.drafts.saveActive(), /still unsaved/);
  assert.equal(doc.isDirty, true);
  assert.deepEqual(f.notices, []);
});

test("deactivation cancels a lease while the picker is waiting", async () => {
  const f = fixture(() => assert.fail("controller must not commit"));
  const waiting = Promise.withResolvers();
  const choose = Promise.withResolvers();
  const result = f.drafts.openWithLease(async (handle, signal) => {
    const stopped = new Promise((_, reject) => {
      signal.addEventListener("abort", () => reject(new Error("disposed")), { once: true });
    });
    await Promise.race([stopped, handle(() => assert.fail("picker sent I/O"))]);
  }, () => {
    waiting.resolve();
    return choose.promise;
  });
  await waiting.promise;
  f.drafts.dispose();
  await assert.rejects(result, /disposed/);
  choose.resolve(undefined);
  assert.equal(f.document(), undefined);
});

test("closing a tab retires its lease and a new tab saves independently", async () => {
  const finished = Promise.withResolvers();
  let opens = 0;
  let commits = 0;
  const f = fixture(async action => {
    if (action === "open") {
      opens++;
      return { snapshot_id: snapshot, version: "reopened", text_b64: "YmFzZQo=" };
    }
    commits++;
    return { snapshot_id: snapshot, version: "saved" };
  });
  await f.drafts.openWithLease(async handle => {
    await handle(async frame => {
      assert.equal(frame.action, "open");
      return { snapshot_id: snapshot, version: "opened", text_b64: "YmFzZQo=" };
    });
    finished.resolve();
  }, read => f.drafts.select(binding(), (action, _point, body) => read({ action, body })));
  const old = f.document();
  // VS Code can retain the clean document model after the last tab closes.
  f.drafts.releaseTab(old.uri);
  await finished.promise;
  assert.equal(Buffer.from(f.drafts.provider.readFile(old.uri)).toString(), "base\n");
  f.documents.splice(f.documents.indexOf(old), 1);
  f.drafts.release(old);
  await new Promise(resolve => setImmediate(resolve));
  assert.throws(() => f.drafts.provider.readFile(old.uri), /missing/);
  await f.drafts.open(binding());
  const doc = f.document();
  doc.content = Buffer.from("new text");
  doc.isDirty = true;
  assert.equal(await f.drafts.saveActive(), "saved");
  assert.equal(opens, 1);
  assert.equal(commits, 1);
});
