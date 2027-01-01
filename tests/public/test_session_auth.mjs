import test from "node:test";
import assert from "node:assert/strict";
import { API, requestJson } from "../../web/js/api.js";
import { eventHub } from "../../web/js/event-hub.js";
import {
  addFileToken, forgetSession, initializeSession, openSessionEvents, parseLaunchFragment, registerJobFileTokens, requestFileToken,
  refreshMediaTokens, renewedMediaUrl, sessionAuthorization, sessionFetch, validSessionToken, verifySession,
} from "../../web/js/session-auth.js";

// Synthetic non-secret token strings; every fetch and EventSource is mocked.
const ADMIN = "A".repeat(43);
const MEDIA = "B".repeat(54);
const EVENTS = "C".repeat(54);
const NEXT_MEDIA = "D".repeat(54);
const NEXT_EVENTS = "E".repeat(54);
const location = { origin: "http://127.0.0.1:8765", href: "http://127.0.0.1:8765/#/", hash: "#/" };
const storage = new Map();
Object.assign(globalThis, {
  location,
  sessionStorage: { getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value), removeItem: key => storage.delete(key) },
  history: { replaceState: (_state, _title, route) => { location.href = location.origin + route; location.hash = new URL(location.href).hash; } },
});
const expires = () => Math.floor(Date.now() / 1000) + 30 * 60;
const tokens = (event = EVENTS) => ({ event_token: event, media_expires_at: expires() });
const jobPayload = (fileToken = MEDIA) => ({ job_dir: "C:\\jobs\\job", files: [{name:"a/b.mp4",access_token:fileToken,access_expires_at:expires()}] });
const response = (payload, status = 200) => ({ ok: status === 200, status, statusText: "", json: async () => payload });

const sources = [];
globalThis.EventSource = class {
  constructor(url) { this.url = url; this.listeners = new Map(); this.closed = false; sources.push(this); }
  addEventListener(type, callback) { const listeners = this.listeners.get(type) || new Set(); listeners.add(callback); this.listeners.set(type, listeners); }
  removeEventListener(type, callback) { this.listeners.get(type)?.delete(callback); }
  close() { this.closed = true; }
  emit(type, event) { for (const fn of this.listeners.get(type) || []) fn(event); }
};

test("invalid or untrusted launch data cannot become Authorization or navigation", () => {
  for (const value of ["", "short", "☃".repeat(50), "A".repeat(42), "A".repeat(129), `${ADMIN}\n`, `Bearer ${ADMIN}`]) {
    assert.equal(validSessionToken(value), false);
  }
  assert.equal(parseLaunchFragment("#/health"), null);
  assert.equal(parseLaunchFragment(`#auth=${ADMIN}&auth=${ADMIN}`).token, "");
  for (const next of ["https://third.example/", "//third.example/", "javascript:alert(1)", "/other#/health", "/#//third.example", "/#/x#auth=secret"]) {
    assert.equal(parseLaunchFragment(`#auth=${ADMIN}&next=${encodeURIComponent(next)}`).cleanRoute, "/#/");
  }
  assert.equal(parseLaunchFragment(`#auth=${ADMIN}&next=${encodeURIComponent("/#/health")}`).cleanRoute, "/#/health");
});

