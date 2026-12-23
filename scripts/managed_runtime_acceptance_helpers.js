"use strict";

const crypto = require("crypto");
const childProcess = require("child_process");
const fs = require("fs");
const path = require("path");

function startManagedServe(executable, args, options) {
  if (process.platform !== "linux") return { child: childProcess.spawn(executable, args, options) };
  // Hauler starts a separate session. Use the installed subreaper so owner
  // death also closes Serve. Node's 'pipe' uses a socket, not the required FIFO.
  const guard = path.join(options.env.JOSH_ROOM_CONTROLLER_ROOT, "josh_room", "serve_process_guard.py");
  const fifo = path.join(options.cwd, "serve-lifetime");
  childProcess.execFileSync("mkfifo", ["-m", "600", "--", fifo]);
  let reader, writer;
  try {
    reader = fs.openSync(fifo, fs.constants.O_RDONLY | fs.constants.O_NONBLOCK);
    writer = fs.openSync(fifo, fs.constants.O_WRONLY | fs.constants.O_NONBLOCK);
    fs.unlinkSync(fifo);
    const child = childProcess.spawn("python", ["-I", guard, "3", "--", executable, ...args], {
      ...options, stdio: ["ignore", "pipe", "pipe", reader],
    });
    return { child, closeLifetime: () => fs.closeSync(writer) };
  } catch (error) {
    if (writer !== undefined) fs.closeSync(writer);
    throw error;
  } finally {
    if (reader !== undefined) fs.closeSync(reader);
  }
}

function jatRestoredWorkspace(result, requestedDestination, sourceName, platform = process.platform) {
  if (!result || result.operation !== "restore" || result.success !== true || result.exit_status !== 0
    || typeof result.payload_path !== "string" || typeof sourceName !== "string") return null;
  const windows = platform === "win32" || platform === "win32-x64";
  const pathApi = windows ? path.win32 : path.posix;
  if (!sourceName || sourceName === "." || sourceName === ".." || pathApi.basename(sourceName) !== sourceName) return null;
  const payloadPath = pathApi.resolve(result.payload_path);
  const expectedPath = pathApi.resolve(requestedDestination);
  const samePath = windows
    ? payloadPath.toLowerCase() === expectedPath.toLowerCase()
    : payloadPath === expectedPath;
  const workspace = pathApi.join(payloadPath, "workspace", sourceName);
  const relative = pathApi.relative(payloadPath, workspace);
  const contained = relative !== ".." && !relative.startsWith(`..${pathApi.sep}`) && !pathApi.isAbsolute(relative);
  return samePath && contained ? workspace : null;
}

function compareRestoredFile({ sourceBytes, restoredBytes, sourceMode, restoredMode, restoredExists = true, platform = process.platform }) {
  const source = Buffer.from(sourceBytes);
  const restored = Buffer.from(restoredBytes);
  const windows = platform === "win32" || platform === "win32-x64";
  const modeSignature = (mode) => windows
    ? ((mode & 0o222) === 0 ? "read-only" : "writable")
    : (mode & 0o777).toString(8).padStart(4, "0");
  const sourceModeSignature = modeSignature(sourceMode);
  const restoredModeSignature = modeSignature(restoredMode);
  return {
    restored_exists: restoredExists,
    bytes_match: restoredExists && source.equals(restored),
    source_size: source.length,
    restored_size: restored.length,
    source_sha256: crypto.createHash("sha256").update(source).digest("hex"),
    restored_sha256: crypto.createHash("sha256").update(restored).digest("hex"),
    source_mode: sourceModeSignature,
    restored_mode: restoredModeSignature,
    mode_semantics: windows ? "windows-readonly-bit" : "posix-permission-bits",
    mode_match: restoredExists && sourceModeSignature === restoredModeSignature,
  };
}

// RCC's full execution report includes local paths and builder metadata.
// Export only the identities and outcome the consumer actually verified.
function executionEvidence(receipt, artifact, exitCode) {
  if (!/^sha256:[a-f0-9]{64}$/.test(artifact) || !Number.isInteger(exitCode)
      || receipt?.artifactDigest !== artifact || receipt.exitCode !== exitCode
      || receipt.verification?.valid !== true || receipt.verification.artifactDigest !== artifact) {
    throw new Error("Unverified shared RCC execution receipt");
  }
  return { artifactDigest: artifact, exitCode, verification: { artifactDigest: artifact, valid: true } };
}

module.exports = { compareRestoredFile, executionEvidence, jatRestoredWorkspace, startManagedServe };
