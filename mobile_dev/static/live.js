/* Native video/PCM over one authenticated same-origin WebSocket. */
class SimulatorPreview {
  constructor(session, canvas, note, audioButton, audioNote, onConnectionChange) {
    this.canvas = canvas;
    this.onConnectionChange = onConnectionChange;
    this.connected = false;
    this.note = note;
    this.session = session;
    this.stopped = false;
    this.controller = false;
    this.sequence = 0;
    this.pending = new Map();
    this.idle = false;
    this.visibility = () => {
      clearTimeout(this.idleTimer);
      if (document.hidden) {
        this.idleTimer = setTimeout(() => {
          if (this.stopped || !document.hidden) return;
          this.idle = true;
          clearTimeout(this.retry);
          this.socket?.close();
          this.setPreviewState('idle');
        }, 30000);
      } else if (this.idle && !this.stopped) {
        this.idle = false;
        this.connect();
      }
    };
    document.addEventListener('visibilitychange', this.visibility);
    this.frames = 0;
    this.lastFrame = 0;
    this.fps = 0;
    this.rtt = null;
    this.hasRenderedFrame = false;
    this.statusOverlay = canvas.parentElement?.querySelector('.preview-status');
    this.audioButton=audioButton; this.audioNote=audioNote;
    this.lastAudio=0;
    this.audioOn=false; this.audioNodes=new Set(); this.videoTimers=new Map();
    if (audioButton) {
      audioButton.disabled=!(window.AudioContext || window.webkitAudioContext);
      audioButton.onclick=()=>this.toggleAudio();
    }
    this.connect();
    this.visibility();
    this.stats = setInterval(() => {
      this.fps = this.frames;
      this.frames = 0;
      if (this.audioOn && this.audioNote && this.socket?.readyState===WebSocket.OPEN &&
          (!this.lastAudio || performance.now()-this.lastAudio>2000)) {
        this.audioStatus('Waiting for simulator audio…');
      }
      if (this.connected) {
        if (performance.now()-this.lastMessage > 5000) {
          this.setPreviewState('reconnecting');
          this.setConnected(false);
        } else {
          this.note.textContent = `Live H.264 · ${this.fps} fps${this.rtt === null ? '' : ` · input ${this.rtt} ms`}${this.controller ? '' : ' · view only'}`;
        }
      }
      if (!this.stopped && performance.now()-this.lastMessage > 10000) this.socket?.close();
    }, 1000);
    let pointer = null;
    let lastMove = 0;
    const touchDot = canvas.parentElement?.querySelector('.preview-touch-dot');
    const showTouch = position => {
      if (!touchDot) return;
      touchDot.style.left = `${canvas.offsetLeft+canvas.clientLeft+position.x*canvas.clientWidth}px`;
      touchDot.style.top = `${canvas.offsetTop+canvas.clientTop+position.y*canvas.clientHeight}px`;
      touchDot.classList.add('active');
    };
    this.clearTouch = () => {
      const captured = pointer;
      pointer = null;
      touchDot?.classList.remove('active');
      if (captured !== null && canvas.hasPointerCapture(captured)) canvas.releasePointerCapture(captured);
    };
    const point = event => {
      const r = canvas.getBoundingClientRect();
      // The canvas border is excluded so normalized coordinates match the framebuffer.
      return {x: Math.max(0, Math.min(1, (event.clientX-r.left-canvas.clientLeft)/canvas.clientWidth)),
        y: Math.max(0, Math.min(1, (event.clientY-r.top-canvas.clientTop)/canvas.clientHeight))};
    };
    canvas.onpointerdown = event => {
      if (!this.controller || pointer !== null) return;
      event.preventDefault(); canvas.focus(); pointer = event.pointerId;
      canvas.setPointerCapture(pointer);
      const position = point(event);
      if (this.send({kind:'touch',phase:'begin',...position})) showTouch(position);
      else this.clearTouch();
    };
    canvas.onpointermove = event => {
      if (event.pointerId !== pointer) return;
      const position = point(event);
      showTouch(position);
      if (performance.now()-lastMove < 16) return;
      lastMove = performance.now();
      this.send({kind:'touch',phase:'move',...position});
    };
    canvas.onpointerup = event => {
      if (event.pointerId !== pointer) return;
      const position = point(event);
      showTouch(position);
      this.send({kind:'touch',phase:'end',...position});
      this.clearTouch();
    };
    canvas.onpointercancel = canvas.onlostpointercapture = () => {
      if (pointer !== null) this.send({kind:'release'});
      this.clearTouch();
    };
    canvas.onkeydown = event => {
      const key = {Enter:40,Backspace:42,Escape:41,Tab:43, ' ':44}[event.key] ||
        (/^[a-z]$/i.test(event.key) ? event.key.toLowerCase().charCodeAt(0)-93 :
          /^[1-9]$/.test(event.key) ? Number(event.key)+29 : event.key === '0' ? 39 : 0);
      if (key && !event.ctrlKey && !event.metaKey && !event.altKey) {
        event.preventDefault(); this.send({kind:'key',key,shift:event.shiftKey});
      }
    };
    this.blur = () => { this.send({kind:'release'}); this.clearTouch(); };
    window.addEventListener('blur', this.blur);
  }
  setConnected(connected) {
    if (this.connected===connected) return;
    this.connected=connected;
    this.onConnectionChange();
  }
  setPreviewState(state, detail) {
    if (state === this.previewState && state !== 'unavailable') return;
    if (state !== 'live' && this.previewState === 'live') {
      this.send({kind:'release'});
      this.clearTouch?.();
    }
    const labels = {
      connecting: ['Connecting to simulator', 'Establishing the preview connection.'],
      queued: ['Queued for simulator', 'Waiting for the owning Mac to become available.'],
      starting: ['Starting simulator', 'Opening your saved app on the owning Mac.'],
      reconnecting: ['Connection lost', this.hasRenderedFrame ? 'Reconnecting… Your last frame is preserved.' : 'Retrying the preview connection…'],
      idle: ['Preview paused', 'Return to this tab to reconnect.'],
      unavailable: ['Preview unavailable', detail || 'The simulator preview could not be opened.'],
    };
    this.previewState = state;
    if (this.canvas.parentElement) this.canvas.parentElement.dataset.previewState = state;
    if (this.statusOverlay) {
      this.statusOverlay.hidden = !labels[state];
      if (labels[state]) {
        const title = this.statusOverlay.querySelector('strong');
        const description = this.statusOverlay.querySelector('p');
        if (title.textContent !== labels[state][0]) title.textContent = labels[state][0];
        if (description.textContent !== labels[state][1]) description.textContent = labels[state][1];
      }
    }
    if (labels[state]) this.note.textContent = labels[state].join(' · ');
    else if (state === 'live') this.note.textContent = 'Live simulator';
  }
  async toggleAudio() {
    if (this.stopped || this.idle) return;
    if (this.audioOn) {
      this.audioOn=false; this.clearAudio();
    } else {
      try {
        if (!this.audioContext) {
          const Context=window.AudioContext || window.webkitAudioContext;
          this.audioContext=new Context({latencyHint:'interactive'});
        }
        await this.audioContext.resume();
        if (this.stopped) return;
        this.audioOn=this.audioContext.state==='running';
      } catch {
        this.audioOn=false;
        this.audioStatus('Audio unavailable in this browser.');
        return;
      }
    }
    if (this.audioButton) {
      this.audioButton.title=this.audioOn?'Mute audio':'Enable audio';
      this.audioButton.setAttribute('aria-pressed',String(this.audioOn));
      this.audioButton.firstElementChild.textContent=this.audioOn?'🔊':'🔇';
    }
    this.audioStatus(this.audioOn?'Waiting for simulator audio…':'Audio muted');
  }
  audioStatus(status) {
    if (this.audioNote) this.audioNote.textContent=this.audioOn?'Audio on':'Audio off';
    if (this.audioButton) this.audioButton.title=`${this.audioOn?'Mute audio':'Enable audio'} · ${status}`;
  }
  clearAudio() {
    for (const node of this.audioNodes) {
      node.onended=null;
      try { node.stop(); } catch {}
      node.disconnect();
    }
    this.audioNodes.clear();
  }
  clearMedia() {
    this.clearAudio();
    for (const [timer,frame] of this.videoTimers) { clearTimeout(timer); frame.close(); }
    this.videoTimers.clear();
  }
  mediaTime(remote) {
    if (!Number.isFinite(remote) || remote<0 || remote>9007199254740) throw new Error('Invalid media time');
    const now=performance.now();
    let target=this.clock ? this.clock.local+remote-this.clock.remote : NaN;
    // Both tracks share a small jitter buffer. Clock jumps and stalled delivery
    // reset it; no delayed sound or old frames are replayed after reconnection.
    if (!Number.isFinite(target) || target<now-150 || target>now+400) {
      this.clearMedia();
      this.clock={remote,local:now+120}; target=now+120;
    }
    return target;
  }
  playAudio(bytes, remote) {
    const view=new DataView(bytes.buffer,bytes.byteOffset,bytes.byteLength);
    if (bytes.length<=14 || bytes.length>131072) throw new Error('Invalid PCM packet');
    const rate=view.getUint32(9), channels=bytes[13], frames=(bytes.length-14)/(4*channels);
    if (![1,2].includes(channels) || rate<8000 || rate>192000 ||
        !Number.isInteger(frames) || frames<1 || frames>8192) throw new Error('Invalid PCM format');
    const target=this.mediaTime(remote), context=this.audioContext;
    if (!this.audioOn || !context || context.state!=='running') return;
    if (target<performance.now()-80) return;
    if (this.audioNodes.size>=64) { this.clearAudio(); return; }
    const buffer=context.createBuffer(channels,frames,rate);
    for (let channel=0;channel<channels;channel++) {
      const data=buffer.getChannelData(channel);
      for (let frame=0;frame<frames;frame++) {
        const sample=view.getFloat32(14+4*(frame*channels+channel),true);
        data[frame]=Number.isFinite(sample)?Math.max(-1,Math.min(1,sample)):0;
      }
    }
    const node=context.createBufferSource();
    node.buffer=buffer; node.connect(context.destination);
    this.audioNodes.add(node);
    node.onended=()=>{ this.audioNodes.delete(node); node.disconnect(); };
    node.start(context.currentTime+Math.max(.005,(target-performance.now())/1000));
    this.lastAudio=performance.now();
    this.audioStatus('Live audio');
  }
  renderFrame(frame, decoder) {
    if (this.stopped || this.decoder!==decoder) { frame.close(); return; }
    const target=this.mediaTime(frame.timestamp/1000);
    // Decoded frames can be skipped safely when browser painting falls behind.
    if (this.videoTimers.size>=16) { frame.close(); return; }
    const timer=setTimeout(()=>{
      this.videoTimers.delete(timer);
      try {
        if (this.stopped || this.decoder!==decoder) return;
        if (this.canvas.width!==frame.displayWidth || this.canvas.height!==frame.displayHeight) {
          this.canvas.width=frame.displayWidth; this.canvas.height=frame.displayHeight;
        }
        this.canvas.getContext('2d').drawImage(frame,0,0);
        this.canvas.hidden=false; this.frames++; this.lastFrame=performance.now();
        this.hasRenderedFrame=true;
        this.receivedFrameOnConnection=true;
        this.setPreviewState('live');
        this.setConnected(true);
      } finally { frame.close(); }
    },Math.max(0,target-performance.now()));
    this.videoTimers.set(timer,frame);
  }
  send(action) {
    if (!this.controller || this.socket?.readyState !== WebSocket.OPEN) return false;
    if (action.kind !== 'release' && this.previewState !== 'live') return false;
    if (this.socket.bufferedAmount > 64000) { this.socket.close(); return false; }
    const id = ++this.sequence;
    if (this.pending.size > 100) this.pending.clear();
    this.pending.set(id, performance.now());
    this.socket.send(JSON.stringify({...action,id}));
    return true;
  }
  connect() {
    if (this.stopped || this.idle) return;
    if (!('VideoDecoder' in window)) {
      this.setPreviewState('unavailable', 'Live video needs a browser with WebCodecs support (current Chrome or Safari).');
      return;
    }
    this.setPreviewState(this.hasConnectedBefore ? 'reconnecting' : 'connecting');
    this.hasConnectedBefore=true;
    this.receivedFrameOnConnection=false;
    this.controller = false;
    this.lastFrame = 0;
    this.pending.clear();
    this.clearMedia(); this.clock=null; this.lastAudio=0;
    let configured = false, keyframe = false;
    const decoder = new VideoDecoder({
      output: frame => this.renderFrame(frame,decoder),
      error: () => socket.close(),
    });
    this.decoder = decoder;
    const socket = new WebSocket(`${location.protocol==='https:'?'wss:':'ws:'}//${location.host}/api/sessions/${this.session}/live`);
    this.socket = socket; socket.binaryType='arraybuffer';
    this.lastMessage=performance.now();
    socket.onmessage = event => {
      if (this.socket !== socket || this.stopped) return;
      this.lastMessage=performance.now();
      if (this.receivedFrameOnConnection && this.previewState === 'reconnecting') {
        this.setPreviewState('live');
        this.setConnected(true);
      }
      if (typeof event.data === 'string') {
        const message=JSON.parse(event.data);
        if (message.preview_unavailable) {
          this.stopped=true;
          this.setPreviewState('unavailable', message.preview_status);
          this.connected=false;
          this.onConnectionChange();
        } else if (['queued','starting','reconnecting'].includes(message.preview_state)) {
          this.setPreviewState(message.preview_state);
          this.setConnected(false);
        }
        if ('controller' in message) {
          this.controller=message.controller;
          if (!this.controller) this.clearTouch();
          this.onConnectionChange();
        }
        if (this.pending.has(message.id)) {
          this.rtt=Math.round(performance.now()-this.pending.get(message.id));
          this.pending.delete(message.id);
        }
        return;
      }
      const bytes=new Uint8Array(event.data);
      if (bytes.length<10 || decoder.state==='closed') return;
      const tag=bytes[0], data=bytes.subarray(9);
      const remote=new DataView(event.data).getFloat64(1);
      try {
        if (tag===4) { this.playAudio(bytes,remote); return; }
        if (tag===1) {
          if (data.length<4) throw new Error('Invalid H.264 configuration');
          decoder.configure({codec:`avc1.${[...data.subarray(1,4)].map(v=>v.toString(16).padStart(2,'0')).join('')}`,description:data,optimizeForLatency:true});
          configured=true; keyframe=false;
        } else if (configured && (tag===2 || (tag===3 && keyframe))) {
          if (decoder.decodeQueueSize>10) { socket.close(); return; }
          keyframe=true;
          this.mediaTime(remote);
          decoder.decode(new EncodedVideoChunk({type:tag===2?'key':'delta',timestamp:Math.round(remote*1000),data}));
        }
      } catch { socket.close(); }
    };
    socket.onclose=()=>{
      if (this.socket !== socket) {
        if (decoder.state!=='closed') decoder.close();
        return;
      }
      this.controller=false;
      this.clearTouch();
      this.setConnected(false);
      this.clearMedia(); this.clock=null; this.lastAudio=0;
      this.audioStatus(this.audioOn?'Audio disconnected · reconnecting…':'Audio muted');
      if (decoder.state!=='closed') decoder.close();
      if (!this.stopped && !this.idle) {
        this.setPreviewState('reconnecting');
        this.retry=setTimeout(()=>this.connect(),1000);
      }
    };
    socket.onerror=()=>socket.close();
  }
  stop() {
    this.send({kind:'release'});
    this.clearTouch();
    this.stopped=true;
    this.setPreviewState('stopped');
    this.setConnected(false);
    clearInterval(this.stats); clearTimeout(this.retry);
    clearTimeout(this.idleTimer);
    document.removeEventListener('visibilitychange',this.visibility);
    window.removeEventListener('blur',this.blur);
    this.clearMedia();
    this.audioOn=false;
    this.audioContext?.close().catch(()=>{});
    if (this.audioButton) this.audioButton.onclick=null;
    this.socket?.close();
    if (this.decoder && this.decoder.state!=='closed') this.decoder.close();
  }
}
