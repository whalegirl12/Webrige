'use strict';

const fs = require('node:fs');
const path = require('node:path');
const { buildPromptParts } = require('./src/persona/prompt');
const { emojiChanceFor, kaomojiPick } = require('./src/persona/expression');
const { portableFields } = require('./src/persona/portable');

function configure(input) {
  const fields = input.persona || {};
  const selected = portableFields({ ...fields, customPrompt: fields.customPrompt ?? fields.instruction }, {local: true});
  const { style, relationship } = fields;
  return {
    paths: { root: __dirname, dataDir: input.state },
    features: { staticSystem: true, stickers: false },
    persona: {
      ...selected,
      name: fields.name || selected.personaName || '小澄',
      ownerName: selected.ownerName || '主人',
      emojiLevel: selected.emoji || '正常',
      customPrompt: [selected.customPrompt, style && '说话习惯：' + style, relationship && '关系设定：' + relationship]
        .filter(Boolean).join('\n'),
    },
    chat: {
      groupMaxChars: selected.groupMaxChars,
      privateMaxChars: selected.privateMaxChars,
      discussionMaxChars: selected.discussionMaxChars,
      emojiChance: selected.emojiChance,
    },
  };
}

const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const config = configure(input);
const msg = input.message || {};
const parts = buildPromptParts({
  config, msg, profile: { count: input.count || 0 },
  notes: input.notes || [], now: new Date(input.now || Date.now()),
});
const emoji = Math.random() < emojiChanceFor(config) ? kaomojiPick() : '';
process.stdout.write(JSON.stringify({ ...parts, emoji }));