test("launch URL loses bearer before exchange; media and events get separate scoped tokens", async () => {
  forgetSession(); storage.clear();
  location.hash = `#auth=${ADMIN}&next=${encodeURIComponent("/#/health")}`;
  location.href = `${location.origin}/${location.hash}`;
  const requests = [];
  globalThis.fetch = async (url, options) => {
    requests.push([url, options]);
    assert.equal(location.hash, "#/health");
    assert.ok(!location.href.includes(ADMIN));
    return response(url === "/auth/session" ? tokens() : { success: true });
  };
  await initializeSession("en", async () => assert.fail("valid launch should not prompt"));
  assert.equal(requests[0][0], "/auth/session");
  assert.equal(requests[0][1].headers.Authorization, `Bearer ${ADMIN}`);
  assert.ok([...storage.values()].includes(ADMIN));
  assert.ok(![...storage.values()].includes(MEDIA));
  await requestJson("/health", { headers: { "Content-Type": "application/json" } });
  assert.equal(requests[1][1].headers.get("Authorization"), `Bearer ${ADMIN}`);
  assert.equal(requests[1][1].headers.get("Content-Type"), "application/json");
  assert.equal(requests[1][1].redirect, "error");
  await sessionFetch("http://127.0.0.1:8766/else", { headers: { Authorization: `Bearer ${ADMIN}` } });
  assert.equal(requests[2][1].headers.has("Authorization"), false);
  assert.equal(sessionAuthorization("//third.example/path"), "");
  assert.equal(sessionAuthorization("http://127.0.0.1:8765.evil.invalid/"), "");
  const job = jobPayload();
  registerJobFileTokens(job);
  assert.equal("access_token" in job.files[0], false);
  assert.match(API.jobFileUrl("job", "a/b.mp4", true), new RegExp(`media_token=${MEDIA}$`));
  assert.equal(API.jobFileUrl("other-job", "a/b.mp4"), "/jobs/other-job/files/a%2Fb.mp4");
  assert.equal(API.jobFileUrl("job", "other.mp4"), "/jobs/job/files/other.mp4");
  assert.ok(!API.jobLogUrl("job").includes(MEDIA));
  let seen = 0;
  const off = eventHub.subscribe("job", () => seen++);
  const source = sources.at(-1);
  assert.equal(source.url, `/events?media_token=${EVENTS}`);
  source.emit("job", { lastEventId: "17", data: "{}" });
  assert.equal(seen, 1);
  globalThis.fetch = async () => response(tokens(NEXT_EVENTS));
  assert.equal(await refreshMediaTokens(true), true);
  assert.equal(source.closed, true);
  const nextSource = sources.at(-1);
  assert.equal(nextSource.url, `/events?media_token=${NEXT_EVENTS}&last_id=17`);
  nextSource.emit("job", { lastEventId: "18", data: "{}" });
  assert.equal(seen, 2);
  assert.equal(renewedMediaUrl(`/jobs/job/files/a%2Fb.mp4?media_token=${MEDIA}&v=1`), null);
  // Fresh credentials for one exact file can replace that file's URL only.
  globalThis.fetch = async (url, options) => {
    assert.equal(url, "/auth/file?job=job&file=a%2Fb.mp4");
    assert.equal(options.headers.get("Authorization"), `Bearer ${ADMIN}`);
    return response({media_token:NEXT_MEDIA,media_expires_at:expires()+1});
  };
  await requestFileToken("job", "a/b.mp4", {force:true});
  assert.equal(renewedMediaUrl(`/jobs/job/files/a%2Fb.mp4?media_token=${MEDIA}&v=1`), `/jobs/job/files/a%2Fb.mp4?media_token=${NEXT_MEDIA}&v=1`);
  assert.equal(renewedMediaUrl(`/jobs/job/files/other.mp4?media_token=${MEDIA}`), null);
  assert.equal(renewedMediaUrl(`https://third.example/jobs/job/files/a%2Fb.mp4?media_token=${MEDIA}`), null);
  off();
  forgetSession();
});

test("invalid saved bearer prompts once without sending credentials elsewhere", async () => {
  forgetSession(); storage.clear(); location.hash = "#/health"; location.href = location.origin + "/#/health";
  storage.set("videoAutomationSessionToken", ADMIN);
  let prompted = 0;
  globalThis.fetch = async (url, options) => {
    assert.equal(url, "/auth/session");
    assert.equal(options.headers.Authorization, `Bearer ${ADMIN}`);
    return response({}, 401);
  };
  await initializeSession("zh", async (lang, failed) => { assert.equal(lang, "zh"); assert.equal(failed, true); prompted++; });
  assert.equal(prompted, 1);
  assert.equal(storage.size, 0);
  assert.equal(sessionAuthorization("/health"), "");
});

test("malformed or incorrectly scoped media response is refused", async () => {
  globalThis.fetch = async () => response(tokens(ADMIN));
  assert.equal(await verifySession(ADMIN), false);
  globalThis.fetch = async () => response({media_token:MEDIA, media_expires_at:expires()});
  assert.equal(await verifySession(ADMIN), false);
  globalThis.fetch = async () => response({ ...tokens(), media_expires_at: 1 });
  assert.equal(await verifySession(ADMIN), false);
  assert.equal(addFileToken(new URLSearchParams(), "job", "a/b.mp4").toString(), "");
});

