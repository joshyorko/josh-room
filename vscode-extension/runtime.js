const childProcess = require("child_process");
const crypto = require("crypto");
const fs = require("fs");
const https = require("https");
const os = require("os");
const path = require("path");
const { pipeline, finished } = require("stream/promises");

const DIGEST = /^[0-9a-f]{64}$/;
const VERSION = /^v\d+\.\d+\.\d+$/;
const ROOM_VERSION = /^(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)(?:-(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*)?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?(?![\s\S])/;
const JAT_SOURCE_URL_PREFIX = "https://api.github.com/repos/joshyorko/josh-all-the-things/tarball/";
const MANIFEST_PATH = path.join(__dirname, "runtime", "manifest.json");
const HAULER_VERSION_CHECK = "import os, shutil, subprocess, sys; executable = shutil.which('hauler'); prefix = os.environ.get('CONDA_PREFIX'); prefix_root = os.path.realpath(prefix) if prefix else ''; resolved = os.path.realpath(executable) if executable else ''; python_resolved = os.path.realpath(sys.executable); inside = bool(prefix_root and resolved.startswith(prefix_root + os.sep)); python_inside = bool(prefix_root and python_resolved.startswith(prefix_root + os.sep)); sys.exit(127 if not (inside and python_inside) else subprocess.run([resolved, 'version'], check=False).returncode)";


function haulerVersionCommand(tools) {
  return tools
    ? ["python", "-I", path.join(__dirname, "runtime", "verify_prefix.py"), JSON.stringify(tools)]
    : ["python", "-c", HAULER_VERSION_CHECK];
}

function isDigest(value) {
  return typeof value === "string" && /^sha256:[0-9a-f]{64}$/.test(value);
}

function rccPathIsSafe(filename) {
  return typeof filename === "string" && !/\s/.test(filename);
}

function rccHomePath(storageRoot) {
  const preferred = path.join(storageRoot, "robocorp");
  if (rccPathIsSafe(preferred)) return preferred;
  const digest = crypto.createHash("sha256").update(storageRoot).digest("hex").slice(0, 16);
  const candidates = [
    process.env.XDG_CACHE_HOME,
    process.env.LOCALAPPDATA,
    path.join(os.homedir(), ".cache"),
    os.tmpdir(),
    path.parse(os.tmpdir()).root,
    process.platform === "win32" ? "C:\\" : "/tmp",
  ];
  const base = candidates.find((candidate) => rccPathIsSafe(candidate));
  if (!base) throw new Error("Josh Room could not find a space-safe RCC home");
  return path.join(base, "josh-room", `rcc-${digest}`);
}

function localFallbackReason(error) {
  const reason = error?.fallbackReason;
  return reason === "environment-compatibility" ? reason : undefined;
}

function compatibilityError(error) {
  if (error && /incompatib|os[-_ ]?version|minimum[-_ ]?version|kernel|compatibility/i.test(error.message || String(error))) {
    error.fallbackReason = "environment-compatibility";
  }
  return error;
}

function localArtifactMissing(error) {
  return /artifact is not local|no provider was supplied/i.test(error?.message || String(error));
}

function cancellationError() {
  return Object.assign(new Error("Josh Room runtime preparation cancelled"), { name: "AbortError", code: "ABORT_ERR" });
}

function throwIfCancelled(options = {}) {
  if (options.cancellationToken?.isCancellationRequested) throw cancellationError();
}

async function cancellableCall(operation, args, options) {
  throwIfCancelled(options);
  try {
    const result = await operation(...args, options);
    throwIfCancelled(options);
    return result;
  } catch (error) {
    throwIfCancelled(options);
    throw error;
  }
}

function runtimeCommand(options) {
  return (executable, args, commandOptions) => cancellableCall(options.runJson || runJsonCommand,
    [executable, args], { ...commandOptions, cancellationToken: options.cancellationToken });
}

async function acquirePinnedArtifact({
  rccExecutable, artifactDigest, archivePath, archiveCached, forceArchive, runJson, cwd, environment, onProgress, onOutput, label, cancellationToken,
}) {
  const options = { cwd, env: environment, onOutput, cancellationToken };
  throwIfCancelled(options);
  if (archiveCached && !forceArchive) {
    onProgress?.({ phase: "verify", message: `Checking cached ${label} materialization` });
    try {
      const acquired = await runJson(
        rccExecutable,
        ["env", "acquire", "--artifact", artifactDigest, "--permissive-local", "--json"],
        options,
      );
      const artifact = acquired?.artifactDigest ?? acquired?.artifact_digest;
      if (artifact === artifactDigest && acquired?.verification?.valid === true) {
        onProgress?.({ phase: "reuse", message: `Reusing cached ${label} materialization` });
        throwIfCancelled(options);
        return acquired;
      }
      const detail = acquired?.error || acquired?.message;
      if (typeof detail === "string" && /incompatib|os[-_ ]?version|minimum[-_ ]?version|kernel|compatibility/i.test(detail)) {
        throw new Error(detail);
      }
    } catch (error) {
      throwIfCancelled(options);
      if (!localArtifactMissing(error)) throw error;
    }
  }
  onProgress?.({ phase: "import", message: `Importing ${label} into private RCC storage` });
  return runJson(
    rccExecutable,
    ["env", "acquire", "--archive", archivePath, "--permissive-local", "--json"],
    options,
  );
}

function resolvePlatform(platform = process.platform, arch = process.arch) {
  if (platform === "linux" && arch === "x64") return "linux-x64";
  if (platform === "win32" && arch === "x64") return "win32-x64";
  if (platform === "darwin") throw new Error("Josh Room does not support macOS yet; use a supported Linux or Windows x64 host.");
  throw new Error(`Josh Room runtime platform is not supported: ${platform}/${arch}`);
}

function selectJatArtifact(jat, platform) {
  const platformArtifacts = jat?.environment_artifacts;
  if (platformArtifacts && typeof platformArtifacts === "object" && !Array.isArray(platformArtifacts)) {
    const selected = platformArtifacts[platform];
    if (selected && typeof selected === "object" && !Array.isArray(selected)) return selected;
  }
  if (platform === "linux-x64" && jat?.environment_artifact) return jat.environment_artifact;
  throw new Error(`Josh Room runtime manifest is missing a JAT environment artifact pin for ${platform}`);
}

function readManifest(source = MANIFEST_PATH) {
  const manifest = typeof source === "string"
    ? JSON.parse(fs.readFileSync(source, "utf8"))
    : source;
  if (!manifest || typeof manifest !== "object" || manifest.schema_version !== 1) {
    throw new Error("Josh Room runtime manifest has an invalid schema");
  }
  if (typeof manifest.extension_version !== "string" || !manifest.extension_version) {
    throw new Error("Josh Room runtime manifest is missing extension_version");
  }
  const rcc = manifest.rcc;
  if (!rcc || typeof rcc !== "object" || !VERSION.test(rcc.version)) {
    throw new Error("Josh Room runtime manifest is missing an exact RCC version");
  }
  if (!rcc.platforms || typeof rcc.platforms !== "object") {
    throw new Error("Josh Room runtime manifest is missing RCC platform pins");
  }
  for (const [platform, pin] of Object.entries(rcc.platforms)) {
    if (!pin || typeof pin !== "object"
      || typeof pin.asset !== "string" || !pin.asset
      || typeof pin.url !== "string" || !pin.url.startsWith("https://")
      || typeof pin.sha256 !== "string" || !DIGEST.test(pin.sha256)) {
      throw new Error(`RCC platform pin is invalid: ${platform}`);
    }
    if (pin.url !== "https://github.com/joshyorko/rcc/releases/download/" + rcc.version + "/" + pin.asset || !/^[A-Za-z0-9._-]+$/.test(pin.asset)) {
      throw new Error(`RCC platform pin is outside the official RCC release host: ${platform}`);
    }
  }
  if (manifest.controller?.source_sha256 || typeof source === "string") {
    if (!DIGEST.test(manifest.controller?.source_sha256 || "") || !DIGEST.test(manifest.controller.probe_sha256 || "")
      || Object.keys(manifest.controller).length !== 2
      || rcc.version !== "v18.20.2" || rcc.source_sha !== "ba834191c7e408fc37700f675c841e03222cec35"
      || Object.keys(rcc.platforms).length !== 2
      || Object.keys(manifest.jat?.environment_artifacts || {}).length !== 2
      || !/^[0-9a-f]{40}$/.test(manifest.jat?.git_sha || "")
      || manifest.jat.source_archive?.asset !== `josh-all-the-things-${manifest.jat.git_sha}.tar.gz`
      || manifest.jat.source_archive.url !== JAT_SOURCE_URL_PREFIX + manifest.jat.git_sha
      || !DIGEST.test(manifest.jat.source_archive.sha256)
      || !Number.isSafeInteger(manifest.jat.source_archive.size) || manifest.jat.source_archive.size <= 0
      || !DIGEST.test(manifest.jat?.source_archive?.tree_sha256 || "")
      || manifest.jat.rcc || manifest.jat.environment_artifact
      || !/^v\d+\.\d+\.\d+-jat-runtime$/.test(manifest.jat.release_tag)) {
      throw new Error("The installed runtime must use one verified JAT release");
    }
    const probe = path.join(__dirname, "runtime", "verify_prefix.py");
    if (!fs.lstatSync(probe).isFile()
        || crypto.createHash("sha256").update(fs.readFileSync(probe)).digest("hex") !== manifest.controller.probe_sha256) {
      throw new Error("Installed runtime verifier differs from the release");
    }
    for (const platform of ["linux-x64", "win32-x64"]) {
      const pin = selectJatArtifact(manifest.jat, platform);
      const tools = pin?.verified_shared_runtime;
      const asset = "jat-runtime-" + (platform === "linux-x64" ? "linux" : "windows") + "-amd64.rcca";
      if (!isDigest(pin?.digest) || !isDigest(pin.specification_digest)
        || pin.rcc_version !== rcc.version || pin.rcc_source_sha !== rcc.source_sha
        || rcc.platforms[platform]?.asset !== (platform === "linux-x64" ? "rcc-linux64" : "rcc-windows64.exe")
        || !Number.isSafeInteger(rcc.platforms[platform].size) || rcc.platforms[platform].size <= 0
        || pin.archive?.asset !== asset
        || pin.archive.url !== `https://github.com/joshyorko/josh-all-the-things/releases/download/${manifest.jat.release_tag}/${asset}`
        || !DIGEST.test(pin.archive.sha256) || !Number.isSafeInteger(pin.archive.size) || pin.archive.size <= 0
        || tools?.protocol !== 1 || tools.python !== "3.13.11" || tools.boto3 !== "1.43.82"
        || tools.zstandard !== "0.25.0" || tools.age !== "1.3.1" || tools.restic !== "0.19.1"
        || !["age", "age_keygen", "reader", "restic"].every(name => DIGEST.test(tools[name + "_sha256"]))
        || (platform === "linux-x64" ? !DIGEST.test(tools.imports_sha256) || tools.verified_writer !== "room-append-v1"
          : tools.imports_sha256 !== null || tools.verified_writer !== "restic-backup")) {
        throw new Error("The shared JAT artifact is missing a verified native tool receipt");
      }
    }
  }
  return manifest;
}

function privatePaths(context) {
  const storageRoot = path.resolve(context.globalStorageUri.fsPath);
  return {
    storageRoot,
    runtimeRoot: path.join(storageRoot, "runtime"),
    rccHome: rccHomePath(storageRoot),
    configRoot: path.join(storageRoot, "config"),
    instanceRoot: path.join(storageRoot, "state", "josh-room"),
    runtimeRootDirectory: path.join(storageRoot, "runtime", "josh-room"),
    jatRoot: path.join(storageRoot, "runtime", "jat"),
    jatArtifactRoot: path.join(storageRoot, "runtime", "jat-artifact"),
    controllerRoot: path.join(storageRoot, "runtime", "controller"),
    logsRoot: path.join(storageRoot, "logs"),
  };
}

function localFallbackRecordPath(context) {
  return path.join(privatePaths(context).runtimeRoot, "local-fallback.json");
}

function readLocalFallbackRecord(context) {
  const filename = localFallbackRecordPath(context);
  try {
    const stat = fs.lstatSync(filename);
    if (!stat.isFile() || stat.isSymbolicLink()) return undefined;
    const record = JSON.parse(fs.readFileSync(filename, "utf8"));
    return record && typeof record === "object" && !Array.isArray(record) ? record : undefined;
  } catch (_error) {
    return undefined;
  }
}

function localFallbackRecordMatches(record, expected) {
  if (!record || !expected || record.schema_version !== 1) return false;
  return Object.entries(expected).every(([key, value]) => record[key] === value);
}

async function verifyLocalJatArtifact(context, rccRuntime, artifact, jatRobot, options = {}) {
  throwIfCancelled(options);
  const paths = privatePaths(context);
  const environment = { ...rccProcessEnvironment(), ROBOCORP_HOME: paths.rccHome, RCC_HOLOTREE_MODE: "private" };
  await fs.promises.mkdir(paths.logsRoot, { recursive: true, mode: 0o700 });
  const receiptFile = path.join(paths.logsRoot, `local-jat-reuse-${process.pid}-${Date.now()}.json`);
  try {
    const verified = await runtimeCommand(options)(
      rccRuntime.executable,
      ["--no-build", "env", "exec", "--artifact", artifact, "--provider", "local", "--permissive-local", "--inherit-streams", "--receipt-file", receiptFile, "--", ...haulerVersionCommand(options.tools)],
      { cwd: path.dirname(jatRobot), env: environment, receiptFile, onOutput: options.onOutput },
    );
    const artifactDigest = verified?.artifactDigest ?? verified?.artifact_digest;
    const exitCode = verified?.exitCode ?? verified?.exit_code ?? verified?.exit;
    return artifactDigest === artifact && exitCode === 0 && verified.verification?.valid === true;
  } catch (error) {
    throwIfCancelled(options);
    if (error.code === "ABORT_ERR" || error.name === "AbortError") throw error;
    return false;
  } finally {
    await fs.promises.rm(receiptFile, { force: true }).catch(() => {});
  }
}

async function buildLocalJatArtifact(context, rccRuntime, jatRobot, options = {}) {
  throwIfCancelled(options);
  const release = await acquireProcessLock(path.join(privatePaths(context).runtimeRoot, "local-jat-build.lock"), options);
  const persistArtifact = async (result) => {
    throwIfCancelled(options);
    await options.onArtifact?.(result);
    return result;
  };
  try {
    const record = readLocalFallbackRecord(context);
    const cachedArtifact = record?.jat_source_sha === options.expectedJatSourceSha
      && (!options.identity || localFallbackRecordMatches(record, options.identity))
      ? (record?.local_jat_artifact_digest || record?.jat_artifact_digest)
      : undefined;
    if (isDigest(cachedArtifact)
      && await verifyLocalJatArtifact(context, rccRuntime, cachedArtifact, jatRobot, options)) {
      return persistArtifact({ artifact: cachedArtifact });
    }
    await options.beforeBuild?.();
    return persistArtifact(await buildLocalJatArtifactUnlocked(context, rccRuntime, jatRobot, options));
  } finally {
    await release();
  }
}

async function buildLocalJatArtifactUnlocked(context, rccRuntime, jatRobot, options = {}) {
  throwIfCancelled(options);
  const paths = privatePaths(context);
  const environment = { ...rccProcessEnvironment(), ROBOCORP_HOME: paths.rccHome, RCC_HOLOTREE_MODE: "private" };
  const runJson = runtimeCommand(options);
  options.onProgress?.({ phase: "local-jat", message: "Building local JAT artifact once" });
  const published = await runJson(
    rccRuntime.executable,
    ["env", "publish", "--robot", jatRobot, "--provider", "local", "--json"],
    { cwd: path.dirname(jatRobot), env: environment, onOutput: options.onOutput },
  );
  const artifact = published?.artifactDigest || published?.artifact_digest;
  if (!isDigest(artifact)) throw new Error("managed RCC local JAT publish did not return an artifact digest");
  await fs.promises.mkdir(paths.logsRoot, { recursive: true, mode: 0o700 });
  const receiptFile = path.join(paths.logsRoot, `local-jat-${process.pid}-${Date.now()}.json`);
  options.onProgress?.({ phase: "local-jat", message: "Verifying Hauler through local JAT artifact" });
  let verified;
  try {
    verified = await runJson(
      rccRuntime.executable,
      ["--no-build", "env", "exec", "--artifact", artifact, "--provider", "local", "--permissive-local", "--inherit-streams", "--receipt-file", receiptFile, "--", ...haulerVersionCommand(options.tools)],
      { cwd: path.dirname(jatRobot), env: environment, receiptFile, onOutput: options.onOutput },
    );
    const exitCode = verified?.exitCode ?? verified?.exit_code ?? verified?.exit;
    if ((verified?.artifactDigest !== artifact && verified?.artifact_digest !== artifact) || exitCode !== 0 || verified.verification?.valid !== true) {
      throw new Error("local JAT artifact failed Hauler version verification");
    }
  } finally {
    await fs.promises.rm(receiptFile, { force: true }).catch(() => {});
  }
  return {
    artifact,
    specification: published.specificationDigest || published.specification_digest,
    blueprint: published.legacyBlueprintKey || published.legacy_blueprint_key,
  };
}


async function writeLocalFallbackRecord(context, record) {
  const filename = localFallbackRecordPath(context);
  await fs.promises.mkdir(path.dirname(filename), { recursive: true, mode: 0o700 });
  const temporary = path.join(path.dirname(filename), `.local-fallback.${process.pid}.${Date.now()}`);
  const value = { schema_version: 1, ...record };
  await fs.promises.writeFile(temporary, `${JSON.stringify(value, null, 2)}\n`, { mode: 0o600 });
  await fs.promises.chmod(temporary, 0o600);
  await fs.promises.rename(temporary, filename);
}

async function writeLocalFallbackRecordWithLock(context, record, options = {}) {
  const release = await acquireProcessLock(path.join(privatePaths(context).runtimeRoot, "local-jat-build.lock"), options);
  try {
    const current = readLocalFallbackRecord(context);
    const identityKeys = [
      "mode", "extension_version", "rcc_version", "platform", "jat_source_sha",
      "portable_jat_artifact_digest", "controller_source_version", "controller_artifact_digest",
    ];
    const sameIdentity = identityKeys.every((key) => current?.[key] === record?.[key]);
    const merged = { ...record };
    if (sameIdentity) {
      if (!merged.local_jat_artifact_digest && current?.local_jat_artifact_digest) {
        merged.local_jat_artifact_digest = current.local_jat_artifact_digest;
      }
      if (!merged.jat_artifact_digest && current?.jat_artifact_digest) {
        merged.jat_artifact_digest = current.jat_artifact_digest;
      }
    }
    await writeLocalFallbackRecord(context, merged);
  } finally {
    await release();
  }
}

async function clearLocalFallbackRecord(context) {
  await fs.promises.rm(localFallbackRecordPath(context), { force: true });
}

async function processLockIsStale(filename, staleAfterMs) {
  try {
    const entries = await fs.promises.readdir(filename, { withFileTypes: true });
    const ownerEntry = entries.find((entry) => entry.isFile() && entry.name.startsWith(".owner-"))
      || entries.find((entry) => entry.isFile() && entry.name === "owner.json");
    if (ownerEntry) {
      const owner = JSON.parse(await fs.promises.readFile(path.join(filename, ownerEntry.name), "utf8"));
      const validOwner = owner && typeof owner === "object" && !Array.isArray(owner)
        && typeof owner.token === "string" && Boolean(owner.token);
      if (validOwner && Number.isInteger(owner.pid) && owner.pid > 0) {
        try {
          process.kill(owner.pid, 0);
          return false;
        } catch (error) {
          if (error.code === "EPERM") return false;
          if (error.code === "ESRCH") return true;
        }
      }
    }
  } catch (error) {
    if (error.name !== "SyntaxError" && error.code !== "ENOENT" && error.code !== "EISDIR") throw error;
  }
  const stat = await fs.promises.stat(filename).catch((error) => {
    if (error.code === "ENOENT") return undefined;
    throw error;
  });
  return Boolean(stat && Date.now() - stat.mtimeMs >= staleAfterMs);
}

async function reclaimStaleProcessLock(filename, staleAfterMs) {
  let entries;
  try {
    entries = await fs.promises.readdir(filename, { withFileTypes: true });
  } catch (error) {
    if (error.code === "ENOENT") return;
    throw error;
  }
  const ownerEntry = entries.find((entry) => entry.isFile() && entry.name.startsWith(".owner-"))
    || entries.find((entry) => entry.isFile() && entry.name === "owner.json");
  if (!ownerEntry) {
    const stat = await fs.promises.stat(filename).catch((error) => {
      if (error.code === "ENOENT") return undefined;
      throw error;
    });
    if (!stat || Date.now() - stat.mtimeMs < staleAfterMs) return;
    const currentEntries = await fs.promises.readdir(filename, { withFileTypes: true }).catch((error) => {
      if (error.code === "ENOENT") return undefined;
      throw error;
    });
    if (!currentEntries || currentEntries.length) return;
    const currentStat = await fs.promises.stat(filename).catch((error) => {
      if (error.code === "ENOENT") return undefined;
      throw error;
    });
    if (
      !currentStat
      || currentStat.dev !== stat.dev
      || currentStat.ino !== stat.ino
      || Date.now() - currentStat.mtimeMs < staleAfterMs
    ) return;
    try {
      await fs.promises.rmdir(filename);
    } catch (error) {
      if (error.code !== "ENOENT" && error.code !== "ENOTEMPTY") throw error;
    }
    return;
  }
  const ownerFilename = path.join(filename, ownerEntry.name);
  let observedToken;
  try {
    const owner = JSON.parse(await fs.promises.readFile(ownerFilename, "utf8"));
    const validOwner = owner && typeof owner === "object" && typeof owner.token === "string" && owner.token;
    observedToken = validOwner ? owner.token : undefined;
    let ownerDead = false;
    if (validOwner && Number.isInteger(owner.pid) && owner.pid > 0) {
      try {
        process.kill(owner.pid, 0);
        return;
      } catch (error) {
        if (error.code === "EPERM") return;
        if (error.code !== "ESRCH") throw error;
        ownerDead = true;
      }
    }
    if (validOwner && !ownerDead) {
      const stat = await fs.promises.stat(filename).catch((error) => {
        if (error.code === "ENOENT") return undefined;
        throw error;
      });
      if (!stat || Date.now() - stat.mtimeMs < staleAfterMs) return;
    }
  } catch (error) {
    if (error.code === "ENOENT") return;
    if (error.name !== "SyntaxError") throw error;
    const stat = await fs.promises.stat(filename).catch((statError) => {
      if (statError.code === "ENOENT") return undefined;
      throw statError;
    });
    if (!stat || Date.now() - stat.mtimeMs < staleAfterMs) return;
  }
  let currentOwner;
  try {
    currentOwner = JSON.parse(await fs.promises.readFile(ownerFilename, "utf8"));
  } catch (error) {
    if (error.code === "ENOENT") return;
    if (error.name !== "SyntaxError") throw error;
  }
  const markerToken = ownerEntry.name.startsWith(".owner-") ? ownerEntry.name.slice(".owner-".length) : undefined;
  if (markerToken && currentOwner?.token && currentOwner.token !== markerToken) return;
  if (!markerToken && observedToken !== undefined && currentOwner?.token !== observedToken) return;
  if (!markerToken && observedToken === undefined && currentOwner?.token) return;
  const directoryStat = await fs.promises.stat(filename).catch((error) => {
    if (error.code === "ENOENT") return undefined;
    throw error;
  });
  if (!directoryStat) return;
  try {
    await fs.promises.unlink(ownerFilename);
  } catch (error) {
    if (error.code === "ENOENT") return;
    throw error;
  }
  const currentEntries = await fs.promises.readdir(filename, { withFileTypes: true }).catch((error) => {
    if (error.code === "ENOENT") return undefined;
    throw error;
  });
  const currentStat = await fs.promises.stat(filename).catch((error) => {
    if (error.code === "ENOENT") return undefined;
    throw error;
  });
  if (
    !currentEntries
    || currentEntries.length
    || !currentStat
    || currentStat.dev !== directoryStat.dev
    || currentStat.ino !== directoryStat.ino
  ) return;
  try {
    await fs.promises.rmdir(filename);
  } catch (error) {
    if (error.code !== "ENOENT" && error.code !== "ENOTEMPTY") throw error;
  }
}


async function acquireProcessLock(filename, options = {}, timeoutMs = 30 * 60 * 1000) {
  throwIfCancelled(options);
  await fs.promises.mkdir(path.dirname(filename), { recursive: true, mode: 0o700 });
  const deadline = Date.now() + timeoutMs;
  const staleAfterMs = 30 * 1000;
  while (true) {
    throwIfCancelled(options);
    try {
      await fs.promises.mkdir(filename, { recursive: false, mode: 0o700 });
      const token = crypto.randomUUID();
      const marker = path.join(filename, `.owner-${token}`);
      await fs.promises.writeFile(
        marker,
        `${JSON.stringify({ pid: process.pid, started_at: Date.now(), token })}\n`,
        { mode: 0o600, flag: "wx" },
      );
      const lockStat = await fs.promises.stat(filename);
      return async () => {
        try {
          await fs.promises.unlink(marker);
          const currentEntries = await fs.promises.readdir(filename, { withFileTypes: true });
          const currentStat = await fs.promises.stat(filename);
          if (
            currentEntries.length
            || currentStat.dev !== lockStat.dev
            || currentStat.ino !== lockStat.ino
          ) return;
          await fs.promises.rmdir(filename);
        } catch (error) {
          if (error.code !== "ENOENT" && error.code !== "ENOTEMPTY") throw error;
        }
      };
    } catch (error) {
      if (error.code === "ENOENT") continue;
      if (error.code === "EEXIST" && await processLockIsStale(filename, staleAfterMs)) {
        await reclaimStaleProcessLock(filename, staleAfterMs);
        continue;
      }
      if (error.code !== "EEXIST" || Date.now() >= deadline) {
        throw new Error(`managed runtime lock unavailable at ${filename}: ${error.message}`);
      }
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
  }
}


async function ensureFreeSpace(root, requiredBytes, label) {
  if (!Number.isInteger(requiredBytes) || requiredBytes < 1 || typeof fs.promises.statfs !== "function") return;
  const stats = await fs.promises.statfs(root);
  const available = Number(stats.bavail) * Number(stats.bsize);
  const needed = requiredBytes * 3;
  if (Number.isFinite(available) && available < needed) {
    throw new Error(`insufficient free space for ${label} under managed path ${root}: need approximately ${needed} bytes, have ${available}`);
  }
}

async function ensureManagedRcc(context, manifestSource = MANIFEST_PATH, options = {}) {
  throwIfCancelled(options);
  const manifest = readManifest(manifestSource);
  const platform = options.platform || resolvePlatform();
  const pin = manifest.rcc.platforms[platform];
  if (!pin) {
    const detail = platform === "win32-x64"
      ? "a Windows RCC binary and matching Windows JAT environment artifact must be published and pinned first"
      : `no RCC binary is pinned for ${platform}`;
    throw new Error(`Josh Room cannot start on ${platform}: ${detail}`);
  }
  const paths = privatePaths(context);
  const executableName = platform === "win32-x64" ? "rcc.exe" : "rcc";
  const executable = path.join(paths.runtimeRoot, "rcc", manifest.rcc.version, platform, executableName);
  const directory = path.dirname(executable);
  await fs.promises.mkdir(directory, { recursive: true, mode: 0o700 });
  const verifyVersion = (executable, expected) => cancellableCall(options.verifyVersion || verifyRccVersion, [executable, expected], options);
  const download = (url, destination) => cancellableCall(options.download || downloadFile, [url, destination], options);
  const report = (message, extra = {}) => options.onProgress?.({ phase: message, message, ...extra });
  report("Resolving managed RCC");

  if (await isRegularFile(executable)) {
    const observed = await sha256File(executable, options);
    if (observed !== pin.sha256) {
      throw new Error(`cached RCC checksum does not match ${manifest.rcc.version}`);
    }
    await verifyVersion(executable, manifest.rcc.version);
    report("Reusing cached verified RCC");
    throwIfCancelled(options);
    return { executable, storageRoot: paths.storageRoot, platform, version: manifest.rcc.version };
  }
  if (await pathExists(executable)) {
    throw new Error(`managed RCC path is not a regular file: ${executable}`);
  }

  throwIfCancelled(options);
  const temporaryDirectory = await fs.promises.mkdtemp(path.join(directory, ".rcc-download-"));
  const temporary = path.join(temporaryDirectory, pin.asset);
  try {
    report("Downloading RCC");
    await download(pin.url, temporary);
    report("Verifying RCC SHA256");
    const observed = await sha256File(temporary, options);
    if (observed !== pin.sha256) {
      throw new Error(`downloaded RCC checksum mismatch: expected ${pin.sha256}, got ${observed}`);
    }
    await fs.promises.chmod(temporary, 0o700);
    await verifyVersion(temporary, manifest.rcc.version);
    throwIfCancelled(options);
    await fs.promises.rename(temporary, executable);
  } finally {
    await fs.promises.rm(temporaryDirectory, { recursive: true, force: true });
  }
  throwIfCancelled(options);
  report("Managed RCC ready");
  throwIfCancelled(options);
  return { executable, storageRoot: paths.storageRoot, platform, version: manifest.rcc.version };
}

async function verifyJatArtifact(context, manifestSource, rccRuntime, artifactDigest, options = {}) {
  throwIfCancelled(options);
  const manifest = readManifest(manifestSource);
  const platform = options.platform || resolvePlatform();
  const artifact = selectJatArtifact(manifest.jat, platform);
  if (!artifactDigest || artifact?.digest !== artifactDigest) {
    throw new Error("managed JAT artifact does not match the pinned manifest artifact");
  }
  if (!rccRuntime?.executable || !rccRuntime?.version) {
    throw new Error("managed RCC runtime is required for JAT verification");
  }
  const paths = privatePaths(context);
  await fs.promises.mkdir(paths.logsRoot, { recursive: true, mode: 0o700 });
  const environment = {
    ...rccProcessEnvironment(),
    ROBOCORP_HOME: paths.rccHome,
    RCC_HOLOTREE_MODE: "private",
  };
  const runJson = runtimeCommand(options);
  const receiptFile = path.join(paths.logsRoot, `jat-artifact-${process.pid}-${Date.now()}-${crypto.randomBytes(8).toString("hex")}.json`);
  const executed = await runJson(
    rccRuntime.executable,
    ["--no-build", "env", "exec", "--artifact", artifactDigest, "--permissive-local", "--inherit-streams", "--receipt-file", receiptFile, "--json", "--", ...haulerVersionCommand(artifact.verified_shared_runtime)],
    { cwd: paths.storageRoot, env: environment, receiptFile, onOutput: options.onOutput },
  );
  const observedArtifact = executed?.artifactDigest ?? executed?.artifact_digest;
  const exitCode = executed?.exitCode ?? executed?.exit_code ?? executed?.exit;
  if (observedArtifact !== artifactDigest || exitCode !== 0 || executed?.verification?.valid !== true) {
    throw new Error("acquired JAT environment failed Hauler version verification");
  }
  return artifactDigest;
}

function artifactArchivePath(root, archivePin) {
  // Asset basenames are reused across releases; the verified archive digest is
  // the cache identity. Keep older cache entries untouched during upgrades.
  if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(archivePin.asset)) {
    throw new Error("environment archive asset must be a safe basename");
  }
  return path.join(root, `${archivePin.sha256}-${archivePin.asset}`);
}

function mergeRuntimeEnvironment(inherited, overrides = {}, platform = process.platform) {
  if (platform !== "win32") return { ...inherited, ...overrides };
  const normalize = (source) => {
    const result = { ...source };
    // Node selects the lexically first case-insensitive duplicate on Windows.
    const keys = Object.keys(result).filter((key) => key.toLowerCase() === "path").sort();
    const value = keys.length ? result[keys[0]] : undefined;
    for (const key of keys) delete result[key];
    if (keys.length) result.PATH = value;
    return result;
  };
  return { ...normalize(inherited), ...normalize(overrides) };
}

function rccProcessEnvironment(source = process.env, platform = process.platform) {
  const environment = mergeRuntimeEnvironment(source, {}, platform);
  if (platform === "linux") {
    // Desktop launchers often omit sbin, where the real ldconfig probe lives.
    // Preserve caller precedence and never substitute a compatibility probe.
    const entries = environment.PATH ? environment.PATH.split(path.delimiter) : [];
    for (const directory of ["/usr/sbin", "/sbin"]) {
      if (!entries.includes(directory)) entries.push(directory);
    }
    environment.PATH = entries.join(path.delimiter);
  }
  return environment;
}

async function ensureJatRuntime(context, manifestSource, rccRuntime, options = {}) {
  throwIfCancelled(options);
  const manifest = readManifest(manifestSource);
  const platform = options.platform || resolvePlatform();
  const jat = manifest.jat;
  const artifact = selectJatArtifact(jat, platform);
  const archivePin = artifact?.archive;
  if (!jat || typeof jat.git_sha !== "string" || !/^[0-9a-f]{40}$/.test(jat.git_sha)
    || !archivePin || typeof artifact.digest !== "string" || !/^sha256:[0-9a-f]{64}$/.test(artifact.digest)
    || typeof archivePin.asset !== "string" || typeof archivePin.url !== "string"
    || !archivePin.url.startsWith("https://") || typeof archivePin.sha256 !== "string"
    || !DIGEST.test(archivePin.sha256)
    || archivePin.size !== undefined && (!Number.isInteger(archivePin.size) || archivePin.size < 1)) {
    throw new Error("Josh Room runtime manifest is missing a valid JAT environment artifact pin");
  }
  if (!rccRuntime?.executable || !rccRuntime?.version) {
    throw new Error("managed RCC runtime is required for JAT acquisition");
  }
  const paths = privatePaths(context);
  await fs.promises.mkdir(paths.jatArtifactRoot, { recursive: true, mode: 0o700 });
  const archivePath = artifactArchivePath(paths.jatArtifactRoot, archivePin);
  const download = (url, destination) => cancellableCall(options.download || downloadFile, [url, destination], options);
  let archiveCached = false;
  if (await isRegularFile(archivePath)) {
    archiveCached = true;
    if (archivePin.size !== undefined && (await fs.promises.stat(archivePath)).size !== archivePin.size) {
      throw new Error("cached JAT environment archive size mismatch");
    }
    options.onProgress?.({ phase: "verify", message: "Verifying cached JAT Environment Artifact" });
    const observed = await sha256File(archivePath, options);
    if (observed !== archivePin.sha256) {
      throw new Error("cached JAT environment archive checksum mismatch");
    }
  } else if (await pathExists(archivePath)) {
    throw new Error(`JAT environment archive is not a regular file: ${archivePath}`);
  } else {
    await ensureFreeSpace(paths.jatArtifactRoot, archivePin.size, "JAT Environment Artifact");
    options.onProgress?.({ phase: "jat-artifact", message: "Downloading JAT Environment Artifact" });
    throwIfCancelled(options);
    const temporaryDirectory = await fs.promises.mkdtemp(path.join(paths.jatArtifactRoot, ".download-"));
    const temporary = path.join(temporaryDirectory, archivePin.asset);
    try {
      await download(archivePin.url, temporary);
      if (archivePin.size !== undefined && (await fs.promises.stat(temporary)).size !== archivePin.size) {
        throw new Error("downloaded JAT environment archive size mismatch");
      }
      options.onProgress?.({ phase: "jat-artifact", message: "Verifying JAT Environment Artifact" });
      const observed = await sha256File(temporary, options);
      if (observed !== archivePin.sha256) {
        throw new Error(`downloaded JAT environment checksum mismatch: expected ${archivePin.sha256}, got ${observed}`);
      }
      await fs.promises.chmod(temporary, 0o600);
      throwIfCancelled(options);
      await fs.promises.rename(temporary, archivePath);
    } finally {
      await fs.promises.rm(temporaryDirectory, { recursive: true, force: true });
    }
  }
  const ensureSource = options.ensureSource || ensureJatSource;
  const jatRoot = await cancellableCall(ensureSource, [context, jat], options);
  const environment = {
    ...rccProcessEnvironment(),
    ROBOCORP_HOME: paths.rccHome,
    RCC_HOLOTREE_MODE: "private",
  };
  const runJson = runtimeCommand(options);
  let acquired;
  try {
    acquired = await acquirePinnedArtifact({
      rccExecutable: rccRuntime.executable,
      artifactDigest: artifact.digest,
      archivePath,
      archiveCached,
      forceArchive: options.forceArchive === true,
      runJson,
      cwd: paths.storageRoot,
      environment,
      onProgress: options.onProgress,
      onOutput: options.onOutput,
      label: "JAT Environment Artifact",
      cancellationToken: options.cancellationToken,
    });
  } catch (error) {
    throw compatibilityError(error);
  }
  const acquiredArtifact = acquired?.artifactDigest ?? acquired?.artifact_digest;
  if (acquiredArtifact !== artifact.digest || acquired?.verification?.valid !== true) {
    const detail = acquired?.error || acquired?.message || "RCC did not validate the pinned JAT environment artifact";
    const error = new Error(`RCC rejected the pinned JAT environment artifact: ${detail}`);
    if (/incompatib|os[-_ ]?version|minimum[-_ ]?version|kernel|compatibility/i.test(String(detail))) {
      error.fallbackReason = "environment-compatibility";
    }
    throw error;
  }
  options.onProgress?.({ phase: "compatibility", message: "Checking host/artifact compatibility" });
  throwIfCancelled(options);
  await verifyJatArtifact(context, manifestSource, rccRuntime, artifact.digest, options);
  options.onProgress?.({ phase: "holotree", message: "Materializing JAT Holotree" });
  throwIfCancelled(options);
  return {
    artifact: artifact.digest,
    archive: archivePath,
    jatRoot,
    sourceSha: jat.git_sha,
  };
}

function runtimeEnvironment(context, runtime, workspace) {
  const paths = privatePaths(context);
  const values = runtime || {};
  const roomVersion = context?.extension?.packageJSON?.version;
  if (typeof roomVersion !== "string" || !ROOM_VERSION.test(roomVersion)) {
    throw new Error("installed Josh Room extension has an invalid package version");
  }
  const managedBin = values.rccExecutable ? path.dirname(values.rccExecutable) : "";
  return {
    RCC_HOLOTREE_MODE: "private",
    ROBOCORP_HOME: paths.rccHome,
    JOSH_ROOM_RCC_HOME: paths.rccHome,
    JOSH_ROOM_RCC_EXE: values.rccExecutable || "",
    JOSH_ROOM_RCC_VERSION: values.rccVersion || "",
    JOSH_ROOM_JAT_RCC_EXE: values.rccExecutable || "",
    JOSH_ROOM_CONTROLLER_ROOT: values.controllerRoot || paths.controllerRoot,
    JOSH_ROOM_CONTROLLER_ARTIFACT: values.controllerArtifact || "",
    JOSH_ROOM_JAT_ROOT: values.jatRoot || paths.jatRoot,
    JOSH_ROOM_JAT_ARTIFACT: values.jatArtifact || "",
    JOSH_ROOM_JAT_SHA: values.jatSourceSha || "",
    ...(values.resticSha256 ? { JOSH_ROOM_RESTIC_SHA256: values.resticSha256 } : {}),
    JOSH_ROOM_INSTANCE: paths.instanceRoot,
    JOSH_ROOM_CONFIG_DIR: paths.configRoot,
    JOSH_ROOM_EXTENSION_VERSION: roomVersion,
    XDG_RUNTIME_DIR: path.join(paths.runtimeRoot, "xdg-runtime"),
    PYTHONPATH: values.controllerRoot || paths.controllerRoot,
    PYTHONNOUSERSITE: "1", PYTHONSAFEPATH: "1", PYTHONDONTWRITEBYTECODE: "1",
    PATH: [managedBin, rccProcessEnvironment().PATH].filter(Boolean).join(path.delimiter),
    JOSH_ROOM_EXTENSION_MODE: "1",
    ...(workspace ? { JOSH_ROOM_WORKSPACE_ROOT: path.resolve(workspace) } : {}),
  };
}

async function isRegularFile(filename) {
  try {
    const stat = await fs.promises.lstat(filename);
    return stat.isFile() && !stat.isSymbolicLink();
  } catch (error) {
    if (error.code === "ENOENT") return false;
    throw error;
  }
}
async function isRealDirectory(filename) {
  try {
    const stat = await fs.promises.lstat(filename);
    return stat.isDirectory() && !stat.isSymbolicLink();
  } catch (error) {
    if (error.code === "ENOENT") return false;
    throw error;
  }
}


async function pathExists(filename) {
  try {
    await fs.promises.lstat(filename);
    return true;
  } catch (error) {
    if (error.code === "ENOENT") return false;
    throw error;
  }
}

async function sha256File(filename, options = {}) {
  throwIfCancelled(options);
  const digest = crypto.createHash("sha256");
  const stream = fs.createReadStream(filename);
  const completion = finished(stream);
  const subscription = options.cancellationToken?.onCancellationRequested(() => stream.destroy(cancellationError()));
  try {
    if (options.cancellationToken?.isCancellationRequested) stream.destroy(cancellationError());
    stream.on("data", (chunk) => digest.update(chunk));
    await completion;
    throwIfCancelled(options);
    return digest.digest("hex");
  } finally {
    subscription?.dispose();
  }
}

async function downloadFile(url, destination, options = {}, redirects = 0) {
  throwIfCancelled(options);
  if (redirects > 5) throw new Error("runtime download redirected too many times");
  let parsed;
  try {
    parsed = new URL(url);
  } catch (error) {
    throw new Error(`runtime download URL is invalid: ${error.message}`);
  }
  if (parsed.protocol !== "https:") throw new Error("runtime downloads require HTTPS");
  let request;
  let response;
  let output;
  const received = new Promise((resolve, reject) => {
    request = https.get(parsed, { headers: { "User-Agent": "Josh-Room-VSCode" } }, resolve);
    request.on("error", reject);
  });
  const closed = new Promise((resolve) => request.once("close", resolve));
  const cancel = () => {
    request.destroy(cancellationError());
    response?.destroy(cancellationError());
    output?.destroy(cancellationError());
  };
  const subscription = options.cancellationToken?.onCancellationRequested(cancel);
  let failed = true;
  try {
    if (options.cancellationToken?.isCancellationRequested) cancel();
    response = await received;
    throwIfCancelled(options);
    if (response.statusCode >= 300 && response.statusCode < 400 && response.headers.location) {
      const location = new URL(response.headers.location, parsed).toString();
      response.destroy();
      await closed;
      return await downloadFile(location, destination, options, redirects + 1);
    }
    if (response.statusCode !== 200) throw new Error(`runtime download returned HTTP ${response.statusCode}`);
    output = fs.createWriteStream(destination, { mode: 0o600 });
    await pipeline(response, output);
    throwIfCancelled(options);
    failed = false;
  } catch (error) {
    throwIfCancelled(options);
    throw error;
  } finally {
    subscription?.dispose();
    response?.destroy();
    request.destroy();
    await closed;
    if (output) {
      output.destroy();
      await finished(output).catch(() => {});
      if (failed) await fs.promises.rm(destination, { force: true });
    }
  }
}

function runCapturedCommand(executable, args, options = {}) {
  return new Promise((resolve, reject) => {
    throwIfCancelled(options);
    const child = childProcess.spawn(executable, args, {
      cwd: options.cwd,
      env: options.env,
      detached: process.platform !== "win32",
      stdio: ["ignore", "pipe", "pipe"],
    });
    let stdout = "";
    let stderr = "";
    let spawnError;
    let cancelled = false;
    let killTimer;
    let treeStopped = Promise.resolve();
    const killGroup = (signal) => {
      if (!child.pid) return;
      try { process.kill(-child.pid, signal); } catch (error) {
        if (error.code !== "ESRCH") child.kill(signal);
      }
    };
    const cancel = () => {
      if (cancelled) return;
      cancelled = true;
      if (process.platform === "win32" && child.pid) {
        treeStopped = new Promise((done) => {
          const killer = childProcess.spawn("taskkill", ["/PID", String(child.pid), "/T", "/F"], { stdio: "ignore", windowsHide: true });
          killer.on("error", () => child.kill());
          killer.on("close", done);
        });
      } else {
        killGroup("SIGTERM");
        killTimer = setTimeout(() => killGroup("SIGKILL"), 1000);
      }
    };
    // RCC stdout can contain environment JSON. Only stderr is eligible for UI sanitization.
    child.stdout.on("data", (chunk) => { stdout += chunk.toString(); });
    child.stderr.on("data", (chunk) => { stderr += chunk.toString(); options.onOutput?.("stderr", chunk.toString()); });
    child.on("error", (error) => { spawnError = error; });
    child.on("close", async (code) => {
      subscription?.dispose();
      clearTimeout(killTimer);
      if (cancelled && process.platform !== "win32") killGroup("SIGKILL");
      await treeStopped;
      if (cancelled || options.cancellationToken?.isCancellationRequested) reject(cancellationError());
      else if (spawnError) reject(spawnError);
      else resolve({ stdout, stderr, code });
    });
    const subscription = options.cancellationToken?.onCancellationRequested(cancel);
    if (options.cancellationToken?.isCancellationRequested) cancel();
  });
}

async function verifyRccVersion(executable, expected, options = {}) {
  const { stdout, stderr, code } = await runCapturedCommand(executable, ["version"], options);
  if (code !== 0 || !(stdout + stderr).includes(expected)) {
    throw new Error(`managed RCC failed version verification for ${expected}`);
  }
}

function parseJsonOutput(output) {
  const text = String(output).trim();
  try {
    return JSON.parse(text);
  } catch (directError) {
    for (let start = 0; start < text.length; start += 1) {
      const opener = text[start];
      if (opener !== "{" && opener !== "[") continue;
      const closer = opener === "{" ? "}" : "]";
      for (let end = text.lastIndexOf(closer); end > start; end = text.lastIndexOf(closer, end - 1)) {
        try {
          return JSON.parse(text.slice(start, end + 1));
        } catch (_error) {
          // Continue until a complete JSON value is found after streamed RCC output.
        }
      }
    }
    throw directError;
  }
}

async function runJsonCommand(executable, args, options = {}) {
  if (options.receiptFile) await fs.promises.rm(options.receiptFile, { force: true });
  const { stdout, stderr, code } = await runCapturedCommand(executable, args, options);
  throwIfCancelled(options);
  if (options.receiptFile) {
    if (!fs.existsSync(options.receiptFile)) {
      throw new Error("managed RCC did not produce an execution receipt");
    }
    try {
      return JSON.parse(fs.readFileSync(options.receiptFile, "utf8"));
    } catch (_error) {
      throw new Error("managed RCC returned an invalid receipt");
    }
  }
  try {
    return parseJsonOutput(stdout);
  } catch (_error) {
    if (code !== 0 && !stdout.trim()) {
      throw new Error(stderr || `managed RCC exited with status ${code}`);
    }
    if (!stdout.trim()) {
      throw new Error("managed RCC returned no JSON result");
    }
    throw new Error("managed RCC returned invalid JSON");
  }
}

function sourceDigest(root, jat = false) {
  const files = [];
  function visit(directory, prefix = "") {
    if (!fs.lstatSync(directory).isDirectory()) throw new Error("Unsafe runtime source directory");
    for (const entry of fs.readdirSync(directory, { withFileTypes: true })) {
      const name = prefix + entry.name;
      if (jat && !prefix && !["src", "scripts", "runtime"].includes(name)
          && !name.endsWith(".yaml") && !name.endsWith(".py")) continue;
      if (entry.name === "__pycache__" || entry.name.endsWith(".pyc")) continue;
      if (entry.isDirectory()) visit(path.join(directory, entry.name), name + "/");
      else if (entry.isFile()) files.push(name);
      else throw new Error("Unsafe runtime source entry");
    }
  }
  visit(root);
  const hash = crypto.createHash("sha256");
  for (const name of files.sort()) {
    const bytes = fs.readFileSync(path.join(root, name));
    hash.update(name).update("\0").update(crypto.createHash("sha256").update(bytes).digest());
  }
  return hash.digest("hex");
}

function verifySourceTree(target, digest) {
  if (digest && sourceDigest(target, true) !== digest) throw new Error("JAT source differs from its verified release");
}

async function ensureJatSource(context, jat, options = {}) {
  throwIfCancelled(options);
  const paths = privatePaths(context);
  const source = jat.source_archive;
  if (!source || typeof source.asset !== "string" || typeof source.url !== "string"
    || typeof source.sha256 !== "string" || !DIGEST.test(source.sha256)) {
    throw new Error("Josh Room runtime manifest is missing a valid JAT source pin");
  }
  if (source.url !== `${JAT_SOURCE_URL_PREFIX}${jat.git_sha}`) {
    throw new Error("JAT source URL must be the official JAT source URL for the pinned commit");
  }
  const target = path.join(paths.jatRoot, jat.git_sha);
  const marker = path.join(target, ".josh-room-source");
  const verifiedTarget = async () => (
    await isRealDirectory(target)
    && await isRegularFile(marker)
    && (await fs.promises.readFile(marker, "utf8")).trim() === jat.git_sha
  );
  if (await verifiedTarget()) {
    verifySourceTree(target, source.tree_sha256);
    throwIfCancelled(options);
    return target;
  }
  if (await pathExists(target)) {
    if (await verifiedTarget()) {
      verifySourceTree(target, source.tree_sha256);
      throwIfCancelled(options);
      return target;
    }
    throw new Error(`JAT source target is not a verified directory: ${target}`);
  }
  throwIfCancelled(options);
  await fs.promises.mkdir(paths.jatRoot, { recursive: true, mode: 0o700 });
  throwIfCancelled(options);
  const temporaryDirectory = await fs.promises.mkdtemp(path.join(paths.jatRoot, ".source-"));
  const archivePath = path.join(temporaryDirectory, source.asset);
  const download = (url, destination) => cancellableCall(options.download || downloadFile, [url, destination], options);
  try {
    await download(source.url, archivePath);
    if ((source.size !== undefined && (await fs.promises.stat(archivePath)).size !== source.size)
        || await sha256File(archivePath, options) !== source.sha256) {
      throw new Error("downloaded JAT source checksum mismatch");
    }
    const staged = path.join(temporaryDirectory, "source");
    await extractGzipTar(archivePath, staged, options);
    verifySourceTree(staged, source.tree_sha256);
    throwIfCancelled(options);
    await fs.promises.writeFile(path.join(staged, ".josh-room-source"), `${jat.git_sha}\n`, { mode: 0o600 });
    throwIfCancelled(options);
    try {
      await fs.promises.rename(staged, target);
    } catch (error) {
      if (!["EEXIST", "ENOTEMPTY", "EPERM"].includes(error.code)) throw error;
      const targetMarker = path.join(target, ".josh-room-source");
      const verifiedTarget = await isRealDirectory(target)
        && await isRegularFile(targetMarker)
        && (await fs.promises.readFile(targetMarker, "utf8")).trim() === jat.git_sha;
      if (!verifiedTarget) throw error;
    }
    const targetMarker = path.join(target, ".josh-room-source");
    if (!(await isRealDirectory(target))
      || !(await isRegularFile(targetMarker))
      || (await fs.promises.readFile(targetMarker, "utf8")).trim() !== jat.git_sha) {
      throw new Error(`JAT source target is not a verified directory: ${target}`);
    }
  } finally {
    await fs.promises.rm(temporaryDirectory, { recursive: true, force: true });
  }
  verifySourceTree(target, source.tree_sha256);
  return target;
}

async function extractGzipTar(archivePath, destination, options = {}) {
  throwIfCancelled(options);
  const zlib = require("zlib");
  const compressed = await fs.promises.readFile(archivePath);
  throwIfCancelled(options);
  const content = zlib.gunzipSync(compressed);
  await fs.promises.mkdir(destination, { recursive: true, mode: 0o700 });
  for (let offset = 0; offset + 512 <= content.length;) {
    throwIfCancelled(options);
    const header = content.subarray(offset, offset + 512);
    if (header.every((byte) => byte === 0)) break;
    const name = header.subarray(0, 100).toString("utf8").replace(/\0.*$/, "");
    const prefix = header.subarray(345, 500).toString("utf8").replace(/\0.*$/, "");
    const member = prefix ? `${prefix}/${name}` : name;
    const sizeText = header.subarray(124, 136).toString("ascii").replace(/\0.*$/, "").trim();
    const size = sizeText ? parseInt(sizeText, 8) : 0;
    const type = header[156];
    if (!member || member.includes("\0") || member.includes("\\") || member.includes(":")
        || member.split("/").some(part => part === ".." || part === ".") || path.posix.isAbsolute(member)
        || !Number.isSafeInteger(size) || size < 0 || offset + 512 + size > content.length) {
      throw new Error("JAT source archive contains an unsafe path");
    }
    const relative = member.split("/").slice(1).join("/");
    if (relative) {
      const target = path.join(destination, relative);
      if (type === 53) {
        await fs.promises.mkdir(target, { recursive: true, mode: 0o700 });
      } else if (type === 0 || type === 48) {
        await fs.promises.mkdir(path.dirname(target), { recursive: true, mode: 0o700 });
        throwIfCancelled(options);
        await fs.promises.writeFile(target, content.subarray(offset + 512, offset + 512 + size), { mode: 0o600, flag: "wx" });
      } else {
        throw new Error("JAT source archive contains an unsupported entry type");
      }
    }
    offset += 512 + Math.ceil(size / 512) * 512;
  }
}

module.exports = {
  ensureManagedRcc,
  ensureJatRuntime,
  verifyJatArtifact,
  ensureJatSource,
  sourceDigest,
  clearLocalFallbackRecord,
  localFallbackRecordMatches,
  localFallbackRecordPath,
  readLocalFallbackRecord,
  buildLocalJatArtifact,
  verifyLocalJatArtifact,
  writeLocalFallbackRecord,
  writeLocalFallbackRecordWithLock,
  privatePaths,
  readManifest,
  resolvePlatform,
  selectJatArtifact,
  runtimeEnvironment,
  rccProcessEnvironment,
  mergeRuntimeEnvironment,
  haulerVersionCommand,
  localFallbackReason,
  parseJsonOutput,
  sha256File,
};
