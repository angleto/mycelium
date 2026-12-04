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
  for (const key of ['title', 'text', 'project_tag_id', 'due_date']) {
    if (!isEmpty(input[key])) {
      body[key] = input[key];
    }
  }
  for (const key of ['importance', 'urgency']) {
    if (!isEmpty(input[key])) {
      body[key] = Number(input[key]);
    }
  }
  return body;
};

module.exports = { buildBody };