test("stale request shows a reconnect prompt instead of reloading an unsaved view", async () => {
  storage.set("videoAutomationSessionToken", ADMIN);
  globalThis.fetch = async () => response(tokens());
  let prompts = 0;
  await initializeSession("en", async (_language, failed, options) => {
    assert.equal(failed, true);
    assert.equal(options.overlay, true);
    prompts++;
  });
  const source = openSessionEvents();
  const current = sources.at(-1);
  globalThis.fetch = async () => response({}, 401);
  await assert.rejects(requestJson("/health", { retries: 0 }), { status: 401 });
  assert.equal(prompts, 1);
  assert.equal(current.closed, true);
  assert.equal(sessionAuthorization("/health"), "");
  assert.equal(storage.size, 0);
  source.close();
});

test("upload XHR sends bearer only as a header and leaves media capability out of its URL", async () => {
  globalThis.fetch = async () => response(tokens());
  assert.equal(await verifySession(ADMIN), true);
  let xhr;
  globalThis.XMLHttpRequest = class {
    constructor() { xhr = this; this.upload = {}; this.headers = {}; this.response = { ok: true }; this.status = 201; }
    open(method, url) { this.method = method; this.url = url; }
    setRequestHeader(name, value) { this.headers[name] = value; }
    send(file) { this.file = file; this.onload(); }
  };
  const file = { name: "synthetic.mp4", type: "video/mp4" };
  assert.deepEqual(await API.uploadRecording(file, null), { ok: true });
  assert.equal(xhr.url, "/recordings/upload?filename=synthetic.mp4");
  assert.equal(xhr.headers.Authorization, `Bearer ${ADMIN}`);
  assert.equal(xhr.headers["Content-Type"], "video/mp4");
  forgetSession();
});

test("a tokenless SSE-created file link obtains only its exact capability then clicks once", async () => {
  forgetSession(); storage.set("videoAutomationSessionToken", ADMIN);
  const handlers = new Map();
  globalThis.document = { addEventListener(type, fn) { handlers.set(type, fn); }, querySelectorAll() { return []; } };
  const requests = [];
  globalThis.fetch = async (url, options) => {
    requests.push([url, options]);
    if (url === "/auth/session") return response(tokens());
    assert.equal(url, "/auth/file?job=synthetic&file=job.log");
    assert.equal(options.headers.get("Authorization"), `Bearer ${ADMIN}`);
    return response({media_token:MEDIA,media_expires_at:expires()});
  };
  await initializeSession("en", () => assert.fail("should not prompt"));
  let href = "/jobs/synthetic/files/job.log?download=1";
  let clicks = 0;
  const link = { isConnected:true, getAttribute:()=>href, setAttribute:(_,v)=>{href=v;}, click(){clicks++;} };
  const event = { target:{closest:()=>link}, preventDefault(){}, stopImmediatePropagation(){} };
  await handlers.get("click")(event);
  assert.equal(href, `/jobs/synthetic/files/job.log?download=1&media_token=${MEDIA}`);
  assert.equal(clicks,1);
  assert.equal(requests.length,2);
  await handlers.get("click")(event);
  assert.equal(clicks,1, "fresh token follows natural browser click, no programmatic re-entry");
  assert.equal(requests.length,2);
  assert.equal(API.jobFileUrl("other", "job.log", true), "/jobs/other/files/job.log?download=1");
  forgetSession(); delete globalThis.document;
});


test("remote unencrypted HTTP never exchanges a bearer or shows token entry", async () => {
  forgetSession();
  const before = {...location};
  try {
    location.origin = "http://remote.example:8765";
    location.hash = `#auth=${ADMIN}&next=${encodeURIComponent("/#/health")}`;
    location.href = location.origin + "/" + location.hash;
    globalThis.fetch = async () => assert.fail("bearer must never be exchanged on insecure origin");
    assert.equal(await verifySession(ADMIN), false);
    let notified = false;
    await initializeSession("en", async (_language, _failed, options) => {
      assert.equal(options.insecure,true);
      notified = true;
    });
    assert.equal(notified,true);
    assert.equal(location.hash,"#/health");
    assert.equal(storage.size,0);
    assert.equal(sessionAuthorization("/health"),"");
  } finally { Object.assign(location,before); }
});

