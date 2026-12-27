import test from 'node:test';
import assert from 'node:assert/strict';
import {createHash,randomBytes,randomUUID} from 'node:crypto';
import gateway from './index.mjs';
import {database} from './testdb.mjs';

function setup(t) {
  const env = {DB:database(),BRIDGE_OWNER_EMAIL:'owner@example.invalid',
    BRIDGE_KEY:randomBytes(32).toString('base64'),BRIDGE_WORKER_TOKEN:randomUUID()};
  t.after(()=>env.DB.close());
  const owner = {'oai-authenticated-user-id':'owner','oai-authenticated-user-email':env.BRIDGE_OWNER_EMAIL};
  const worker = {authorization:'Bearer '+env.BRIDGE_WORKER_TOKEN};
  async function post(path,body,headers) {
    const tasks = [];
    const response = await gateway.fetch(new Request('https://test.invalid'+path,{
      method:'POST',headers:{'content-type':'application/json',...headers},body:JSON.stringify(body)
    }),env,{waitUntil:p=>tasks.push(p)});
    await Promise.all(tasks);
    return response;
  }
  const sync = async body => (await post('/bridge/sync',body,worker)).json();
  const rpc = async (method,params,headers=owner) => (await post('/mcp',{id:1,jsonrpc:'2.0',method,params},headers)).json();
  const call = async (name,args,headers) => {
    const {result,error} = await rpc('tools/call',{name,arguments:args},headers);
    return error || JSON.parse(result.content[0].text);
  };
  return {env,worker,owner,post,sync,rpc,call};
}

test('JSON endpoints cap actual bytes even without an honest Content-Length', async t=>{
  const {env,worker} = setup(t);
  for (const path of ['/mcp','/bridge/sync']) {
    for (const headers of [{}, {'content-length':'2'}]) {
      const response = await gateway.fetch(new Request('https://test.invalid'+path,{
        method:'POST',headers:{'content-type':'application/json',...worker,...headers},
        body:JSON.stringify({padding:'x'.repeat(100001)})
      }),env,{});
      assert.equal(response.status,413);
    }
  }
});

test('an addressed group message requires a live group grant and cannot enter the owner flow', async t=>{
  const {rpc,worker,post,sync,call,env} = setup(t);
  const deliveries = [];
  t.mock.method(globalThis,'fetch',async (_,opts)=>{
    const body = JSON.parse(opts.body);
    if (body.challenge) return Response.json({challenge:body.challenge});
    deliveries.push(body);
    return new Response(null,{status:204});
  });
  const params = {name:'pepper.group_message',arguments:{},delivery:{mode:'webhook',
    url:'https://connectors.api.openai.com/webhook/mcp-events/'+randomUUID(),
    secret:'whsec_'+randomBytes(32).toString('base64')}};
  const group = {kind:'mention',chatId:'opaque-room',senderId:'opaque-member'};
  const event = {id:randomUUID(),text:'group question',expiresAt:Date.now()+220000,group};
  const body = {event,groupReplies:true};
  const skipped = {command:{kind:'skip',id:event.id,group:true}};
  assert.deepEqual(await sync(body),skipped);
  assert.equal((await post('/bridge/sync',{event},worker)).status,400);
  assert.ok((await rpc('events/subscribe',params)).result.id);
  const poll = async ()=> (await post('/bridge/sync',body,{...worker,'x-pepper-activity':'1'})).json();
  assert.deepEqual(await poll(),{command:null});
  assert.equal(deliveries.length,1);
  assert.deepEqual(deliveries[0].data,{messageId:event.id});
  const args = {messageId:event.id}, reply = {...args,text:'group answer'};
  assert.equal((await call('pepper_read',args)).status,'unavailable');
  assert.equal((await call('pepper_reply',reply)).status,'unavailable');
  assert.deepEqual(await call('pepper_group_read',args),{...args,...group,text:event.text,expiresAt:event.expiresAt});
  for (const text of ['\u0085','\ud800']) {
    assert.equal((await call('pepper_group_reply',{...args,text})).code,-32602);
  }
  assert.equal((await call('pepper_group_reply',reply)).status,'queued');
  assert.deepEqual(await poll(),{command:{kind:'reply',group:true,id:event.id,text:reply.text}});
  const saved = env.DB.prepare("SELECT * FROM bridge_queue WHERE id=?").bind(event.id).first();
  for (const value of [group.chatId,group.senderId,event.text,reply.text]) assert.ok(!JSON.stringify(saved).includes(value));
  const dm = {id:randomUUID(),text:'owner',expiresAt:event.expiresAt};
  await sync({event:dm});
  assert.equal((await call('pepper_group_read',{messageId:dm.id})).status,'unavailable');
  assert.equal((await call('pepper_group_reply',{...reply,messageId:dm.id})).status,'unavailable');
  await rpc('events/unsubscribe',params);
  assert.equal((await call('pepper_group_read',args)).status,'unavailable');
  assert.deepEqual(await poll(),skipped);
});

