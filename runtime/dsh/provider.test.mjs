import test from 'node:test';
import assert from 'node:assert/strict';
import {isPublicIP, publicAddresses, providerPost} from './provider.mjs';

test('blocks private, loopback, metadata, mapped and special addresses', () => {
  for (const ip of ['127.0.0.1','10.1.2.3','169.254.169.254','100.64.0.1','172.16.1.1',
    '192.168.1.1','198.18.0.1','224.0.0.1','::1','::ffff:127.0.0.1','fe80::1',
    'fc00::1','2001:db8::1','2002:7f00:1::','0x7f000001']) assert.equal(isPublicIP(ip), false, ip);
  for (const ip of ['1.1.1.1','8.8.8.8','2606:4700:4700::1111']) assert.equal(isPublicIP(ip), true, ip);
});
test('validates every DNS answer, including a mixed public/private result', async () => {
  const resolve = async () => [{address:'1.1.1.1',family:4},{address:'127.0.0.1',family:4}];
  await assert.rejects(publicAddresses('api.xingchiapi.com', resolve), /private_address/);
  await assert.rejects(publicAddresses('localhost', resolve), /not_approved/);
  assert.throws(() => providerPost('https://evil.example/v1', new Headers(), '{}'), /not_approved/);
});
