// The end-to-end test's evidence rule for one worker row (test harness only). Pure, so it is unit-tested with
// synthetic observations (tests/test_e2e_evidence.py) as well as used against the real UI by ui.mjs.
//
// observed: { url, assistantTexts: [text of each assistant-authored message row], error? }
// expected: { childUrl, vm, bytes, sha256_16, status }
// Returns the list of problems; an empty list is the only passing result.

export const DONE_LINE = /E2E_DONE status=(\S+) vm=(\S+) pwd=(\S+) bytes=(\d+) sha256_16=([0-9a-f]{16})\b/g;

export function thread(url) {
  // A thread URL as origin and decoded path, so an encoded and a plain thread ID compare equal.
  try {
    const parsed = new URL(url);
    return parsed.origin + decodeURIComponent(parsed.pathname).replace(/\/+$/, "");
  } catch {
    return null;
  }
}

export function check(observed, expected) {
  const problems = [];
  for (const field of ["childUrl", "vm", "bytes", "sha256_16", "status"]) {
    if (expected?.[field] === undefined || expected[field] === null || expected[field] === "") {
      problems.push(`expectation without ${field}`);
    }
  }
  if (!/^[0-9a-f]{16}$/.test(String(expected?.sha256_16))) problems.push("expected digest is not 16 hex digits");
  if (observed?.error) problems.push(`error: ${observed.error}`);
  const opened = thread(observed?.url);
  if (opened === null || opened !== thread(expected?.childUrl)) {
    problems.push(`opened ${observed?.url}, not the child thread ${expected?.childUrl}`);
  }
  const texts = Array.isArray(observed?.assistantTexts) ? observed.assistantTexts : [];
  const lines = [];
  for (const text of texts) {
    for (const match of String(text).matchAll(DONE_LINE)) {
      lines.push({ status: match[1], vm: match[2], pwd: match[3], bytes: Number(match[4]), sha256_16: match[5] });
    }
  }
  if (lines.length === 0) problems.push("no assistant-authored E2E_DONE line");
  for (const line of lines) {
    for (const field of ["status", "vm", "sha256_16"]) {
      if (line[field] !== String(expected?.[field])) {
        problems.push(`assistant reported ${field}=${line[field]}, expected ${expected?.[field]}`);
      }
    }
    if (line.bytes !== Number(expected?.bytes)) problems.push(`assistant reported bytes=${line.bytes}, expected ${expected?.bytes}`);
  }
  return problems;
}