test('captionless photos require exact, live, owner-scoped reads and vanish after acknowledgement', async t=>{
  const {env,owner,worker,post,sync,rpc} = setup(t);
  const id = randomUUID(), expiresAt = Date.now()+220000;
  const bytes = Buffer.concat([Buffer.from([255,216,255]),randomBytes(375000),Buffer.from([255,217])]);
  const photo = {sha256:createHash('sha256').update(bytes).digest('hex'),size:bytes.length};
  const event = {id,text:'',expiresAt,photo};
  const upload = (data=bytes,headers=worker)=>gateway.fetch(new Request('https://test.invalid/bridge/input-photo',{
    method:'POST',body:data,headers:{'content-type':'image/jpeg','x-pepper-event':id,
      'x-pepper-expires':String(expiresAt),...headers}
  }),env,{});
  const read = (messageId=id,headers=owner)=>rpc('tools/call',{name:'pepper_read',arguments:{messageId}},headers);
  assert.equal((await upload(bytes,owner)).status,401);
  assert.equal((await upload(Buffer.alloc(393217))).status,413);
  assert.equal((await upload(Buffer.alloc(12))).status,400);
  assert.equal((await post('/bridge/sync',{event,ownerPhotos:true},worker)).status,400);
  assert.equal((await upload()).status,204);
  assert.equal((await upload()).status,204);
  const other = Buffer.from(bytes);
  other[5] ^= 1;
  assert.equal((await upload(other)).status,409);
  assert.ok((await read()).result.isError);
  assert.equal((await post('/bridge/sync',{event},worker)).status,400);
  assert.equal((await post('/bridge/sync',{event:{...event,photo:{...photo,size:15}},ownerPhotos:true},worker)).status,400);
  await sync({event,ownerPhotos:true});
  assert.equal((await read(id,{...owner,'oai-authenticated-user-id':'other'})).error.code,-32001);
  assert.ok((await read(randomUUID())).result.isError);
  const {content} = (await read()).result;
  assert.equal(content.length,2);
  assert.equal(JSON.parse(content[0].text).text,'');
  assert.deepEqual(content[1],{type:'image',mimeType:'image/jpeg',data:bytes.toString('base64')});
  const db = env.DB;
  assert.ok(!db.prepare('SELECT payload FROM bridge_inputs').first().payload.includes(content[1].data.slice(0,80)));
  db.prepare("UPDATE bridge_queue SET seen=0").run();
  assert.ok((await read()).result.isError);
  await sync({event,ownerPhotos:true});
  assert.equal((await read()).result.content.length,2);
  await sync({done:{kind:'expire',id},ownerPhotos:true});
  assert.ok((await read()).result.isError);
  assert.equal(db.prepare('SELECT COUNT(*) n FROM bridge_inputs').first().n,0);
  assert.equal((await upload()).status,409);
});

