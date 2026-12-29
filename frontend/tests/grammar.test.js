import test from "node:test";
import assert from "node:assert/strict";
import { locateRange, replaceRange, replacements } from "../src/utils/grammar.js";

const source = "  \u{1F600} We didnt went. We went.";
function finding(phrase, suggestion, offset = source.indexOf(phrase)) {
    return { offset, length: phrase.length, matched_text: phrase, suggestions: [suggestion] };
}

test("Locate and apply use the exact occurrence after prior edits", () => {
    const first = finding("didnt went", "didn't go");
    const range = locateRange(first, source, source, []);
    assert.equal(source.slice(range.start, range.end), "didnt went");
    const updated = replaceRange(source, range, first, "didn't go");
    assert.equal(updated, "  \u{1F600} We didn't go. We went.");
    const edits = [{ ...first, replacement: "didn't go" }];
    const later = finding("went", "left", source.lastIndexOf("went"));
    const shifted = locateRange(later, source, updated, edits);
    assert.equal(shifted.start, updated.lastIndexOf("went"));
    assert.equal(replaceRange(updated, shifted, later, "left"), "  \u{1F600} We didn't go. We left.");
    assert.equal(locateRange(first, source, updated, edits), null);
    assert.equal(locateRange(finding("went", "go"), source, updated, edits), null);
});

test("Reject incorrect offsets, stale text, wrong lengths and empty or identical suggestions", () => {
    const error = finding("went", "go");
    for (const offset of [-1, null, "14", 0, 999]) {
        assert.equal(locateRange({ ...error, offset }, source, source, []), null);
    }
    assert.equal(locateRange({ ...error, length: 3 }, source, source, []), null);
    assert.equal(locateRange(error, source, source.replace("went", "left"), []), null);
    error.suggestions = ["", " ", null, "went", " went ", "go", "go"];
    assert.deepEqual(replacements(error), ["go"]);
    const range = locateRange(error, source, source, []);
    for (const bad of ["", " ", "went", "other"]) assert.equal(replaceRange(source, range, error, bad), null);
});
