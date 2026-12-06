import {lookup} from 'node:dns/promises';
import {request} from 'node:https';
import {BlockList, isIP} from 'node:net';
import {Readable, pipeline} from 'node:stream';
import {createGunzip, createInflate, createBrotliDecompress, createZstdDecompress} from 'node:zlib';

const blocked = new BlockList();
for (const [address, prefix] of [
  ['0.0.0.0',8], ['10.0.0.0',8], ['100.64.0.0',10], ['127.0.0.0',8],
  ['169.254.0.0',16], ['172.16.0.0',12], ['192.0.0.0',24],
  ['192.0.2.0',24], ['192.88.99.0',24], ['192.168.0.0',16],
  ['198.18.0.0',15], ['198.51.100.0',24], ['203.0.113.0',24],
  ['224.0.0.0',4], ['240.0.0.0',4],
]) blocked.addSubnet(address, prefix, 'ipv4');
const globalV6 = new BlockList();
globalV6.addSubnet('2000::', 3, 'ipv6');
for (const [address, prefix] of [['2001::',23], ['2001:db8::',32], ['2002::',16], ['3fff::',20]]) {
  blocked.addSubnet(address, prefix, 'ipv6');
}

export function isPublicIP(address) {
  const version = isIP(address);
  return version === 4 ? !blocked.check(address, 'ipv4')
    : version === 6 && globalV6.check(address, 'ipv6') && !blocked.check(address, 'ipv6');
}

export async function publicAddresses(hostname, resolve = lookup) {
  if (hostname !== 'api.xingchiapi.com') throw new Error('provider_not_approved');
  const addresses = await resolve(hostname, {all: true, verbatim: true});
  if (!addresses.length || addresses.some(item => !isPublicIP(item.address))) throw new Error('provider_private_address');
  return addresses;
}

export function providerBody(response) {
  const encodings = String(response.headers['content-encoding'] || '')
    .split(',').map(value => value.trim().toLowerCase()).filter(value => value && value !== 'identity');
  const factories = {gzip:createGunzip, 'x-gzip':createGunzip, deflate:createInflate,
    br:createBrotliDecompress, zstd:createZstdDecompress};
  if (encodings.length > 4 || encodings.some(value => !Object.hasOwn(factories, value))) {
    throw new Error('provider_unsupported_content_encoding');
  }
  if (!encodings.length) return Readable.toWeb(response);
  // Core https.request supplies compressed bytes. Match fetch's decoded-body
  // behavior while streaming; pipeline propagates errors and reader cancellation
  // back to the socket. The bridge's decoded 2 MiB limit remains in force.
  const decoders = encodings.reverse().map(value => factories[value]());
  pipeline(response, ...decoders, () => {});
  return Readable.toWeb(decoders.at(-1));
}

function publicLookup(hostname, options, callback) {
  publicAddresses(hostname).then(addresses => {
    const selected = options.family ? addresses.filter(item => item.family === options.family) : addresses;
    if (!selected.length) throw new Error('provider_address_family_unavailable');
    options.all ? callback(null, selected) : callback(null, selected[0].address, selected[0].family);
  }).catch(callback);
}

export function providerPost(baseUrl, headers, payload, signal) {
  if (baseUrl !== 'https://api.xingchiapi.com/v1') throw new Error('provider_not_approved');
  // Validate inside the actual socket lookup, then return that very IP to the
  // connector. TLS still checks api.xingchiapi.com. No second DNS resolution,
  // redirects, environment proxies, or caller-selected hosts are used.
  return new Promise((resolve, reject) => {
    const upstream = request(`${baseUrl}/responses`, {
      method: 'POST', headers: Object.fromEntries(headers), signal,
      lookup: publicLookup, agent: false,
    }, response => {
      try {
        resolve({
          status: response.statusCode, ok: response.statusCode >= 200 && response.statusCode < 300,
          headers: new Headers(Object.entries(response.headers).flatMap(([name, value]) =>
            value === undefined ? [] : (Array.isArray(value) ? value.map(item => [name, item]) : [[name, value]]))),
          body: providerBody(response),
        });
      } catch (error) {response.destroy(); reject(error)}
    });
    upstream.on('error', reject);
    upstream.end(payload);
  });
}