test('photos require a capable worker and exact active owner slot, survive URL rotation, and are erased on receipt', async t=>{
  const {worker,owner,post,sync,call,rpc,env} = setup(t);
  const event = {id:randomUUID(),text:'picture',expiresAt:Date.now()+240000};
  const spec = (await rpc('tools/list',{})).result.tools.find(t=>t.name==='pepper_reply_photo');
  assert.deepEqual(spec._meta['openai/fileParams'],['photo']);
  const photo = {file_id:'uploaded',download_url:'https://files.oaiusercontent.com/file.png'};
  const reply = (file=photo,id=event.id)=>call(spec.name,{messageId:id,photo:file});
  const data = randomBytes(530000);
  data.set([137,80,78,71,13,10,26,10]);
  const fetch = t.mock.method(globalThis,'fetch',async (url,opts)=>{
    assert.equal(url,photo.download_url);
    assert.equal(opts.redirect,'manual');
    assert.equal(opts.headers,undefined);
    return new Response(data);
  });
  await sync({event});
  assert.equal((await reply()).status,'photo_unavailable');
  await sync({event,photo:true});
  assert.equal((await call('pepper_status',{})).photoAvailable,true);
  assert.equal((await reply(photo,randomUUID())).status,'unavailable');
  for (const url of ['http://files.oaiusercontent.com/a','https://files.oaiusercontent.com.evil.invalid/a',
    'https://files.oaiusercontent.com@localhost/b','https://localhost/a','https://files.oaiusercontent.com:444/a']) {
    assert.equal((await reply({...photo,download_url:url})).code,-32602);
  }
  assert.equal(fetch.mock.callCount(),0);
  assert.equal((await reply()).status,'queued');
  assert.equal((await reply({...photo,download_url:photo.download_url+'?new'})).status,'queued');
  assert.equal((await reply({...photo,file_id:'other'})).status,'conflict');
  assert.equal(fetch.mock.callCount(),1);
  assert.equal((await sync({event})).command,null);
  const {command} = await sync({event,photo:true});
  const req = {kind:'reply',id:event.id,sha256:command.photo.sha256};
  const get = (args,headers=worker)=>post('/bridge/photo',args,headers);
  assert.equal((await get(req,owner)).status,401);
  assert.equal((await get({...req,kind:'notify'})).status,404);
  assert.equal((await get({...req,sha256:'0'.repeat(64)})).status,404);
  assert.deepEqual(Buffer.from(await (await get(req)).arrayBuffer()),data);
  assert.equal(env.DB.prepare('SELECT COUNT(*) n FROM bridge_photos').first().n,3);
  await sync({done:{kind:'reply',id:event.id},photo:true});
  assert.equal((await get(req)).status,404);
  assert.equal(env.DB.prepare('SELECT COUNT(*) n FROM bridge_photos').first().n,0);
  assert.equal((await reply()).status,'sent');
  const alert = ()=>call('pepper_notify_photo',{requestId:'photo.test',photo,caption:'Hello'});
  fetch.mock.mockImplementationOnce(async()=>Response.redirect('https://localhost/'));
  assert.equal((await alert()).status,'invalid_photo');
  assert.equal((await alert()).status,'queued');
  await sync({done:{kind:'notify',id:'photo.test',failed:true},photo:true});
  assert.equal((await alert()).status,'failed');
});

test('a failed subscription records only the stage and official hostname',async t=>{
  const {env,rpc} = setup(t);
  const name = (await rpc('events/list',{})).result.events[0].name;
  const url = 'https://connectors.api.openai.com/webhook/mcp-events/private';
  const response = await rpc('events/subscribe',{name,delivery:{url,mode:'webhook',secret:'invalid'}});
  assert.equal(response.error.code,-32602);
  const row = env.DB.prepare("SELECT * FROM bridge_lifecycle WHERE method='events/subscribe'").first();
  assert.equal(row.destination,'connectors.api.openai.com');
  assert.equal(row.outcome,'invalid_secret');
  assert.ok(!JSON.stringify(row).includes('private'));
});

