"""The page of a remote project while its connection is lost and comes back.

Run with: python3 tests/connection_frontend_checks.py
"""

from pathlib import Path
import json
import re
import subprocess
import unittest

from workspaces_frontend_checks import function_body

ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "app.js").read_text()
FUNCTIONS = (
    "projectPlace", "fileName", "isTerminal", "createEditorFlowState", "rebaseEditorAfterApply", "editorFlowAction", "noticeShownFor",
    "showConnection", "watchConnection", "checkConnection", "forgetLostWork", "settleLostSave", "resumeAfterReconnect", "showOtherProject",
    "takeOverAppliedFile", "pollJob", "loadWorkspaces", "startJob", "startPage", "isSuccess", "matchesApplyContext",
)
HARNESS = r"""
const assert = require("assert"), CONNECTION_POLL_MS = 4000;
const elements = {}, dialogs = [], timers = new Map(), calls = [], storage = {};
const $ = id => elements[id] ||= { hidden: true, textContent: "", value: "", open: false };
const $$ = () => dialogs.filter(dialog => dialog.open);
let nextTimer = 1, reloads = 0, trustShown = 0;
globalThis.setTimeout = (run, delay) => { timers.set(nextTimer, { run, delay }); return nextTimer++; };
globalThis.clearTimeout = id => timers.delete(id);
const sessionStorage = { getItem: key => storage[key] ?? null, setItem: (key, value) => { storage[key] = value; } };
const window = { location: { reload: () => { reloads += 1; } } };
const errors = [], statuses = [];
const showError = error => errors.push(error.message), setStatus = text => statuses.push(text);
const nothing = () => {};
const [renderJobs, updateEditorActions, renderAgentStatus, syncFileSelection, updateLineNumbers, renderGraph, scheduleDiagnostics, renderWorkspaces, workspaceStatus, startAgentReadinessWatch] = Array(10).fill(nothing);
const refreshReplStatus = async () => {}, refreshWorkspaceState = async () => {};
let starting = null, load = async () => { state.loaded = true; };
const initialize = async () => { calls.push("initialize"); await load(); };
const openFile = async path => { calls.push(`open ${path}`); state.selectedFile = path; }, setMainView = nothing, markReplStale = nothing, refreshGraph = nothing;
const normalizeAgentStatus = value => value, agentIsReady = () => true, normalizeWorkspaces = value => ({ ...state.workspaces, ...value });
const scheduleJobPoll = (id, delay) => { state.jobTimer = setTimeout(() => pollJob(id), delay); };
const showTrustQuestion = () => { trustShown += 1; };
const remote = { project: "shop", project_path: "/srv/shop", trusted: true, remote: { host: "devbox", location: "devbox:/srv/shop" } };
const local = { project: "notes", project_path: "/home/notes", trusted: true };
const state = { project: remote, loaded: true, dirty: true, selectedFile: "seeknal/a.yml", jobs: [], activeJob: null, jobTimer: null, jobGeneration: 0,
  editorFlow: { kind: "active", phase: "dirty", busy: false, approval: null, buffer: "mine" }, editorValidation: null, pendingDraftApply: null,
  draftValidationJobId: null, draftJobContexts: new Map(), agent: { mode: "owned", readinessTimer: null, readinessGeneration: 0 },
  workspaces: { openPending: null }, connection: { instance: "one", timer: null, check: 0, lost: false, otherProject: false, saving: null } };
$("#code-editor").value = "mine";
// The service: undefined means that nothing answers.
let service = { instance: "one", project: remote, files: {}, jobs: {}, notice: null };
async function api(path, options = {}) {
  calls.push(path);
  if (!service) throw new Error("no answer");
  const fail = (status, code) => { throw Object.assign(new Error(`${status} ${code}`), { status, payload: { error_code: code } }); };
  if (path === "/api/instance") return { instance: service.instance };
  if (path === "/api/state") return service.project;
  if (path === "/api/workspaces") return { instance: service.instance, notice: service.notice };
  if (projectPlace(service.project) !== projectPlace(state.project)) fail(409, "other_project");
  if (path === "/api/jobs" && options.method === "POST") { await service.gap; return (service.jobs.j2 = { id: "j2", action: options.body.action, status: "running" }); }
  if (path === "/api/jobs") return { jobs: Object.values(service.jobs) };
  if (path === "/api/agent/status" && service.agent) await service.agent();
  if (path === "/api/agent/status") return { state: "ready" };
  if (path.startsWith("/api/jobs/")) return service.jobs[path.slice(10)] || fail(404, "gone");
  const file = service.files[decodeURIComponent(path.split("path=")[1])];
  return file === undefined ? fail(404, "gone") : { content: file, content_hash: "hash" };
}
const banner = () => $("#connection").hidden ? "" : $("#connection-text").textContent;
const button = () => $("#connection-action");
const applying = () => {
  state.pendingDraftApply = { destination: "seeknal/a.yml", sourcePath: "seeknal/a.yml", bufferAtApply: "mine" };
  state.editorFlow = { kind: "active", phase: "applying", busy: true, approval: {}, buffer: "mine" };
  state.activeJob = { id: "j1", status: "running" }; state.jobs = [state.activeJob];
};
"""


