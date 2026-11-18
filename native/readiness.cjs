// Run under the managed LaunchAgent identity. Verify observable effects, not successful calls.
const fs = require('node:fs');
const {SimCapture, SimHID} = require('./node_modules/serve-sim/dist/native/serve-sim-native.node');
const {AudioBridge} = require('./audio.cjs');
const [simulator, stateFile, reportFile] = process.argv.slice(2);
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const report = {video: false, touch: false, keyboard: false, audio: false};
const capture = new SimCapture(simulator);
const hid = new SimHID(simulator);
let unsubscribe, audio;
async function until(check, description, milliseconds=30000) {
  const end = Date.now() + milliseconds;
  while (Date.now() < end) {
    if (check()) return;
    await sleep(100);
  }
  throw new Error(description);
}
function state() {
  try { return JSON.parse(fs.readFileSync(stateFile, 'utf8')); }
  catch { return {}; }
}
async function tap(x, y) {
  await hid.touch('begin', x, y, 1, 1, 0);
  await sleep(100);
  await hid.touch('end', x, y, 1, 1, 0);
}
async function main() {
  await capture.start();
  unsubscribe = await capture.subscribe(1, (data, width, height, flags) => {
    if (width > 0 && height > 0 && data.length > 8 && (flags & 2)) report.video = true;
  });
  await until(() => report.video, 'Simulator video produced no encoded keyframe');
  // SimHID initializes asynchronously in the pinned native addon.
  await sleep(2000);
  await tap(0.5, 0.35);
  await until(() => state().taps > 0, 'Simulator touch did not reach the readiness app');
  report.touch = true;
  await tap(0.5, 0.55);
  await sleep(500);
  await hid.key('down', 4); // USB HID usage for the A key.
  await hid.key('up', 4);
  await until(() => state().text === 'a',
    'Simulator keyboard failed; on Xcode 27 approve Accessibility and keep the readiness Device Hub window focused');
  report.keyboard = true;
  audio = new AudioBridge(simulator, packet => {
    if (packet.length <= 14 || packet[0] !== 4) return;
    for (let offset=14; offset+4<=packet.length; offset+=4) {
      const value=packet.readFloatLE(offset);
      if (Number.isFinite(value) && Math.abs(value)>0.01) { report.audio=true; break; }
    }
  });
  await until(() => report.audio,
    'No audible simulator samples; approve System Audio Recording for the managed worker', 300000);
}
main().then(() => {
  fs.writeFileSync(reportFile, JSON.stringify({...report, ok: true}), {mode: 0o600});
}).catch(error => {
  fs.writeFileSync(reportFile, JSON.stringify({...report, ok: false, error: error.message}), {mode: 0o600});
  process.exitCode=1;
}).finally(async () => {
  audio?.stop(true);
  if (unsubscribe) await unsubscribe();
  await capture.stop();
  process.exit(process.exitCode || 0);
});