test('only the subscribed agent reading this exact DM signals handling, bounded by expiry and reply', async t=>{
  const {rpc,worker,post,sync,call} = setup(t);
  let now = Date.now();
  t.mock.method(Date,'now',()=>now);
  t.mock.method(globalThis,'fetch',async (_,opts)=>{
    const body = JSON.parse(opts.body);
    return body.challenge ? Response.json({challenge:body.challenge}) : new Response(null,{status:204});
  });
  const params = {name:'pepper.owner_dm',arguments:{},delivery:{mode:'webhook',
    url:'https://connectors.api.openai.com/webhook/mcp-events/'+randomUUID(),
    secret:'whsec_'+randomBytes(32).toString('base64')}};
  assert.ok((await rpc('events/subscribe',params)).result.id);
  const id = randomUUID(), event = {id,text:'A question',expiresAt:now+220000};
  const poll = async ()=> (await post('/bridge/sync',{event},{...worker,'x-pepper-activity':'1'})).json();
  assert.deepEqual(await sync({event}),{command:null});
  await call('pepper_status',{});
  await call('pepper_read',{messageId:randomUUID()});
  assert.deepEqual((await poll()).activity,{id,typing:false});
  await call('pepper_read',{messageId:id});
  assert.deepEqual((await poll()).activity,{id,typing:true});
  now += 91000;
  assert.equal((await poll()).activity.typing,false);
  await call('pepper_read',{messageId:id});
  assert.equal((await poll()).activity.typing,true);
  await call('pepper_reply',{messageId:id,text:'Reply'});
  await call('pepper_read',{messageId:id});
  assert.equal((await poll()).activity.typing,false);
  await sync({done:{id,kind:'reply'}});
  assert.equal((await poll()).activity,undefined);
});

test('private DM is readable by one principal only while leased and live',async t=>{
  const {env,owner,worker,post,sync,call} = setup(t);
  const event = {id:randomUUID(),text:'private question',expiresAt:Date.now()+240000};
  const read = headers => call('pepper_read',{messageId:event.id},headers);
  assert.equal((await post('/bridge/sync',{event},owner)).status,401);
  assert.deepEqual(await sync({event}),{command:null});
  assert.equal((await read(worker)).code,-32001);
  assert.equal((await read()).text,event.text);
  assert.equal((await read({...owner,'oai-authenticated-user-id':'other'})).code,-32001);
  assert.equal((await read({...owner,'oai-authenticated-user-email':'other@example.invalid'})).code,-32001);
  assert.equal((await call('pepper_read',{messageId:randomUUID()})).status,'unavailable');
  assert.equal((await call('pepper_read',{messageId:event.id,chatId:'other'})).code,-32602);
  assert.equal((await post('/bridge/sync',{event:{...event,text:'other'}},worker)).status,400);
  const db = env.DB;
  assert.ok(!JSON.stringify(db.prepare('SELECT * FROM bridge_queue').first()).includes(event.text));
  db.prepare('UPDATE bridge_queue SET seen=0').run();
  assert.equal((await read()).status,'unavailable');
  await sync({event});
  assert.equal((await read()).text,event.text);
  db.prepare('UPDATE bridge_queue SET expires=0').run();
  assert.equal((await read()).status,'unavailable');
  assert.equal((await call('pepper_reply',{messageId:event.id,text:'late'})).status,'unavailable');
  assert.deepEqual(await sync({}),{command:null});
  assert.equal(db.prepare('SELECT incoming FROM bridge_queue').first().incoming,null);
});

test('one immutable reply, exact event only, no notify fallback, retries survive lost acknowledgements',async t=>{
  const {sync,call} = setup(t);
  const event = {id:randomUUID(),text:'question',expiresAt:Date.now()+240000};
  const reply = text=>call('pepper_reply',{messageId:event.id,text});
  await sync({event});
  assert.equal((await reply('✨'.repeat(1500))).code,-32602);
  assert.equal((await reply('hello')).status,'queued');
  assert.equal((await reply('other')).status,'conflict');
  assert.deepEqual(await sync({}),{command:null});
  assert.deepEqual(await sync({event:{...event,id:randomUUID()}}),{command:null});
  const expected = {command:{kind:'reply',id:event.id,text:'hello'}};
  assert.deepEqual(await sync({event}),expected);
  assert.deepEqual(await sync({event}),expected);
  await sync({done:{kind:'reply',id:event.id}});
  assert.deepEqual(await sync({event}),{command:null});
  assert.equal((await reply('hello')).status,'sent');
  const notify = text=>call('pepper_notify',{requestId:'notice.42',text});
  assert.equal((await notify('one')).status,'queued');
  assert.equal((await notify('two')).status,'conflict');
  assert.deepEqual(await sync({}),{command:{kind:'notify',id:'notice.42',text:'one'}});
  await sync({done:{kind:'notify',id:'notice.42'}});
  assert.equal((await notify('one')).status,'sent');
  assert.deepEqual(await sync({}),{command:null});
});
