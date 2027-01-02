const AC = window.AudioContext || window.webkitAudioContext;
let ctx = null;
function ac(){ if(!ctx) ctx = new AC(); if(ctx.state==='suspended') ctx.resume(); return ctx; }
function tone(f, t0, dur, type, vol, slideTo){
  const c=ac(), o=c.createOscillator(), g=c.createGain();
  o.type=type||'sine'; o.frequency.setValueAtTime(f,t0);
  if(slideTo) o.frequency.exponentialRampToValueAtTime(slideTo,t0+dur);
  g.gain.setValueAtTime(0.0001,t0);
  g.gain.exponentialRampToValueAtTime(vol||0.2,t0+0.01);
  g.gain.exponentialRampToValueAtTime(0.0001,t0+dur);
  o.connect(g).connect(c.destination); o.start(t0); o.stop(t0+dur+0.02);
}
function noise(t0,dur,vol,hp){
  const c=ac(), b=c.createBuffer(1, c.sampleRate*dur, c.sampleRate), d=b.getChannelData(0);
  for(let i=0;i<d.length;i++) d[i]=(Math.random()*2-1);
  const s=c.createBufferSource(); s.buffer=b; const g=c.createGain(), f=c.createBiquadFilter();
  f.type='highpass'; f.frequency.value=hp||800;
  g.gain.setValueAtTime(vol||0.15,t0); g.gain.exponentialRampToValueAtTime(0.0001,t0+dur);
  s.connect(f).connect(g).connect(c.destination); s.start(t0); s.stop(t0+dur);
}
const sfx = {
  chime(){ const t=ac().currentTime; [523,659,784,1046].forEach((f,i)=>tone(f,t+i*0.08,0.9,'sine',0.18)); tone(2093,t,1.2,'sine',0.06); },
  whoosh(){ const t=ac().currentTime; noise(t,0.7,0.25,400); tone(120,t,0.7,'sawtooth',0.12,1400); },
  pop(){ const t=ac().currentTime; tone(900,t,0.08,'sine',0.3,180); },
  ambient(){ const t=ac().currentTime; [110,165,220,275].forEach(f=>tone(f,t,6,'sine',0.05)); tone(55,t,6,'triangle',0.12); },
  power(){ const t=ac().currentTime; tone(60,t,0.5,'sawtooth',0.15,240); tone(880,t+0.35,0.6,'sine',0.12); },
  glitch(){ const t=ac().currentTime; [220,180,260,150].forEach((f,i)=>tone(f,t+i*0.05,0.05,'square',0.12)); noise(t,0.3,0.2,1500); }
};
document.querySelectorAll('button').forEach(b=>b.addEventListener('click',()=>{ ac(); sfx[b.dataset.s](); }));
