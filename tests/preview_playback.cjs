// Execute the production preview class. Mock only browser/transport dependencies.
const assert=require('node:assert/strict'), fs=require('node:fs'), vm=require('node:vm'), path=require('node:path');
let now=1000, number=0; const timers=new Map(), sockets=[], decoders=[], contexts=[], intervals=[];
const timeout=(fn,delay)=>{const id=++number; timers.set(id,{fn,delay}); return id;};
class Socket {
  static OPEN=1;
  constructor(){ this.readyState=1; this.bufferedAmount=0; sockets.push(this); }
  send(){}
  close(){if(this.readyState===3)return; this.readyState=3; this.onclose?.();}
}
class Decoder {
  constructor(callbacks){this.callbacks=callbacks;this.state='unconfigured';this.decodeQueueSize=0;decoders.push(this);}
  configure(){this.state='configured';}
  decode(chunk){
    const frame={timestamp:chunk.timestamp,displayWidth:100,displayHeight:200,closed:0,close(){this.closed++;}};
    this.frame=frame; this.callbacks.output(frame);
  }
  close(){this.state='closed';}
}
class Context {
  constructor(){this.state='suspended';this.currentTime=10;this.destination={};this.nodes=[];contexts.push(this);}
  async resume(){this.state='running';}
  async close(){this.state='closed';}
  createBuffer(channels,frames,rate){const data=Array.from({length:channels},()=>new Float32Array(frames));return{data,rate,getChannelData:c=>data[c]};}
  createBufferSource(){const node={connect(){},disconnect(){this.disconnected=true;},start(time){this.when=time;},stop(){this.stopped=true;}};this.nodes.push(node);return node;}
}
const window={AudioContext:Context,VideoDecoder:Decoder,addEventListener(){},removeEventListener(){}};
const document={hidden:false,addEventListener(){},removeEventListener(){}};
const sandbox={window,document,VideoDecoder:Decoder,EncodedVideoChunk:class{constructor(o){Object.assign(this,o);}},WebSocket:Socket,
  location:{protocol:'http:',host:'testserver'},performance:{now:()=>now},
  setInterval:fn=>{intervals.push(fn);return 1;},clearInterval(){},setTimeout:timeout,clearTimeout:id=>timers.delete(id),console};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(path.join(__dirname,'../mobile_dev/static/live.js'),'utf8'),sandbox);
