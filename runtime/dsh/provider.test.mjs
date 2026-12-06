import test from 'node:test';
import assert from 'node:assert/strict';
import {Readable} from 'node:stream';
import {gzipSync, deflateSync, brotliCompressSync, zstdCompressSync} from 'node:zlib';
import {isPublicIP, publicAddresses, providerPost, providerBody} from './provider.mjs';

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

test('decodes supported compressed provider streams, including stacked encodings', async () => {
  const payload='data: {"text":"部署连通测试"}\n\n';
  for (const [encoding,encode] of [['gzip',gzipSync],['deflate',deflateSync],['br',brotliCompressSync],['zstd',zstdCompressSync]]) {
    const bytes=encode(Buffer.from(payload));
    const source=Readable.from([bytes.subarray(0,2),bytes.subarray(2)]);
    source.headers={'content-encoding':encoding};
    assert.equal(await new Response(providerBody(source)).text(),payload,encoding);
  }
  const source=Readable.from([brotliCompressSync(gzipSync(Buffer.from(payload)))]);
  source.headers={'content-encoding':'gzip, br'};
  assert.equal(await new Response(providerBody(source)).text(),payload);
});

test('cancelling a decoded response closes the source rather than leaving an orphan stream', async () => {
  let sent=false;
  const source=new Readable({read(){if(!sent){sent=true;this.push(gzipSync(Buffer.from('fixture')))}}});
  source.headers={'content-encoding':'gzip'};
  const reader=providerBody(source).getReader();
  assert.equal(new TextDecoder().decode((await reader.read()).value),'fixture');
  await reader.cancel(); await new Promise(setImmediate);
  assert.equal(source.destroyed,true);
  const unsupported=Readable.from([]);unsupported.headers={'content-encoding':'untrusted-format'};
  assert.throws(()=>providerBody(unsupported),/unsupported_content_encoding/);
  unsupported.destroy();
});
