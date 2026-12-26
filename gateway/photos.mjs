// A file reference supplied through openai/fileParams is still untrusted.
// Only the Site fetches the temporary file. Never forward credentials or the
// signed URL to the bot worker, store it in the database, or follow redirects.
const maxSize = 8 * 1024 * 1024;
const chunkSize = 256 * 1024;
const fields = ['download_url','file_id','mime_type','file_name'];
export const photo = {
  description:'Still PNG, JPEG or WebP up to 8 MiB. Opaque photos arrive as JPEG. Transparency requires a PNG-capable worker and node. A queued result does not confirm delivery.',
  type:'object', properties:Object.fromEntries(fields.map(k => [k,{type:'string'}])),
  required:['download_url','file_id'], additionalProperties:false,
};

export function validFile(file) {
  if (!file || typeof file !== 'object' || !Object.entries(file).every(([k,v]) =>
    fields.includes(k) && typeof v === 'string' && v.length <= 8192)) return false;
  const {file_id:id, download_url:url} = file;
  if (!id?.trim() || id.length > 256 || !url || !URL.canParse(url)) return false;
  const u = new URL(url);
  return u.protocol === 'https:' && !u.username && !u.password && !u.port && !u.hash &&
    /^[a-z0-9-]+\.oaiusercontent\.com$/.test(u.hostname) && u.pathname !== '/';
}

export async function download(file) {
  if (!validFile(file)) return null;
  const response = await fetch(file.download_url, {
    redirect:'manual', credentials:'omit', signal:AbortSignal.timeout(12000),
  });
  if (response.status !== 200 || !response.body || Number(response.headers.get('content-length')) > maxSize) {
    await response.body?.cancel();
    return null;
  }
  const buffer = new Uint8Array(maxSize);
  let size = 0;
  for await (const chunk of response.body) {
    if (size + chunk.length > maxSize) return null;
    buffer.set(chunk,size);
    size += chunk.length;
  }
  const starts = (index,...bytes) => bytes.every((b,i) => buffer[index+i] === b);
  if (size < 12 || !(starts(0,255,216,255) || starts(0,137,80,78,71,13,10,26,10) ||
      (starts(0,82,73,70,70) && starts(8,87,69,66,80)))) return null;
  return buffer.subarray(0,size);
}

const checksum = async data => Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',data)),
  byte => byte.toString(16).padStart(2,'0')).join('');
const aad = (kind,id,sha) => new TextEncoder().encode('pepper:photo:'+kind+':'+id+':'+sha);

// Keep each row below D1's row limit. Enqueue and store the sealed bytes
// in one transaction, conditional on winning the immutable output binding.
export function base64(data) {
  let raw = '';
  for (let i=0;i<data.length;i+=8192) raw += String.fromCharCode(...data.subarray(i,i+8192));
  return btoa(raw);
}
export function binary(s) {
  const raw = atob(s);
  const data = new Uint8Array(raw.length);
  for (let i=0;i<data.length;i++) data[i]=raw.charCodeAt(i);
  return data;
}

// A node has already decoded this still image and the worker has checked
// its identity. Stage it before the event can wake the owner. Only a live
// pepper_read on the exact event can return it.
export async function storeInput(q,key,request,id,expires) {
  const limit = 384 * 1024;
  if (!request.body || Number(request.headers.get('content-length')) > limit) return 413;
  const bytes = new Uint8Array(limit);
  let size = 0;
  for await (const chunk of request.body) {
    if (size + chunk.length > limit) return 413;
    bytes.set(chunk,size);
    size += chunk.length;
  }
  if (size < 5 || bytes[0] !== 255 || bytes[1] !== 216 || bytes[2] !== 255 ||
      bytes[size-2] !== 255 || bytes[size-1] !== 217) return 400;
  const data = bytes.subarray(0,size);
  const sha = await checksum(data);
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const sealed = await crypto.subtle.encrypt({
    name:'AES-GCM',iv,additionalData:aad('input',id,sha)
  },key,data);
  if (expires <= Date.now()) return 410;
  await q(`INSERT OR IGNORE INTO bridge_inputs(id,expires,sha,size,iv,payload)
    SELECT ?,?,?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM bridge_queue WHERE kind='reply' AND id=?)`,
    id,expires,sha,size,base64(iv),base64(new Uint8Array(sealed)),id).run();
  const row = await q('SELECT sha,expires FROM bridge_inputs WHERE id=?',id).first();
  return row?.sha === sha && row.expires === expires ? 204 : 409;
}

export async function inputBlock(row,key) {
  if (!row.payload || !row.sourceHash.startsWith('photo:'+row.sha+':')) return null;
  const data = await crypto.subtle.decrypt({
    name:'AES-GCM',iv:binary(row.iv),additionalData:aad('input',row.id,row.sha)
  },key,binary(row.payload));
  return {type:'image',mimeType:'image/jpeg',data:base64(new Uint8Array(data))};
}

export async function stage(q,key,kind,id,out,data) {
  const sha = await checksum(data);
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const sealed = new Uint8Array(await crypto.subtle.encrypt({
    name:'AES-GCM', iv, additionalData:aad(kind,id,sha)
  },key,data));
  const chunks = [];
  for (let p=0; p<sealed.length; p+=chunkSize) {
    chunks.push(q(`INSERT OR IGNORE INTO bridge_photos(kind,id,sha,size,part,iv,payload)
      SELECT kind,id,?,?,?,?,? FROM bridge_queue
      WHERE kind=? AND id=? AND status='active' AND outgoing=?`,
      sha,data.byteLength,p,base64(iv),base64(sealed.subarray(p,p+chunkSize)),kind,id,out));
  }
  return chunks;
}

export async function retrieve(q,key,{kind,id,sha256}) {
  const now = Date.now();
  const {results} = await q(`SELECT p.iv,p.payload,p.size FROM bridge_photos p
    JOIN bridge_queue b USING(kind,id)
    WHERE p.kind=? AND p.id=? AND p.sha=? AND b.status='active' AND b.expires>?
      AND (b.kind='notify' OR b.seen>?) ORDER BY p.part`,kind,id,sha256,now,now-15000).all();
  if (!results.length) return null;
  const {size,iv} = results[0];
  if (size > maxSize) return null;
  const sealed = new Uint8Array(size+16);
  let offset = 0;
  for (const row of results) {
    const chunk = binary(row.payload);
    sealed.set(chunk,offset);
    offset += chunk.length;
  }
  if (offset !== sealed.length) return null;
  return crypto.subtle.decrypt({
    name:'AES-GCM',iv:binary(iv),additionalData:aad(kind,id,sha256)
  },key,sealed);
}