test("rotating a file capability preserves logical media identity, a real version change does not", async () => {
  const {sameMediaResource} = await import("../../web/js/session-auth.js");
  const old = "/jobs/j/files/f.mp4?v=1&media_token=" + MEDIA;
  const next = "/jobs/j/files/f.mp4?v=1&media_token=" + NEXT_MEDIA;
  assert.equal(sameMediaResource(old, next), true);
  assert.equal(sameMediaResource(old, next.replace("v=1", "v=2")), false);
  assert.equal(sameMediaResource(old, next.replace("/jobs/j/", "/jobs/k/")), false);
  assert.equal(sameMediaResource(old, ""), false);
});

test("browser fallback removes one-time code before exchanging it, never stores it", async () => {
  forgetSession();
  storage.clear();
  location.hash = "#launch=" + MEDIA + "&next=" + encodeURIComponent("/#/health");
  location.href = location.origin + "/" + location.hash;
  const requests = [];
  globalThis.fetch = async (url, options) => {
    requests.push([url, options.headers.Authorization]);
    assert.equal(location.hash, "#/health");
    return response(url === "/auth/launch" ? {session_token: ADMIN} : tokens());
  };
  await initializeSession("en", async () => assert.fail("valid code should not prompt"));
  assert.deepEqual(requests, [["/auth/launch", "Launch " + MEDIA], ["/auth/session", "Bearer " + ADMIN]]);
  assert.ok([...storage.values()].includes(ADMIN));
  assert.ok(![...storage.values()].includes(MEDIA));
  forgetSession();
});

test("expired media capability retries exact file once, restores position and resumes; fresh decoder error is not swallowed", async () => {
  forgetSession(); storage.set("videoAutomationSessionToken", ADMIN);
  const callbacks = new Map(); const handlers = new Map();
  globalThis.document = { addEventListener(type, fn) { handlers.set(type, fn); }, querySelectorAll() { return []; } };
  const future = expires() + "_" + NEXT_MEDIA;
  const expired = (Math.floor(Date.now()/1000) - 1) + "_" + MEDIA;
  let requests = 0;
  globalThis.fetch = async (url) => {
    if (url === "/auth/session") return response(tokens());
    assert.equal(url,"/auth/file?job=j&file=f.mp4");
    requests++;
    return response({ media_token: future, media_expires_at: expires() });
  };
  await initializeSession("en", async () => assert.fail("session accepted"));
  let src = "/jobs/j/files/f.mp4?v=1&media_token=" + expired;
  let resumed = 0; let stopped = 0;
  const video = {
    tagName:"VIDEO", currentTime:7, duration:20, paused:false, ended:false, isConnected:true,
    getAttribute: () => src, setAttribute: (_, value) => {src = value; video.currentTime = 0;},
    addEventListener:(name,callback)=>callbacks.set(name,callback),
    play:async()=>{resumed++;}, dispatchEvent:()=>assert.fail("unexpected terminal error"),
  };
  const event = {target:video,stopImmediatePropagation:()=>{stopped++;}};
  await handlers.get("error")(event);
  assert.equal(stopped,1); assert.equal(requests,1); assert.match(src,new RegExp(future));
  callbacks.get("loadedmetadata")();
  assert.equal(video.currentTime,7); assert.equal(resumed,1);
  // No second refresh when the valid token cannot decode the input.
  await handlers.get("error")(event);
  assert.equal(stopped,1); assert.equal(requests,1);
  forgetSession(); delete globalThis.document;
});

test("audition after a long idle refreshes only the selected file before play", async () => {
  const { prepareMediaElement } = await import("../../web/js/session-auth.js");
  forgetSession();
  const expiration = expires();
  const valid = expiration + "_" + NEXT_MEDIA;
  const old = (Math.floor(Date.now()/1000)-1) + "_" + MEDIA;
  globalThis.fetch = async (url) => {
    if (url === "/auth/session") return response(tokens());
    assert.equal(url, "/auth/file?job=j&file=audio.wav");
    return response({ media_token:valid,media_expires_at:expiration });
  };
  assert.equal(await verifySession(ADMIN), true);
  let src = "/jobs/j/files/audio.wav?v=2&media_token="+old;
  const audio = {isConnected:true,getAttribute:()=>src,setAttribute:(_,value)=>{src=value;}};
  assert.equal(await prepareMediaElement(audio),true);
  assert.equal(src,"/jobs/j/files/audio.wav?v=2&media_token="+valid);
  assert.equal(prepareMediaElement(audio),true);
  forgetSession();
});

