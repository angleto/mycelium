'use strict';

// Optional fields are left out of the body when empty: the server refuses
// task-only fields on a note (rather than dropping them silently), and an
// empty string is not "no project".
const isEmpty = (v) => v === undefined || v === null || (typeof v === 'string' && v.trim() === '');

const buildBody = (input) => {
  const body = {
    kind: isEmpty(input.kind) ? 'note' : input.kind,
    external_ref: input.external_ref,
  };
  for (const key of ['title', 'text', 'project_tag_id', 'note_kind', 'due_date']) {
    if (!isEmpty(input[key])) {
      body[key] = input[key];
    }
  }
  for (const key of ['importance', 'urgency']) {
    if (!isEmpty(input[key])) {
      body[key] = Number(input[key]);
    }
  }
  const tags = tagNames(input.tags);
  if (tags.length > 0) {
    body.tags = tags;
  }
  return body;
};

// A list field arrives as an array; a value mapped from an earlier step, or
// typed into a plain field, often arrives as one comma-separated string.
// Both become the list of names the server resolves (it refuses an unknown
// one by name, it never creates it).
const tagNames = (value) => {
  if (isEmpty(value)) return [];
  const parts = Array.isArray(value) ? value : String(value).split(',');
  return [...new Set(parts.map((v) => String(v).trim()).filter((v) => v !== ''))];
};

module.exports = { buildBody };
