'use strict';

const { baseUrl } = require('../lib/base_url');
const { buildBody } = require('../lib/ingest_body');

const perform = async (z, bundle) => {
  const response = await z.request({
    url: `${baseUrl(bundle.authData.base_url)}/api/v1/ingest`,
    method: 'POST',
    headers: { 'content-type': 'application/json', accept: 'application/json' },
    body: JSON.stringify(buildBody(bundle.inputData)),
  });
  return response.json;
};

module.exports = {
  key: 'deliver_note',
  noun: 'Item',
  display: {
    label: 'Deliver to Mycelium',
    description:
      'Creates a note (or a task) in Mycelium, or updates the one an earlier delivery with the same reference created.',
  },
  operation: {
    perform,
    inputFields: [
      {
        key: 'external_ref',
        label: 'External reference',
        required: true,
        helpText:
          'A stable id of the source item (e.g. `plaud:<create_time>`). Delivering the same reference again updates the same note instead of creating a second one; a note you edited in Mycelium keeps your edit.',
      },
      { key: 'title', label: 'Title', required: false },
      { key: 'text', label: 'Text', type: 'text', required: false, helpText: 'Markdown.' },
      {
        key: 'kind',
        label: 'Kind',
        required: false,
        default: 'note',
        choices: { note: 'Note', task: 'Task' },
        helpText: 'What the delivery becomes. The connector decides which kinds it accepts.',
      },
      {
        key: 'project_tag_id',
        label: 'Project id',
        required: false,
        helpText: "A project's id. Empty: the connector's default project.",
      },
      {
        key: 'note_kind',
        label: 'Note kind',
        required: false,
        choices: { text: 'Text', voice: 'Voice (a recording)' },
        helpText:
          'Notes only. Empty: a text note. Fixed when the note is created: naming another kind on a later delivery is refused.',
      },
      {
        key: 'tags',
        label: 'Tags',
        list: true,
        required: false,
        helpText:
          "Names of tags that already exist in Mycelium (e.g. `call`), added to the connector's own when the note or task is created and never on a later delivery. An unknown name is refused, not created.",
      },
      {
        key: 'due_date',
        label: 'Due date',
        type: 'datetime',
        required: false,
        helpText: 'Tasks only. Refused on a note.',
      },
      {
        key: 'importance',
        label: 'Importance (1 = most)',
        type: 'integer',
        required: false,
        helpText: 'Tasks only, 1 to 5. Refused on a note.',
      },
      {
        key: 'urgency',
        label: 'Urgency (1 = most)',
        type: 'integer',
        required: false,
        helpText: 'Tasks only, 1 to 5. Refused on a note.',
      },
    ],
    sample: {
      item_id: '0b6f1d7e-4a43-4c7e-9a52-1d1f6a3b9c11',
      kind: 'note',
      external_ref: 'plaud:2026-12-03T09:31:22Z',
      target_id: '5c3e9f20-8d7b-4f61-b2a4-7e0c4d1a2b33',
      outcome: 'created',
      project_tag_id: null,
    },
    outputFields: [
      { key: 'item_id', label: 'Delivery id' },
      { key: 'kind', label: 'Kind' },
      { key: 'external_ref', label: 'External reference' },
      { key: 'target_id', label: 'Note or task id' },
      // created, updated, unchanged, kept_local_edits, target_deleted or erased.
      // Output fields take no help text in the schema.
      { key: 'outcome', label: 'Outcome' },
      { key: 'project_tag_id', label: 'Project id' },
    ],
  },
};
