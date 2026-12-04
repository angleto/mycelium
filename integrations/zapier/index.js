'use strict';

const authentication = require('./authentication');
const deliverNote = require('./creates/deliver_note');
const { includeBearer, handleErrors } = require('./lib/middleware');

module.exports = {
  version: require('./package.json').version,
  platformVersion: require('zapier-platform-core').version,
  authentication,
  beforeRequest: [includeBearer],
  afterResponse: [handleErrors],
  triggers: {},
  searches: {},
  creates: {
    [deliverNote.key]: deliverNote,
  },
};
