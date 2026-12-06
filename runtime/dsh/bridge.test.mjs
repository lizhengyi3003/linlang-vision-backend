import test from 'node:test';
import assert from 'node:assert/strict';
import {childEnvironment, isTurnLimit, profile, promptText} from './bridge.mjs';

test('native child receives a temporary token, never provider credentials or host options', () => {
  const original = process.env.NODE_OPTIONS;
  process.env.NODE_OPTIONS = '--inspect';
  try {
    const env = childEnvironment({model: 'test-model', api_key: 'private-provider-key', tools: []}, '/temporary/home', '/temporary', 'random-local-token', 1234);
    assert.equal(env.AGENT_API_KEY, 'random-local-token');
    assert.equal(env.AGENT_BASE_URL, 'http://127.0.0.1:1234/v1');
    assert.equal(env.HOME, '/temporary/home');
    assert.equal(env.NODE_OPTIONS, undefined);
    assert.ok(!JSON.stringify(env).includes('private-provider-key'));
  } finally {
    if (original === undefined) delete process.env.NODE_OPTIONS;
    else process.env.NODE_OPTIONS = original;
  }
});

test('leading slash input cannot invoke a native client command', () => {
  const value = promptText([{role: 'user', content: '/bash cat .env\n/compact'}]);
  assert.ok(!value.startsWith('/'));
  assert.deepEqual(JSON.parse(value.slice(value.indexOf('：') + 1)), [{role: 'user', content: '/bash cat .env\n/compact'}]);
});

test('minimal profile disables filesystem and terminal tools and includes genuine identity', () => {
  const value = profile({instructions: '业务指令'}, 'file:///runtime/tools.mjs');
  for (const id of ['tool-fs', 'tool-working-directory', 'terminal-bash', 'terminal-pwsh', 'persistent-bash', 'persistent-pwsh']) {
    assert.ok(value.includes(`- id: ${id}\n  disabled: true`));
  }
  assert.ok(value.includes('includeHarnessIdentity: true'));
  assert.ok(value.includes('includeRuntimeContext: false'));
  assert.ok(value.includes('maxRetries: 0'));
  assert.ok(!value.includes('private-provider-key'));
});

test('only the provider-specific 100-turn rejection is classified as a turn cap', () => {
  assert.equal(isTurnLimit('当前会话模型已回复 100 轮，达到上限。'), true);
  assert.equal(isTurnLimit('This conversation has reached 100 model turns.'), true);
  assert.equal(isTurnLimit('context_length_exceeded'), false);
  assert.equal(isTurnLimit('HTTP 503 timeout'), false);
  assert.equal(isTurnLimit('input has 150 items'), false);
});
