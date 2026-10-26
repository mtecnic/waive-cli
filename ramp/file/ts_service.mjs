// ts_service -- the TypeScript language service, spoken to over stdio by ramp.
//
// One request per line on stdin, one response per line on stdout, matched by `id`:
//
//   {"id": 1, "op": "definition"|"references"|"rename", "root": "/abs/project",
//    "file": "/abs/file.js", "line": 12, "column": 4, "newName": "x"}
//   {"id": 1, "ok": true, "locations": [{"file", "line", "column", "code"}]}
//   {"id": 1, "ok": true, "files": {"/abs/file.js": "<new text>"}}        (rename)
//   {"id": 1, "ok": false, "error": "<model-facing words>"}
//
// argv[2] is the directory of the `typescript` package to load. Lines are 1-based and
// columns 0-based, as on the Python side. One service per project root, kept for the
// life of the process; files are re-read when their mtime moves, so an edit made by
// another tool is seen on the next request.

import { createRequire } from "node:module";
import fs from "node:fs";
import path from "node:path";
import readline from "node:readline";

const require = createRequire(import.meta.url);
const ts = require(process.argv[2]);

const SOURCE = /\.(?:[cm]?[jt]sx?)$/;
const SKIP = new Set(["node_modules", ".git", "dist", "build", "coverage", ".next", "out"]);
// A project bigger than this is answered from the files it has; walking a monorepo
// whole on the first question costs more than the answer is worth.
const MAX_FILES = 5000;

const projects = new Map();

function walk(root) {
  const found = [];
  const stack = [root];
  while (stack.length && found.length < MAX_FILES) {
    const dir = stack.pop();
    let entries;
    try {
      entries = fs.readdirSync(dir, { withFileTypes: true });
    } catch {
      continue;
    }
    for (const entry of entries) {
      if (entry.isDirectory()) {
        if (!SKIP.has(entry.name) && !entry.name.startsWith(".")) stack.push(path.join(dir, entry.name));
      } else if (SOURCE.test(entry.name) && !entry.name.endsWith(".d.ts")) {
        found.push(path.join(dir, entry.name));
      }
    }
  }
  return found;
}

function configure(root) {
  const fallback = {
    allowJs: true,
    checkJs: false,
    noEmit: true,
    target: ts.ScriptTarget.ESNext,
    module: ts.ModuleKind.CommonJS,
    moduleResolution: ts.ModuleResolutionKind.Node10,
    jsx: ts.JsxEmit.Preserve,
    esModuleInterop: true,
    skipLibCheck: true,
  };
  for (const name of ["tsconfig.json", "jsconfig.json"]) {
    const config = path.join(root, name);
    if (!fs.existsSync(config)) continue;
    const parsed = ts.getParsedCommandLineOfConfigFile(config, {}, {
      ...ts.sys,
      onUnRecoverableConfigFileDiagnostic() {},
    });
    if (parsed && parsed.fileNames.length) {
      return { options: { ...parsed.options, allowJs: true, noEmit: true }, files: parsed.fileNames };
    }
  }
  return { options: fallback, files: walk(root) };
}

function project(root) {
  let entry = projects.get(root);
  if (entry) return entry;
  const { options, files } = configure(root);
  const names = new Set(files.map((f) => path.resolve(f)));
  const host = {
    getScriptFileNames: () => [...names],
    getScriptVersion: (file) => {
      try {
        return String(fs.statSync(file).mtimeMs);
      } catch {
        return "0";
      }
    },
    getScriptSnapshot: (file) => {
      const text = ts.sys.readFile(file);
      return text === undefined ? undefined : ts.ScriptSnapshot.fromString(text);
    },
    getCurrentDirectory: () => root,
    getCompilationSettings: () => options,
    getDefaultLibFileName: (o) => ts.getDefaultLibFilePath(o),
    fileExists: ts.sys.fileExists,
    readFile: ts.sys.readFile,
    readDirectory: ts.sys.readDirectory,
    directoryExists: ts.sys.directoryExists,
    getDirectories: ts.sys.getDirectories,
  };
  entry = { service: ts.createLanguageService(host, ts.createDocumentRegistry()), names };
  projects.set(root, entry);
  return entry;
}

function sourceFile(entry, file) {
  entry.names.add(file);
  const source = entry.service.getProgram().getSourceFile(file);
  if (!source) throw new Error(`${file} is not part of the project the language service built`);
  return source;
}

function locate(entry, file, start) {
  const source = entry.service.getProgram().getSourceFile(file);
  if (!source) return null;
  const { line, character } = ts.getLineAndCharacterOfPosition(source, start);
  const lines = source.text.split(/\r?\n/);
  return { file, line: line + 1, column: character, code: lines[line] ?? "" };
}

function isLibrary(file) {
  return file.includes(`${path.sep}node_modules${path.sep}typescript${path.sep}lib${path.sep}`);
}

