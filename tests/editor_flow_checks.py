import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class EditorFlowChecks(unittest.TestCase):
    def test_editor_undo_restores_original_buffer_and_redo_restores_edit(self):
        script = r"""
          const assert = require('node:assert/strict');
          const { createEditorHistory, recordEditorEdit, restoreEditorEdit } = require('./app.js');
          const editor = {
            value: 'original', selectionStart: 8, selectionEnd: 8,
            setSelectionRange(start, end) { this.selectionStart = start; this.selectionEnd = end; },
          };
          const history = createEditorHistory(editor);
          for (const [data, timeStamp] of [['x', 100], ['y', 200]]) {
            editor.value += data;
            editor.setSelectionRange(editor.value.length, editor.value.length);
            recordEditorEdit(history, editor, { inputType: 'insertText', data, timeStamp });
          }
          assert.equal(restoreEditorEdit(history, editor, false), true);
          assert.equal(editor.value, 'original');
          assert.equal(editor.selectionStart, 8);
          recordEditorEdit(history, editor, {});
          assert.equal(restoreEditorEdit(history, editor, true), true);
          assert.equal(editor.value, 'originalxy');
          assert.equal(restoreEditorEdit(history, editor, false), true);
          editor.value += 'z';
          recordEditorEdit(history, editor, { inputType: 'insertText', data: 'z', timeStamp: 300 });
          assert.equal(restoreEditorEdit(history, editor, true), false);
          assert.equal(editor.value, 'originalz');
        """
        subprocess.run(["node", "-e", script], cwd=ROOT, check=True)

    def test_runtime_model_covers_active_and_draft_lifecycle(self):
        script = r"""
          const assert = require('node:assert/strict');
          const {
            createEditorFlowState, editorFlowAction, editorFlowTransition,
            nextRequestGeneration, matchesValidationContext, matchesApplyContext,
            rebaseEditorAfterApply, rebaseDirtyDraftAfterPrepare,
            captureDraftContext,
          } = require('./app.js');

          let active = { ...createEditorFlowState(), kind: 'active', buffer: 'saved' };
          assert.deepEqual(editorFlowAction(active, false), { label: 'Dry run changes', action: null });

          active = editorFlowTransition(active, 'edit', { buffer: 'changed', dirty: true });
          assert.equal(active.phase, 'dirty');
          assert.deepEqual(editorFlowAction(active, true), { label: 'Dry run changes', action: 'dry-run' });

          const approval = { path: '.seeknal/drafts/.editor-a.yml', contentHash: 'h1', buffer: 'changed' };
          active = editorFlowTransition(active, 'validation-start', { approval });
          assert.equal(active.phase, 'validating');
          assert.equal(editorFlowAction(active, true).action, null);

          active = editorFlowTransition(active, 'validation-finish', { success: true, buffer: 'changed' });
          assert.equal(active.phase, 'passed');
          assert.deepEqual(editorFlowAction(active, true), { label: 'Save changes', action: 'apply' });

          const saving = editorFlowTransition(active, 'apply-start');
          assert.deepEqual(editorFlowAction(saving, true), { label: 'Saving changes…', action: null });

          const admissionRejected = editorFlowTransition({ ...active, busy: true }, 'failure');
          assert.equal(admissionRejected.phase, 'failed');
          assert.equal(admissionRejected.approval, null);
          assert.equal(admissionRejected.busy, false);
          assert.equal(editorFlowAction(admissionRejected, true).action, 'dry-run');

          active = editorFlowTransition(active, 'edit', { buffer: 'changed again', dirty: true });
          assert.equal(active.approval, null);
          assert.equal(active.phase, 'dirty');
          assert.equal(editorFlowAction(active, true).action, 'dry-run');

          active = editorFlowTransition(active, 'validation-start', { approval: { ...approval, buffer: 'changed again' } });
          active = editorFlowTransition(active, 'validation-finish', { success: false, buffer: 'changed again', message: 'Transform preview failed' });
          assert.equal(active.phase, 'failed');
          assert.equal(active.approval, null);
          assert.equal(active.validationMessage, 'Transform preview failed');
          assert.equal(editorFlowAction(active, true).action, 'dry-run');

          let draft = { ...createEditorFlowState(), kind: 'draft', buffer: 'draft body' };
          assert.deepEqual(editorFlowAction(draft, false), { label: 'Dry run', action: 'dry-run' });
          draft = editorFlowTransition(draft, 'validation-start', { approval: { path: '.seeknal/drafts/new.yml', contentHash: 'd1', buffer: 'draft body' } });
          draft = editorFlowTransition(draft, 'validation-finish', { success: true, buffer: 'draft body', message: 'Definition checked; no data preview' });
          assert.equal(draft.validationMessage, 'Definition checked; no data preview');
          assert.deepEqual(editorFlowAction(draft, false), { label: 'Apply draft', action: 'apply' });
          assert.deepEqual(editorFlowAction(editorFlowTransition(draft, 'apply-start'), false), { label: 'Applying draft…', action: null });

          const generation = { value: 0 };
          assert.equal(nextRequestGeneration(generation), 1);
          assert.equal(nextRequestGeneration(generation), 2);
          assert.equal(nextRequestGeneration(generation), 3);

          const validation = { sourcePath: 'seeknal/a.yml', preparedPath: '.seeknal/drafts/.editor-a.yml', contentHash: 'h1' };
          const validatingFlow = { approval: { path: validation.preparedPath, contentHash: 'h1', buffer: 'changed' } };
          assert.equal(matchesValidationContext(validation, validatingFlow, 'seeknal/a.yml', 'changed'), true);
          assert.equal(matchesValidationContext(validation, validatingFlow, 'seeknal/b.yml', 'changed'), false);
          assert.equal(matchesValidationContext(validation, validatingFlow, 'seeknal/a.yml', 'newer'), false);

          const applied = { sourcePath: '.seeknal/drafts/new.yml', bufferAtApply: 'draft body' };
          assert.equal(matchesApplyContext(applied, '.seeknal/drafts/new.yml', 'draft body'), true);
          assert.equal(matchesApplyContext(applied, 'seeknal/other.yml', 'draft body'), false);

          const rebased = rebaseEditorAfterApply({ destination: 'seeknal/transforms/new.yml', bufferAtApply: 'applied' }, 'newer edit');
          assert.equal(rebased.selectedFile, 'seeknal/transforms/new.yml');
          assert.equal(rebased.originalContent, 'applied');
          assert.equal(rebased.dirty, true);
          assert.equal(rebased.flow.kind, 'active');
          assert.equal(rebased.flow.approval, null);

          assert.deepEqual(
            rebaseDirtyDraftAfterPrepare('draft', 'prepared body', 'newer body'),
            { originalContent: 'prepared body', dirty: true, buffer: 'newer body' },
          );
          assert.equal(rebaseDirtyDraftAfterPrepare('active', 'prepared body', 'newer body'), null);

          const groups = { activeGroup: 'left' };
          const draftContext = captureDraftContext(groups, 'seeknal/a.yml');
          groups.activeGroup = 'right';
          assert.deepEqual(draftContext, { groupId: 'left', selectedFile: 'seeknal/a.yml' });
        """
        result = subprocess.run(
            ["node", "-e", script],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_diagnostic_decorations_and_stale_responses(self):
        script = r"""
          const assert = require('node:assert/strict');
          const {
            diagnosticsResponseCurrent, nextDiagnosticsState, diagnosticDecorations, splitDecoratedPieces,
            diagnosticLineSeverities, diagnosticAt, offsetToPosition, positionToOffset,
            pointerPosition, diagnosticSummary,
          } = require('./app.js');
          const at = (line, character) => ({ line, character });
          const diag = (start, end, severity = 1, message = 'm') => ({ range: { start, end }, severity, message });
          const content = 'kind: transform\nSELECT a\nFROM b\n\nend';

          // A range over three lines covers the end of the first, all of the middle and the start of the last.
          assert.deepEqual(diagnosticDecorations(content, [diag(at(0, 6), at(2, 4))]), [
            { line: 0, start: 6, end: 15, severity: 1 },
            { line: 1, start: 0, end: 8, severity: 1 },
            { line: 2, start: 0, end: 4, severity: 1 },
          ]);

          // Overlaps split into segments that keep the most severe level; equal neighbours merge.
          assert.deepEqual(diagnosticDecorations(content, [diag(at(1, 0), at(1, 6), 2), diag(at(1, 3), at(1, 8), 1)]), [
            { line: 1, start: 0, end: 3, severity: 2 },
            { line: 1, start: 3, end: 8, severity: 1 },
          ]);
          assert.deepEqual(diagnosticDecorations(content, [diag(at(1, 0), at(1, 4), 3), diag(at(1, 0), at(1, 8), 3)]), [
            { line: 1, start: 0, end: 8, severity: 3 },
          ]);

          // Past the end of a line or the buffer: clamped; empty ranges cover one character.
          assert.deepEqual(diagnosticDecorations(content, [diag(at(2, 2), at(2, 99))]), [{ line: 2, start: 2, end: 6, severity: 1 }]);
          assert.deepEqual(diagnosticDecorations(content, [diag(at(2, 40), at(2, 40))]), [{ line: 2, start: 5, end: 6, severity: 1 }]);
          assert.deepEqual(diagnosticDecorations(content, [diag(at(1, 2), at(1, 2))]), [{ line: 1, start: 2, end: 3, severity: 1 }]);
          assert.deepEqual(diagnosticDecorations(content, [diag(at(3, 0), at(3, 0)), diag(at(9, 0), at(9, 3))]), []);
          assert.deepEqual(diagnosticDecorations(content, [diag(at(4, 1), at(12, 0))]), [{ line: 4, start: 1, end: 3, severity: 1 }]);

          // Syntax pieces are cut at segment boundaries without losing text.
          const pieces = [['SELECT', 'syntax-keyword'], [' a', '']];
          const fragments = splitDecoratedPieces(pieces, [{ line: 1, start: 3, end: 7, severity: 1 }]);
          assert.deepEqual(fragments, [
            { text: 'SEL', className: 'syntax-keyword', segment: -1 },
            { text: 'ECT', className: 'syntax-keyword', segment: 0 },
            { text: ' ', className: '', segment: 0 },
            { text: 'a', className: '', segment: -1 },
          ]);
          assert.equal(fragments.map(item => item.text).join(''), 'SELECT a');

          const severities = diagnosticLineSeverities([diag(at(0, 0), at(1, 1), 2), diag(at(1, 0), at(1, 1), 1), diag(at(3, 0), at(30, 0), 3)], 5);
          assert.deepEqual([...severities.entries()].sort(), [[0, 2], [1, 1], [3, 3], [4, 3]]);

          const items = [diag(at(1, 0), at(1, 6), 2, 'warn'), diag(at(1, 3), at(1, 8), 1, 'err')];
          assert.equal(diagnosticAt(items, at(1, 4)).message, 'err');
          assert.equal(diagnosticAt(items, at(1, 1)).message, 'warn');
          assert.equal(diagnosticAt(items, at(1, 8)).message, 'err');
          assert.equal(diagnosticAt(items, at(2, 0)), null);
          assert.equal(diagnosticAt(items, at(-1, 0)), null);

          assert.deepEqual(offsetToPosition(content, 18), at(1, 2));
          assert.equal(positionToOffset(content, at(1, 2)), 18);
          assert.equal(positionToOffset(content, at(1, 99)), 24);
          assert.equal(positionToOffset(content, at(99, 0)), content.lastIndexOf('\n') + 1);
          assert.deepEqual(pointerPosition({ x: 54, y: 50 }, { left: 10, top: 5, lineHeight: 20, charWidth: 8 }), at(2, 5));
          assert.equal(diagnosticSummary([diag(at(0, 0), at(0, 1), 1), diag(at(0, 0), at(0, 1), 1), diag(at(0, 0), at(0, 1), 2)]), '2 errors · 1 warning');

          // A response is used only for the buffer version and path it was requested for.
          const current = { path: 'seeknal/transforms/a.yml', version: 4 };
          assert.equal(diagnosticsResponseCurrent({ path: 'seeknal/transforms/a.yml', version: 4, diagnostics: [] }, current), true);
          assert.equal(diagnosticsResponseCurrent({ path: 'seeknal/transforms/a.yml', version: 3, diagnostics: [] }, current), false);
          assert.equal(diagnosticsResponseCurrent({ path: 'seeknal/transforms/b.yml', version: 4, diagnostics: [] }, current), false);
          assert.equal(diagnosticsResponseCurrent(null, current), false);

          // "unavailable" keeps the previous diagnostics of the same file and records the reason;
          // they are stale only when they describe different content.
          const previous = { path: current.path, items: [diag(at(0, 0), at(0, 4))], contentHash: 'h1', unavailable: null };
          const kept = nextDiagnosticsState(previous, { path: current.path, version: 4, diagnostics: [], content_sha256: 'h2', unavailable: 'lint timed out after 5 s' }, current);
          assert.deepEqual(kept, { path: current.path, items: previous.items, contentHash: 'h1', stale: true, unavailable: 'lint timed out after 5 s' });
          assert.equal(nextDiagnosticsState(previous, { path: current.path, version: 4, content_sha256: 'h1', unavailable: 'busy' }, current).stale, false);
          assert.equal(nextDiagnosticsState(previous, { path: current.path, version: 4, unavailable: 'request failed' }, current).stale, true);
          const otherFile = nextDiagnosticsState({ ...previous, path: 'seeknal/transforms/b.yml' }, { path: current.path, version: 4, unavailable: 'busy' }, current);
          assert.deepEqual([otherFile.items, otherFile.stale], [[], false]);
          const fresh = nextDiagnosticsState(kept, { path: current.path, version: 4, diagnostics: [], content_sha256: 'h3' }, current);
          assert.deepEqual(fresh, { path: current.path, items: [], contentHash: 'h3', stale: false, unavailable: null });
          assert.equal(nextDiagnosticsState(previous, { path: current.path, version: 3, unavailable: 'busy' }, current), null);
        """
        result = subprocess.run(
            ["node", "-e", script],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_symbol_lookup_and_hover_text(self):
        script = r"""
          const assert = require('node:assert/strict');
          const { nextSymbolState, symbolAt, symbolHoverText } = require('./app.js');
          const at = (line, character) => ({ line, character });
          const current = { path: 'seeknal/transforms/a.yml', version: 4 };
          const amount = { kind: 'column', name: 'amount', type: 'integer', last_run_type: 'BIGINT', owner: 'source.orders', origin: 'declared' };
          const alias = { kind: 'alias', name: 'o', of: 'source.orders' };
          const reply = { path: current.path, version: 4, diagnostics: [], targets: [amount, alias], symbols: [[9, 4, 9, 5, 1], [9, 6, 9, 12, 0], [3, 0, 5, 2, 1], [3, 1, 3, 3, 9], 'junk'] };
          const symbols = nextSymbolState(reply, current);
          assert.deepEqual(symbols, { path: current.path, version: 4, targets: reply.targets, symbols: reply.symbols });

          // Inside a symbol, at its end (caret after the word), the narrower one, never past it.
          assert.equal(symbolAt(symbols, current, at(9, 8)), amount);
          assert.equal(symbolAt(symbols, current, at(9, 12)), amount);
          assert.equal(symbolAt(symbols, current, at(9, 5)), alias);
          assert.equal(symbolAt(symbols, current, at(9, 13)), null);
          assert.equal(symbolAt(symbols, current, at(4, 7)), alias);
          assert.equal(symbolAt(symbols, current, at(3, 2)), alias);  // a symbol whose target is missing is ignored

          // Symbols from an older reply, another file or an unavailable reply are never used.
          assert.equal(symbolAt(symbols, { ...current, version: 5 }, at(9, 8)), null);
          assert.equal(symbolAt(symbols, { ...current, path: 'seeknal/transforms/b.yml' }, at(9, 8)), null);
          assert.equal(symbolAt(nextSymbolState({ ...reply, version: 3 }, current), current, at(9, 8)), null);
          assert.equal(symbolAt(nextSymbolState({ ...reply, unavailable: 'busy' }, current), current, at(9, 8)), null);
          assert.deepEqual(nextSymbolState({ path: current.path, version: 4, diagnostics: [] }, current).symbols, []);
          assert.equal(symbolAt(null, current, at(9, 8)), null);

          assert.equal(symbolHoverText(amount), 'amount: integer · source.orders (declared) · last run: BIGINT');
          assert.equal(symbolHoverText({ ...amount, last_run_type: undefined }), 'amount: integer · source.orders (declared)');
          assert.equal(symbolHoverText({ kind: 'column', name: 'customer_id', type: 'string', owner: 'source.orders', origin: 'declared', also: ['source.customers'] }),
            'customer_id: string · source.orders (declared) · also source.customers');
          assert.equal(symbolHoverText({ kind: 'column', name: 'total', type: 'BIGINT', owner: 'paid', origin: 'inferred' }), 'total: BIGINT · paid (from SQL)');
          assert.equal(symbolHoverText({ kind: 'column', name: 'x', owner: 'source.raw' }), 'x: source.raw (columns unknown)');
          assert.equal(symbolHoverText({ kind: 'column', name: 'segment', origin: 'ambiguous', candidates: ['source.orders', 'source.customers'] }),
            'segment: ambiguous: source.orders or source.customers');
          assert.equal(symbolHoverText({ kind: 'column', name: 'nope', origin: 'unresolved', candidates: ['p'] }), 'nope: not found in p');
          assert.equal(symbolHoverText({ kind: 'column', name: 'foo', origin: 'unresolved', candidates: ['m'], unknown: ['m'] }), 'foo: not resolved: columns of m are unknown');
          assert.equal(symbolHoverText({ kind: 'column', name: 'amount', origin: 'unresolved', candidates: ['source.orders', 'm'], unknown: ['m'] }),
            'amount: in source.orders, but columns of m are unknown');
          // A declared column the last run lacks: unresolved, but with its declared definition and owner.
          assert.equal(symbolHoverText({ kind: 'column', name: 'dropped', origin: 'unresolved', candidates: ['source.staged'], owner: 'source.staged',
                                         path: 'seeknal/sources/staged.yml', range: { start: at(5, 2), end: at(5, 9) } }),
            'dropped: declared but not in the last run output of source.staged');
          assert.equal(symbolHoverText({ kind: 'node', name: 'source.orders', file: 'seeknal/sources/orders.yml', columns: 5, origin: 'last_run' }),
            'node source.orders · seeknal/sources/orders.yml · 5 columns (from last run)');
          assert.equal(symbolHoverText({ kind: 'input', name: 'input_0', node: 'source.orders', file: 'seeknal/sources/orders.yml' }),
            'input_0 → source.orders · seeknal/sources/orders.yml');
          assert.equal(symbolHoverText({ kind: 'cte', name: 'paid', columns: 1 }), 'CTE paid · 1 column');
          assert.equal(symbolHoverText(alias), 'alias o → source.orders');
          assert.equal(symbolHoverText(null), '');
        """
        result = subprocess.run(
            ["node", "-e", script],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_definition_lookup_keys_and_back_position(self):
        script = r"""
          const assert = require('node:assert/strict');
          const { nextSymbolState, definitionFor, isMacPlatform, navigationKey, isDefinitionClick, backSelection } = require('./app.js');
          const at = (line, character) => ({ line, character });
          const range = (line, start, end) => ({ start: at(line, start), end: at(line, end) });
          const current = { path: 'seeknal/transforms/a.yml', version: 7 };
          const targets = [
            { kind: 'node', name: 'source.orders', file: 'seeknal/sources/orders.yml', path: 'seeknal/sources/orders.yml', range: range(1, 6, 12) },
            { kind: 'cte', name: 'paid', range: range(5, 7, 11) },
            { kind: 'column', name: 'customer_id', origin: 'ambiguous', candidates: ['source.orders', 'source.customers'], reason: 'ambiguous: source.orders or source.customers' },
            { kind: 'column', name: 'late', owner: 'source.orders', origin: 'last_run', reason: 'known from last run only' },
            { kind: 'alias', name: 'o', range: { start: at(2, -1), end: at(2, 1) } },
            { kind: 'column', name: 'x', path: 7, range: range(0, 0, 1) },
            { kind: 'cte', name: 'bare' },
          ];
          const symbols = [[3, 9, 3, 22, 0], [8, 7, 8, 11, 1], [9, 2, 9, 13, 2], [10, 2, 10, 6, 3], [11, 0, 11, 1, 4], [12, 0, 12, 1, 5], [13, 0, 13, 4, 6]];
          const state = nextSymbolState({ path: current.path, version: 7, diagnostics: [], targets, symbols }, current);

          // Another file: its path and the range in that file; this buffer: the buffer's own path.
          assert.deepEqual(definitionFor(state, current, at(3, 12)), { path: 'seeknal/sources/orders.yml', range: range(1, 6, 12) });
          assert.deepEqual(definitionFor(state, current, at(8, 9)), { path: current.path, range: range(5, 7, 11) });
          // No definition: the reply's reason, or a fallback; never a malformed range or path.
          assert.deepEqual(definitionFor(state, current, at(9, 5)), { reason: 'ambiguous: source.orders or source.customers' });
          assert.deepEqual(definitionFor(state, current, at(10, 3)), { reason: 'known from last run only' });
          assert.deepEqual(definitionFor(state, current, at(11, 0)), { reason: 'No definition for o' });
          assert.deepEqual(definitionFor(state, current, at(12, 0)), { reason: 'No definition for x' });
          assert.deepEqual(definitionFor(state, current, at(13, 2)), { reason: 'No definition for bare' });
          assert.equal(definitionFor(state, current, at(20, 0)), null);
          // Same gating as hover: a reply for another version or file is never used.
          assert.equal(definitionFor(state, { ...current, version: 8 }, at(3, 12)), null);
          assert.equal(definitionFor(state, { ...current, path: 'seeknal/transforms/b.yml' }, at(3, 12)), null);
          assert.equal(definitionFor(nextSymbolState({ path: current.path, version: 6, targets, symbols }, current), current, at(3, 12)), null);
          assert.equal(definitionFor(null, current, at(3, 12)), null);

          assert.equal(isMacPlatform({ userAgentData: { platform: 'macOS' } }), true);
          assert.equal(isMacPlatform({ platform: 'MacIntel' }), true);
          assert.equal(isMacPlatform({ platform: 'Win32' }), false);
          assert.equal(isMacPlatform({ userAgentData: { platform: 'Linux' }, platform: 'Linux x86_64' }), false);
          assert.equal(isMacPlatform(undefined), false);

          const key = (key, modifiers = {}) => ({ key, shiftKey: false, ctrlKey: false, altKey: false, metaKey: false, ...modifiers });
          assert.equal(navigationKey(key('F12'), true), 'definition');
          assert.equal(navigationKey(key('F12'), false), 'definition');
          assert.equal(navigationKey(key('F12', { shiftKey: true }), false), null);  // Shift+F12 is the keyboard hover
          assert.equal(navigationKey(key('F12', { metaKey: true }), true), null);
          assert.equal(navigationKey(key('-', { ctrlKey: true }), true), 'back');
          assert.equal(navigationKey(key('-', { ctrlKey: true }), false), null);  // zoom out on Windows and Linux
          assert.equal(navigationKey(key('-', { metaKey: true }), true), null);
          assert.equal(navigationKey(key('ArrowLeft', { altKey: true }), false), 'back');
          assert.equal(navigationKey(key('ArrowLeft', { altKey: true }), true), null);  // word left on macOS
          assert.equal(navigationKey(key('ArrowLeft', { altKey: true, shiftKey: true }), false), null);
          assert.equal(navigationKey(key('ArrowLeft'), false), null);

          const click = (modifiers = {}) => ({ button: 0, ctrlKey: false, metaKey: false, altKey: false, shiftKey: false, ...modifiers });
          assert.equal(isDefinitionClick(click({ metaKey: true }), true), true);
          assert.equal(isDefinitionClick(click({ ctrlKey: true }), true), false);  // the context menu on macOS
          assert.equal(isDefinitionClick(click({ ctrlKey: true }), false), true);
          assert.equal(isDefinitionClick(click({ metaKey: true }), false), false);
          assert.equal(isDefinitionClick(click(), false), false);
          assert.equal(isDefinitionClick(click({ ctrlKey: true, shiftKey: true }), false), false);
          assert.equal(isDefinitionClick({ ...click({ ctrlKey: true }), button: 2 }, false), false);

          // The back selection is restored in order and clamped to the buffer as it is now.
          assert.deepEqual(backSelection({ start: 4, end: 9 }, 100), { start: 4, end: 9 });
          assert.deepEqual(backSelection({ start: 9, end: 4 }, 100), { start: 4, end: 9 });
          assert.deepEqual(backSelection({ start: 40, end: 90 }, 50), { start: 40, end: 50 });
          assert.deepEqual(backSelection({ start: -3, end: 'x' }, 50), { start: 0, end: 0 });
        """
        result = subprocess.run(
            ["node", "-e", script],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_definition_navigation_with_a_stubbed_editor(self):
        script = r"""
          const assert = require('node:assert/strict');
          const { nextSymbolState, goToDefinition, resumePendingDefinition, dropPendingDefinition, goBackFromDefinition, definitionClick } = require('./app.js');
          const at = (line, character) => ({ line, character });
          const range = (line, start, end) => ({ start: at(line, start), end: at(line, end) });
          const A = 'seeknal/transforms/a.yml', B = 'seeknal/sources/orders.yml';
          const targets = [
            { kind: 'node', name: 'source.orders', path: B, range: range(1, 6, 12) },
            { kind: 'cte', name: 'paid', range: range(5, 7, 11) },
            { kind: 'column', name: 'late', origin: 'last_run', reason: 'known from last run only' },
          ];
          const reply = version => nextSymbolState({ path: A, version, targets, symbols: [[3, 9, 3, 22, 0], [8, 7, 8, 11, 1], [9, 2, 9, 6, 2]] }, { path: A, version });

          // A stubbed editor, file opener (with an unsaved-changes guard) and status line.
          function context({ version = 4, symbolsVersion = 4, guard = true, openFails = false } = {}) {
            const ctx = {
              files: { [A]: 'a\n'.repeat(20), [B]: 'b\n'.repeat(20) }, opened: [], revealed: [], statuses: [], requests: 0, timers: [],
              lint: { version, controller: null, pendingDefinition: null, symbols: reply(symbolsVersion) },
              nav: { definitionBack: null }, mac: true, current: A,
              editor: { value: '', selectionStart: 3, selectionEnd: 3, scrollTop: 40, scrollLeft: 0, focus() {}, setSelectionRange(start, end) { this.selectionStart = start; this.selectionEnd = end; } },
              selectedFile: () => ctx.current, eligible: () => true,
              openFile: async path => {
                ctx.opened.push(path);
                if (openFails) throw new Error('offline');
                if (!guard) return;  // the user kept the unsaved buffer
                ctx.current = path; ctx.editor.value = ctx.files[path]; ctx.editor.selectionStart = ctx.editor.selectionEnd = 0; ctx.editor.scrollTop = 0;
              },
              reveal: position => ctx.revealed.push([ctx.current, position]),
              setStatus: message => ctx.statuses.push(message), status: () => ctx.statuses.at(-1), updateStatus: () => {},
              requestLint: () => { ctx.requests += 1; }, later: callback => ctx.timers.push(callback),
              pointer: event => event.position,
            };
            ctx.editor.value = ctx.files[A];
            return ctx;
          }
          const click = (position, modifiers = { metaKey: true }) => ({ button: 0, ctrlKey: false, altKey: false, shiftKey: false, metaKey: false, ...modifiers, position, prevented: false, preventDefault() { this.prevented = true; } });

          (async () => {
            // Same file: caret to the CTE declaration; the jump origin is remembered.
            let ctx = context();
            await goToDefinition(at(8, 9), {}, ctx);
            assert.deepEqual(ctx.revealed, [[A, at(5, 7)]]);
            assert.deepEqual(ctx.nav.definitionBack, { path: A, start: 3, end: 3, scrollTop: 40, scrollLeft: 0 });
            // No definition: the reason, nothing opened.
            ctx = context();
            await goToDefinition(at(9, 3), {}, ctx);
            assert.deepEqual([ctx.statuses, ctx.opened, ctx.nav.definitionBack], [['known from last run only'], [], null]);
            await goToDefinition(at(15, 0), {}, ctx);
            assert.equal(ctx.statuses.at(-1), 'No definition at the cursor');

            // Other file, then back across files.
            ctx = context();
            await goToDefinition(at(3, 12), {}, ctx);
            assert.deepEqual([ctx.opened, ctx.revealed], [[B], [[B, at(1, 6)]]]);
            await goBackFromDefinition(ctx);
            assert.deepEqual([ctx.current, ctx.opened.at(-1), ctx.editor.selectionStart, ctx.editor.scrollTop, ctx.nav.definitionBack], [A, A, 3, 40, null]);
            await goBackFromDefinition(ctx);
            assert.equal(ctx.statuses.at(-1), 'No earlier position to go back to');
            // A cancelled guard keeps the buffer and the caret, and records no jump; going back is kept too.
            ctx = context({ guard: false });
            await goToDefinition(at(3, 12), {}, ctx);
            assert.deepEqual([ctx.current, ctx.opened, ctx.revealed, ctx.nav.definitionBack], [A, [B], [], null]);
            ctx.nav.definitionBack = { path: B, start: 1, end: 1 };
            await goBackFromDefinition(ctx);
            assert.deepEqual([ctx.current, ctx.nav.definitionBack], [A, { path: B, start: 1, end: 1 }]);
            // openFile failing: a status, no jump.
            ctx = context({ openFails: true });
            await goToDefinition(at(3, 12), {}, ctx);
            assert.deepEqual([ctx.current, ctx.revealed, ctx.nav.definitionBack, ctx.statuses], [A, [], null, [`Could not open ${B}: offline`]]);

            // F12 while the lint for this version is pending: an immediate lint, then the jump from its reply.
            ctx = context({ version: 5, symbolsVersion: 4 });
            await goToDefinition(at(8, 9), {}, ctx);
            assert.deepEqual([ctx.requests, ctx.revealed, ctx.statuses], [1, [], ['Looking up the definition…']]);
            ctx.lint.symbols = reply(5);
            resumePendingDefinition(ctx);
            await Promise.resolve();
            assert.deepEqual([ctx.revealed, ctx.lint.pendingDefinition], [[[A, at(5, 7)]], null]);
            // ... not when a lint is already in flight (its reply resumes), and not if the caret moved.
            ctx = context({ version: 5, symbolsVersion: 4 });
            ctx.lint.controller = {};
            await goToDefinition(at(8, 9), {}, ctx);
            assert.equal(ctx.requests, 0);
            ctx.editor.selectionStart = 9;
            ctx.lint.symbols = reply(5);
            resumePendingDefinition(ctx);
            assert.deepEqual([ctx.revealed, ctx.statuses.at(-1)], [[], '']);
            // A reply that is again not for this buffer does not wait a second time.
            ctx = context({ version: 5, symbolsVersion: 4 });
            await goToDefinition(at(8, 9), {}, ctx);
            resumePendingDefinition(ctx);
            await Promise.resolve();
            assert.deepEqual([ctx.requests, ctx.statuses.at(-1)], [1, 'Go to definition is not available for this file']);
            // An unsupported file or older server ends the wait.
            ctx = context({ version: 5, symbolsVersion: 4 });
            await goToDefinition(at(8, 9), {}, ctx);
            dropPendingDefinition(ctx);
            assert.deepEqual([ctx.lint.pendingDefinition, ctx.statuses.at(-1)], [null, 'Go to definition is not available for this file']);
            // A newer status (e.g. a save) is never replaced or wiped when the wait ends.
            for (const end of [dropPendingDefinition, resumePendingDefinition]) {
              ctx = context({ version: 5, symbolsVersion: 4 });
              await goToDefinition(at(8, 9), {}, ctx);
              ctx.setStatus('Saved seeknal/transforms/a.yml');
              ctx.editor.selectionStart = 9;  // the caret moved, so a resume drops the jump
              end(ctx);
              assert.deepEqual([ctx.lint.pendingDefinition, ctx.statuses.at(-1), ctx.revealed], [null, 'Saved seeknal/transforms/a.yml', []]);
            }

            // Cmd+click: preventDefault only on a symbol with a definition.
            ctx = context();
            let event = click(at(3, 12));
            definitionClick(event, ctx); await Promise.resolve();
            assert.deepEqual([event.prevented, ctx.opened], [true, [B]]);
            ctx = context();
            for (const [position, modifiers, status] of [[at(9, 3), undefined, 'known from last run only'], [at(15, 0), undefined, undefined], [at(3, 12), {}, undefined], [at(3, 12), { ctrlKey: true }, undefined]]) {
              event = click(position, modifiers);
              definitionClick(event, ctx);
              assert.deepEqual([event.prevented, ctx.statuses.at(-1), ctx.opened], [false, status, []]);
              ctx.statuses = [];
            }
            // While a lint is pending: whitespace does nothing; a point that had a symbol waits for the reply.
            ctx = context({ version: 5, symbolsVersion: 4 });
            event = click(at(15, 0));
            definitionClick(event, ctx);
            assert.deepEqual([event.prevented, ctx.requests, ctx.statuses, ctx.lint.pendingDefinition], [false, 0, [], null]);
            event = click(at(8, 9));
            definitionClick(event, ctx); await Promise.resolve();
            assert.deepEqual([event.prevented, ctx.requests, ctx.timers.length], [false, 1, 1]);
            ctx.editor.selectionStart = 7; ctx.timers[0]();  // where the click put the caret
            ctx.lint.symbols = reply(5);
            resumePendingDefinition(ctx);
            await Promise.resolve();
            assert.deepEqual(ctx.revealed, [[A, at(5, 7)]]);
          })().catch(error => { console.error(error); process.exit(1); });
        """
        result = subprocess.run(
            ["node", "-e", script],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