class ConnectionChecks(unittest.TestCase):
    def run_node(self, body: str) -> None:
        source = HARNESS + "\n".join(function_body(APP, name) for name in FUNCTIONS) + "\n(async () => {" + body + "})().catch(error => { console.error(error); process.exit(1); });"
        result = subprocess.run(["node"], input=source, text=True, capture_output=True, check=False, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_short_gap_shows_a_message_and_takes_it_away(self):
        self.run_node("""
await checkConnection(); assert.equal(banner(), ""); assert.deepEqual(calls, ["/api/instance"]);
service = null; await checkConnection(); assert.match(banner(), /connection to devbox is lost/); assert.equal(button().hidden, true);
service = { instance: "one", project: remote, files: {}, jobs: {} }; await checkConnection(); assert.equal(banner(), "");
assert.equal(timers.get(state.connection.timer).delay, 4000);
""")

    def test_a_save_on_its_way_can_be_made_again_after_reconnecting(self):
        self.run_node("""
applying(); service = { instance: "two", project: remote, files: { "seeknal/a.yml": "old" }, jobs: {} };
await checkConnection();
assert.match(banner(), /Connected to devbox again.*a\\.yml was not saved, so save it again/); assert.equal(button().textContent, "OK");
assert.equal(state.activeJob, null); assert.equal(state.connection.instance, "two");
assert.deepEqual(editorFlowAction(state.editorFlow, state.dirty), { label: "Dry run changes", action: "dry-run" });
assert.equal($("#code-editor").value, "mine"); assert.equal(state.dirty, true);
""")

    def test_a_save_that_arrived_is_recognised_and_later_typing_is_kept(self):
        self.run_node("""
applying(); service = { instance: "two", project: remote, files: { "seeknal/a.yml": "mine" }, jobs: {} };
$("#code-editor").value = "mine and more";
await checkConnection();
assert.match(banner(), /a\\.yml was saved before the connection was lost/);
assert.equal(state.originalContent, "mine"); assert.equal(state.originalHash, "hash"); assert.equal(state.dirty, true);
assert.equal(editorFlowAction(state.editorFlow, state.dirty).action, "dry-run");
""")

    def test_a_dry_run_that_was_lost_can_be_started_again(self):
        self.run_node("""
state.editorFlow = { kind: "active", phase: "validating", approval: { buffer: "mine" }, buffer: "mine" }; state.editorValidation = { jobId: "j1" };
service = { instance: "two", project: remote, files: {}, jobs: {} }; await checkConnection();
assert.equal(editorFlowAction(state.editorFlow, state.dirty).action, "dry-run"); assert.equal(state.editorValidation, null);
""")

    def test_another_project_stops_everything_and_leaves_one_way_on(self):
        self.run_node("""
applying(); const dialog = { open: true, close() { this.open = false; } }; dialogs.push(dialog);
service = { instance: "two", project: local, files: {}, jobs: {}, notice: "Lost connection" };
const polling = pollJob("j1"); await checkConnection(); await polling;
assert.match(banner(), /opened notes on this computer instead/); assert.equal(button().textContent, "Open notes"); assert.equal(dialog.open, false);
// The workspace menu brings the launcher's notice; it must not take the button away.
await loadWorkspaces(); assert.equal(button().textContent, "Open notes"); assert.match(banner(), /opened notes/);
assert.equal(state.project, remote);
for (const { run } of [...timers.values()]) assert.ok(!String(run).includes("pollJob"), "a job is still polled");
button().onclick(); assert.equal(reloads, 1); assert.equal(state.workspaces.unloadAuthorized, true);
""")

    def test_a_job_that_the_new_service_does_not_know_is_not_polled_for_ever(self):
        self.run_node("""
applying(); service = { instance: "two", project: remote, files: {}, jobs: {} };
await pollJob("j1"); assert.equal(timers.size, 0); assert.equal(state.activeJob, null); assert.equal(errors.length, 1);
await checkConnection(); assert.match(banner(), /a\\.yml was not saved/);
// An answer that comes after the reconnect changes nothing.
applying(); const late = pollJob("j1"); forgetLostWork(); await late; assert.equal(errors.length, 1); assert.equal(state.activeJob, null);
""")

    def test_it_goes_on_after_the_trust_question_is_asked_again(self):
        self.run_node("""
applying(); service = { instance: "two", project: { ...remote, trusted: false }, files: { "seeknal/a.yml": "mine" }, jobs: {} };
await checkConnection(); assert.equal(trustShown, 1); assert.equal(banner(), "");
service.project = remote; await resumeAfterReconnect({ ...remote }, "devbox");
assert.match(banner(), /a\\.yml was saved before/); assert.equal(calls.includes("initialize"), false);
// A page that never finished loading starts from the beginning.
state.loaded = false; await resumeAfterReconnect(remote, "devbox"); assert.equal(calls.filter(call => call === "initialize").length, 1);
""")

    def test_a_save_asked_for_during_the_gap_is_finished_by_the_new_service(self):
        self.run_node("""
applying(); state.activeJob = null; state.jobs = []; state.draftSnapshots = new Map();
let go; service = { instance: "two", project: remote, files: { "seeknal/a.yml": "old" }, jobs: {}, gap: new Promise(resolve => { go = resolve; }) };
const asked = startJob("apply-draft", null, {}, { snapshotAuthorized: true }), checked = checkConnection();
go(); await asked; await checked;
assert.doesNotMatch(banner(), /was not saved/); assert.ok(state.pendingDraftApply, "the save was forgotten"); assert.equal(state.activeJob.id, "j2");
// It is asked about until it ends, and only once at a time.
assert.equal([...timers.values()].filter(({ run }) => String(run).includes("pollJob")).length, 1);
service.jobs.j2 = { id: "j2", action: "apply-draft", status: "succeeded" }; service.files["seeknal/a.yml"] = "mine";
await pollJob("j2"); assert.equal(state.pendingDraftApply, null); assert.equal(calls.at(-1), "open seeknal/a.yml");
""")

    def test_a_save_asked_for_while_the_jobs_are_read_is_not_called_lost(self):
        self.run_node("""
applying(); state.activeJob = null; state.jobs = []; state.draftSnapshots = new Map();
service = { instance: "two", project: remote, files: { "seeknal/a.yml": "old" }, jobs: {} };
// The save starts after the list of jobs was read, but before the agent answers.
let asked; service.agent = () => { service.agent = null; asked = startJob("apply-draft", null, {}, { snapshotAuthorized: true }); return asked; };
await checkConnection(); await asked;
assert.doesNotMatch(banner(), /was not saved/); assert.ok(state.pendingDraftApply); assert.equal(state.activeJob.id, "j2");
assert.equal(calls.filter(call => call === "/api/jobs").length, 3);
""")

    def test_a_job_that_runs_on_the_new_service_is_followed(self):
        self.run_node("""
service = { instance: "two", project: remote, files: {}, jobs: { x: { id: "x", action: "run", status: "running" } } };
await checkConnection(); assert.equal(state.activeJob.id, "x");
assert.equal([...timers.values()].filter(({ run }) => String(run).includes("pollJob")).length, 1);
""")

    def test_no_job_starts_while_the_connection_is_lost(self):
        self.run_node("""
state.dirty = false; service = null; await checkConnection(); calls.length = 0;
assert.equal(await startJob("run"), null); assert.deepEqual(calls, []); assert.match(statuses.at(-1), /connected again/);
""")

    def test_it_says_when_it_cannot_tell_whether_a_save_arrived(self):
        self.run_node("""
const saving = { destination: "seeknal/a.yml", sourcePath: "seeknal/a.yml", bufferAtApply: "mine" };
assert.match(await settleLostSave(saving), /was not saved, so save it again/);
service.project = local; assert.match(await settleLostSave(saving), /could not check whether a\\.yml was saved/);
service = null; await assert.rejects(settleLostSave(saving), /no answer/);
""")

    def test_only_one_start_runs_and_it_leaves_an_open_file_alone(self):
        self.run_node("""
state.loaded = false; let go; load = async () => { await new Promise(resolve => { go = resolve; }); state.loaded = true; };
const first = startPage(); service = { instance: "two", project: remote, files: {}, jobs: {} };
const resumed = checkConnection(); await new Promise(setImmediate); await new Promise(setImmediate);
go(); await first; await resumed;
assert.equal(calls.filter(call => call === "initialize").length, 1); assert.match(banner(), /Connected to devbox again/);
""")
        body = function_body(APP, "initialize")
        self.assertLess(body.index("if (state.selectedFile)"), body.index("selectNode(initialNode.id, { guard: false })"))
        self.assertEqual(1, APP.count("initialize()."))
        # One failed answer after the trust question must not leave an empty page.
        self.assertIn("const again = !state.loaded && (!error.status || error.status === 502);", body)
        self.assertNotRegex(APP, r"(?<!function )initialize\(\);")

    def test_the_page_knows_its_service_from_the_first_answer(self):
        start = function_body(APP, "initialize")
        first = start.index("state.connection.instance = project.instance")
        self.assertLess(first, start.index("watchConnection()"))
        self.assertLess(start.index("watchConnection()"), start.index("project.trusted !== true"))
        self.assertIn("state.project?.trusted !== true && !state.connection.otherProject", APP)
        self.assertEqual(1, len(re.findall(r'"/api/instance"', APP)))


if __name__ == "__main__":
    unittest.main()
