// Bridge the pinned serve-sim native framebuffer/HID API to our outbound relay.
const {SimCapture, SimHID} = require('./node_modules/serve-sim/dist/native/serve-sim-native.node');
const WebSocket = require('./node_modules/ws');
const {AudioBridge} = require('./audio.cjs');
let audio=null;
const capture = new SimCapture(process.argv[2], 4000000);
const hid = new SimHID(process.argv[2]);
const socket = new WebSocket(process.env.MOBILE_DEV_STREAM_URL, {
  headers: JSON.parse(process.env.MOBILE_DEV_STREAM_HEADERS),
  perMessageDeflate: false,
  maxPayload: 8192,
});
// Binary messages: uint8 tag (1=avcC, 2=keyframe, 3=delta), float64BE emission
// time in milliseconds, then AVCC bytes. Tag 4 carries self-describing PCM
// from the device-scoped helper. Slow consumers reconnect at a keyframe.
function send(data) {
  if (socket.readyState !== WebSocket.OPEN) return;
  if (socket.bufferedAmount > 2000000) return socket.close(1013, 'Slow relay');
  socket.send(data);
}
function packet(tag, data) {
  const header = Buffer.alloc(9);
  header[0] = tag;
  header.writeDoubleBE(Date.now(), 1);
  send(Buffer.concat([header, Buffer.from(data)]));
}
function fatal(error) { console.error(error); process.exit(1); }
let finger = null;
let subscription = null;
let readyResolve;
const ready = new Promise(resolve => { readyResolve = resolve; });
async function subscribe() {
  if (subscription) await subscription();
  subscription = await capture.subscribe(1, async (data, _width, _height, flags) => {
    // 0.1.46 returns a length-prefixed AVCCEnvelope, not bare NAL bytes.
    const envelope = Buffer.from(data);
    if (envelope.length < 6 || envelope.readUInt32BE(0) !== envelope.length-4) {
      fatal(new Error('Invalid native AVCC envelope'));
    }
    packet(flags & 1 ? 1 : flags & 2 ? 2 : 3, envelope.subarray(5));
  });
}
async function release() {
  if (finger) await hid.touch('end', finger.x, finger.y, 1, 1, 0);
  finger = null;
}
async function action(body) {
  if (body.kind === 'keyframe') {
    await subscribe();
  } else if (body.kind === 'touch') {
    if (body.phase === 'begin') await release();
    if (body.phase !== 'begin' && !finger) return;
    await hid.touch(body.phase, body.x, body.y, 1, 1, 0);
    finger = body.phase === 'end' ? null : {x: body.x, y: body.y};
  } else if (body.kind === 'home') {
    await release();
    await hid.button('home');
  } else if (body.kind === 'key') {
    if (body.shift) await hid.key('down', 225);
    try {
      await hid.key('down', body.key);
      await hid.key('up', body.key);
    } finally { if (body.shift) await hid.key('up', 225); }
  } else if (body.kind === 'release') {
    await release();
  }
  socket.send(JSON.stringify({id: body.id, ok: true}));
}
let inputs = ready;
let pending = 0;
socket.on('message', raw => {
  if (++pending > 64) return socket.close(1013, 'Input backlog');
  inputs = inputs.then(() => action(JSON.parse(raw.toString()))).finally(() => pending--);
  inputs.catch(fatal);
});
socket.on('open', async () => {
  try {
    await capture.start();
    await subscribe();
    audio = new AudioBridge(process.argv[2], send);
    readyResolve();
    console.log('Native H.264 stream connected');
  } catch (error) { fatal(error); }
});
socket.on('error', fatal);
socket.on('close', async () => {
  audio?.stop();
  try { await release(); await capture.stop(); } finally { process.exit(0); }
});
process.on('exit', () => audio?.stop(true));
process.on('SIGTERM', () => socket.close());
process.on('SIGINT', () => socket.close());