test("publish list grants only its exact manual package URL before native download", async () => {
  forgetSession();
  globalThis.fetch = async () => response(tokens());
  assert.equal(await verifySession(ADMIN), true);
  const listing = {items:[],file_access:[
    {job:"a",file:"publish_package.json",access_token:MEDIA,access_expires_at:expires()},
    {job:"a",file:"job.json",access_token:NEXT_MEDIA,access_expires_at:expires()},
  ]};
  registerJobFileTokens(listing);
  assert.equal("file_access" in listing,false);
  assert.match(API.jobFileUrl("a","publish_package.json",true),new RegExp(MEDIA+"$"));
  assert.ok(!API.jobFileUrl("a","job.json",true).includes(NEXT_MEDIA));
  assert.ok(!API.jobFileUrl("b","publish_package.json",true).includes(MEDIA));
  forgetSession();
});

test("authenticated server time accepts valid leases even when the client clock runs fast", async () => {
  forgetSession();
  const server = Math.floor(Date.now()/1000)-600;
  const lease = server+180;
  const event = lease+"_"+EVENTS;
  globalThis.fetch = async (url) => url === "/auth/session"
    ? response({event_token:event,media_expires_at:lease,server_time:server})
    : response({media_token:lease+"_"+MEDIA,media_expires_at:lease,server_time:server});
  assert.equal(await verifySession(ADMIN),true);
  const {requestFileToken} = await import("../../web/js/session-auth.js");
  assert.equal((await requestFileToken("skew","a.wav")).token,lease+"_"+MEDIA);
  assert.match(API.jobFileUrl("skew","a.wav"),new RegExp(lease+"_"+MEDIA));
  forgetSession();
});

test("slow client uses authenticated server time for expired capability renewal", async () => {
  forgetSession(); storage.set("videoAutomationSessionToken",ADMIN);
  const handlers = new Map();
  globalThis.document = {addEventListener:(name,fn)=>handlers.set(name,fn),querySelectorAll:()=>[]};
  const server = Math.floor(Date.now()/1000)+300;
  const fresh = (server+1800)+"_"+NEXT_MEDIA;
  const expired = (server-1)+"_"+MEDIA;
  globalThis.fetch = async (url) => url === "/auth/session"
    ? response({event_token:(server+1800)+"_"+EVENTS,media_expires_at:server+1800,server_time:server})
    : response({media_token:fresh,media_expires_at:server+1800,server_time:server});
  await initializeSession("en",async()=>assert.fail("verified session required"));
  let src = "/jobs/skew/files/a.mp4?media_token="+expired;
  let intercepted=0;
  const target={tagName:"VIDEO",isConnected:true,currentTime:3,duration:9,paused:true,
    getAttribute:()=>src,setAttribute:(_,v)=>{src=v;},addEventListener(){},dispatchEvent(){assert.fail("renewal failed")}};
  await handlers.get("error")({target,stopImmediatePropagation:()=>intercepted++});
  assert.equal(intercepted,1);
  assert.match(src,new RegExp(fresh));
  forgetSession();delete globalThis.document;
});

test("audio renewal waits for new metadata, a superseding request cancels prior wait", async () => {
  const {prepareMediaElement} = await import("../../web/js/session-auth.js");
  forgetSession();
  const expiration=expires();
  globalThis.fetch=async url=>url==="/auth/session"?response(tokens()):response({media_token:expiration+"_"+NEXT_MEDIA,media_expires_at:expiration});
  assert.equal(await verifySession(ADMIN),true);
  class Audio extends EventTarget {
    tagName="AUDIO";isConnected=true;readyState=0;networkState=2;
    src="/jobs/j/files/a.wav?media_token="+(Math.floor(Date.now()/1000)-1)+"_"+MEDIA;
    getAttribute(){return this.src;}
    setAttribute(_,v){this.src=v;this.readyState=0;}
    load(){this.networkState=2;}
  }
  const audio=new Audio(), cancel=new AbortController();
  const first=Promise.resolve(prepareMediaElement(audio,{signal:cancel.signal}));
  await new Promise(resolve=>setTimeout(resolve,0));
  assert.match(audio.src,new RegExp(NEXT_MEDIA));
  cancel.abort();
  assert.equal(await first,false);
  let complete=false;
  const second=Promise.resolve(prepareMediaElement(audio)).then(ok=>{complete=true;return ok;});
  await new Promise(resolve=>setTimeout(resolve,0));
  assert.equal(complete,false);
  audio.readyState=1;audio.dispatchEvent(new Event("loadedmetadata"));
  assert.equal(await second,true);
  forgetSession();
});

