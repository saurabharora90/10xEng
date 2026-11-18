// One supervised, device-scoped PCM source for an existing authenticated preview.
const {spawn: spawnProcess} = require('node:child_process');
const path = require('node:path');

class AudioBridge {
  constructor(simulator, send, {spawn=spawnProcess, report=console.error, retryMs=5000}={}) {
    this.simulator=simulator; this.send=send; this.spawn=spawn;
    this.report=report; this.retryMs=retryMs; this.stopped=false;
    this.start();
  }
  start() {
    if (this.stopped) return;
    let pending=Buffer.alloc(0), failed=false;
    // No coordinator authorization headers, agent tokens or inherited credential
    // overrides are needed by a helper that only reads its assigned simulator.
    const env=Object.fromEntries(['PATH','HOME','DEVELOPER_DIR'].filter(k=>process.env[k]).map(k=>[k,process.env[k]]));
    const child=this.spawn(path.join(__dirname,'.build/audio-capture'),['--simulator',this.simulator],
      {env,stdio:['ignore','pipe','inherit']});
    this.child=child;
    const invalid=()=>{
      if (failed) return;
      failed=true; this.report('Invalid native audio stream'); child.kill('SIGKILL');
    };
    child.stdout?.on('data', chunk=>{
      if (failed || this.stopped) return;
      if (pending.length+chunk.length>262144) return invalid();
      pending=Buffer.concat([pending,chunk]);
      while (pending.length>=4) {
        const size=pending.readUInt32BE();
        if (size<=14 || size>131072) return invalid();
        if (pending.length<size+4) break;
        const packet=pending.subarray(4,4+size);
        const channels=packet[13], rate=packet.readUInt32BE(9), stamp=packet.readDoubleBE(1);
        const frames=(size-14)/(4*channels);
        if (packet[0]!==4 || !Number.isFinite(stamp) || stamp<0 || stamp>9007199254740 ||
            ![1,2].includes(channels) || rate<8000 || rate>192000 ||
            !Number.isInteger(frames) || frames<1 || frames>8192) return invalid();
        this.send(Buffer.from(packet));
        pending=pending.subarray(4+size);
      }
    });
    child.on('error', ()=>this.report('Native audio helper could not start'));
    child.on('close', ()=>{
      if (this.child===child) this.child=null;
      if (!this.stopped) {
        this.report('Native audio unavailable; retrying capture');
        this.retry=setTimeout(()=>this.start(),this.retryMs);
      }
    });
  }
  stop(immediate=false) {
    this.stopped=true; clearTimeout(this.retry);
    if (this.child) this.child.kill(immediate?'SIGKILL':'SIGTERM');
  }
}
module.exports={AudioBridge};
