// Compact every model at about 240k tokens.
//
// OpenCode compacts at (model window - compaction.buffer). The buffer is 32,000 in
// opencode.json, so a 272,000 window compacts at 240,000. Models with a smaller
// window keep it and compact 32,000 tokens before their own limit.

const WINDOW = 272_000;

export default {
  id: "local.compact-at-240k",
  async setup(ctx) {
    await ctx.model.transform((models) => {
      for (const model of models.list()) {
        if ((model.limit.input || model.limit.context) <= WINDOW) continue;
        models.update(model.providerID, model.id, (draft) => {
          draft.limit = { ...draft.limit, input: WINDOW };
        });
      }
    });
  },
};
