"use strict";

const { randomUUID } = require("node:crypto");

const SCHEME = "josh-room-draft";
const MAX_BYTES = 2 * 1024 * 1024;
const SAVED = "Encrypted draft saved to Room storage";
const LEASE_IDLE_MS = 30000;

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((accept, refuse) => { resolve = accept; reject = refuse; });
  return { promise, resolve, reject };
}

function createRoomDrafts(vscode, request) {
  const files = new Map();
  const events = new vscode.EventEmitter();
  let accepted = false;
  let activeLease;
  let opening = false;
  let disposed = false;

  function existing(uri) {
    const found = files.get(uri.authority);
    if (!found || uri.toString() !== found.uri.toString()) {
      throw vscode.FileSystemError.FileNotFound(uri);
    }
    return found;
  }

  function readOnly() {
    throw vscode.FileSystemError.NoPermissions("Room drafts can only update an opened file.");
  }

  const provider = {
    onDidChangeFile: events.event,
    watch: () => ({ dispose() {} }),
    stat(uri) {
      const file = existing(uri);
      return { type: vscode.FileType.File, ctime: file.created, mtime: file.modified, size: file.bytes.length };
    },
    readFile(uri) {
      return existing(uri).bytes.slice();
    },
    async writeFile(uri, content) {
      const file = existing(uri);
      if (file.saving) throw vscode.FileSystemError.Unavailable("A Room draft save is already in progress.");
      if (content.byteLength > MAX_BYTES) {
        throw vscode.FileSystemError.Unavailable("Room drafts support UTF-8 text files up to 2 MiB.");
      }
      const bytes = Uint8Array.from(content);
      file.saving = true;
      try {
        const body = {
          path: file.path, version: file.version, text_b64: Buffer.from(bytes).toString("base64"),
        };
        const lease = file.lease;
        file.lease = undefined;
        const result = await lease?.commit(body) ?? await request("commit", file, body);
        if (result.snapshot_id !== file.snapshot || !isVersion(result.version)) {
          throw new Error("Room storage did not confirm the pinned draft.");
        }
        file.version = result.version;
        file.bytes = bytes;
        file.modified = Math.max(Date.now(), file.modified + 1);
        void vscode.window.showInformationMessage(SAVED);
      } catch (error) {
        throw vscode.FileSystemError.Unavailable(error.message || "The encrypted draft was not confirmed.");
      } finally {
        file.saving = false;
      }
    },
    readDirectory: readOnly,
    createDirectory: readOnly,
    delete: readOnly,
    rename: readOnly,
  };

  function isVersion(value) {
    return typeof value === "string" && /^[A-Za-z0-9_-]{1,2048}={0,2}$/.test(value);
  }

  async function acknowledgeEditorBackups() {
    if (accepted) return true;
    const choice = await vscode.window.showWarningMessage("Open an encrypted Room file in VS Code?", {
      modal: true,
      detail: "VS Code can store plaintext editor recovery backups on this device. Turning off files.hotExit alone does not prevent them. Room storage encrypts drafts. Continue only if this VS Code profile is suitable for the file.",
    }, "Open Room File");
    accepted = choice === "Open Room File";
    return accepted;
  }

  async function chooseFile(binding, read) {
    const mode = await vscode.window.showQuickPick(["Browse Room files", "Enter a relative path"], {
      title: "Choose a Room file",
    });
    if (mode === "Enter a relative path") {
      return vscode.window.showInputBox({ title: "Open a Room file by path", placeHolder: "Relative file path" });
    }
    if (mode !== "Browse Room files") return undefined;

    let directory = ".";
    let offset = 0;
    while (true) {
      const listing = await read("list", binding, { path: directory, offset });
      if (!isSnapshot(listing.snapshot_id) || !Array.isArray(listing.entries)
          || (binding.snapshot !== "latest" && binding.snapshot !== listing.snapshot_id)) {
        throw new Error("Room file listing did not match the recovery point.");
      }
      binding.snapshot = listing.snapshot_id;
      const choices = listing.entries.flatMap(entry => {
        if (typeof entry?.name !== "string" || /[/\\\u0000-\u001f]/.test(entry.name)
          || entry.name === "." || entry.name === ".." || entry.name === ".josh-room.json") return [];
        const path = directory === "." ? entry.name : `${directory}/${entry.name}`;
        if (entry.type === "dir") return [{ label: `${entry.name}/`, directory: path }];
        if (entry.type === "file" && Number.isSafeInteger(entry.size) && entry.size >= 0 && entry.size <= MAX_BYTES) {
          return [{ label: entry.name, path }];
        }
        return [];
      });
      if (directory !== ".") {
        const slash = directory.lastIndexOf("/");
        choices.unshift({ label: "../", directory: slash < 0 ? "." : directory.slice(0, slash) });
      }
      if (offset > 0) choices.unshift({ label: "Previous page", offset: Math.max(0, offset - 100) });
      if (Number.isSafeInteger(listing.next_offset) && listing.next_offset > offset) {
        choices.push({ label: "Next page", offset: listing.next_offset });
      }
      if (!choices.length) throw new Error("This directory has no eligible Room files.");
      const choice = await vscode.window.showQuickPick(choices, { title: "Choose a Room file", placeHolder: directory });
      if (!choice || choice.path) return choice?.path;
      directory = choice.directory ?? directory;
      offset = choice.offset ?? 0;
    }
  }

  function isSnapshot(value) {
    return typeof value === "string" && /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(value) && value !== "latest";
  }

  async function select(binding, read = request) {
    if (!await acknowledgeEditorBackups()) return undefined;
    const path = await chooseFile(binding, read);
    if (!path) return undefined;
    const result = await read("open", binding, { path });
    if (!isSnapshot(result.snapshot_id) || !isVersion(result.version) || typeof result.text_b64 !== "string"
      || (binding.snapshot !== "latest" && binding.snapshot !== result.snapshot_id)) {
      throw new Error("Room file did not match the recovery point.");
    }
    const bytes = Uint8Array.from(Buffer.from(result.text_b64, "base64"));
    if (bytes.length > MAX_BYTES || Buffer.from(bytes).toString("base64") !== result.text_b64) {
      throw new Error("Invalid Room file response.");
    }
    return { ...binding, path, snapshot: result.snapshot_id, version: result.version, bytes };
  }

  async function show(selection) {
    if (!selection) return "cancelled";
    const id = randomUUID();
    const uri = vscode.Uri.from({ scheme: SCHEME, authority: id, path: "/" + selection.path.split("/").at(-1) });
    const created = Date.now();
    files.set(id, { ...selection, uri, created, modified: created });
    try {
      await vscode.window.showTextDocument(await vscode.workspace.openTextDocument(uri), { preview: false });
    } catch (error) {
      if (!vscode.workspace.textDocuments.some(doc => doc.uri.toString() === uri.toString())) files.delete(id);
      throw error;
    }
    return "opened";
  }

  async function openWithLease(run, choose) {
    if (disposed || opening) throw new Error("A Room file selection is already in progress.");
    opening = true;
    activeLease?.close();
    const displayed = deferred();
    const released = deferred();
    const cancellation = new AbortController();
    let closed = false;
    let cancelledSelection = false;
    let idle;
    const lease = {
      close() {
        closed = true;
        clearTimeout(idle);
        released.resolve();
        if (activeLease === lease) activeLease = undefined;
      },
      cancel() {
        cancellation.abort();
        lease.close();
      },
    };
    activeLease = lease;
    const execution = Promise.resolve().then(() => run(async (read) => {
      const selected = await choose(read);
      if (!selected || closed) {
        cancelledSelection = true;
        return;
      }
      lease.commit = async (body) => {
        if (closed) return undefined;
        clearTimeout(idle);
        let result;
        try {
          result = await read({
            action: "commit", project: selected.project, dimension: selected.dimension,
            snapshot: selected.snapshot, namespace: selected.namespace ?? null, body,
          });
        } finally {
          lease.close();
        }
        // The pipe result is provisional until the managed RCC exit receipt verifies.
        await execution;
        return result;
      };
      idle = setTimeout(lease.close, LEASE_IDLE_MS);
      idle.unref?.();
      displayed.resolve(await show({ ...selected, lease }));
      await released.promise;
    }, cancellation.signal));
    execution.then(() => {
      lease.close();
      if (cancelledSelection) displayed.resolve("cancelled");
      else displayed.reject(new Error("The managed Room editor session ended before opening the file."));
    }, (error) => {
      lease.close();
      displayed.reject(error);
    });
    try {
      return await displayed.promise;
    } finally {
      opening = false;
    }
  }

  async function saveActive() {
    const document = vscode.window.activeTextEditor?.document;
    if (document?.uri?.scheme !== SCHEME) throw new Error("Open a Room draft before saving it.");
    existing(document.uri);
    if (!document.isDirty) return "unchanged";
    if (!await document.save()) throw new Error("Room draft is still unsaved.");
    return "saved";
  }

  function release(document) {
    if (document.uri.scheme !== SCHEME) return;
    const uri = document.uri;
    setImmediate(() => {
      if (!vscode.workspace.textDocuments.some(doc => doc.uri.toString() === uri.toString())) {
        files.get(uri.authority)?.lease?.close();
        files.delete(uri.authority);
      }
    });
  }

  function releaseTab(uri) {
    const file = files.get(uri?.authority);
    if (file && file.uri.toString() === uri.toString()) file.lease?.close();
  }

  return { provider, select, show, openWithLease, async open(binding) { return show(await select(binding)); },
    saveActive, release, releaseTab, dispose() {
      disposed = true;
      activeLease?.cancel();
      files.clear();
      events.dispose();
    } };
}

module.exports = { createRoomDrafts, SCHEME };
