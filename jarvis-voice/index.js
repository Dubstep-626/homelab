// Jarvis voice: joins the owner's voice channel, listens (DAVE-capable @discordjs/voice),
// transcribes with jarvis-speech, asks jarvis-bot, and speaks the reply with Kokoro (Piper fallback),
// sentence by sentence so the first one plays while the rest are synthesized.
const { Client, GatewayIntentBits, Events } = require('discord.js');
const {
  joinVoiceChannel, getVoiceConnection, EndBehaviorType, createAudioPlayer,
  createAudioResource, StreamType, AudioPlayerStatus, VoiceConnectionStatus,
  entersState, generateDependencyReport,
} = require('@discordjs/voice');
const prism = require('prism-media');
const { Readable } = require('node:stream');
const { spawn } = require('node:child_process');

const TOKEN = process.env.DISCORD_BOT_TOKEN;
const OWNER = process.env.JARVIS_OWNER_ID;
const GUILD = process.env.JARVIS_GUILD_ID;
const BOT = process.env.BOT_URL || 'http://jarvis-bot:8099';
const SPEECH = process.env.SPEECH_URL || 'http://jarvis-speech:8000';   // M920q: CPU STT fallback + voice profile
// STT endpoints in order: vult's GPU Whisper first, then the M920q CPU one.
const STT_URLS = (process.env.STT_URLS || SPEECH).split(',').map((u) => u.trim()).filter(Boolean);
const WAKE = (process.env.WAKE_WORD || 'jarvis').toLowerCase();
const REQUIRE_WAKE = (process.env.REQUIRE_WAKE_WORD || 'true') === 'true';
// Speaker verification: only Mitch's voice gets through once he has enrolled ("Jarvis, learn my voice").
// Until then the wake word stays required, even with REQUIRE_WAKE_WORD=false.
const SPEAKER_GATE = (process.env.SPEAKER_GATE || 'true') === 'true';
const SPEAKER_MIN = parseFloat(process.env.SPEAKER_MIN || '0.30');
// Saying "Jarvis" is strong evidence of intent, so a lower voice match is accepted with the wake word
const WAKE_SPEAKER_MIN = parseFloat(process.env.WAKE_SPEAKER_MIN || '0.20');
// Long clips give the voiceprint more to go on: Mitch's long sentences score 0.49-0.78, but long TV dialogue
// can reach ~0.4 because one of its many 2 s windows lands near his voice by chance. So long clips need more.
const LONG_CLIP_S = parseFloat(process.env.LONG_CLIP_S || '3.5');
const LONG_SPEAKER_MIN = parseFloat(process.env.LONG_SPEAKER_MIN || '0.45');
const NO_SPEECH_MAX = parseFloat(process.env.NO_SPEECH_MAX || '0.6');   // Whisper thinks it wasn't speech
const LOGPROB_MIN = parseFloat(process.env.LOGPROB_MIN || '-1.0');      // Whisper wasn't sure what it heard
const COOLDOWN_MS = parseInt(process.env.COOLDOWN_MS || '800', 10);     // ignore audio right after Jarvis talks (speaker echo)
// Noisy room (TV, other people): after NOISY_HITS clips of someone else's speech within NOISY_WINDOW_S,
// require the wake word until NOISY_HOLD_S pass with no foreign speech - unless the clip is strongly his.
const NOISY_HITS = parseInt(process.env.NOISY_HITS || '2', 10);
const NOISY_WINDOW_S = parseInt(process.env.NOISY_WINDOW_S || '90', 10);
const NOISY_HOLD_S = parseInt(process.env.NOISY_HOLD_S || '120', 10);
const NOISY_PASS = parseFloat(process.env.NOISY_PASS || '0.45');
let foreignAt = [];        // times of recent rejected (not-Mitch) speech
let noisy = false;
function noteForeign(text) {
  if ((text || '').split(/\s+/).length < 3) return;           // ignore coughs / one-word blips
  const now = Date.now();
  foreignAt = foreignAt.filter((t) => now - t < NOISY_WINDOW_S * 1000).concat(now);
  if (!noisy && foreignAt.length >= NOISY_HITS) { noisy = true; log('noisy room: other voices nearby, wake word required (or a strong voice match)'); }
}
function noisyNow() {
  if (noisy && Date.now() - (foreignAt[foreignAt.length - 1] || 0) > NOISY_HOLD_S * 1000) {
    noisy = false; foreignAt = []; log('noisy room: quiet again, open mic back on');
  }
  return noisy;
}
// Mixed clips (Mitch + TV/someone else): words spoken in 2 s windows scoring below this are dropped
const TRIM_BELOW = parseFloat(process.env.TRIM_BELOW || '0.22');
const ENROLL_SAMPLES = parseInt(process.env.ENROLL_SAMPLES || '12', 10);   // 3 s chunks -> ~36 s of talking
const ENROLL_WINDOW_MS = parseInt(process.env.ENROLL_WINDOW_MS || '120000', 10);
const SILENCE_MS = parseInt(process.env.SILENCE_MS || '1200', 10);
// Smart Turn: each SILENCE_MS pause ends a segment; jarvis-speech /turn judges from the audio (pitch, pace,
// trailing-off) whether Mitch finished. Finished -> answer now. Not finished -> hold up to TURN_HOLD_MS for him
// to keep going; new speech joins the same turn and is judged again as a whole. /turn down -> answer now.
const SMART_TURN = (process.env.SMART_TURN || 'false') === 'true';
const TURN_HOLD_MS = parseInt(process.env.TURN_HOLD_MS || '1500', 10);
const TTS_ENGINE = (process.env.TTS_ENGINE || 'kokoro').toLowerCase();
const KOKORO_URLS = (process.env.KOKORO_URLS || process.env.KOKORO_URL || 'http://kokoro:8880').split(',').map((u) => u.trim()).filter(Boolean);
const KOKORO_VOICE = process.env.KOKORO_VOICE || 'bm_george';
const KOKORO_SPEED = parseFloat(process.env.KOKORO_SPEED || '1.0');
// Sentence streaming: synthesize the reply one sentence at a time and start playing the first while the
// rest are still being made. Short sentences ("Yes, sir.") are merged into the next so clips aren't blips.
const TTS_STREAM = (process.env.TTS_STREAM || 'true') === 'true';
const STREAM_MIN_CHARS = parseInt(process.env.STREAM_MIN_CHARS || '20', 10);
// Ask jarvis-bot to stream its reply: it sends each sentence as the model writes it (NDJSON {"say"} lines),
// then a final line whose "rest" is anything still unspoken. An older bot answering plain JSON still works.
const BOT_STREAM = (process.env.BOT_STREAM || 'true') === 'true';
const MIN_RMS = parseInt(process.env.MIN_RMS || '350', 10);
const MIC_FILTER = process.env.MIC_FILTER || 'highpass=f=100,lowpass=f=7000,afftdn=nf=-25';