// Every whole-word occurrence of `name` in the project that is the same symbol as the
// one at `position`, keyed by "file:start".
//
// `findReferences` alone is not enough: asked from a declaration, it never crosses a
// CommonJS `module.exports = { name }`, so in a plain-JS project it reported the
// definition and the export line and none of the callers -- measured on the eval
// fixture, while the same query from an importer found them all. So the text gives the
// candidates and the checker gives the verdict: a candidate belongs when its definition
// is the target, or is an occurrence that already belongs (an importer resolves to the
// shorthand export, which resolves to the function). Iterated to a fixpoint.
const MAX_OCCURRENCES = 2000;

function occurrences(entry, file, position, name) {
  const service = entry.service;
  const program = service.getProgram();
  const key = (f, start) => `${f}:${start}`;
  const members = new Set(
    (service.getDefinitionAtPosition(file, position) ?? []).map((d) => key(d.fileName, d.textSpan.start)),
  );
  const pattern = new RegExp(`(?<![\\w$])${name.replace(/[$]/g, "\\$&")}(?![\\w$])`, "g");
  const candidates = [];
  for (const source of program.getSourceFiles()) {
    if (isLibrary(source.fileName) || source.fileName.includes(`${path.sep}node_modules${path.sep}`)) continue;
    pattern.lastIndex = 0;
    let match;
    while ((match = pattern.exec(source.text)) && candidates.length < MAX_OCCURRENCES) {
      const defs = (service.getDefinitionAtPosition(source.fileName, match.index) ?? []).map((d) =>
        key(d.fileName, d.textSpan.start),
      );
      candidates.push({ file: source.fileName, start: match.index, defs });
    }
  }
  let grew = true;
  while (grew) {
    grew = false;
    for (const c of candidates) {
      const own = key(c.file, c.start);
      if (!members.has(own) && c.defs.some((d) => members.has(d))) {
        members.add(own);
        grew = true;
      }
    }
  }
  const found = new Map();
  for (const c of candidates) {
    const own = key(c.file, c.start);
    if (!members.has(own)) continue;
    const where = locate(entry, c.file, c.start);
    if (where) found.set(own, { ...where, start: c.start });
  }
  return found;
}

function answer(request) {
  const root = path.resolve(request.root);
  const file = path.resolve(request.file);
  const entry = project(root);
  const source = sourceFile(entry, file);
  const position = ts.getPositionOfLineAndCharacter(source, request.line - 1, request.column);
  const service = entry.service;

  if (request.op === "definition") {
    const found = service.getDefinitionAtPosition(file, position) ?? [];
    return {
      locations: found
        .filter((d) => !isLibrary(d.fileName))
        .map((d) => locate(entry, d.fileName, d.textSpan.start))
        .filter(Boolean),
    };
  }

  if (request.op === "references") {
    return { locations: [...occurrences(entry, file, position, request.symbol).values()] };
  }

  if (request.op === "rename") {
    const info = service.getRenameInfo(file, position, { allowRenameOfImportPath: false });
    if (!info.canRename) throw new Error(info.localizedErrorMessage || "this symbol cannot be renamed");
    const spans = new Map();
    for (const [key, where] of occurrences(entry, file, position, request.symbol)) {
      spans.set(key, { file: where.file, start: where.start });
    }
    // Without this, a shorthand `{ computeScore }` is renamed to `computeScore:
    // scoreRound` -- the export keeps its old name, and every importer renamed with it
    // breaks.
    for (const span of service.findRenameLocations(file, position, false, false, {
      providePrefixAndSuffixTextForRename: false,
    }) ?? []) {
      spans.set(`${span.fileName}:${span.textSpan.start}`, { file: span.fileName, start: span.textSpan.start });
    }
    const byFile = new Map();
    for (const span of spans.values()) {
      if (!byFile.has(span.file)) byFile.set(span.file, []);
      byFile.get(span.file).push(span.start);
    }
    const files = {};
    for (const [name, starts] of byFile) {
      let text = ts.sys.readFile(name);
      if (text === undefined) continue;
      starts.sort((a, b) => b - a);
      for (const at of starts) {
        // Only where the old name is literally written: a span that says otherwise is
        // one this cannot vouch for, and a wrong splice is worse than a missed one.
        if (text.slice(at, at + request.symbol.length) !== request.symbol) continue;
        text = text.slice(0, at) + request.newName + text.slice(at + request.symbol.length);
      }
      files[name] = text;
    }
    return { files };
  }

  throw new Error(`unknown op ${request.op}`);
}

const input = readline.createInterface({ input: process.stdin });
input.on("line", (line) => {
  let request;
  try {
    request = JSON.parse(line);
  } catch {
    return;
  }
  let response;
  try {
    response = { id: request.id, ok: true, ...answer(request) };
  } catch (error) {
    response = { id: request.id, ok: false, error: String(error && error.message ? error.message : error) };
  }
  process.stdout.write(JSON.stringify(response) + "\n");
});