test("rendered page with forty download links receives all exact-file capabilities", async () => {
  const {refreshVisibleFiles} = await import("../../web/js/session-auth.js");
  forgetSession();
  const count=40;
  const anchors=Array.from({length:count},(_,i)=>({
    tagName:"A",href:"/jobs/j/files/f"+i+".txt",getAttribute(){return this.href;},setAttribute(_,v){this.href=v;},isConnected:true
  }));
  globalThis.document={querySelectorAll:()=>anchors};
  let requests=0;
  globalThis.fetch=async url=>{
    if(url==="/auth/session")return response(tokens());
    assert.match(url,/^\/auth\/file\?job=j&file=f\d+\.txt$/);
    requests++;
    return response({media_token:MEDIA,media_expires_at:expires()});
  };
  assert.equal(await verifySession(ADMIN),true);
  await refreshVisibleFiles();
  assert.equal(requests,count);
  assert.ok(anchors.every(a=>a.href.includes("media_token=")));
  delete globalThis.document;forgetSession();
});

test("delayed authenticated file response cannot move lease clock backward", async () => {
  forgetSession();
  const {requestFileToken,addFileToken}=await import("../../web/js/session-auth.js");
  const now = Math.floor(Date.now()/1000);
  let releaseOld;
  globalThis.fetch = async url => {
    if (url==="/auth/session") return response({event_token:EVENTS,media_expires_at:now+1800,server_time:now});
    if (url.includes("original")) return response({media_token:MEDIA,media_expires_at:now+5,server_time:now});
    if (url.includes("late")) return new Promise(resolve => {releaseOld=()=>resolve(response({media_token:MEDIA,media_expires_at:now+5,server_time:now}));});
    return response({media_token:NEXT_MEDIA,media_expires_at:now+1800,server_time:now+10});
  };
  assert.equal(await verifySession(ADMIN),true);
  await requestFileToken("j","original.mp4");
  const delayed=requestFileToken("j","late.mp4");
  await new Promise(resolve=>setTimeout(resolve,0));
  await requestFileToken("j","new.mp4");
  releaseOld();await delayed;
  assert.equal(addFileToken(new URLSearchParams(),"j","original.mp4").has("media_token"),false);
  assert.equal(addFileToken(new URLSearchParams(),"j","late.mp4").has("media_token"),false);
  forgetSession();
});

test("starting newer video preview cancels pending audition metadata wait", async () => {
  forgetSession();
  globalThis.fetch=async()=>response(tokens());
  assert.equal(await verifySession(ADMIN),true);
  globalThis.localStorage={getItem:()=>"en"};
  const {bindCutAudition}=await import("../../web/js/cut-audition.js");
  class Audio extends EventTarget {
    tagName="AUDIO";readyState=0;networkState=2;isConnected=true;paused=true;duration=9;
    dataset={};playCount=0;
    src="/jobs/j/files/a.wav?media_token="+expires()+"_"+MEDIA;
    getAttribute(){return this.src;} setAttribute(_,v){this.src=v;} removeAttribute(){this.src="";}
    pause(){this.paused=true;} play(){this.playCount++;return Promise.resolve();} load(){}
  }
  const audio=new Audio();
  const preview={pauseCount:0,matches:()=>true,pause(){this.pauseCount++;}};
  const button={disabled:false,dataset:{cutAuditionSide:"right",cutAuditionTime:"2"},closest(selector){return selector.startsWith("button")?this:null;}};
  const listeners=new Map();
  const root={
    contains:()=>true,
    querySelector(selector){if(selector.startsWith("audio"))return audio;if(selector.includes("video"))return preview;return null;},
    addEventListener(name,fn){listeners.set(name,fn);}
  };
  const cleanup=bindCutAudition(root);
  listeners.get("click")({target:button});
  await new Promise(resolve=>setTimeout(resolve,0));
  listeners.get("play")({target:preview});
  audio.readyState=1;audio.dispatchEvent(new Event("loadedmetadata"));
  await new Promise(resolve=>setTimeout(resolve,0));
  assert.equal(audio.playCount,0);
  assert.equal(preview.pauseCount,0);
  cleanup();forgetSession();
});