const log = (...a) => console.log(new Date().toISOString(), ...a);
console.log(generateDependencyReport());

const client = new Client({ intents: [GatewayIntentBits.Guilds, GatewayIntentBits.GuildVoiceStates] });
const player = createAudioPlayer();
player.on('error', (e) => log('player error:', e.message));

let busy = false;
let armedUntil = 0;
let lastSpokeEnd = 0;          // when Jarvis finished talking
let lastSegEnd = 0;            // when the last speech segment closed (SILENCE_MS after his last word); stage timing
let paused = false;            // "Jarvis, stop listening"
let enrolling = null;          // { start, added, timer, queue } while learning Mitch's voice
let voiceProfile = { enrolled: false, samples: 0, ready: false };
// Whisper's favourite hallucinations on silence/noise
const JUNK = /^(thank you\.?|thanks for watching!?|you|bye\.?|\.+|okay\.?|uh+|um+|hmm+|so\.?)$/i;

// ---------- audio helpers ----------
function pcmToWav(pcm, rate = 48000, channels = 2) {
  const h = Buffer.alloc(44);
  h.write('RIFF', 0); h.writeUInt32LE(36 + pcm.length, 4); h.write('WAVE', 8);
  h.write('fmt ', 12); h.writeUInt32LE(16, 16); h.writeUInt16LE(1, 20); h.writeUInt16LE(channels, 22);
  h.writeUInt32LE(rate, 24); h.writeUInt32LE(rate * channels * 2, 28); h.writeUInt16LE(channels * 2, 32);
  h.writeUInt16LE(16, 34); h.write('data', 36); h.writeUInt32LE(pcm.length, 40);
  return Buffer.concat([h, pcm]);
}