const title={},description={},overlay={hidden:true,querySelector:tag=>tag==='strong'?title:description};
const stage={dataset:{},querySelector:selector=>selector==='.preview-status'?overlay:null};
const canvas={parentElement:stage,hidden:true,width:100,height:200,getContext:()=>({drawImage(){canvas.drawn=(canvas.drawn||0)+1;}})};
sandbox.canvas=canvas;sandbox.note={};sandbox.button={firstElementChild:{},setAttribute(key,value){this[key]=value;}};sandbox.audioNote={};const connections=[];sandbox.onConnectionChange=()=>connections.push(sandbox.preview.connected);
vm.runInContext("preview=new SimulatorPreview('session',canvas,note,button,audioNote,onConnectionChange)",sandbox);
const preview=sandbox.preview;
function packet(tag,stamp,{channels=2,rate=48000,sample=.25}={}) {
  const buffer=new ArrayBuffer(tag===4?14+8:13), view=new DataView(buffer);
  view.setUint8(0,tag);view.setFloat64(1,stamp);
  if(tag===4){view.setUint32(9,rate);view.setUint8(13,channels);view.setFloat32(14,sample,true);view.setFloat32(18,-sample,true);}
  else {new Uint8Array(buffer).set([1,100,0,31],9);}
  return buffer;
}
const deliver=(tag,stamp,options)=>sockets.at(-1).onmessage({data:packet(tag,stamp,options)});
(async()=>{
  assert.equal(preview.connected,false);
  assert.equal(preview.previewState,'connecting');
  sockets[0].onmessage({data:JSON.stringify({preview_state:'queued'})});
  assert.equal(preview.previewState,'queued');assert.equal(overlay.hidden,false);
  preview.controller=true;assert.equal(preview.send({kind:'home'}),false,'No blind input while queued');
  sockets[0].onmessage({data:JSON.stringify({preview_state:'starting'})});
  assert.equal(preview.previewState,'starting');
  preview.controller=false;
  deliver(4,20000);assert.equal(contexts.length,0,'Muted preview must not create an audio context');
  await preview.toggleAudio();
  deliver(4,20000);const audio=contexts[0].nodes[0];
  assert.ok(Math.abs(audio.when-10.120)<.001);
  assert.equal(audio.buffer.data[0][0],.25);assert.equal(audio.buffer.data[1][0],-.25);
  deliver(1,20000);deliver(2,20000);
  const frame=decoders[0].frame;
  const render=[...timers.values()].find(t=>Math.abs(t.delay-120)<1);
  assert.ok(render,'Video must share the audio presentation deadline');
  render.fn();assert.equal(frame.closed,1);assert.equal(canvas.drawn,1);assert.equal(preview.connected,true);assert.deepEqual(connections,[true]);
  assert.equal(preview.previewState,'live');assert.equal(overlay.hidden,true);
  // Remove the already-fired fake timer just as the real event loop does.
  for(const [id,t] of timers)if(t===render)timers.delete(id);
  // A static framebuffer is healthy while relay heartbeats keep arriving.
  now+=7000;
  sockets[0].onmessage({data:JSON.stringify({heartbeat:true})});
  intervals[0]();
  assert.equal(sockets[0].readyState,Socket.OPEN,'An unchanged screen must not reconnect');
  // A throttled paint loop drops decoded frames without restarting the transport.
  for(let index=0;index<20;index++)deliver(2,20000);
  assert.equal(sockets[0].readyState,Socket.OPEN,'Delayed painting must not reconnect');
  assert.equal(preview.videoTimers.size,16,'Decoded frame buffering stays bounded');
  await preview.toggleAudio();assert.ok(audio.stopped && audio.disconnected);
  await preview.toggleAudio();deliver(4,20000,{sample:NaN});
  assert.equal(contexts[0].nodes.at(-1).buffer.data[0][0],0);
  const pending=contexts[0].nodes.at(-1);
  sockets[0].close();assert.equal(preview.connected,false);assert.deepEqual(connections,[true,false]);assert.ok(pending.stopped);assert.equal(preview.audioNodes.size,0);
  assert.equal(preview.videoTimers.size,0);
  assert.equal(preview.previewState,'reconnecting');assert.equal(canvas.hidden,false,'Keep the last frame');
  assert.equal(canvas.drawn,1);assert.equal(overlay.hidden,false);
  // New connection must have no prior media clock or queued sound.
  [...timers.values()].find(t=>t.delay===1000).fn();
  assert.equal(preview.previewState,'reconnecting','Reconnect does not reset to queued');
  sockets.at(-1).onmessage({data:JSON.stringify({preview_state:'reconnecting'})});
  assert.equal(preview.previewState,'reconnecting');
  sockets.at(-1).onmessage({data:JSON.stringify({preview_state:'queued'})});
  assert.equal(preview.previewState,'queued','An explicit new start can queue again');
  sockets.at(-1).onmessage({data:JSON.stringify({preview_state:'starting'})});
  assert.equal(preview.previewState,'starting');
  deliver(1,90000);deliver(2,90000);
  const renderID=[...preview.videoTimers.keys()][0];timers.get(renderID).fn();timers.delete(renderID);
  assert.equal(preview.previewState,'live');assert.equal(overlay.hidden,true);
  now+=10000; deliver(4,90000);
  assert.ok(Math.abs(contexts[0].nodes.at(-1).when-10.120)<.001);
  deliver(4,90001,{channels:0});assert.equal(sockets.at(-1).readyState,3);
  // Hidden tabs pause after a grace period and reconnect only when visible.
  document.hidden=true;preview.visibility();
  const idleTimer=timers.get(preview.idleTimer);assert.equal(idleTimer.delay,30000);
  idleTimer.fn();assert.equal(preview.idle,true);assert.equal(preview.previewState,'idle');
  const beforeVisible=sockets.length;
  preview.connect();assert.equal(sockets.length,beforeVisible);
  document.hidden=false;preview.visibility();
  assert.equal(preview.idle,false);assert.equal(sockets.length,beforeVisible+1);
  assert.equal(preview.previewState,'reconnecting');
  preview.stop();assert.equal(contexts[0].state,'closed');
  // Silent transport recovers before the first frame as well as after streaming starts.
  for (const rendered of [false,true]) {
    vm.runInContext("probe=new SimulatorPreview('session',canvas,note,button,audioNote,onConnectionChange)",sandbox);
    if (rendered) sandbox.probe.lastFrame=now;
    now+=11000;
    intervals.at(-1)();
    assert.equal(sockets.at(-1).readyState,3);
    sandbox.probe.stop();
  }
  vm.runInContext("probe=new SimulatorPreview('session',canvas,note,button,audioNote,()=>terminalChanges++)",Object.assign(sandbox,{terminalChanges:0}));
  sockets.at(-1).onmessage({data:JSON.stringify({preview_unavailable:true,preview_status:'Saved app unavailable'})});
  assert.equal(sandbox.probe.connected,false);
  assert.equal(sandbox.probe.stopped,true);
  assert.equal(sandbox.probe.previewState,'unavailable');
  assert.equal(sandbox.terminalChanges,1,'A failed initial connection notifies the retry controls');
  sandbox.probe.stop();
  console.log('Muted start, PCM channels, finite samples, shared presentation timing, mute/reconnect/stop cleanup passed.');
})().catch(error=>{console.error(error);process.exitCode=1;});
