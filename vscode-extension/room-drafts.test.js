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
  return { drafts, notices, document: () => document };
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

test("a picker read remains invisible until the managed session closes", async () => {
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