function forSpeech(text) {
  return text
    .replace(/```[\s\S]*?```/g, ' ')
    .replace(/[*_`#>~|]/g, '')
    .replace(/https?:\/\/\S+/g, 'a link')
    .replace(/\s+/g, ' ')
    .trim();
}

function ffmpeg(args, input) {
  return new Promise((resolve, reject) => {
    const p = spawn('ffmpeg', ['-hide_banner', '-loglevel', 'error', ...args]);
    const out = []; let err = '';
    p.stdout.on('data', (c) => out.push(c));
    p.stderr.on('data', (c) => { err += c; });
    p.on('error', reject);
    p.on('close', (code) => (code === 0 ? resolve(Buffer.concat(out)) : reject(new Error(`ffmpeg ${code}: ${err.slice(-300)}`))));
    p.stdin.on('error', () => {});
    p.stdin.end(input);
  });
}

function rms(pcm) {
  let sum = 0; const n = pcm.length >> 1;
  for (let i = 0; i < n; i++) { const v = pcm.readInt16LE(i * 2); sum += v * v; }
  return n ? Math.sqrt(sum / n) : 0;
}

// Mic audio -> speech-band filter + noise reduction -> 16 kHz mono WAV for Whisper
function cleanMic(pcm) {
  return ffmpeg(['-f', 's16le', '-ar', '48000', '-ac', '2', '-i', 'pipe:0',
    '-af', MIC_FILTER, '-ar', '16000', '-ac', '1', '-f', 'wav', 'pipe:1'], pcm);
}

const probeCache = new Map();
async function kokoroUp(url) {
  const c = probeCache.get(url);
  if (c && Date.now() - c.at < 30_000) return c.ok;
  let ok = false;
  try { ok = (await fetch(`${url}/v1/audio/voices`, { signal: AbortSignal.timeout(1500) })).ok; } catch {}
  probeCache.set(url, { ok, at: Date.now() });
  return ok;
}

async function synth(text) {
  if (TTS_ENGINE === 'kokoro') {
    for (const url of KOKORO_URLS) {
      if (!(await kokoroUp(url))) continue;
      try {
        const r = await fetch(`${url}/v1/audio/speech`, {
          method: 'POST', headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ model: 'kokoro', input: text, voice: KOKORO_VOICE, response_format: 'wav', speed: KOKORO_SPEED }),
          signal: AbortSignal.timeout(60_000),
        });
        if (!r.ok) throw new Error(`HTTP ${r.status}: ${(await r.text()).slice(0, 200)}`);
        return Buffer.from(await r.arrayBuffer());
      } catch (e) {
        probeCache.delete(url);
        log(`kokoro ${url} failed: ${e.message}`);
      }
    }
    log('no kokoro endpoint available, falling back to piper');
  }
  const r = await fetch(`${SPEECH}/tts`, {
    method: 'POST', headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ text }), signal: AbortSignal.timeout(90_000),
  });
  if (!r.ok) throw new Error(`tts HTTP ${r.status}`);
  return Buffer.from(await r.arrayBuffer());
}

// Split spoken text into sentences: break after . ! ? followed by a space and a capital, digit or quote,
// but not after common abbreviations; decimals ("21.5") have no space after the dot, so they stay whole.
const ABBR = /\b(?:mr|mrs|ms|dr|st|vs|etc|e\.g|i\.e|approx)\.$/i;
function sentences(text) {
  const raw = []; let start = 0; let m;
  const re = /[.!?]+["')\]]?\s+(?=["'(\[]?[A-Z0-9])/g;
  while ((m = re.exec(text))) {
    const piece = text.slice(start, m.index + m[0].trimEnd().length).trim();
    if (ABBR.test(piece)) continue;
    raw.push(piece); start = m.index + m[0].length;
  }
  if (text.slice(start).trim()) raw.push(text.slice(start).trim());
  const out = [];
  for (const p of raw) {
    if (out.length && out[out.length - 1].length < STREAM_MIN_CHARS) out[out.length - 1] += ` ${p}`;
    else out.push(p);
  }
  return out;
}

// One piece of speech -> Ogg/Opus, encoded up front with ffmpeg's native libopus so playback never waits on
// a real-time JS encoder (that was the stutter). Returns null on failure so one bad sentence doesn't sink the rest.
async function toOgg(text) {
  try {
    const t = Date.now();
    const wav = await synth(text);
    const t2 = Date.now();
    const ogg = await ffmpeg(['-i', 'pipe:0', '-ar', '48000', '-ac', '2', '-c:a', 'libopus', '-b:a', '96k', '-f', 'ogg', 'pipe:1'], wav);
    ogg.synthMs = t2 - t; ogg.encMs = Date.now() - t2;   // stage timing for the first clip
    return ogg;
  } catch (e) {
    log(`tts failed for ${JSON.stringify(text.slice(0, 60))}: ${e.message}`);
    return null;
  }
}

async function playOgg(ogg, onPlaying) {
  const t = Date.now();
  player.play(createAudioResource(Readable.from([ogg]), { inputType: StreamType.OggOpus }));
  await entersState(player, AudioPlayerStatus.Playing, 10_000).catch(() => {});
  if (onPlaying) onPlaying(Date.now() - t);
  await entersState(player, AudioPlayerStatus.Idle, 180_000).catch(() => {});
}

// Ordered speech queue: push() text as it arrives; synthesis runs one piece after another and playback follows
// right behind, so the first sentence plays while later ones are still being written or synthesized.
function makeSpeaker(lap = {}) {
  const ts = Date.now();
  let synthChain = Promise.resolve(); let playChain = Promise.resolve(); let played = 0; let queued = 0;
  return {
    push(text) {
      const clean = forSpeech(text || '');
      if (!clean) return;
      for (const part of (TTS_STREAM ? sentences(clean) : [clean])) {
        queued += 1;
        const clip = (synthChain = synthChain.then(() => toOgg(part)));
        playChain = playChain.then(async () => {
          const ogg = await clip;
          if (!ogg) return;
          const first = !played;
          if (first) {
            lap.tts = Date.now() - ts; lap.audioAt = Date.now();   // first audio
            lap.kokoro = ogg.synthMs; lap.opus = ogg.encMs;
          }
          played += 1;
          await playOgg(ogg, first ? (ms) => { lap.play = ms; lap.playingAt = Date.now(); } : null);
        });
      }
    },
    async done() {
      await playChain;
      if (queued) lastSpokeEnd = Date.now();
      return { played, queued, ms: Date.now() - ts };
    },
  };
}

async function say(text, lap = {}) {
  const sp = makeSpeaker(lap);
  sp.push(text);
  const { played, queued, ms } = await sp.done();
  if (!queued) return;
  if (queued > 1) log(`spoke ${played}/${queued} sentences, first audio after ${lap.tts ?? '-'} ms, all done ${ms} ms`);
  if (!played) throw new Error('tts produced no audio');
}

// POST /ask and speak the reply, sentence by sentence as the bot streams it. Returns the bot's final object.
async function askAndSpeak(body, lap, t0) {
  lap.askAt = Date.now();
  const res = await fetch(`${BOT}/ask`, {
    method: 'POST', headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ ...body, stream: BOT_STREAM }), signal: AbortSignal.timeout(290_000),
  });
  const sp = makeSpeaker(lap);
  let final = null;
  if ((res.headers.get('content-type') || '').includes('ndjson') && res.body) {
    const dec = new TextDecoder(); let buf = '';
    const take = (line) => {
      if (!line.trim()) return;
      const msg = JSON.parse(line);
      if (msg.say !== undefined) {
        if (lap.firstSay === undefined) { lap.firstSay = Date.now() - t0 - lap.stt; lap.firstSayAt = Date.now(); }
        sp.push(msg.say);
      } else final = msg;
    };
    for await (const chunk of res.body) {
      buf += dec.decode(chunk, { stream: true });
      let nl;
      while ((nl = buf.indexOf('\n')) >= 0) { take(buf.slice(0, nl)); buf = buf.slice(nl + 1); }
    }
    take(buf + dec.decode());
  } else {
    const j = await res.json();
    final = { ...j, rest: j.rest ?? j.reply };
  }
  final = final || {};
  lap.llm = Date.now() - t0 - lap.stt;
  if (final.ignored) return final;
  log('reply:', JSON.stringify(final.reply), final.streamed ? `(streamed${final.rest ? `, rest ${JSON.stringify(final.rest)}` : ''})` : '');
  if (final.rest) sp.push(final.rest);
  else if (!final.streamed) sp.push("I didn't get an answer.");
  const { played, queued, ms } = await sp.done();
  if (queued > 1) log(`spoke ${played}/${queued} pieces, all done ${ms} ms`);
  if (queued && !played) throw new Error('tts produced no audio');
  return final;
}

// ---------- speech-to-text with GPU -> CPU fallback ----------
const sttDown = new Map();   // url -> time it last failed (skip it for 30 s)
async function stt(wav) {
  let lastErr = null;
  for (const url of STT_URLS) {
    if (Date.now() - (sttDown.get(url) || 0) < 30_000 && url !== STT_URLS[STT_URLS.length - 1]) continue;
    try {
      const r = await fetch(`${url}/stt`, {
        method: 'POST', headers: { 'content-type': 'audio/wav' }, body: wav,
        signal: AbortSignal.timeout(url === STT_URLS[STT_URLS.length - 1] ? 60_000 : 15_000),
      });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      return { ...(await r.json()), via: url };
    } catch (e) {
      sttDown.set(url, Date.now());
      lastErr = e;
      log(`stt ${url} failed: ${e.message}`);
    }
  }
  throw lastErr || new Error('no STT endpoint');
}

async function speaker(path, wav) {
  try {
    const r = await fetch(`${SPEECH}${path}`, {
      method: wav ? 'POST' : 'GET', headers: wav ? { 'content-type': 'audio/wav' } : {},
      body: wav, signal: AbortSignal.timeout(10_000),
    });
    return await r.json();
  } catch (e) {
    log(`speaker ${path} failed: ${e.message}`);
    return null;
  }
}

async function refreshProfile() {
  const s = await speaker('/speaker');
  const before = JSON.stringify(voiceProfile);
  if (s) voiceProfile = { enrolled: !!s.enrolled, samples: s.samples || 0, ready: !!s.ready };
  if (JSON.stringify(voiceProfile) !== before) log(`voice profile: ${JSON.stringify(voiceProfile)}`);
}
// jarvis-speech may still be loading its models when this container starts (they restart together on a
// rebuild); keep asking until the speaker model is ready, instead of believing "not enrolled" forever.
setInterval(() => { if (!voiceProfile.ready) refreshProfile().catch(() => {}); }, 15_000);

// Keep only the words spoken while Mitch's voice was present. Each word is scored by the best 2 s speaker
// window covering its middle; words where every covering window is clearly someone else (< TRIM_BELOW)
// are dropped. Short clips (no windows), or clips where nothing would be dropped, pass through unchanged.
function trimToMitch(text, words, windows) {
  if (!Array.isArray(words) || !words.length || !Array.isArray(windows) || windows.length < 2) return text;
  let dropped = 0;
  const kept = words.filter((w) => {
    const mid = (w.s + w.e) / 2;
    const cover = windows.filter((x) => x.s <= mid && mid <= x.e);
    if (!cover.length) return true;                               // silence-skipped window: keep
    const ok = Math.max(...cover.map((x) => x.score)) >= TRIM_BELOW;
    if (!ok) dropped += 1;
    return ok;
  });
  if (!dropped || !kept.length) return text;
  const out = kept.map((w) => w.w).join('').replace(/\s+/g, ' ').trim();
  log(`trimmed ${dropped}/${words.length} words not in Mitch's voice -> ${JSON.stringify(out)}`);
  return out;
}

// Seconds from the first word to the last. Clips also carry the pause before a turn ends (up to TURN_HOLD_MS), which
// pushed a short question past LONG_CLIP_S. No word times: the clip length.
function speechSeconds(words, clipS) {
  if (!Array.isArray(words) || !words.length) return clipS;
  const span = words[words.length - 1].e - words[0].s;
  return span > 0 ? Math.min(span, clipS) : clipS;
}

// Why this clip isn't accepted as Mitch, or null if it is. No score while the gate is on means the voice check failed
// or timed out (over a minute of TV takes the CPU model more than its 10 s): then only the wake word gets through.
function voiceReject(score, saidWake, clipS, gated, speechS = clipS) {
  if (score === null) return gated && !saidWake ? `voice check gave no score (${clipS.toFixed(1)} s clip), wake word needed` : null;
  const long = speechS >= LONG_CLIP_S;
  const min = saidWake ? WAKE_SPEAKER_MIN : (long ? LONG_SPEAKER_MIN : SPEAKER_MIN);
  if (score >= min) return null;
  return `not Mitch's voice (${score} < ${min}${saidWake ? ', wake word' : long ? `, ${speechS.toFixed(1)} s of speech` : ''})`;
}

// Returns { cmd, wake } - cmd '' if only the wake word was said - or null to ignore.
function extractCommand(text, score = null) {
  const t = text.trim();
  if (!t) return null;
  // "Hey Jarvis, X" -> X.  "X, Jarvis?" / "X Jarvis Y" -> the sentence without the name (it used to strip
  // everything up to the name, so "How are you doing today, Jarvis?" became an empty wake call).
  const lead = new RegExp(`^\\s*(?:(?:hey|ok|okay|yo)[\\s,]+)?${WAKE}\\b[\\s,.!?:-]*`, 'i');
  if (lead.test(t)) return { cmd: t.replace(lead, '').trim(), wake: true };
  // "<someone else's words>. Hey, Jarvis." -> a fresh call: drop what came before (often the TV) and answer "Yes, sir?"
  const trailingCall = new RegExp(`\\b(?:hey|ok|okay|yo)[\\s,]+${WAKE}[\\s,.!?]*$`, 'i');
  if (trailingCall.test(t)) return { cmd: '', wake: true };
  const anywhere = new RegExp(`[\\s,]*\\b(?:hey\\s+)?${WAKE}\\b[,.!?]?`, 'gi');
  if (anywhere.test(t)) {
    const cmd = t.replace(anywhere, ' ').replace(/\s+([,.!?])/g, '$1').replace(/\s{2,}/g, ' ').replace(/^[\s,.!?-]+/, '').trim();
    return { cmd: /^[.!?,]*$/.test(cmd) ? '' : cmd, wake: true };
  }
  const needWake = REQUIRE_WAKE || paused || (SPEAKER_GATE && !voiceProfile.enrolled)
    || (noisyNow() && !(score !== null && score >= NOISY_PASS));
  if (!needWake || Date.now() < armedUntil) return { cmd: t, wake: false };
  return null;
}

// ---------- the conversation loop ----------
// ---------- voice enrollment ----------
// Every utterance during enrollment is cut into 3 s chunks; each chunk becomes one voice sample. It runs on its
// own queue and never sets `busy`, so long continuous talking isn't dropped while samples are processed.
const CHUNK = 48000 * 2 * 2 * 3;   // 3 s of 48 kHz stereo s16le
function startEnroll() {
  if (enrolling) clearTimeout(enrolling.timer);
  enrolling = { start: voiceProfile.samples, added: 0, queue: Promise.resolve(), timer: setTimeout(() => finishEnroll(true), ENROLL_WINDOW_MS) };
}
function enrollUtterance(pcm) {
  const e = enrolling;
  e.queue = e.queue.then(async () => {
    for (let off = 0; off + 48000 * 2 * 2 * 1.5 <= pcm.length && enrolling === e; off += CHUNK) {
      const piece = pcm.subarray(off, Math.min(off + CHUNK, pcm.length));
      if (rms(piece) < MIN_RMS) continue;
      let wav;
      try { wav = await cleanMic(piece); } catch { wav = pcmToWav(piece); }
      const r = await speaker('/speaker/enroll', wav);
      if (!r || r.error) { log(`enroll sample failed: ${JSON.stringify(r)}`); continue; }
      e.added += 1;
      log(`enroll sample ${e.added}/${ENROLL_SAMPLES} (profile now ${r.samples})`);
      if (e.added >= ENROLL_SAMPLES || r.samples >= 80) { await finishEnroll(false); return; }
    }
  }).catch((err) => log('enroll error:', err.message));
}
async function finishEnroll(timedOut) {
  const e = enrolling;
  if (!e) return;
  clearTimeout(e.timer);
  enrolling = null;
  await refreshProfile();
  busy = true;
  try {
    if (voiceProfile.enrolled && (!timedOut || e.added >= 4)) {
      await say(`Got it, sir. ${e.added} samples, and I know your voice now; anyone else in the room can save their breath.`);
    } else {
      await say(`I only caught ${e.added} usable samples, sir. Say "learn my voice" and try again, a little closer to the mic.`);
    }
  } finally {
    busy = false;
  }
}

async function handleUtterance(pcm) {
  if (enrolling) {
    log(`enroll utterance: ${(pcm.length / 192000).toFixed(1)} s, rms ${rms(pcm).toFixed(0)}`);
    enrollUtterance(pcm);
    return;
  }
  if (busy) return;
  if (pcm.length < 48000 * 2 * 2 * 0.4) return; // under 0.4 s: a cough or a click
  const level = rms(pcm);
  if (level < MIN_RMS) { log(`ignored quiet audio (rms ${level.toFixed(0)} < ${MIN_RMS})`); return; }
  busy = true;
  const t0 = Date.now(); const lap = {};
  lap.turn = lastSegEnd ? t0 - lastSegEnd : null;   // segment closed -> utterance handled (Smart Turn check)
  try {
    let wav;
    try { wav = await cleanMic(pcm); } catch (e) { log('mic filter failed, sending raw:', e.message); wav = pcmToWav(pcm); }
    lap.mic = Date.now() - t0;

    // STT and speaker check run in parallel
    const tParallel = Date.now();
    const timed = (p, k) => p.finally(() => { lap[k] = Date.now() - tParallel; });
    const [heard, spk] = await Promise.all([
      timed(stt(wav), 'sttOnly'),
      timed(SPEAKER_GATE && voiceProfile.enrolled ? speaker('/speaker/verify', wav) : Promise.resolve(null), 'spk'),
    ]);
    let text = (heard.text || '').trim();
    lap.stt = Date.now() - t0;
    const score = spk && typeof spk.score === 'number' ? spk.score : null;
    log(`heard: ${JSON.stringify(text)} | no_speech ${heard.no_speech} logprob ${heard.logprob} | speaker ${score ?? '-'} | via ${heard.via}`);

    if (!text || JUNK.test(text)) return;
    if (heard.no_speech > NO_SPEECH_MAX || heard.logprob < LOGPROB_MIN) { log('ignored: low-confidence transcript'); return; }
    const saidWake = new RegExp(`\\b${WAKE}\\b`, 'i').test(text);
    const clipS = pcm.length / 192000;
    const rejected = voiceReject(score, saidWake, clipS, SPEAKER_GATE && voiceProfile.enrolled, speechSeconds(heard.words, clipS));
    if (rejected) {
      log(`ignored: ${rejected}`);
      if (score !== null) noteForeign(text);
      return;
    }
    text = trimToMitch(text, heard.words, spk && spk.windows);

    // Voice-control commands (handled here, never sent to the brain)
    if (/\b(learn|enrol+|train|memori[sz]e)\b.{0,15}\bmy voice\b/i.test(text)) {
      await say("Very well, sir. Talk to me for half a minute or so: read something aloud, describe your day, anything. I'll tell you when I have it.");
      startEnroll();   // after the intro, so Jarvis's own voice isn't enrolled
      return;
    }
    if (/\b(forget|reset|delete)\b.{0,15}\bmy voice\b/i.test(text)) {
      await speaker('/speaker/reset', Buffer.alloc(0));
      await refreshProfile();
      await say("Done, sir. Your voice profile is gone; I'll need the wake word again until you teach me.");
      return;
    }
    const ex = extractCommand(text, score);
    if (ex === null && noisy) log(`ignored: noisy room, no wake word (voice match ${score} < ${NOISY_PASS})`);
    if (ex === null) return;
    if (/\b(stop listening|go to sleep|mute yourself|stand by)\b/i.test(ex.cmd)) {
      paused = true;
      await say("Standing by, sir. Say my name and 'wake up' when you need me.");
      return;
    }
    if (paused) {
      if (ex.wake && /\b(wake up|start listening|i need you|you there)\b/i.test(ex.cmd)) {
        paused = false;
        await say('At your service, sir.');
      }
      return;
    }
    if (ex.cmd === '' || /^[.!?]*$/.test(ex.cmd)) {
      armedUntil = Date.now() + 10_000;
      await say('Yes, sir?');
      return;
    }
    armedUntil = 0;
    const tBrain = Date.now();
    const brain = await fetch(`${BOT}/brain`, { signal: AbortSignal.timeout(10_000) })
      .then((r) => r.json()).catch(() => ({ up: false }));
    lap.brain = Date.now() - tBrain;
    if (!brain.up) await say('One moment, I need to wake up the X570.');
    // open_mic: no wake word was said, so the bot first checks the words were meant for Jarvis
    const final = await askAndSpeak({ text: ex.cmd, open_mic: !ex.wake, noisy: noisyNow() }, lap, t0);
    if (final.ignored) { log(`ignored: not addressed to Jarvis (${lap.llm} ms check)`); noteForeign(text); return; }   // room conversation counts as noise too
    log(`timing: stt ${lap.stt}ms | first sentence from bot ${lap.firstSay ?? '-'}ms | bot done ${lap.llm}ms | ` +
      `total-to-voice ${lap.audioAt ? lap.audioAt - t0 : '-'}ms (+${SILENCE_MS}ms silence wait)`);
    // Per-stage breakdown, from the moment the last segment closed to Discord starting playback.
    const v = (x) => (x === undefined || x === null ? '-' : `${x}`);
    const queued = lap.audioAt && lap.firstSayAt ? lap.audioAt - lap.firstSayAt - (lap.kokoro || 0) - (lap.opus || 0) : null;
    log(`stages: silence ${SILENCE_MS} | turn ${v(lap.turn)} | mic ${v(lap.mic)} | stt ${v(lap.sttOnly)} (spk ${v(lap.spk)}) | ` +
      `brain ${v(lap.brain)} | bot-first ${lap.firstSayAt ? lap.firstSayAt - lap.askAt : '-'} | kokoro ${v(lap.kokoro)} | ` +
      `opus ${v(lap.opus)} | wait ${v(queued)} | play-start ${v(lap.play)} | ` +
      `TOTAL seg->playing ${lap.playingAt ? lap.playingAt - (t0 - (lap.turn || 0)) : "-"} ms`);
  } catch (e) {
    log('utterance failed:', e.message);
    await say('Apologies, sir, something went wrong on my end.').catch(() => {});
  } finally {
    busy = false;
  }
}

// ---------- Smart Turn: is he done talking? ----------
let turnBuf = [];          // PCM segments of the turn in progress (48 kHz stereo s16le)
let turnTimer = null;      // hold timer after an "incomplete" verdict
let turnSeq = 0;           // bumps when new speech starts, so a stale /turn answer is ignored
const TURN_MAX_BYTES = 48000 * 2 * 2 * 8;   // the model looks at the last 8 s
const TURN_PAD = Buffer.alloc(48000 * 2 * 2 * 0.2);   // 200 ms of trailing silence, as after a real VAD stop

async function turnCheck(pcm) {
  const tail = pcm.length > TURN_MAX_BYTES ? pcm.subarray(pcm.length - TURN_MAX_BYTES) : pcm;
  try {
    const r = await fetch(`${SPEECH}/turn`, {
      method: 'POST', headers: { 'content-type': 'audio/wav' },
      body: pcmToWav(Buffer.concat([tail, TURN_PAD])), signal: AbortSignal.timeout(2000),
    });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    return await r.json();
  } catch (e) {
    log(`turn check failed (${e.message}); answering now`);
    return null;
  }
}

function finishTurn(why) {
  clearTimeout(turnTimer); turnTimer = null;
  const pcm = Buffer.concat(turnBuf); turnBuf = [];
  if (!pcm.length) return;
  log(`turn end (${why}): ${(pcm.length / 192000).toFixed(1)} s`);
  handleUtterance(pcm);
}

async function segmentEnded(pcm) {
  lastSegEnd = Date.now();
  if (!SMART_TURN || enrolling || busy) { handleUtterance(pcm); return; }
  clearTimeout(turnTimer); turnTimer = null;
  turnBuf.push(pcm);
  const seq = turnSeq;
  const t = Date.now();
  const res = await turnCheck(Buffer.concat(turnBuf));
  if (seq !== turnSeq) return;                // he started talking again while we checked: that segment decides
  if (!res || res.complete) { finishTurn(res ? `complete p=${res.prob} in ${Date.now() - t} ms` : 'no turn check'); return; }
  log(`turn: not finished (p=${res.prob}, ${Date.now() - t} ms); holding ${TURN_HOLD_MS} ms`);
  turnTimer = setTimeout(() => finishTurn('hold expired'), TURN_HOLD_MS);
}

function listen(connection) {
  const receiver = connection.receiver;
  receiver.speaking.on('start', (userId) => {
    log(`speaking start: ${userId}${userId === OWNER ? ' (owner)' : ''} busy=${busy} sub=${receiver.subscriptions.has(userId)}`);
    if (userId !== OWNER || busy || receiver.subscriptions.has(userId)) return;
    if (Date.now() - lastSpokeEnd < COOLDOWN_MS) return;   // his mic picking up Jarvis through the speakers
    if (turnTimer || turnBuf.length) { clearTimeout(turnTimer); turnTimer = null; turnSeq++; }   // still his turn
    const opus = receiver.subscribe(userId, { end: { behavior: EndBehaviorType.AfterSilence, duration: SILENCE_MS } });
    const decoder = new prism.opus.Decoder({ rate: 48000, channels: 2, frameSize: 960 });
    const chunks = [];
    opus.on('error', (e) => log('receive error:', e.message));
    decoder.on('error', (e) => log('decode error:', e.message));
    decoder.on('data', (c) => chunks.push(c));
    decoder.on('end', () => { const pcm = Buffer.concat(chunks); log(`utterance: ${(pcm.length / 192000).toFixed(1)} s, rms ${rms(pcm).toFixed(0)}`); segmentEnded(pcm); });
    opus.pipe(decoder);
  });
}

// ---------- follow the owner between voice channels ----------
async function join(channel) {
  const existing = getVoiceConnection(channel.guild.id);
  if (existing && existing.joinConfig.channelId === channel.id) return;
  if (existing) existing.destroy();
  log(`joining ${channel.name}`);
  const connection = joinVoiceChannel({
    channelId: channel.id, guildId: channel.guild.id,
    adapterCreator: channel.guild.voiceAdapterCreator, selfDeaf: false, selfMute: false,
  });
  connection.on('error', (e) => log('connection error:', e.message));
  connection.on(VoiceConnectionStatus.Disconnected, async () => {
    try {
      await Promise.race([
        entersState(connection, VoiceConnectionStatus.Signalling, 5_000),
        entersState(connection, VoiceConnectionStatus.Connecting, 5_000),
      ]);
    } catch {
      connection.destroy();
    }
  });
  try {
    await entersState(connection, VoiceConnectionStatus.Ready, 30_000);
  } catch (e) {
    log('voice connection never became ready:', e.message);
    connection.destroy();
    return;
  }
  connection.subscribe(player);
  listen(connection);
  log('ready and listening');
}

function leave(guildId) {
  const c = getVoiceConnection(guildId);
  if (c) { log('owner left voice; leaving'); c.destroy(); }
}

client.on(Events.VoiceStateUpdate, (oldState, newState) => {
  if (newState.id !== OWNER) return;
  if (newState.channelId && newState.channelId !== oldState.channelId) join(newState.channel);
  else if (!newState.channelId && oldState.channelId) leave(oldState.guild.id);
});

client.once(Events.ClientReady, async () => {
  log(`voice logged in as ${client.user.tag}; following owner ${OWNER}`);
  log(`stt: ${STT_URLS.join(' -> ')} | wake word ${REQUIRE_WAKE ? 'required' : 'off'} | speaker gate ${SPEAKER_GATE ? `on (min ${SPEAKER_MIN})` : 'off'}`);
  await refreshProfile();
  const guild = client.guilds.cache.get(GUILD);
  const vs = guild && guild.voiceStates.cache.get(OWNER);
  if (vs && vs.channel) join(vs.channel);
});

require('node:http').createServer((req, res) => {
  const conn = GUILD ? getVoiceConnection(GUILD) : null;
  const ok = client.isReady();
  res.writeHead(ok ? 200 : 503, { 'content-type': 'application/json' });
  res.end(JSON.stringify({ discord: ok, in_voice: !!conn, voice_state: conn ? conn.state.status : null, busy, paused, noisy,
    enrolling: !!enrolling, voice_profile: voiceProfile }));
}).listen(8098);

client.login(TOKEN);
