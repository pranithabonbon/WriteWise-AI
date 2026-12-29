export function sourceRange(error, source) {
    const { offset: start, length, matched_text: phrase } = error;
    if (!Number.isInteger(start) || !Number.isInteger(length) || start < 0 || length < 1 ||
        start + length > source.length || source.slice(start, start + length) !== phrase) return null;
    return { start, end: start + length };
}

export function locateRange(error, source, current, edits) {
    const range = sourceRange(error, source);
    if (!range) return null;
    let shift = 0;
    for (const edit of edits) {
        if (edit.offset + edit.length <= range.start) shift += edit.replacement.length - edit.length;
        else if (edit.offset < range.end) return null;
    }
    const start = range.start + shift;
    const end = range.end + shift;
    return current.slice(start, end) === error.matched_text ? { start, end } : null;
}

export function replacements(error) {
    const values = Array.isArray(error.suggestions) ? error.suggestions : [];
    return [...new Set(values.filter(value => typeof value === "string" &&
        value.trim() && value.trim() !== error.matched_text?.trim()))];
}

export function replaceRange(text, range, error, replacement) {
    if (!range || text.slice(range.start, range.end) !== error.matched_text ||
        !replacements(error).includes(replacement)) return null;
    return text.slice(0, range.start) + replacement + text.slice(range.end);
}
