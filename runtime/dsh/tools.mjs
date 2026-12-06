export const name = 'vision-readonly-tools';
export const inject = ['tools'];

export function apply(ctx) {
  const definitions = JSON.parse(process.env.VISION_TOOL_DEFINITIONS || '[]');
  for (const definition of definitions) {
    ctx.tools.register({
      name: definition.name,
      description: definition.description,
      parameters: definition.parameters,
      timeoutMs: 20000,
      output: {
        schema: {type: 'object', additionalProperties: true},
        render: (_args, value) => [{type: 'text', text: JSON.stringify(value)}],
      },
      async execute(args) {
        const response = await fetch(process.env.VISION_TOOL_URL, {
          method: 'POST',
          headers: {'Content-Type': 'application/json', Authorization: `Bearer ${process.env.AGENT_API_KEY}`},
          body: JSON.stringify({name: definition.name, arguments: args}),
          signal: AbortSignal.timeout(18000),
        });
        if (!response.ok) throw new Error('授权工具执行失败，请检查权限或图片是否有效。');
        return response.json();
      },
    });
  }
}

export default {name, inject, apply};
